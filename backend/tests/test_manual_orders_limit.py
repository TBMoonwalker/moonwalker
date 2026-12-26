"""Limit-order arming + monitoring regression coverage (task t4-limit-arming).

Frozen from the acceptance criteria of docs/designs/manual-order-both-modes.md
(APPROVED 2026-12-11) plus the owner restart decision of 2026-12-16 recorded in
the run log:

1. A manual limit buy with a valid precision-conforming price passes the same
   gate set as market (delisting, deny, pause), submits through the placement
   workflow, and arms the OpenTrades manual_limit_* single slot (order id,
   price, amount, armed_at); a missing or exchange-precision-failing price is
   rejected with a typed result and places no order.
2. A second manual limit while one is armed is refused with a typed rejected
   result carrying reason manual_limit_armed; the slot never holds two orders.
3. The per-ticker reconcile decides from fetch-order evidence only: filled ->
   booked exactly once with SO math; partially filled -> stays armed with the
   reserved quote; terminal without fill evidence -> quarantined with reason
   buy_fill_evidence_missing (never silently dropped); inactive/canceled -> the
   slot is cleared.
4. An armed manual limit never times out; a partial fill stays armed (standard
   exchange behavior).
5. A restart recovers the armed state from durable placement-journal/slot
   state, monitoring continues without re-submission, and surviving a restart
   is not itself a quarantine trigger.
6. A mission pause does not stop monitoring: the ticker keeps reconciling
   armed manual limits each tick (fills booked).
7. Arming a manual limit first cancels an armed TP limit through the
   confirmed-cancel path; a failed cancel refuses the arming (typed result).

Boundaries: submission scenarios drive the operator endpoint handler
(POST /orders/buy/{symbol}/{ordersize} with type=limit and the price carried
in query and body, mirroring how the frozen t3 market tests carry type);
monitoring scenarios drive the DCA engine's per-ticker path
(process_ticker_data). Exchange interaction is stubbed at the ccxt client
boundary (the established test_accumulation_execution.py pattern), so the
contract is asserted through durable state (OpenTrades slot, placement
journal, Trades/TradeExecutions), the typed mutation contract, and recorded
exchange effects — never through implementation-specific adapter names.

What fails today: the limit path does not exist. type=limit is refused at the
endpoint with a 400 error response (no typed mutation), nothing arms the slot,
there is no manual_limit_armed refusal, the ticker path has no manual-limit
reconcile (so no mission-pause monitoring exemption), and manual-limit arming
has no TP-cancel-at-arm step. Every test here fails on an assertion.
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import ccxt.async_support as ccxt
import model
import pytest
import pytest_asyncio
import service.config.settings as config_module
from controller import orders as orders_controller
from service.autopilot import ResolvedTradingPolicy
from service.config import Config, parse_denylist_tokens
from service.dca import Dca
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.admission.capital_budget import (
    CapitalBudgetService,
    load_pending_capital,
)
from service.orders.admission.delisting_protection import DelistingProtectionService
from service.orders.placement.intents import PlacementIntentState
from tortoise import Tortoise

SYMBOL = "BTC/USDC"
BASE_TOKEN = "BTC"
ORDERSIZE = 25.0

# The 0.01 price tick of the stubbed market: 95.0 conforms, 95.005 does not.
LIMIT_PRICE = "95.0"
LIMIT_PRICE_FLOAT = 95.0
INVALID_PRECISION_PRICE = "95.005"

# The seeded position buys 1.0 base for 100.0 quote at 100.0 and is marked at
# 95.0, so the actual-PnL evaluation is exactly -5.0%: a distinctive value no
# requested amount can produce by accident (the frozen t3 market seed).
MARK_PRICE = 95.0
EXPECTED_SO_PERCENTAGE = -5.0

# The resting-limit order id the stubbed exchange acks submissions with.
ARMED_ORDER_ID = "exchange-manual-limit-1"

# A long-resting armed_at: far beyond any plausible limit timeout.
STALE_ARMED_AT = "2026-10-01T00:00:00+00:00"

QUARANTINE_STATES = frozenset(
    {
        PlacementIntentState.QUARANTINED.value,
        PlacementIntentState.RESTORED_QUARANTINED.value,
    }
)
# The typed statuses a successfully armed resting order may map to: the order
# was placed and is monitored, but the fill outcome is not yet known.
ARMING_SUCCESS_STATUSES = frozenset({"applied", "indeterminate"})


class _StubRedis:
    async def publish(self, _channel, _message) -> int:
        return 1


async def _pinned_config_instance(cls) -> Config:
    """Return the fixture config singleton without the class-level lock."""
    if cls._instance is None:
        cls._instance = Config()
    return cls._instance


def _resting_evidence(order_id: str) -> dict[str, Any]:
    """Return fetch evidence for a resting, unfilled limit order."""
    return {
        "id": order_id,
        "orderid": order_id,
        "symbol": SYMBOL,
        "side": "buy",
        "type": "limit",
        "status": "open",
        "amount": 1.0,
        "filled": 0.0,
        "remaining": 1.0,
        "average": 0.0,
        "price": LIMIT_PRICE_FLOAT,
        "cost": 0.0,
        "fee": None,
        "timestamp": "1778000100000",
    }


def _partial_fill_evidence(order_id: str) -> dict[str, Any]:
    """Return fetch evidence for a partially filled, still-open limit order."""
    return {
        **_resting_evidence(order_id),
        "filled": 0.4,
        "remaining": 0.6,
        "average": LIMIT_PRICE_FLOAT,
    }


def _filled_evidence(order_id: str) -> dict[str, Any]:
    """Return fetch evidence for a fully filled limit order.

    The fill price matches the mark and the ticker price, so the SO math is
    -5.0% under any evaluation price the booking may legitimately use.
    """
    return {
        **_resting_evidence(order_id),
        "status": "closed",
        "filled": 1.0,
        "remaining": 0.0,
        "average": MARK_PRICE,
        "price": MARK_PRICE,
        "cost": MARK_PRICE,
        "fees": 0.001,
        "amount_fee": 0.0,
        "precision": 8,
    }


def _terminal_unproven_evidence(order_id: str) -> dict[str, Any]:
    """Return terminal fetch evidence that proves no fill quantity."""
    return {
        "id": order_id,
        "orderid": order_id,
        "symbol": SYMBOL,
        "side": "buy",
        "type": "limit",
        "status": "closed",
        "amount": 0.0,
        "filled": 0.0,
        "remaining": 0.0,
        "average": None,
        "price": None,
        "cost": 0.0,
        "timestamp": "1778000100000",
    }


def _canceled_evidence(order_id: str) -> dict[str, Any]:
    """Return fetch evidence for an inactive/canceled limit order."""
    return {
        **_resting_evidence(order_id),
        "status": "canceled",
        "filled": 0.0,
        "remaining": 0.0,
    }


class _ManualLimitClient:
    """A ccxt client double recording submissions, evidence, and cancels.

    Stubs at the transport boundary (the established
    test_accumulation_execution.py pattern): the real exchange adapters run
    against this client, so the tests assert the contract through durable
    state and the typed mutation contract instead of adapter method names.
    """

    id = "binance"
    precisionMode = ccxt.TICK_SIZE

    def __init__(self) -> None:
        self.markets = {
            "BTC/USDC": {
                "id": "BTCUSDC",
                "symbol": "BTC/USDC",
                "spot": True,
                "active": True,
                "precision": {"price": 0.01, "amount": 0.001},
                "limits": {"cost": {"min": 5}, "amount": {"min": 0.001, "max": 100}},
            }
        }
        self.balance = {"free": {"USDC": "10000", "BTC": "0"}, "used": {"USDC": "0"}}
        self.submissions: list[dict[str, Any]] = []
        self.fetch_calls: list[tuple[str, str]] = []
        self.cancellations: list[tuple[str, str]] = []
        # order_id -> base fetch_order status (persisted script).
        self.order_statuses: dict[str, dict[str, Any]] = {}
        # order_id -> fetch status served once cancel_order took effect.
        self.cancel_effects: dict[str, dict[str, Any]] = {}
        self.cancelled_ids: set[str] = set()
        self.order_response_id = ARMED_ORDER_ID
        self.clock = "1778000100000"

    def price_to_precision(self, symbol: str, value: Any) -> str:
        return ccxt.decimal_to_precision(
            value,
            ccxt.ROUND,
            self.markets[symbol]["precision"]["price"],
            self.precisionMode,
        )

    def amount_to_precision(self, symbol: str, value: Any) -> str:
        return ccxt.decimal_to_precision(
            value,
            ccxt.TRUNCATE,
            self.markets[symbol]["precision"]["amount"],
            self.precisionMode,
        )

    async def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "ask": str(MARK_PRICE),
            "bid": str(MARK_PRICE),
            "last": str(MARK_PRICE),
            "timestamp": int(self.clock),
        }

    async def fetch_balance(self, params: Any = None) -> dict[str, Any]:
        return copy.deepcopy(self.balance)

    async def create_order(
        self,
        symbol: str,
        order_type: Any = None,
        side: Any = None,
        amount: Any = None,
        price: Any = None,
        params: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        order_type = order_type or kwargs.get("type") or kwargs.get("ordertype")
        side = side if side is not None else kwargs.get("side")
        amount = amount if amount is not None else kwargs.get("amount")
        price = price if price is not None else kwargs.get("price")
        merged_params = dict(params or kwargs.get("params") or {})
        self.submissions.append(
            {
                "symbol": symbol,
                "order_type": str(order_type or ""),
                "side": str(side or ""),
                "amount": amount,
                "price": price,
                "params": merged_params,
            }
        )
        numeric_amount = float(amount) if amount is not None else 0.0
        numeric_price = float(price) if price is not None else None
        return {
            "id": self.order_response_id,
            "clientOrderId": merged_params.get("clientOrderId")
            or merged_params.get("newClientOrderId"),
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "status": "open",
            "amount": numeric_amount,
            "filled": 0.0,
            "remaining": numeric_amount,
            "average": 0.0,
            "price": numeric_price,
            "cost": 0.0,
            "timestamp": int(self.clock),
            "fee": None,
            "info": {},
        }

    async def fetch_order(
        self, order_id: str, symbol: Any = None
    ) -> dict[str, Any] | None:
        self.fetch_calls.append((str(order_id), str(symbol)))
        if order_id in self.cancelled_ids and order_id in self.cancel_effects:
            return dict(self.cancel_effects[order_id])
        status = self.order_statuses.get(order_id)
        return dict(status) if status is not None else None

    async def cancel_order(self, order_id: str, symbol: Any = None) -> dict[str, Any]:
        self.cancellations.append((str(order_id), str(symbol)))
        if order_id in self.cancel_effects:
            self.cancelled_ids.add(order_id)
        return {"id": order_id, "symbol": symbol, "status": "open"}

    async def close(self) -> None:
        return None


class _ScheduledDelistExchange:
    """Adapter double staging a scheduled delisting for BTC/USDC."""

    async def fetch_market_metadata(
        self, config: Any, **kwargs: Any
    ) -> list[dict[str, Any]]:
        return [{"id": "BTCUSDC", "symbol": SYMBOL, "spot": True, "active": True}]

    async def fetch_spot_delist_schedule(self, config: Any) -> list[dict[str, Any]]:
        return [{"delistTime": 1_900_000_000_000, "symbols": ["BTCUSDC"]}]

    async def close(self) -> None:
        return None


@dataclass
class _ManualLimitEnv:
    """One isolated manual-limit scenario: DB, config, lifecycle, stub."""

    lifecycle: DcaOrderLifecycle
    config_service: Config
    client: _ManualLimitClient
    deal_id: str


def _lifecycle_with_client(
    client: _ManualLimitClient, monkeypatch: pytest.MonkeyPatch
) -> DcaOrderLifecycle:
    """Build a lifecycle whose exchange transport is the recording client."""
    lifecycle = DcaOrderLifecycle()
    lifecycle.exchange.exchange = client  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]
    monkeypatch.setattr(lifecycle.exchange, "_ensure_exchange", AsyncMock())
    monkeypatch.setattr(lifecycle.exchange, "_ensure_markets_loaded", AsyncMock())
    return lifecycle


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    """Real SQLite DB, pinned Config, and a lifecycle on the stub client."""
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "manual-orders-limit.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", _StubRedis())
    config_service = Config()
    await config_service.load_all()
    # Demo venue by default. A funded capital budget keeps the budget gate
    # from masking the gated criteria; DCA sizing stays off so the ticker
    # path only exercises TP/reconcile machinery.
    await config_service.set("dry_run", {"value": True, "type": "bool"})
    await config_service.set("exchange", {"value": "binance", "type": "str"})
    await config_service.set("market", {"value": "spot", "type": "str"})
    await config_service.set("capital_max_fund", {"value": 1000.0, "type": "float"})
    await config_service.set("dca", {"value": False, "type": "bool"})
    Config._instance = config_service
    monkeypatch.setattr(Config, "instance", classmethod(_pinned_config_instance))
    CapitalBudgetService._leases.clear()

    client = _ManualLimitClient()
    lifecycle = _lifecycle_with_client(client, monkeypatch)

    deal_id = str(uuid4())
    await model.OpenTrades.create(
        symbol=SYMBOL, deal_id=deal_id, current_price=MARK_PRICE
    )
    await model.Trades.create(
        timestamp="1778000000000",
        ordersize=100.0,
        fee=0.0,
        precision=8,
        amount=1.0,
        amount_fee=0.0,
        price=100.0,
        symbol=SYMBOL,
        deal_id=deal_id,
        orderid="seed-base-1",
        bot="test",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        direction="long",
        side="buy",
    )

    scenario = _ManualLimitEnv(
        lifecycle=lifecycle,
        config_service=config_service,
        client=client,
        deal_id=deal_id,
    )
    try:
        yield scenario
    finally:
        CapitalBudgetService._leases.clear()
        Config._instance = None
        await Tortoise.close_connections()


class _FakeBuyRequest:
    """Minimal request double for the buy endpoint handler."""

    def __init__(
        self,
        headers: dict[str, str],
        query_params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        self.headers = headers
        self.query_params = dict(query_params or {})
        self._body = dict(body or {})

    async def json(self) -> dict[str, Any]:
        return dict(self._body)


def _typed_mutation(response: Any) -> dict[str, Any]:
    """Assert the endpoint response carries the typed mutation contract."""
    assert isinstance(response, dict), (
        "a manual limit submission must reach the typed mutation contract; "
        f"the endpoint returned a raw response: "
        f"{getattr(response, 'content', response)!r}"
    )
    assert "mutation" in response, (
        f"the endpoint response lacks a typed mutation: {response!r}"
    )
    return response["mutation"]


async def _submit_manual_limit(
    env: _ManualLimitEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    operation_id: str,
    price: str | None = LIMIT_PRICE,
) -> Any:
    """Submit one manual limit buy through the operator endpoint handler."""
    monkeypatch.setattr(orders_controller, "order_lifecycle", env.lifecycle)
    query = {"type": "limit"}
    body: dict[str, Any] = {"type": "limit"}
    if price is not None:
        query["price"] = price
        body["price"] = price
    request = _FakeBuyRequest(
        {"x-moonwalker-operation-id": operation_id},
        query_params=query,
        body=body,
    )
    return await orders_controller.buy_order.fn(SYMBOL, str(ORDERSIZE), request)


async def _manual_limit_slot() -> model.OpenTrades:
    """Return the deal's OpenTrades row carrying the manual-limit slot."""
    return await model.OpenTrades.get(symbol=SYMBOL)


async def _stage_armed_manual_limit(
    env: _ManualLimitEnv,
    *,
    order_id: str,
    price: float = LIMIT_PRICE_FLOAT,
    amount: float = 1.0,
    armed_at: str | None = None,
    reserved_quote: float = 25.0,
) -> model.PlacementIntent:
    """Stage a resting armed manual limit as durable state.

    The staged state mirrors what a successful arming leaves behind: the
    OpenTrades single slot occupied and one non-terminal buy placement in the
    journal bound to the exchange order id.
    """
    await model.OpenTrades.filter(symbol=SYMBOL).update(
        manual_limit_order_id=order_id,
        manual_limit_order_price=price,
        manual_limit_order_amount=amount,
        manual_limit_order_armed_at=armed_at or datetime.now(timezone.utc).isoformat(),
    )
    intent = await model.PlacementIntent.create(
        operation_id=f"op-armed-{order_id}",
        symbol=SYMBOL,
        action="buy",
        side="buy",
        order_type="limit",
        state=PlacementIntentState.ACCEPTED.value,
        exchange_order_id=order_id,
        exchange_name="binance",
        requested_quote=reserved_quote,
        reserved_quote=reserved_quote,
        deal_id=env.deal_id,
    )
    await env.lifecycle.trades.invalidate_trade_caches()
    return intent


def _build_trading_policy() -> ResolvedTradingPolicy:
    """Return a fixed policy: TP 110 / SL 50 around the 100.0 entry price."""
    return ResolvedTradingPolicy(
        symbol=SYMBOL,
        mode="low",
        effective_max_bots=2,
        take_profit=10.0,
        baseline_take_profit=10.0,
        stop_loss=50.0,
        stop_loss_timeout=0,
        adaptive_tp_applied=False,
        adaptive_reason_code=None,
        adaptive_trust_direction=None,
        adaptive_trust_score=None,
        adaptive_entry_size_applied=False,
        adaptive_entry_reason_code=None,
        memory_status="fresh",
        baseline_base_order=50.0,
        entry_order_size=50.0,
        suggested_base_order=50.0,
    )


def _build_engine(
    env: _ManualLimitEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lifecycle: DcaOrderLifecycle | None = None,
) -> Dca:
    """Build the DCA engine on the scenario lifecycle with faked policy."""
    dca = Dca()
    dca.order_lifecycle = lifecycle if lifecycle is not None else env.lifecycle

    async def fake_get_profit() -> dict[str, Any]:
        return {"funds_locked": 0.0}

    async def fake_resolve_policy(
        _symbol: str, _funds: float, _config: dict[str, Any]
    ) -> ResolvedTradingPolicy:
        return _build_trading_policy()

    async def fake_update_statistic_data(_payload: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(dca.statistic, "get_profit", fake_get_profit)
    monkeypatch.setattr(dca.autopilot, "resolve_trading_policy", fake_resolve_policy)
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )
    return dca


async def _drive_ticker(
    env: _ManualLimitEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lifecycle: DcaOrderLifecycle | None = None,
) -> None:
    """Drive one full ticker evaluation through the engine."""
    dca = _build_engine(env, monkeypatch, lifecycle=lifecycle)
    config = env.config_service.snapshot()
    ticker = {
        "type": "ticker_price",
        "ticker": {"symbol": SYMBOL, "price": MARK_PRICE},
    }
    await dca.process_ticker_data(ticker, config)


async def _observed_orders(client: _ManualLimitClient, order_id: str) -> bool:
    """Return whether the client was asked for the armed order's evidence."""
    return any(
        recorded_order_id == order_id for recorded_order_id, _ in client.fetch_calls
    )


# ---------------------------------------------------------------------------
# Criterion 1: valid price arms the slot; invalid price is typed-rejected.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_limit_buy_with_valid_price_submits_a_limit_order_and_arms_the_single_slot(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: a valid limit buy submits and arms the manual slot."""
    response = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c1-valid"
    )

    mutation = _typed_mutation(response)
    assert mutation["status"] in ARMING_SUCCESS_STATUSES, (
        f"a valid manual limit must be accepted and monitored, got {mutation!r}"
    )

    assert len(env.client.submissions) == 1, (
        "a valid manual limit must place exactly one exchange order"
    )
    submission = env.client.submissions[0]
    assert submission["order_type"] == "limit", (
        "a manual limit request must submit a limit order, not a market order"
    )
    assert submission["side"] == "buy"
    assert submission["symbol"] == SYMBOL
    assert float(submission["price"]) == pytest.approx(LIMIT_PRICE_FLOAT)

    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == ARMED_ORDER_ID, (
        "a valid manual limit must arm the OpenTrades single slot with the "
        "exchange order id"
    )
    assert float(slot.manual_limit_order_price or 0.0) == pytest.approx(
        LIMIT_PRICE_FLOAT
    )
    assert float(slot.manual_limit_order_amount or 0.0) > 0, (
        "the armed slot must carry the order amount"
    )
    assert slot.manual_limit_order_armed_at, (
        "the armed slot must carry an armed_at timestamp"
    )

    intent = await model.PlacementIntent.filter(
        exchange_order_id=ARMED_ORDER_ID, symbol=SYMBOL
    ).first()
    assert intent is not None, (
        "a manual limit must submit through the placement workflow: a "
        "journal row bound to the exchange order is missing"
    )


@pytest.mark.asyncio
async def test_limit_buy_with_missing_price_is_typed_rejected_without_an_order(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: a limit order without a price is a typed rejection."""
    response = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c1-missing", price=None
    )

    mutation = _typed_mutation(response)
    assert mutation["status"] == "rejected", (
        f"a missing limit price must reject with a typed result, got {mutation!r}"
    )
    assert env.client.submissions == [], (
        "a manual limit without a price must place no exchange order"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_limit_buy_with_precision_failing_price_is_typed_rejected_without_an_order(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: a price failing exchange precision is typed-rejected."""
    response = await _submit_manual_limit(
        env,
        monkeypatch,
        operation_id="op-limit-c1-precision",
        price=INVALID_PRECISION_PRICE,
    )

    mutation = _typed_mutation(response)
    assert mutation["status"] == "rejected", (
        "a limit price failing exchange precision must reject with a typed "
        f"result, got {mutation!r}"
    )
    assert env.client.submissions == [], (
        "a manual limit with a precision-failing price must place no exchange "
        "order (it must not silently round and submit)"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_denylisted_symbol_rejects_a_manual_limit_before_any_exchange_effect(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: the deny gate applies to manual limits like market."""
    await env.config_service.append_denylist_token(SYMBOL)
    config = env.config_service.snapshot()
    assert BASE_TOKEN in parse_denylist_tokens(config.get("pair_denylist"))

    response = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c1-deny"
    )

    mutation = _typed_mutation(response)
    assert mutation["status"] == "rejected", (
        f"a denylisted symbol must reject a manual limit, got {mutation!r}"
    )
    assert env.client.submissions == [], (
        "a denylisted symbol must not produce any exchange order"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_global_pause_rejects_a_manual_limit_before_any_exchange_effect(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: the global trading pause gate applies to manual limits."""
    await env.config_service.set("trading_paused", {"value": True, "type": "bool"})

    response = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c1-pause"
    )

    mutation = _typed_mutation(response)
    assert mutation["status"] == "rejected", (
        f"the global pause must reject a manual limit, got {mutation!r}"
    )
    assert env.client.submissions == [], (
        "a paused trading window must not produce any exchange order"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_scheduled_delisting_rejects_a_manual_limit_before_any_exchange_effect(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: the delisting gate applies to manual limits like market."""
    protection = DelistingProtectionService()

    async def _no_open_trades() -> list[dict[str, Any]]:
        return []

    protection.trades.get_open_trades = _no_open_trades  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[method-assign]
    protection.exchange = (
        _ScheduledDelistExchange()
    )  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]
    env.lifecycle.delisting_protection = protection
    await env.config_service.set(
        "delisting_protection_enabled", {"value": True, "type": "bool"}
    )

    # The staging itself must be real: the gate blocks before submission.
    decision = await protection.evaluate_buy(SYMBOL, env.config_service.snapshot())
    assert decision.allowed is False
    assert decision.reason_code == "blocked_scheduled_delisting"

    response = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c1-delist"
    )

    mutation = _typed_mutation(response)
    assert mutation["status"] == "rejected", (
        f"a scheduled delisting must reject a manual limit, got {mutation!r}"
    )
    assert env.client.submissions == [], (
        "a delisting-scheduled symbol must not produce any exchange order"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


# ---------------------------------------------------------------------------
# Criterion 2: one armed manual limit per deal.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_second_manual_limit_is_refused_while_one_is_armed(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2: a second limit is refused with reason manual_limit_armed."""
    first = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c2-first"
    )
    first_mutation = _typed_mutation(first)
    assert first_mutation["status"] in ARMING_SUCCESS_STATUSES, (
        f"the first manual limit must arm, got {first_mutation!r}"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == ARMED_ORDER_ID

    second = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c2-second"
    )
    second_mutation = _typed_mutation(second)
    assert second_mutation["status"] == "rejected", (
        "a second manual limit while one is armed must be refused, got "
        f"{second_mutation!r}"
    )
    assert second_mutation["reason_code"] == "manual_limit_armed", (
        "the refusal must carry reason manual_limit_armed"
    )

    # The single slot never holds two orders: it still holds exactly the
    # first order, and no second order ever reached the exchange.
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == ARMED_ORDER_ID
    assert float(slot.manual_limit_order_price or 0.0) == pytest.approx(
        LIMIT_PRICE_FLOAT
    )
    assert len(env.client.submissions) == 1, (
        "the single-slot rule must refuse before any second exchange order"
    )


# ---------------------------------------------------------------------------
# Criterion 3: per-ticker reconcile decides from fetch-order evidence only.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_books_a_filled_manual_limit_exactly_once_with_so_math(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 3: a filled manual limit is booked once with SO math."""
    order_id = "exchange-manual-c3"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.order_statuses[order_id] = _filled_evidence(order_id)

    await _drive_ticker(env, monkeypatch)
    await env.lifecycle.trades.invalidate_trade_caches()
    # A second tick with the same evidence: the fill must not book twice.
    await _drive_ticker(env, monkeypatch)

    assert await _observed_orders(env.client, order_id), (
        "reconcile must decide from fetch-order evidence: the armed order "
        "was never observed"
    )
    rows = await model.Trades.filter(orderid=order_id)
    assert len(rows) == 1, (
        "a manual limit fill must be booked exactly once (even when the "
        "evidence is observed again)"
    )
    row = rows[0]
    assert row.safetyorder is True
    assert row.baseorder is False
    # The position's actual PnL at the mark is -5.0%; the recorded SO
    # percentage must derive from that actual, never from requested figures.
    assert float(row.so_percentage) == pytest.approx(EXPECTED_SO_PERCENTAGE)

    executions = await model.TradeExecutions.filter(deal_id=env.deal_id)
    assert len(executions) == 1
    assert executions[0].role == "manual_order"
    assert executions[0].order_type == "limit"

    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id != order_id, (
        "a filled order must not remain armed in the single slot"
    )


@pytest.mark.asyncio
async def test_reconcile_keeps_a_partially_filled_manual_limit_armed_with_its_reserved_quote(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 3: a partial fill stays armed with the quote reserved."""
    order_id = "exchange-manual-c3-partial"
    intent = await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.order_statuses[order_id] = _partial_fill_evidence(order_id)

    await _drive_ticker(env, monkeypatch)

    assert await _observed_orders(env.client, order_id), (
        "reconcile must decide from fetch-order evidence: the armed order "
        "was never observed"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "a partially filled manual limit stays armed (standard exchange behavior)"
    )
    assert float(slot.manual_limit_order_price or 0.0) == pytest.approx(
        LIMIT_PRICE_FLOAT
    )
    assert float(slot.manual_limit_order_amount or 0.0) == pytest.approx(1.0)

    pending = await load_pending_capital()
    assert pending.get(intent.operation_id, 0) > 0, (
        "an armed manual limit keeps its quote reserved (pending capital) "
        "while the partial fill rests"
    )
    assert env.client.cancellations == [], (
        "a partial fill must not cancel the resting order"
    )
    assert env.client.submissions == [], "a partial fill must not resubmit the order"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("evidence_overrides", "expected_cost"),
    [
        # The evidence cost wins when present and usable.
        ({"cost": 38.0, "average": LIMIT_PRICE_FLOAT}, 38.0),
        # Without a usable evidence cost, the evidence-only arithmetic
        # filled x average wins; the requested quote is never booked.
        ({"cost": 0.0, "average": 90.0}, 36.0),
    ],
)
async def test_reconcile_books_a_terminal_partial_fill_at_evidence_cost(
    env: _ManualLimitEnv,
    monkeypatch: pytest.MonkeyPatch,
    evidence_overrides: dict[str, Any],
    expected_cost: float,
) -> None:
    """A canceled order's partial fill books at the evidence cost.

    The staged request carries a 25.0 quote; neither parametrization may
    book it as spent — partial fills must never overstate the deal's cost.
    """
    order_id = "exchange-manual-c3-partial-cancel"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.order_statuses[order_id] = {
        **_resting_evidence(order_id),
        "status": "canceled",
        "filled": 0.4,
        "remaining": 0.6,
        "price": LIMIT_PRICE_FLOAT,
        "fees": 0.001,
        "amount_fee": 0.0,
        "precision": 8,
        **evidence_overrides,
    }

    await _drive_ticker(env, monkeypatch)

    rows = await model.Trades.filter(orderid=order_id)
    assert len(rows) == 1, (
        "a canceled order with a partial fill must book the fill through "
        f"reconcile, got {len(rows)} rows"
    )
    row = rows[0]
    assert float(row.amount) == pytest.approx(0.4)
    assert float(row.ordersize) == pytest.approx(expected_cost), (
        "the booked cost is the evidence cost (or filled x average), never "
        "the requested quote"
    )
    assert float(row.ordersize) != pytest.approx(25.0), (
        "the staged requested quote must never be booked as spent"
    )


@pytest.mark.asyncio
async def test_reconcile_quarantines_terminal_evidence_without_fill_proof(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 3: terminal unproven evidence quarantines, never drops."""
    order_id = "exchange-manual-c3-quarantine"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.order_statuses[order_id] = _terminal_unproven_evidence(order_id)

    await _drive_ticker(env, monkeypatch)

    rows = await model.PlacementIntent.filter(exchange_order_id=order_id).all()
    quarantined = [
        row
        for row in rows
        if str(row.state) == PlacementIntentState.QUARANTINED.value
        and row.reason_code == "buy_fill_evidence_missing"
    ]
    assert quarantined, (
        "terminal evidence without a proven fill must quarantine with reason "
        "buy_fill_evidence_missing (never silently dropped); journal rows: "
        f"{[(row.state, row.reason_code) for row in rows]}"
    )
    assert await model.Trades.filter(deal_id=env.deal_id).count() == 1, (
        "an unproven terminal order must not book a fill"
    )
    assert await model.TradeExecutions.filter(deal_id=env.deal_id).count() == 0


@pytest.mark.asyncio
async def test_reconcile_clears_the_slot_when_the_manual_limit_is_inactive(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 3: inactive/canceled evidence clears the slot."""
    order_id = "exchange-manual-c3-inactive"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.order_statuses[order_id] = _canceled_evidence(order_id)

    await _drive_ticker(env, monkeypatch)

    assert await _observed_orders(env.client, order_id), (
        "reconcile must decide from fetch-order evidence: the armed order "
        "was never observed"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None, (
        "an inactive/canceled manual limit must clear the slot"
    )
    assert slot.manual_limit_order_price is None
    assert slot.manual_limit_order_amount is None
    assert slot.manual_limit_order_armed_at is None
    assert await model.Trades.filter(deal_id=env.deal_id).count() == 1, (
        "a canceled order with no fill must not book a fill"
    )


# ---------------------------------------------------------------------------
# Criterion 4: no timeout expiry; partial fills stay armed.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resting_manual_limit_never_times_out_and_keeps_being_monitored(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 4: an armed limit never expires; monitoring stays alive."""
    order_id = "exchange-manual-c4"
    await _stage_armed_manual_limit(env, order_id=order_id, armed_at=STALE_ARMED_AT)
    env.client.order_statuses[order_id] = _resting_evidence(order_id)

    # Tick 1: the long-resting limit observes resting evidence and must
    # remain armed — there is no timeout expiry.
    await _drive_ticker(env, monkeypatch)
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "an armed manual limit must remain armed past any elapsed time"
    )
    assert float(slot.manual_limit_order_price or 0.0) == pytest.approx(
        LIMIT_PRICE_FLOAT
    )
    assert float(slot.manual_limit_order_amount or 0.0) == pytest.approx(1.0)
    assert slot.manual_limit_order_armed_at == STALE_ARMED_AT, (
        "arming metadata must be untouched while the limit rests"
    )
    assert env.client.cancellations == [], (
        "an armed limit must never be auto-canceled by elapsed time"
    )
    assert env.client.submissions == [], (
        "an armed limit must never be resubmitted by elapsed time"
    )

    # Tick 2: monitoring is still alive after the long rest — fresh evidence
    # is consumed and the inactive rule applies.
    env.client.order_statuses[order_id] = _canceled_evidence(order_id)
    await _drive_ticker(env, monkeypatch)
    assert await _observed_orders(env.client, order_id), (
        "monitoring must still consume evidence after a long rest"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


# ---------------------------------------------------------------------------
# Criterion 5: restart recovery from durable state, no re-submission.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_recovers_the_armed_manual_limit_without_resubmission(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 5: a restart recovers the armed state; no re-submission."""
    # Phase 1: arm through the operator endpoint (pre-restart durable state).
    first = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c5-restart"
    )
    first_mutation = _typed_mutation(first)
    assert first_mutation["status"] in ARMING_SUCCESS_STATUSES, (
        f"the manual limit must arm before the restart, got {first_mutation!r}"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == ARMED_ORDER_ID

    # Phase 2: restart — a fresh lifecycle with no in-memory state, on the
    # same durable database, with a fresh exchange stub.
    restarted_client = _ManualLimitClient()
    restarted_lifecycle = _lifecycle_with_client(restarted_client, monkeypatch)
    restarted_client.order_statuses[ARMED_ORDER_ID] = _resting_evidence(ARMED_ORDER_ID)

    # Phase 3: monitoring continues from durable state; nothing resubmits.
    await _drive_ticker(env, monkeypatch, lifecycle=restarted_lifecycle)
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == ARMED_ORDER_ID, (
        "the armed state must survive the restart, recovered from durable "
        "placement-journal/slot state"
    )
    assert restarted_client.submissions == [], (
        "a restarted app must not resubmit the armed manual limit"
    )
    assert await _observed_orders(restarted_client, ARMED_ORDER_ID), (
        "monitoring must continue after the restart"
    )
    intents = await model.PlacementIntent.filter(exchange_order_id=ARMED_ORDER_ID).all()
    assert not any(str(intent.state) in QUARANTINE_STATES for intent in intents), (
        "surviving a restart must not quarantine the armed order"
    )

    # Phase 4: the order fills while monitored after the restart; the fill
    # books exactly once and still no re-submission occurs.
    restarted_client.order_statuses[ARMED_ORDER_ID] = _filled_evidence(ARMED_ORDER_ID)
    await _drive_ticker(env, monkeypatch, lifecycle=restarted_lifecycle)
    rows = await model.Trades.filter(orderid=ARMED_ORDER_ID)
    assert len(rows) == 1, "the post-restart fill must be booked exactly once"
    assert rows[0].safetyorder is True
    assert float(rows[0].so_percentage) == pytest.approx(EXPECTED_SO_PERCENTAGE)
    assert restarted_client.submissions == [], (
        "filling after the restart must not resubmit the order"
    )
    intents = await model.PlacementIntent.filter(exchange_order_id=ARMED_ORDER_ID).all()
    assert not any(str(intent.state) in QUARANTINE_STATES for intent in intents), (
        "surviving a restart must not quarantine the armed order"
    )


# ---------------------------------------------------------------------------
# Criterion 6: mission-pause hardening — monitoring keeps running.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mission_pause_keeps_reconciling_the_armed_manual_limit(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 6: the ticker reconciles armed limits while paused."""
    order_id = "exchange-manual-c6"
    await _stage_armed_manual_limit(env, order_id=order_id)
    await model.OpenTrades.filter(symbol=SYMBOL).update(automation_paused=True)
    await env.lifecycle.trades.invalidate_trade_caches()
    env.client.order_statuses[order_id] = _filled_evidence(order_id)

    await _drive_ticker(env, monkeypatch)

    assert await _observed_orders(env.client, order_id), (
        "the mission pause must not stop the per-ticker reconcile of an "
        "armed manual limit (the fill evidence was never observed)"
    )
    rows = await model.Trades.filter(orderid=order_id)
    assert len(rows) == 1, (
        "a manual limit fill observed while the mission is paused must "
        "still be booked exactly once"
    )
    assert rows[0].safetyorder is True
    assert float(rows[0].so_percentage) == pytest.approx(EXPECTED_SO_PERCENTAGE)
    executions = await model.TradeExecutions.filter(deal_id=env.deal_id)
    assert len(executions) == 1
    assert executions[0].role == "manual_order"
    assert executions[0].order_type == "limit"
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id != order_id, (
        "a filled order must not remain armed while the mission is paused"
    )


# ---------------------------------------------------------------------------
# Criterion 7: TP-cancel-at-arm through the confirmed-cancel path.
# ---------------------------------------------------------------------------


async def _stage_armed_tp_limit(env: _ManualLimitEnv) -> None:
    """Stage an armed TP limit sell on the deal (the conflict target)."""
    await model.OpenTrades.filter(symbol=SYMBOL).update(
        tp_limit_order_id="tp-limit-c7",
        tp_limit_order_price=110.0,
        tp_limit_order_amount=1.0,
        tp_limit_order_armed_at=datetime.now(timezone.utc).isoformat(),
    )
    await env.lifecycle.trades.invalidate_trade_caches()
    env.client.order_statuses["tp-limit-c7"] = {
        "id": "tp-limit-c7",
        "symbol": SYMBOL,
        "side": "sell",
        "type": "limit",
        "status": "open",
        "amount": 1.0,
        "filled": 0.0,
        "remaining": 1.0,
        "average": 0.0,
        "price": 110.0,
        "timestamp": "1778000100000",
    }


@pytest.mark.asyncio
async def test_arming_a_manual_limit_cancels_an_armed_tp_limit_first(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 7: arming cancels the TP limit through confirmed cancel."""
    await _stage_armed_tp_limit(env)
    env.client.cancel_effects["tp-limit-c7"] = {
        "id": "tp-limit-c7",
        "symbol": SYMBOL,
        "side": "sell",
        "status": "canceled",
        "filled": 0.0,
        "amount": 1.0,
        "timestamp": "1778000100000",
    }

    response = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c7-cancel"
    )

    mutation = _typed_mutation(response)
    assert mutation["status"] in ARMING_SUCCESS_STATUSES, (
        f"a confirmed TP cancel must allow the manual limit to arm, got {mutation!r}"
    )
    assert env.client.cancellations == [("tp-limit-c7", SYMBOL)], (
        "the armed TP limit must be cancelled through the confirmed-cancel "
        "path before the manual limit arms"
    )
    slot = await _manual_limit_slot()
    assert slot.tp_limit_order_id is None, (
        "the confirmed TP cancel must clear the TP limit slot"
    )
    assert slot.manual_limit_order_id == ARMED_ORDER_ID, (
        "the manual limit arms once the TP limit is confirmed canceled"
    )
    assert len(env.client.submissions) == 1
    assert env.client.submissions[0]["order_type"] == "limit"


@pytest.mark.asyncio
async def test_arming_a_manual_limit_is_refused_when_the_tp_cancel_fails(
    env: _ManualLimitEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 7: a failed TP cancel refuses the arming (typed)."""
    await _stage_armed_tp_limit(env)
    # No cancel effect: the order stays open after the cancel request, so
    # the cancel can never be confirmed.

    response = await _submit_manual_limit(
        env, monkeypatch, operation_id="op-limit-c7-fail"
    )

    mutation = _typed_mutation(response)
    assert mutation["status"] == "rejected", (
        "an unconfirmable TP cancel must refuse the arming with a typed "
        f"result, got {mutation!r}"
    )
    assert env.client.cancellations == [("tp-limit-c7", SYMBOL)], (
        "the confirmed-cancel path must have been attempted for the TP limit"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None, (
        "the manual limit must not arm when the TP cancel fails"
    )
    assert slot.tp_limit_order_id == "tp-limit-c7", (
        "an unconfirmed cancel must leave the TP limit untouched"
    )
    assert env.client.submissions == [], "a refused arming must place no exchange order"
