"""Cancel + close-while-armed regression coverage (task t5-cancel-close-block).

Frozen from the acceptance criteria of docs/designs/manual-order-both-modes.md
(APPROVED 2026-12-11) plus the owner restart decision of 2026-12-16 recorded in
the run log:

1. WHEN the operator cancels an armed manual limit THEN the cancel runs through
   the placement journal with a derived CANCEL operation id and
   cancel_order_and_confirm, and WHEN the cancel is confirmed THEN the slot is
   cleared and the reserved quote capital is released; WHEN the cancel outcome
   is uncertain THEN the result is indeterminate or quarantined (fail-closed)
   and the slot is not silently cleared.
2. WHEN the operator attempts to sell or stop a deal whose manual limit is
   armed or potentially live THEN both are refused with a typed rejection
   naming the condition ('cancel armed manual limit first'); the refusal holds
   under the symbol lock (the guard re-checks slot, non-terminal state and
   quarantine, mirroring the entry guard). A confirmed-cancelled slot no longer
   blocks.
3. WHEN an engine-driven sell (TP, SL or autopilot) fires on a deal with an
   armed manual limit THEN the engine cancels the armed limit through
   cancel_order_and_confirm before selling; WHEN that cancel fails THEN the
   sell aborts with the tp_cancel_failed pattern and surfaces the failure; WHEN
   the engine cancel succeeds THEN the cancellation is announced (monitoring
   message and a durable activity entry) - the operator's order never
   disappears silently.
4. WHEN a non-engine sell path executes on a deal with an armed manual limit
   THEN the same cancel-first rule applies (the lifecycle sell path mirrors
   the engine hook).
5. WHEN the operator pauses the mission of a deal with an armed manual limit
   THEN the pause succeeds (pause is not a sell/stop) and the armed limit keeps
   being monitored.

Boundaries: operator cancel drives the lifecycle cancel entry
(``cancel_manual_limit_order`` - the typed-mutation service entry the future
cancel endpoint handler calls, mirroring how the sell/stop endpoints call
``receive_sell_signal_result`` / ``receive_stop_signal_result``). The
close-while-armed block drives the operator sell/stop service entries and
stages the under-lock re-evaluation with the established lock-contention
pattern (the frozen t3 deny-race test: hold the symbol mutation lock, queue
the request, land the state change, release). Engine sells drive the DCA
engine's per-ticker path (``process_ticker_data``) at a take-profit price;
the non-engine sell path drives the lifecycle sell execution entry
(``receive_sell_order``). Mission pause drives ``TradingControlsService``.
Exchange interaction is stubbed at the ccxt client boundary (the established
t4 pattern) so the contract is asserted through durable state (OpenTrades
slot, placement journal, Trades), the typed mutation contract, and an ordered
exchange-effect log - never through implementation-specific adapter names.

What fails today: there is no operator manual-limit cancel at all (no
``cancel_manual_limit_order`` entry, so every criterion-1 test fails on the
missing entry); operator sell and stop are not refused while a manual limit is
armed or potentially live (a static stop closes the deal outright, a static
sell is stopped only by the generic placement-conflict query and surfaces as
a generic indeterminate/rejected result that names no condition, and neither
refusal is proven under the symbol lock); the engine never cancels the armed
limit before an engine sell and nothing is announced; the lifecycle sell path
carries no cancel-first hook; only the mission-pause guard (criterion 5)
holds today: pause already succeeds with an armed manual limit and the t4
pause-safe reconcile keeps monitoring it.
"""

from __future__ import annotations

import asyncio
import copy
import json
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
import service.orders.contracts.order_persistence as order_persistence_module
from service.autopilot import ResolvedTradingPolicy
from service.config import Config
from service.dca import Dca
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.admission.capital_budget import (
    CapitalBudgetService,
    load_pending_capital,
)
from service.orders.admission.trading_controls import TradingControlsService
from service.orders.contracts.lifecycle_mutation import lifecycle_mutation_coordinator
from service.orders.contracts.order_mutation_result import (
    OrderMutationResult,
    OrderMutationStatus,
)
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentState,
    build_derived_operation_id,
    is_terminal_placement_state,
)
from tortoise import Tortoise
from tortoise.exceptions import BaseORMException

SYMBOL = "BTC/USDC"
LIMIT_PRICE_FLOAT = 95.0

# The seeded position buys 1.0 base for 100.0 quote at 100.0 and is marked at
# 95.0, so the actual-PnL evaluation is exactly -5.0% (the frozen t3/t4 seed).
MARK_PRICE = 95.0
EXPECTED_SO_PERCENTAGE = -5.0

# A price above the 110.0 take-profit bound (100.0 entry * 1.10) fires the
# engine-driven take-profit sell; the stubbed exit-price guard bid matches it.
ENGINE_SELL_PRICE = 115.0

# The reserved quote the armed manual limit holds in the placement journal.
RESERVATION_QUOTE = 25.0

# Journal dispositions where an exchange outcome stays unresolved (the
# fail-closed window: neither silently cleared nor falsely completed).
FAIL_CLOSED_JOURNAL_STATES = frozenset(
    {
        PlacementIntentState.INDETERMINATE.value,
        PlacementIntentState.RECONCILING.value,
        PlacementIntentState.QUARANTINED.value,
        PlacementIntentState.RESTORED_QUARANTINED.value,
    }
)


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


def _canceled_evidence(order_id: str) -> dict[str, Any]:
    """Return fetch evidence for a canceled limit order (cancel confirmation)."""
    return {
        **_resting_evidence(order_id),
        "status": "canceled",
        "filled": 0.0,
        "remaining": 0.0,
    }


def _filled_evidence(order_id: str) -> dict[str, Any]:
    """Return fetch evidence for a fully filled limit order at the mark."""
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


class _ManualLimitClient:
    """A ccxt client double recording submissions, evidence, and cancels.

    Stubs at the transport boundary (the established t4 pattern): the real
    exchange adapters run against this client, so the tests assert the
    contract through durable state and the typed mutation contract instead of
    adapter method names. ``events`` is one ordered exchange-effect log shared
    with the sell-submission stub, so cancel-before-sell ordering is directly
    observable; ``cancel_raises`` stages a lost cancel response.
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
        # One ordered log of exchange effects across the client and the
        # sell-submission stub (kinds: "cancel", "fetch", "sell_submit").
        self.events: list[tuple[str, str]] = []
        # order_id -> base fetch_order status (persisted script).
        self.order_statuses: dict[str, dict[str, Any]] = {}
        # order_id -> fetch status served once cancel_order took effect.
        self.cancel_effects: dict[str, dict[str, Any]] = {}
        self.cancelled_ids: set[str] = set()
        # When set, cancel_order raises it (a lost cancel response).
        self.cancel_raises: Exception | None = None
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
            "id": "exchange-order-stub",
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
        self.events.append(("fetch", str(order_id)))
        if order_id in self.cancelled_ids and order_id in self.cancel_effects:
            return dict(self.cancel_effects[order_id])
        status = self.order_statuses.get(order_id)
        return dict(status) if status is not None else None

    async def cancel_order(self, order_id: str, symbol: Any = None) -> dict[str, Any]:
        self.cancellations.append((str(order_id), str(symbol)))
        self.events.append(("cancel", str(order_id)))
        if self.cancel_raises is not None:
            raise self.cancel_raises
        if order_id in self.cancel_effects:
            self.cancelled_ids.add(order_id)
        return {"id": order_id, "symbol": symbol, "status": "open"}

    async def close(self) -> None:
        return None


@dataclass
class _ManualCancelEnv:
    """One isolated manual-order scenario: DB, config, lifecycle, stub."""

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
    db_path = tmp_path / "manual-orders-cancel.sqlite"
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
    # A completed close triggers the post-commit replay-archive repair, which
    # fetches candles over the network through a fresh Exchange instance.
    # The repair is incidental to the cancel/close-block contract; neutralize
    # it with the established pattern (test_order_persistence.py) so completed
    # closes stay deterministic and offline.
    monkeypatch.setattr(
        order_persistence_module,
        "archive_replay_candles_for_deal",
        AsyncMock(return_value=0),
    )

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

    scenario = _ManualCancelEnv(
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


# ---------------------------------------------------------------------------
# Staging helpers.
# ---------------------------------------------------------------------------


async def _stage_armed_manual_limit(
    env: _ManualCancelEnv,
    *,
    order_id: str,
    price: float = LIMIT_PRICE_FLOAT,
    amount: float = 1.0,
    armed_at: str | None = None,
    reserved_quote: float = RESERVATION_QUOTE,
) -> model.PlacementIntent:
    """Stage a resting armed manual limit as durable state.

    Mirrors what a successful arming leaves behind: the OpenTrades single
    slot occupied and one non-terminal buy placement in the journal bound to
    the exchange order id, holding the reserved quote.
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


async def _stage_potentially_live_manual_limit(
    env: _ManualCancelEnv,
    *,
    order_id: str,
) -> model.PlacementIntent:
    """Stage a potentially live manual limit: journal non-terminal, slot empty.

    The defect class the owner ruling hardens: a placement acknowledgement
    without the slot write leaves a non-terminal buy placement the slot-based
    view cannot see, while the venue may still hold a live resting order.
    """
    intent = await model.PlacementIntent.create(
        operation_id=f"op-live-{order_id}",
        symbol=SYMBOL,
        action="buy",
        side="buy",
        order_type="limit",
        state=PlacementIntentState.ACCEPTED.value,
        exchange_order_id=order_id,
        exchange_name="binance",
        requested_quote=RESERVATION_QUOTE,
        reserved_quote=RESERVATION_QUOTE,
        deal_id=env.deal_id,
    )
    await env.lifecycle.trades.invalidate_trade_caches()
    return intent


async def _manual_limit_slot() -> model.OpenTrades:
    """Return the deal's OpenTrades row carrying the manual-limit slot."""
    return await model.OpenTrades.get(symbol=SYMBOL)


async def _assert_no_armed_slot_survives() -> None:
    """Assert no surviving OpenTrades row keeps an armed manual-limit slot.

    A completed engine/lifecycle sell may close the deal and delete the row;
    in that case the slot is gone with the deal. Either way no armed slot may
    survive the confirmed cancel.
    """
    open_rows = await model.OpenTrades.filter(symbol=SYMBOL).all()
    assert all(not str(row.manual_limit_order_id or "").strip() for row in open_rows), (
        "a confirmed manual-limit cancel must leave no armed slot behind; "
        f"surviving rows: {[row.manual_limit_order_id for row in open_rows]!r}"
    )


# ---------------------------------------------------------------------------
# Contract-observation helpers.
# ---------------------------------------------------------------------------


def _first_event_index(
    client: _ManualLimitClient, kind: str, detail: str | None = None
) -> int | None:
    """Return the index of the first exchange effect of one kind."""
    for index, event in enumerate(client.events):
        if event[0] == kind and (detail is None or event[1] == detail):
            return index
    return None


def _count_events(client: _ManualLimitClient, kind: str) -> int:
    """Return how many exchange effects of one kind were recorded."""
    return sum(1 for event in client.events if event[0] == kind)


async def _observed_orders(client: _ManualLimitClient, order_id: str) -> bool:
    """Return whether the client was asked for the order's evidence."""
    return any(
        recorded_order_id == order_id for recorded_order_id, _ in client.fetch_calls
    )


def _rejection_names_manual_limit(result: Any, *, require_cancel_first: bool) -> bool:
    """Return whether a typed rejection names the manual-limit condition.

    The criterion quotes the condition 'cancel armed manual limit first': the
    rejection must identify the manual limit, and for the armed state the
    cancel-first instruction ('cancel'/'armed'). Generic refusals
    ('mutation_rejected', a bare placement state) name nothing.
    """
    text = f"{result.reason_code} {result.user_message}".lower()
    if "manual" not in text:
        return False
    if require_cancel_first:
        return "cancel" in text or "armed" in text
    return True


def _capture_announcements(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, dict[str, Any]]]:
    """Capture the monitoring announcement channel (notify_trade)."""
    announcements: list[tuple[str, dict[str, Any]]] = []

    async def fake_notify(
        event_type: str, payload: dict[str, Any], _config: dict[str, Any]
    ) -> None:
        announcements.append((event_type, payload))

    monkeypatch.setattr(env.lifecycle.monitoring, "notify_trade", fake_notify)
    return announcements


def _announcement_names_engine_cancel(announcement: tuple[str, dict[str, Any]]) -> bool:
    """Return whether one announcement names the manual-limit engine cancel."""
    event_type, payload = announcement
    text = json.dumps([event_type, payload], default=str).lower()
    return "manual" in text and "sell" in text


def _journal_row_names_engine_context(row: model.PlacementIntent) -> bool:
    """Return whether one durable journal row attributes the cancel to the
    engine-sell context (the durable activity entry of the announcement)."""
    text = (
        f"{row.request_json} {row.result_json} "
        f"{row.reason_code or ''} {row.error_message or ''}"
    ).lower()
    return "engine" in text


def _stub_sell_submission(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record every sell submission on the ordered effect log.

    The lifecycle sell path always submits through
    ``exchange.create_spot_sell``; stubbing the adapter boundary keeps the
    sell observable without exercising the whole market-sell machinery. The
    returned status is a filled sell so a submitted sell completes normally.
    """
    client = env.client

    async def fake_create_spot_sell(
        order: dict[str, Any], _config: Any, **_kwargs: Any
    ):
        client.events.append(("sell_submit", str(order.get("side") or "sell")))
        total_amount = float(order.get("total_amount") or 0.0) or 1.0
        return {
            **dict(order),
            "id": "exchange-sell-stub-1",
            "status": "closed",
            "filled": total_amount,
            "amount": total_amount,
            "price": ENGINE_SELL_PRICE,
            "cost": total_amount * ENGINE_SELL_PRICE,
            "fee": 0.0,
            "timestamp": int(client.clock),
        }

    monkeypatch.setattr(
        env.lifecycle.exchange, "create_spot_sell", fake_create_spot_sell
    )


async def _cancel_entry(
    env: _ManualCancelEnv, operation_id: str
) -> OrderMutationResult:
    """Drive the operator manual-limit cancel entry point."""
    entry = getattr(env.lifecycle, "cancel_manual_limit_order", None)
    assert callable(entry), (
        "the operator cancel entry point (lifecycle.cancel_manual_limit_order) "
        "does not exist: an armed manual limit cannot be cancelled through the "
        "typed mutation contract"
    )
    result = await entry(
        SYMBOL, env.config_service.snapshot(), operation_id=operation_id
    )
    assert isinstance(result, OrderMutationResult), (
        f"the operator cancel must report through the typed mutation contract, "
        f"got {result!r}"
    )
    return result


async def _wait_for_symbol_lock_waiter(symbol: str) -> None:
    """Yield until the per-symbol mutation lock shows a queued waiter.

    The frozen t3 deny-race pattern: polling for the queued waiter makes the
    'state lands while the request waits' staging deterministic instead of
    sleep-based.
    """
    for _ in range(10_000):
        lock = lifecycle_mutation_coordinator._locks.get(symbol)
        if lock is not None and lock._waiters:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"no caller ever queued on the {symbol} mutation lock")


# ---------------------------------------------------------------------------
# Engine fixture helpers (the frozen t4 pattern, extended for engine sells).
# ---------------------------------------------------------------------------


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
    env: _ManualCancelEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lifecycle: DcaOrderLifecycle | None = None,
    exit_bid_price: float = MARK_PRICE,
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

    async def fake_exit_bid(_pair: str, _config: dict[str, Any]) -> str:
        return str(exit_bid_price)

    monkeypatch.setattr(dca.statistic, "get_profit", fake_get_profit)
    monkeypatch.setattr(dca.autopilot, "resolve_trading_policy", fake_resolve_policy)
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )
    # The engine's exit-price guard fetches one live bid before a market sell.
    monkeypatch.setattr(dca.exchange, "get_bid_price_for_symbol", fake_exit_bid)
    return dca


async def _drive_ticker(
    env: _ManualCancelEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    dca: Dca | None = None,
    price: float = MARK_PRICE,
) -> None:
    """Drive one full ticker evaluation through the engine."""
    if dca is None:
        dca = _build_engine(env, monkeypatch)
    config = env.config_service.snapshot()
    ticker = {
        "type": "ticker_price",
        "ticker": {"symbol": SYMBOL, "price": price},
    }
    await dca.process_ticker_data(ticker, config)


# ---------------------------------------------------------------------------
# Criterion 1: operator cancel of an armed manual limit.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_operator_cancel_of_an_armed_manual_limit_is_confirmed_cleared_and_releases_the_reserved_capital(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: a confirmed cancel clears the slot and releases capital."""
    order_id = "exchange-manual-cancel-c1"
    armed_operation_id = f"op-armed-{order_id}"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # The cancel takes effect: the verification fetch sees the canceled order.
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id)

    # Staging sanity: the armed order holds its quote reservation.
    pending_before = await load_pending_capital()
    assert float(pending_before.get(armed_operation_id, 0)) == pytest.approx(
        RESERVATION_QUOTE
    ), "staging error: the armed manual limit must hold its reserved quote"

    result = await _cancel_entry(env, "op-cancel-c1-confirmed")

    assert result.status is OrderMutationStatus.APPLIED, (
        f"a confirmed manual-limit cancel must report applied, got {result!r}"
    )
    assert result.applied is True

    # The confirmed cancel ran through the exchange: one cancel request plus
    # the verification fetch (cancel_order_and_confirm behavior).
    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "the operator cancel must cancel the armed order through the "
        "confirmed-cancel path"
    )
    assert await _observed_orders(env.client, order_id), (
        "the cancel must be confirmed by re-fetching the order evidence"
    )

    # The cancel ran through the placement journal with a derived CANCEL
    # operation id (the established TP-cancel derivation).
    expected_cancel_operation_id = build_derived_operation_id(
        PlacementAction.CANCEL, "binance", SYMBOL, order_id
    )
    cancel_rows = await model.PlacementIntent.filter(
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        exchange_order_id=order_id,
    ).all()
    assert cancel_rows, (
        "the operator cancel must run through the placement journal: no CANCEL "
        "operation is bound to the armed order"
    )
    assert any(
        row.operation_id == expected_cancel_operation_id for row in cancel_rows
    ), (
        "the cancel must carry the derived CANCEL operation id for "
        f"(exchange, symbol, order); expected {expected_cancel_operation_id}, "
        f"journal rows: {[row.operation_id for row in cancel_rows]!r}"
    )
    assert all(is_terminal_placement_state(str(row.state)) for row in cancel_rows), (
        "a confirmed cancel must durably close its CANCEL journal operation; "
        f"states: {[str(row.state) for row in cancel_rows]!r}"
    )

    # The slot is cleared.
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None
    assert slot.manual_limit_order_price is None
    assert slot.manual_limit_order_amount is None
    assert slot.manual_limit_order_armed_at is None

    # The reserved quote capital is released: the armed placement reaches a
    # terminal state and no longer counts as pending capital.
    armed_intent = await model.PlacementIntent.get(operation_id=armed_operation_id)
    assert is_terminal_placement_state(str(armed_intent.state)), (
        "a confirmed cancel must retire the armed buy placement (the durable "
        "holder of the reserved quote)"
    )
    pending_after = await load_pending_capital()
    assert float(pending_after.get(armed_operation_id, 0)) == 0.0, (
        "a confirmed cancel must release the reserved quote capital"
    )


@pytest.mark.asyncio
async def test_operator_cancel_of_a_partially_filled_manual_limit_books_the_fill(
    env: _ManualCancelEnv,
) -> None:
    """A cancel on a partially filled order books the fill, never drops it."""
    order_id = "exchange-manual-cancel-partial"
    armed_operation_id = f"op-armed-{order_id}"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # The cancel takes effect on a partially filled order: the verification
    # fetch sees canceled evidence carrying a real partial fill.
    env.client.cancel_effects[order_id] = {
        **_resting_evidence(order_id),
        "status": "canceled",
        "filled": 0.4,
        "remaining": 0.6,
        "average": LIMIT_PRICE_FLOAT,
        "price": LIMIT_PRICE_FLOAT,
        "cost": 0.4 * LIMIT_PRICE_FLOAT,
        "fees": 0.001,
        "amount_fee": 0.0,
        "precision": 8,
    }

    result = await _cancel_entry(env, "op-cancel-partial-fill")

    assert result.status is OrderMutationStatus.APPLIED, (
        "a confirmed cancel of a partially filled order must report applied, "
        f"got {result!r}"
    )

    # The partial fill reached the deal ledger exactly once, at the
    # evidence cost — the bought tokens and spent quote are on the books.
    rows = await model.Trades.filter(orderid=order_id)
    assert len(rows) == 1, (
        "the partial fill of a canceled manual limit must be booked into the "
        f"deal ledger, got {len(rows)} rows"
    )
    row = rows[0]
    assert float(row.amount) == pytest.approx(0.4)
    assert float(row.ordersize) == pytest.approx(0.4 * LIMIT_PRICE_FLOAT), (
        "the booked cost is what the fill actually cost (evidence), never "
        "the requested quote"
    )
    executions = await model.TradeExecutions.filter(deal_id=env.deal_id)
    assert len(executions) == 1
    assert executions[0].role == "manual_order"
    assert executions[0].order_type == "limit"

    # The slot is cleared and the reserved quote capital is released.
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None
    armed_intent = await model.PlacementIntent.get(operation_id=armed_operation_id)
    assert is_terminal_placement_state(str(armed_intent.state)), (
        "the bound buy placement must reach a terminal state once the fill is booked"
    )
    pending_after = await load_pending_capital()
    assert float(pending_after.get(armed_operation_id, 0)) == 0.0, (
        "a booked partial fill must release the reserved quote capital"
    )


@pytest.mark.asyncio
async def test_operator_cancel_with_an_unconfirmable_outcome_stays_fail_closed_and_keeps_the_slot(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: an unconfirmable cancel never silently clears the slot."""
    order_id = "exchange-manual-cancel-unconfirmed"
    armed_operation_id = f"op-armed-{order_id}"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # No cancel effect: the order stays open after the cancel request, so
    # the cancel can never be confirmed.
    env.client.order_statuses[order_id] = _resting_evidence(order_id)

    result = await _cancel_entry(env, "op-cancel-c1-unconfirmed")

    assert result.applied is False, (
        "an unconfirmable cancel must not report the cancel as complete"
    )
    assert result.status in {
        OrderMutationStatus.INDETERMINATE,
        OrderMutationStatus.QUARANTINED,
    }, (
        "an uncertain cancel outcome must be indeterminate or quarantined "
        f"(fail-closed), got {result!r}"
    )

    # The slot is NOT silently cleared.
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "an unconfirmable cancel must keep the armed slot (fail-closed); "
        "silently clearing it would orphan a potentially live order"
    )

    # The reservation is NOT released while the outcome is unknown.
    pending = await load_pending_capital()
    assert float(pending.get(armed_operation_id, 0)) == pytest.approx(
        RESERVATION_QUOTE
    ), "an unconfirmable cancel must keep the reserved quote capital"

    # The cancel was attempted through the confirmed-cancel path and the
    # journal surfaces the unresolved outcome (fail-closed, never silent).
    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "the confirmed-cancel path must have been attempted"
    )
    cancel_rows = await model.PlacementIntent.filter(
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        exchange_order_id=order_id,
    ).all()
    assert cancel_rows, "the cancel attempt must run through the placement journal"
    assert all(str(row.state) in FAIL_CLOSED_JOURNAL_STATES for row in cancel_rows), (
        "an unconfirmable cancel must leave its journal row in a fail-closed "
        f"state; states: {[str(row.state) for row in cancel_rows]!r}"
    )


@pytest.mark.asyncio
async def test_operator_cancel_with_a_lost_cancel_response_stays_fail_closed_and_keeps_the_slot(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1: a lost cancel response is indeterminate, not cleared."""
    order_id = "exchange-manual-cancel-lost"
    armed_operation_id = f"op-armed-{order_id}"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # The cancel request may have reached the venue: the response is lost.
    env.client.cancel_raises = ccxt.NetworkError("cancel response lost")

    result = await _cancel_entry(env, "op-cancel-c1-lost")

    assert result.applied is False, (
        "a lost cancel response must not report the cancel as complete"
    )
    assert result.status in {
        OrderMutationStatus.INDETERMINATE,
        OrderMutationStatus.QUARANTINED,
    }, (
        "a lost cancel response is an uncertain outcome: indeterminate or "
        f"quarantined (fail-closed), got {result!r}"
    )

    # The slot is NOT silently cleared: the order may be live on the venue.
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "a lost cancel response must keep the armed slot (fail-closed)"
    )
    pending = await load_pending_capital()
    assert float(pending.get(armed_operation_id, 0)) == pytest.approx(
        RESERVATION_QUOTE
    ), "a lost cancel response must keep the reserved quote capital"

    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "the cancel request must have been attempted"
    )
    cancel_rows = await model.PlacementIntent.filter(
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        exchange_order_id=order_id,
    ).all()
    assert cancel_rows, (
        "the lost-response cancel attempt must run through the placement journal"
    )
    assert all(str(row.state) in FAIL_CLOSED_JOURNAL_STATES for row in cancel_rows), (
        "a lost cancel response must leave its journal row fail-closed; "
        f"states: {[str(row.state) for row in cancel_rows]!r}"
    )


# ---------------------------------------------------------------------------
# Criterion 2: the close-while-armed block (operator sell and stop).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_operator_sell_is_refused_while_a_manual_limit_is_armed(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2: the operator sell is refused while the limit is armed."""
    order_id = "exchange-manual-sell-block"
    await _stage_armed_manual_limit(env, order_id=order_id)
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_sell_signal_result(
        SYMBOL, config, operation_id="op-sell-armed"
    )

    assert result.status is OrderMutationStatus.REJECTED, (
        "an operator sell while a manual limit is armed must be refused with "
        f"a typed rejection, got {result!r}"
    )
    assert result.applied is False
    assert _rejection_names_manual_limit(result, require_cancel_first=True), (
        "the refusal must name the condition ('cancel armed manual limit "
        f"first'); got reason={result.reason_code!r} message={result.user_message!r}"
    )
    # No exchange effect: the block happens before any sell or cancel.
    assert _count_events(env.client, "sell_submit") == 0
    assert env.client.cancellations == []
    assert env.client.submissions == []
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "a refused sell must leave the armed slot untouched"
    )


@pytest.mark.asyncio
async def test_operator_stop_is_refused_while_a_manual_limit_is_armed(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2: the operator stop is refused while the limit is armed."""
    order_id = "exchange-manual-stop-block"
    await _stage_armed_manual_limit(env, order_id=order_id)
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_stop_signal_result(SYMBOL, config)

    assert result.status is OrderMutationStatus.REJECTED, (
        "an operator stop while a manual limit is armed must be refused with "
        f"a typed rejection, got {result!r}"
    )
    assert result.applied is False
    assert _rejection_names_manual_limit(result, require_cancel_first=True), (
        "the refusal must name the condition ('cancel armed manual limit "
        f"first'); got reason={result.reason_code!r} message={result.user_message!r}"
    )
    # The deal is NOT closed: a stop must never delete the row that owns the
    # armed slot while a potentially live order rests on the venue.
    row = await model.OpenTrades.filter(symbol=SYMBOL).first()
    assert row is not None, (
        "a refused stop must not close the deal (the OpenTrades row owns the "
        "armed manual-limit slot)"
    )
    assert row.manual_limit_order_id == order_id
    assert await model.ClosedTrades.filter(symbol=SYMBOL).count() == 0
    assert env.client.cancellations == []


@pytest.mark.asyncio
async def test_operator_sell_refusal_holds_under_the_symbol_lock_when_arming_lands_while_waiting(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2: the sell refusal re-evaluates under the symbol lock.

    The sell request passes its request-time phase while the slot is still
    empty; the manual limit arms while the request waits for the symbol
    lock. The under-lock guard must re-check the slot and refuse - the
    entry-time check alone cannot cover the window (the owner ruling: the
    under-lock guard mirrors the entry guard).
    """
    order_id = "exchange-manual-sell-race"
    config = env.config_service.snapshot()

    release = asyncio.Event()
    acquired = asyncio.Event()

    async def hold_symbol_lock() -> None:
        async with lifecycle_mutation_coordinator.mutation(SYMBOL):
            acquired.set()
            await release.wait()

    holder = asyncio.create_task(hold_symbol_lock())
    await asyncio.wait_for(acquired.wait(), timeout=10)
    sell_task = asyncio.create_task(
        env.lifecycle.receive_sell_signal_result(
            SYMBOL, config, operation_id="op-sell-race"
        )
    )
    try:
        # The sell has queued on the symbol lock; the arm lands inside the
        # lock-wait window, after any request-time check.
        await _wait_for_symbol_lock_waiter(SYMBOL)
        await _stage_armed_manual_limit(env, order_id=order_id)
        await env.lifecycle.trades.invalidate_trade_caches()
        release.set()
        result = await asyncio.wait_for(sell_task, timeout=30)
        await asyncio.wait_for(holder, timeout=10)
    finally:
        if not sell_task.done():
            sell_task.cancel()
        if not holder.done():
            holder.cancel()

    assert result.status is OrderMutationStatus.REJECTED, (
        "an operator sell must be refused under the symbol lock when the "
        f"manual limit armed while the request waited, got {result!r}"
    )
    assert _rejection_names_manual_limit(result, require_cancel_first=True), (
        "the under-lock refusal must name the condition; got "
        f"reason={result.reason_code!r} message={result.user_message!r}"
    )
    assert _count_events(env.client, "sell_submit") == 0, (
        "the under-lock guard must refuse before any sell submission"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id


@pytest.mark.asyncio
async def test_operator_stop_refusal_holds_under_the_symbol_lock_when_arming_lands_while_waiting(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2: the stop refusal re-evaluates under the symbol lock."""
    order_id = "exchange-manual-stop-race"
    config = env.config_service.snapshot()

    release = asyncio.Event()
    acquired = asyncio.Event()

    async def hold_symbol_lock() -> None:
        async with lifecycle_mutation_coordinator.mutation(SYMBOL):
            acquired.set()
            await release.wait()

    holder = asyncio.create_task(hold_symbol_lock())
    await asyncio.wait_for(acquired.wait(), timeout=10)
    stop_task = asyncio.create_task(
        env.lifecycle.receive_stop_signal_result(SYMBOL, config)
    )
    try:
        await _wait_for_symbol_lock_waiter(SYMBOL)
        await _stage_armed_manual_limit(env, order_id=order_id)
        await env.lifecycle.trades.invalidate_trade_caches()
        release.set()
        result = await asyncio.wait_for(stop_task, timeout=30)
        await asyncio.wait_for(holder, timeout=10)
    finally:
        if not stop_task.done():
            stop_task.cancel()
        if not holder.done():
            holder.cancel()

    assert result.status is OrderMutationStatus.REJECTED, (
        "an operator stop must be refused under the symbol lock when the "
        f"manual limit armed while the request waited, got {result!r}"
    )
    assert _rejection_names_manual_limit(result, require_cancel_first=True), (
        "the under-lock refusal must name the condition; got "
        f"reason={result.reason_code!r} message={result.user_message!r}"
    )
    row = await model.OpenTrades.filter(symbol=SYMBOL).first()
    assert row is not None, (
        "the under-lock refusal must not close the deal while the manual "
        "limit armed inside the lock-wait window"
    )
    assert row.manual_limit_order_id == order_id


@pytest.mark.asyncio
async def test_a_potentially_live_manual_limit_blocks_operator_sell_and_stop(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2: a potentially live manual limit blocks sell and stop.

    The slot is empty but the placement journal holds a non-terminal buy
    placement: the order may still rest on the venue (a lost acknowledgement
    before the slot write). Both operator exits must be refused until the
    journal resolves.
    """
    order_id = "exchange-manual-potentially-live"
    await _stage_potentially_live_manual_limit(env, order_id=order_id)
    config = env.config_service.snapshot()

    sell_result = await env.lifecycle.receive_sell_signal_result(
        SYMBOL, config, operation_id="op-sell-live"
    )
    assert sell_result.status is OrderMutationStatus.REJECTED, (
        "an operator sell must be refused while a potentially live manual "
        f"limit holds the journal, got {sell_result!r}"
    )
    assert _rejection_names_manual_limit(sell_result, require_cancel_first=False), (
        "the refusal must name the manual-limit condition; got "
        f"reason={sell_result.reason_code!r} message={sell_result.user_message!r}"
    )

    stop_result = await env.lifecycle.receive_stop_signal_result(SYMBOL, config)
    assert stop_result.status is OrderMutationStatus.REJECTED, (
        "an operator stop must be refused while a potentially live manual "
        f"limit holds the journal, got {stop_result!r}"
    )
    assert _rejection_names_manual_limit(stop_result, require_cancel_first=False), (
        "the refusal must name the manual-limit condition; got "
        f"reason={stop_result.reason_code!r} message={stop_result.user_message!r}"
    )

    assert _count_events(env.client, "sell_submit") == 0
    assert env.client.cancellations == []
    row = await model.OpenTrades.filter(symbol=SYMBOL).first()
    assert row is not None, (
        "a refused stop must not close the deal while a potentially live "
        "manual limit rests on the venue"
    )


@pytest.mark.asyncio
async def test_a_confirmed_cancelled_manual_limit_no_longer_blocks_the_operator_sell(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2 complement: the block lifts after a confirmed cancel."""
    order_id = "exchange-manual-cancel-then-sell"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id)

    cancel_result = await _cancel_entry(env, "op-cancel-then-sell")
    assert cancel_result.applied is True, (
        f"the confirmed cancel must succeed before the block can lift, got {cancel_result!r}"
    )
    await _assert_no_armed_slot_survives()

    _stub_sell_submission(env, monkeypatch)
    config = env.config_service.snapshot()
    sell_result = await env.lifecycle.receive_sell_signal_result(
        SYMBOL, config, operation_id="op-sell-after-cancel"
    )

    assert _count_events(env.client, "sell_submit") == 1, (
        "a confirmed-cancelled manual limit must no longer block the operator "
        "sell: the sell must reach the exchange"
    )
    assert sell_result.applied is True, (
        "the operator sell must proceed after the confirmed cancel, got "
        f"{sell_result!r}"
    )
    armed_intent = await model.PlacementIntent.get(operation_id=f"op-armed-{order_id}")
    assert is_terminal_placement_state(str(armed_intent.state)), (
        "the confirmed cancel must have retired the armed placement"
    )


# ---------------------------------------------------------------------------
# Criterion 3: engine-driven sells cancel first and announce the cancel.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_engine_tp_sell_cancels_the_armed_manual_limit_first_and_announces_the_cancellation(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 3: the engine cancels the armed limit before selling.

    The successful engine cancel is always announced: a monitoring message
    naming the engine-sell condition and a durable activity entry; the
    operator's order never disappears silently.
    """
    order_id = "exchange-manual-c3-engine"
    armed_operation_id = f"op-armed-{order_id}"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # The tick-start reconcile sees resting evidence (the order stays armed);
    # the sell-flow cancel then confirms against the canceled evidence.
    env.client.order_statuses[order_id] = _resting_evidence(order_id)
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id)

    announcements = _capture_announcements(env, monkeypatch)
    _stub_sell_submission(env, monkeypatch)
    dca = _build_engine(env, monkeypatch, exit_bid_price=ENGINE_SELL_PRICE)
    await _drive_ticker(env, monkeypatch, dca=dca, price=ENGINE_SELL_PRICE)

    # The engine cancels the armed limit BEFORE submitting the sell.
    cancel_index = _first_event_index(env.client, "cancel", order_id)
    submit_index = _first_event_index(env.client, "sell_submit")
    assert cancel_index is not None, (
        "an engine-driven sell must cancel the armed manual limit through the "
        "confirmed-cancel path first; no cancel was recorded"
    )
    assert submit_index is not None, (
        "an engine-driven sell is never blocked by an armed manual limit: the "
        "sell must be submitted after the confirmed cancel"
    )
    assert cancel_index < submit_index, (
        "the engine cancel must happen BEFORE the sell submission "
        f"(cancel-first); events: {env.client.events!r}"
    )
    assert _count_events(env.client, "sell_submit") == 1, (
        "the engine sell must submit exactly one sell order"
    )

    # The confirmed cancel cleared the slot and released the reservation.
    await _assert_no_armed_slot_survives()
    pending = await load_pending_capital()
    assert float(pending.get(armed_operation_id, 0)) == 0.0, (
        "the engine's confirmed cancel must release the reserved quote capital"
    )
    armed_intent = await model.PlacementIntent.get(operation_id=armed_operation_id)
    assert is_terminal_placement_state(str(armed_intent.state)), (
        "the engine's confirmed cancel must retire the armed placement"
    )

    # The cancellation is announced to the operator (monitoring message).
    assert any(
        _announcement_names_engine_cancel(announcement)
        for announcement in announcements
    ), (
        "a successful engine-triggered cancel must be announced (monitoring "
        "message naming the manual-limit engine-sell condition); captured "
        f"announcements: {[event for event, _ in announcements]!r}"
    )

    # And durably recorded (activity entry): the cancel journal row attributes
    # the cancel to the engine-sell context.
    cancel_rows = await model.PlacementIntent.filter(
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        exchange_order_id=order_id,
    ).all()
    assert cancel_rows, (
        "the engine cancel must run through the placement journal: no CANCEL "
        "operation is bound to the armed order"
    )
    assert any(_journal_row_names_engine_context(row) for row in cancel_rows), (
        "the durable activity entry must attribute the cancel to the "
        "engine-sell context (never silent); journal rows: "
        f"{[(row.state, row.reason_code, row.result_json) for row in cancel_rows]!r}"
    )


@pytest.mark.asyncio
async def test_engine_sell_aborts_when_the_armed_manual_limit_cancel_cannot_be_confirmed(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 3: a failed engine cancel aborts the sell (tp_cancel_failed).

    The abort is surfaced durably (the tp_cancel_failed pattern): the sell
    never submits, the order stays armed, the reservation stays held, and the
    cancel journal row records the unresolved outcome - nothing is silent.
    """
    order_id = "exchange-manual-c3-abort"
    armed_operation_id = f"op-armed-{order_id}"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # Resting evidence with no cancel effect: the cancel can never be
    # confirmed, so the engine sell must abort.
    env.client.order_statuses[order_id] = _resting_evidence(order_id)

    _capture_announcements(env, monkeypatch)
    _stub_sell_submission(env, monkeypatch)
    dca = _build_engine(env, monkeypatch, exit_bid_price=ENGINE_SELL_PRICE)
    await _drive_ticker(env, monkeypatch, dca=dca, price=ENGINE_SELL_PRICE)

    # The confirmed-cancel path was attempted for the armed order...
    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "the engine must attempt the confirmed cancel of the armed manual "
        "limit before selling"
    )
    # ...but the sell ABORTS: no sell submission reached the exchange.
    assert _count_events(env.client, "sell_submit") == 0, (
        "the engine sell must abort when the armed manual limit cancel cannot "
        f"be confirmed; events: {env.client.events!r}"
    )

    # Fail-closed: the order stays armed and the reservation stays held.
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "an aborted engine sell must leave the armed manual limit untouched"
    )
    pending = await load_pending_capital()
    assert float(pending.get(armed_operation_id, 0)) == pytest.approx(
        RESERVATION_QUOTE
    ), "an aborted engine sell must keep the reserved quote capital"

    # The failure surfaces durably: the cancel journal row exists and stays
    # in a fail-closed state (never completed, never silently dropped).
    cancel_rows = await model.PlacementIntent.filter(
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        exchange_order_id=order_id,
    ).all()
    assert cancel_rows, (
        "the attempted engine cancel must run through the placement journal "
        "and surface the failure there"
    )
    assert all(str(row.state) in FAIL_CLOSED_JOURNAL_STATES for row in cancel_rows), (
        "an unconfirmable engine cancel must leave its journal row fail-closed; "
        f"states: {[str(row.state) for row in cancel_rows]!r}"
    )


# ---------------------------------------------------------------------------
# Criterion 4: the non-engine lifecycle sell path mirrors the cancel-first rule.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lifecycle_sell_path_cancels_the_armed_manual_limit_before_selling(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 4: the lifecycle sell path applies the cancel-first rule.

    A non-engine sell executing through the lifecycle sell entry must cancel
    the armed manual limit through the confirmed-cancel path before the sell
    submission - the same rule the engine hook applies.
    """
    order_id = "exchange-manual-c4"
    armed_operation_id = f"op-armed-{order_id}"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id)
    config = env.config_service.snapshot()
    _stub_sell_submission(env, monkeypatch)

    sell_order = {
        "symbol": SYMBOL,
        "direction": "long",
        "side": "sell",
        "type_sell": "order_sell",
        "sell_reason": "manual_sell",
        "actual_pnl": EXPECTED_SO_PERCENTAGE,
        "total_cost": 100.0,
        "current_price": ENGINE_SELL_PRICE,
    }
    await env.lifecycle.receive_sell_order(sell_order, config)

    cancel_index = _first_event_index(env.client, "cancel", order_id)
    submit_index = _first_event_index(env.client, "sell_submit")
    assert cancel_index is not None, (
        "the lifecycle sell path must cancel the armed manual limit through "
        "the confirmed-cancel path first; no cancel was recorded"
    )
    assert submit_index is not None, (
        "the lifecycle sell path must submit the sell after the confirmed "
        "cancel (the cancel-first rule must not block the sell)"
    )
    assert cancel_index < submit_index, (
        "the lifecycle sell path cancel must happen BEFORE the sell "
        f"submission; events: {env.client.events!r}"
    )

    await _assert_no_armed_slot_survives()
    pending = await load_pending_capital()
    assert float(pending.get(armed_operation_id, 0)) == 0.0, (
        "the lifecycle sell path's confirmed cancel must release the "
        "reserved quote capital"
    )
    armed_intent = await model.PlacementIntent.get(operation_id=armed_operation_id)
    assert is_terminal_placement_state(str(armed_intent.state)), (
        "the lifecycle sell path's confirmed cancel must retire the armed placement"
    )


# ---------------------------------------------------------------------------
# Criterion 5: mission pause is not a sell/stop (guard).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mission_pause_with_an_armed_manual_limit_succeeds_and_monitoring_continues(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 5: pause succeeds with an armed manual limit; monitoring
    keeps consuming evidence (the t4 pause-safe reconcile).

    Guard test: pinning that the close-while-armed block is NOT over-applied
    to pause - pause is not a sell/stop, so there is no cancel-first refusal,
    the armed order keeps resting, and the per-ticker monitor keeps running.
    """
    order_id = "exchange-manual-c5-pause"
    await _stage_armed_manual_limit(env, order_id=order_id)
    config = env.config_service.snapshot()

    controls = TradingControlsService(order_lifecycle=env.lifecycle)
    result = await controls.pause_mission(SYMBOL, config)

    assert result.status == "paused", (
        f"pausing a mission with an armed manual limit must succeed (pause is "
        f"not a sell/stop), got {result!r}"
    )
    assert result.automation_paused is True
    # The pause must not cancel the armed limit: it keeps resting on the
    # venue and stays monitored.
    assert env.client.cancellations == [], (
        "mission pause must not cancel the armed manual limit"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "the armed manual limit must survive the mission pause"
    )

    # Monitoring continues through the pause: the fill evidence is consumed
    # and booked exactly once while paused (the t4 pause-safe behavior).
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    await _drive_ticker(env, monkeypatch)

    assert await _observed_orders(env.client, order_id), (
        "the mission pause must not stop the per-ticker reconcile of an "
        "armed manual limit (the fill evidence was never observed)"
    )
    rows = await model.Trades.filter(orderid=order_id)
    assert len(rows) == 1, (
        "a manual limit fill observed while the mission is paused must be "
        "booked exactly once"
    )
    assert rows[0].safetyorder is True
    assert float(rows[0].so_percentage) == pytest.approx(EXPECTED_SO_PERCENTAGE)


@pytest.mark.asyncio
async def test_close_block_fails_closed_on_journal_read_errors(
    env: _ManualCancelEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The close-while-armed guard fails closed on unreadable journal state.

    The guard's contract is fail-closed: an unreadable open-trade state or
    placement journal must block the close, never read as "no live manual
    limit" — a transient DB error must not orphan a resting order.
    """

    def boom_sync(*args: Any, **kwargs: Any) -> Any:
        raise BaseORMException("database is locked")

    async def boom_async(*args: Any, **kwargs: Any) -> Any:
        raise BaseORMException("database is locked")

    # The placement-journal read (the live guard read) fails closed.
    # filter() is synchronous (it returns a queryset; .first() is awaited),
    # so the stub raises at call time.
    monkeypatch.setattr(model.PlacementIntent, "filter", boom_sync)
    block = await env.lifecycle._manual_limit_close_block(SYMBOL)
    assert block is not None, (
        "a placement-journal read error must block the close (fail-closed), "
        "not read as 'no live manual limit'"
    )
    assert block[0] == "manual_limit_unresolved"

    # The open-trade state read fails closed too.
    monkeypatch.setattr(env.lifecycle.trades, "get_open_trades_by_symbol", boom_async)
    block = await env.lifecycle._manual_limit_close_block(SYMBOL)
    assert block is not None, (
        "an open-trade state read error must block the close (fail-closed)"
    )
    assert block[0] == "manual_limit_unresolved"
