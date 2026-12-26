"""DCA retry proof (the dated 2026-12-24 assignment's automatable half).

Frozen from the acceptance criteria of task t9-retry-proof and the design's
"Acceptance tests (the recovery proofs)" section (docs/designs/manual-order-
both-modes.md, APPROVED 2026-12-11):

    "in demo mode, submit a manual market or limit buy, force a timeout after
    exchange acceptance, restart the app, retry with the same operation ID.
    Required outcomes: exactly one exchange order; the actual fill accounted
    exactly once; the receipt/awaiting-reconciliation state resolves
    truthfully."

Criteria enforced here:

1. WHEN a manual buy is submitted in demo mode, a timeout is forced after
   exchange acceptance, the application restarts, and the retry uses the same
   operation id THEN exactly one exchange order exists, the actual fill is
   accounted exactly once, and the receipt/awaiting-reconciliation state
   resolves truthfully from durable state after the restart.
   -> test_market_proof_timeout_after_acceptance_restart_same_operation_id_retry
   -> test_limit_proof_timeout_after_acceptance_restart_same_operation_id_retry
2. WHEN the post-restart retry uses the same operation id but a different
   request payload THEN no second exchange order is placed and the mismatch
   surfaces as a typed result (dedup never books a second order).
   -> test_market_proof_post_restart_retry_with_different_payload_never_places_a_second_order
   -> test_limit_proof_post_restart_retry_with_different_payload_never_places_a_second_order

Staging (the full submit-timeout-restart-retry sequence, both flavors):

- Demo mode: the pinned config runs dry_run (the design requires the proof in
  demo mode) on binance spot with a funded capital budget.
- The exchange stub lives at the ccxt client boundary (the established
  test_manual_orders_limit.py pattern) and additionally keeps an
  exchange-side order ledger: every create_order records the submission,
  ACCEPTS the order exchange-side (assigns an exchange order id bound to the
  placement's client order id), and then loses the response to Moonwalker
  (ccxt.NetworkError) — the ExchangeSubmissionIndeterminate path. The
  exchange does not restart with the app: the same ledger serves the
  post-restart order lookup.
- The accepted order fills on the exchange side while the app is down (the
  stub's settle step writes the authoritative fill evidence).
- "Restart" = a fresh DcaOrderLifecycle with no in-memory state on the same
  durable SQLite database, driven through the application's real startup
  recovery entry (PlacementRecoveryEntry.reconcile_placement_intents), then
  the operator retries through the same service entry with the same
  operation id.

"Accounted exactly once" is encoded with the repo's established manual-fill
observables (frozen t3 C5 / t4 C3): the Trades row (safety-order row with the
deal's actual-PnL SO math) plus the TradeExecutions row carrying the t2
manual-order marking (role ``manual_order`` and the order type). A recovered
manual fill that books without the marking attributes a human-placed order to
the strategy ledger — the fill would not be accounted AS the manual fill it
is — so the marking is part of this criterion's encoding.

"Resolves truthfully from durable state" is encoded as: the placement journal
reaches its terminal resolved state (no stale awaiting/indeterminate row),
the same-operation-id retry reports the resolved typed outcome (deduplicated,
carrying the exchange order id — never a stale awaiting result), and the
t3 receipt carrier (assemble_manual_buy_receipt) over the resolved durable
intent returns the recovery-recorded fill evidence, never requested-amount
figures.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import ccxt.async_support as ccxt
import model
import pytest
import pytest_asyncio
import service.config.settings as config_module
from service.config import Config
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.admission.capital_budget import CapitalBudgetService
from service.orders.contracts.order_mutation_result import OrderMutationStatus
from service.orders.manual_orders import assemble_manual_buy_receipt
from service.orders.placement.intents import PlacementIntentState
from service.orders.placement.recovery_entry import PlacementRecoveryEntry
from tortoise import Tortoise

SYMBOL = "BTC/USDC"

# The seeded position buys 1.0 base for 100.0 quote at 100.0 and is marked at
# 95.0, so the actual-PnL evaluation is exactly -5.0%: a distinctive value no
# requested amount can produce by accident (the frozen t3/t4 seed).
MARK_PRICE = 95.0
EXPECTED_SO_PERCENTAGE = -5.0

REQUESTED_ORDERSIZE = 25.0
LIMIT_PRICE = "95.0"

# The authoritative exchange-side fill evidence. The filled quantity is
# deliberately NOT the requested-amount-derived figure (25.0/25000.0 = 0.001
# for the market price; 25.0/95.0 ~ 0.2632 for the limit price), so a
# receipt or booking built from requested amounts can never match these.
FILL_AMOUNT = 0.002
FILL_FEE = 0.0005
MARKET_FILL_PRICE = 25000.0
LIMIT_FILL_PRICE = 95.0

# A different order size / limit price: the "different request payload" of
# criterion 2 under the same operation id.
MISMATCH_ORDERSIZE = 50.0
MISMATCH_LIMIT_PRICE = "96.0"


class _StubRedis:
    async def publish(self, _channel, _message) -> int:
        return 1


async def _pinned_config_instance(cls) -> Config:
    """Return the fixture config singleton without the class-level lock."""
    if cls._instance is None:
        cls._instance = Config()
    return cls._instance


class _ProofExchangeClient:
    """A ccxt client double that models the demo exchange's order ledger.

    Submissions are recorded and ACCEPTED exchange-side (an exchange order id
    is assigned and bound to the placement's client order id), and the
    response to Moonwalker then times out (ccxt.NetworkError): the order
    exists on the venue, the receipt is lost. The ledger survives the app
    restart — the exchange does not restart — so the post-restart order
    lookup (fetch_order, served through the real lookup_spot_order path)
    sees the accepted order and its exchange-side fill.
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
        # order_id -> the exchange-side order state (the venue's record).
        self.exchange_side_orders: dict[str, dict[str, Any]] = {}
        self.clock = "1778000100000"

    def market(self, symbol: str) -> dict[str, Any]:
        if symbol not in self.markets:
            raise KeyError(symbol)
        return self.markets[symbol]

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
        return {**self.balance, "free": dict(self.balance["free"])}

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
        order_id = f"exchange-manual-proof-{len(self.submissions)}"
        self.exchange_side_orders[order_id] = {
            "id": order_id,
            "clientOrderId": merged_params.get("clientOrderId")
            or merged_params.get("newClientOrderId"),
            "symbol": symbol,
            "side": str(side or ""),
            "type": str(order_type or ""),
            "status": "open",
            "amount": numeric_amount,
            "filled": 0.0,
            "remaining": numeric_amount,
            "average": 0.0,
            "price": float(price) if price is not None else None,
            "cost": 0.0,
            "timestamp": int(self.clock),
            "fee": None,
            "info": {},
        }
        # The exchange ACCEPTED the order (the id above is its venue record),
        # but the response to Moonwalker times out: the acceptance is real
        # and the receipt is lost — the ExchangeSubmissionIndeterminate path.
        raise ccxt.NetworkError("demo exchange response lost after acceptance")

    async def fetch_order(
        self, order_id: str, symbol: Any = None, params: Any = None
    ) -> dict[str, Any]:
        self.fetch_calls.append((str(order_id), str(symbol)))
        merged_params = dict(params or {})
        client_id = str(merged_params.get("clientOrderId") or "")
        for state in self.exchange_side_orders.values():
            if (
                str(state["id"]) == str(order_id)
                or str(state.get("clientOrderId") or "") == str(order_id)
                or (client_id and str(state.get("clientOrderId")) == client_id)
            ):
                return dict(state)
        raise ccxt.OrderNotFound(f"order {order_id} not found")

    async def close(self) -> None:
        return None

    def sole_exchange_side_order(self) -> dict[str, Any]:
        """Return the single exchange-side order, failing on any ambiguity."""
        assert len(self.exchange_side_orders) == 1, (
            "the proof stages exactly one exchange-side order; ledger: "
            f"{sorted(self.exchange_side_orders)}"
        )
        return next(iter(self.exchange_side_orders.values()))

    def settle_exchange_side_order(
        self,
        order_id: str,
        *,
        amount: float,
        price: float,
        fee: float,
        requested_ordersize: float,
    ) -> None:
        """Record the exchange-side fill of an accepted order.

        The venue fills the order while the app is down; the evidence written
        here is the authoritative fill record the post-restart lookup serves.
        """
        state = self.exchange_side_orders[order_id]
        state.update(
            {
                "status": "closed",
                "filled": amount,
                "amount": amount,
                "amount_fee": 0.0,
                "price": price,
                "average": price,
                "fees": fee,
                "precision": 8,
                "cost": amount * price,
                "ordersize": requested_ordersize,
                "timestamp": "1778000100000",
                "orderid": state["id"],
            }
        )


@dataclass
class _ProofEnv:
    """One isolated proof scenario: DB, demo config, lifecycle, exchange stub."""

    lifecycle: DcaOrderLifecycle
    config_service: Config
    client: _ProofExchangeClient
    deal_id: str


def _lifecycle_with_client(
    client: _ProofExchangeClient, monkeypatch: pytest.MonkeyPatch
) -> DcaOrderLifecycle:
    """Build a lifecycle whose exchange transport is the recording client."""
    lifecycle = DcaOrderLifecycle()
    lifecycle.exchange.exchange = client  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]
    monkeypatch.setattr(lifecycle.exchange, "_ensure_exchange", AsyncMock())
    monkeypatch.setattr(lifecycle.exchange, "_ensure_markets_loaded", AsyncMock())
    return lifecycle


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    """Real SQLite DB, pinned demo-mode Config, and the exchange stub."""
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "manual-orders-proof.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", _StubRedis())
    config_service = Config()
    await config_service.load_all()
    # Demo mode is the proof's venue (the design requires it); a funded
    # capital budget keeps the budget gate from masking the proof.
    await config_service.set("dry_run", {"value": True, "type": "bool"})
    await config_service.set("exchange", {"value": "binance", "type": "str"})
    await config_service.set("market", {"value": "spot", "type": "str"})
    await config_service.set("capital_max_fund", {"value": 1000.0, "type": "float"})
    Config._instance = config_service
    monkeypatch.setattr(Config, "instance", classmethod(_pinned_config_instance))
    CapitalBudgetService._leases.clear()

    client = _ProofExchangeClient()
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

    scenario = _ProofEnv(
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


async def _submit_manual_market(
    env: _ProofEnv,
    operation_id: str,
    *,
    lifecycle: DcaOrderLifecycle,
    ordersize: float = REQUESTED_ORDERSIZE,
) -> Any:
    """Submit one manual market buy through the service entry."""
    config = env.config_service.snapshot()
    return await lifecycle.receive_buy_signal_result(
        SYMBOL, ordersize, config, operation_id=operation_id
    )


async def _submit_manual_limit(
    env: _ProofEnv,
    operation_id: str,
    *,
    lifecycle: DcaOrderLifecycle,
    ordersize: float = REQUESTED_ORDERSIZE,
    price_raw: str = LIMIT_PRICE,
) -> Any:
    """Submit one manual limit buy through the service entry."""
    config = env.config_service.snapshot()
    return await lifecycle.receive_manual_limit_buy_result(
        SYMBOL,
        ordersize,
        config,
        price_raw=price_raw,
        operation_id=operation_id,
    )


async def _assert_fill_accounted_exactly_once(
    env: _ProofEnv, *, order_id: str, order_type: str
) -> None:
    """Assert the fill is booked exactly once with the manual-fill contract.

    The established manual-fill observables (frozen t3 C5 / t4 C3): the Trades
    row is the deal's safety-order row with the actual-PnL SO math, and the
    TradeExecutions row carries the t2 manual-order marking (role + order
    type). The count assertions also prove a retry never re-books the fill.
    """
    rows = await model.Trades.filter(orderid=order_id)
    assert len(rows) == 1, (
        "the actual fill must be accounted exactly once; found "
        f"{len(rows)} row(s) for exchange order {order_id}"
    )
    row = rows[0]
    assert row.safetyorder is True
    assert row.baseorder is False
    # The position's actual PnL at the seed is -5.0%; the recorded SO
    # percentage must derive from that actual, never from requested figures.
    assert float(row.so_percentage) == pytest.approx(EXPECTED_SO_PERCENTAGE)

    executions = await model.TradeExecutions.filter(deal_id=env.deal_id)
    assert len(executions) == 1, (
        f"the fill must produce exactly one execution row; found {len(executions)}"
    )
    assert executions[0].role == "manual_order", (
        "a manual buy fill accounted after the timeout-restart-retry "
        "sequence must carry the manual_order marking; a strategy role "
        "would misattribute the human-placed order"
    )
    assert executions[0].order_type == order_type


# ---------------------------------------------------------------------------
# Criterion 1: the full submit-timeout-restart-retry proof, both flavors.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_market_proof_timeout_after_acceptance_restart_same_operation_id_retry(
    env: _ProofEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1 (market flavor): one order, one fill, truthful resolution."""
    operation_id = "op-proof-market-c1"

    # Phase 1 — demo-mode submission; the exchange accepts and the response
    # times out: the awaiting-reconciliation state is the truthful outcome.
    first = await _submit_manual_market(env, operation_id, lifecycle=env.lifecycle)
    assert first.status is OrderMutationStatus.INDETERMINATE, (
        "a timeout after exchange acceptance must surface the awaiting "
        f"outcome, got {first!r}"
    )
    intent = await model.PlacementIntent.get(operation_id=operation_id)
    assert intent.state == PlacementIntentState.INDETERMINATE.value, (
        "the durable journal must hold the awaiting state after the timeout"
    )
    assert len(env.client.submissions) == 1, (
        "the timed-out submission must reach the exchange exactly once"
    )
    accepted = env.client.sole_exchange_side_order()
    assert accepted["clientOrderId"] == intent.client_order_id, (
        "the exchange-side order must be bound to the placement identity"
    )
    assert await model.Trades.filter(orderid=accepted["id"]).count() == 0, (
        "a lost response must not book a fill before reconciliation"
    )

    # The order fills on the exchange side while the app is down.
    env.client.settle_exchange_side_order(
        accepted["id"],
        amount=FILL_AMOUNT,
        price=MARKET_FILL_PRICE,
        fee=FILL_FEE,
        requested_ordersize=REQUESTED_ORDERSIZE,
    )

    # Phase 2 — restart: a fresh lifecycle with no in-memory state on the
    # same durable database, driven through the real startup recovery entry.
    restarted = _lifecycle_with_client(env.client, monkeypatch)
    summary = await PlacementRecoveryEntry(
        lifecycle=restarted
    ).reconcile_placement_intents(env.config_service.snapshot())
    assert summary.ready is True, (
        f"startup recovery must resolve the pending placement; summary: {summary!r}"
    )
    assert summary.inspected == 1, (
        f"exactly one pending operation existed; inspected {summary.inspected}"
    )
    assert summary.completed == 1, (
        f"the pending operation must resolve through recovery; completed "
        f"{summary.completed}"
    )
    assert len(env.client.submissions) == 1, (
        "startup recovery must never resubmit the accepted order"
    )
    intent = await model.PlacementIntent.get(operation_id=operation_id)
    assert intent.state == PlacementIntentState.COMPLETED.value, (
        "the awaiting journal state must resolve truthfully from durable "
        f"state after the restart; state: {intent.state}"
    )
    assert intent.exchange_order_id == accepted["id"]
    await _assert_fill_accounted_exactly_once(
        env, order_id=accepted["id"], order_type="market"
    )

    # Phase 3 — the operator retries with the SAME operation id.
    retry = await _submit_manual_market(env, operation_id, lifecycle=restarted)
    assert retry.status is OrderMutationStatus.DEDUPLICATED, (
        "the same-operation-id retry after resolution must report the "
        f"resolved typed outcome, not a stale awaiting result; got {retry!r}"
    )
    assert retry.applied is True
    assert retry.exchange_order_id == accepted["id"]
    assert len(env.client.submissions) == 1, (
        "exactly one exchange order may exist across submit-timeout-restart-retry"
    )
    assert await model.PlacementIntent.all().count() == 1, (
        "the whole sequence must produce exactly one durable placement"
    )
    await _assert_fill_accounted_exactly_once(
        env, order_id=accepted["id"], order_type="market"
    )

    # The receipt carrier resolves truthfully from the resolved durable
    # intent: the recovery-recorded fill evidence, never requested amounts.
    receipt = assemble_manual_buy_receipt(intent)
    assert receipt is not None, (
        "the resolved intent must yield receipt figures from durable state"
    )
    assert receipt["intended_spend"] == pytest.approx(REQUESTED_ORDERSIZE)
    assert receipt["filled_quantity"] == pytest.approx(FILL_AMOUNT)
    assert receipt["average_price"] == pytest.approx(MARKET_FILL_PRICE)
    assert receipt["fee"] == pytest.approx(FILL_FEE)
    assert receipt["executed_cost"] == pytest.approx(FILL_AMOUNT * MARKET_FILL_PRICE)
    assert receipt["exchange_order_id"] == accepted["id"]


@pytest.mark.asyncio
async def test_limit_proof_timeout_after_acceptance_restart_same_operation_id_retry(
    env: _ProofEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 1 (limit flavor): armed-slot + reconcile-recovery proof."""
    operation_id = "op-proof-limit-c1"

    # Phase 1 — demo-mode limit submission; the exchange accepts the resting
    # order and the response times out: awaiting, and no phantom arming.
    first = await _submit_manual_limit(env, operation_id, lifecycle=env.lifecycle)
    assert first.status is OrderMutationStatus.INDETERMINATE, (
        "a timeout after exchange acceptance must surface the awaiting "
        f"outcome, got {first!r}"
    )
    intent = await model.PlacementIntent.get(operation_id=operation_id)
    assert intent.state == PlacementIntentState.INDETERMINATE.value, (
        "the durable journal must hold the awaiting state after the timeout"
    )
    assert len(env.client.submissions) == 1, (
        "the timed-out limit submission must reach the exchange exactly once"
    )
    assert env.client.submissions[0]["order_type"] == "limit", (
        "a manual limit request must submit a limit order"
    )
    accepted = env.client.sole_exchange_side_order()
    assert accepted["clientOrderId"] == intent.client_order_id, (
        "the exchange-side order must be bound to the placement identity"
    )
    slot = await model.OpenTrades.get(symbol=SYMBOL)
    assert slot.manual_limit_order_id is None, (
        "a lost acknowledgement must never arm a phantom manual-limit slot"
    )
    assert await model.Trades.filter(orderid=accepted["id"]).count() == 0, (
        "a lost response must not book a fill before reconciliation"
    )

    # The limit fills on the exchange side while the app is down.
    env.client.settle_exchange_side_order(
        accepted["id"],
        amount=FILL_AMOUNT,
        price=LIMIT_FILL_PRICE,
        fee=FILL_FEE,
        requested_ordersize=REQUESTED_ORDERSIZE,
    )

    # Phase 2 — restart + the real startup recovery entry.
    restarted = _lifecycle_with_client(env.client, monkeypatch)
    summary = await PlacementRecoveryEntry(
        lifecycle=restarted
    ).reconcile_placement_intents(env.config_service.snapshot())
    assert summary.ready is True, (
        f"startup recovery must resolve the pending placement; summary: {summary!r}"
    )
    assert summary.inspected == 1
    assert summary.completed == 1
    assert len(env.client.submissions) == 1, (
        "startup recovery must never resubmit the accepted order"
    )
    intent = await model.PlacementIntent.get(operation_id=operation_id)
    assert intent.state == PlacementIntentState.COMPLETED.value, (
        "the awaiting journal state must resolve truthfully from durable "
        f"state after the restart; state: {intent.state}"
    )
    assert intent.exchange_order_id == accepted["id"]
    slot = await model.OpenTrades.get(symbol=SYMBOL)
    assert slot.manual_limit_order_id is None, (
        "the resolved fill must leave no stale armed slot behind"
    )
    await _assert_fill_accounted_exactly_once(
        env, order_id=accepted["id"], order_type="limit"
    )

    # Phase 3 — the operator retries with the SAME operation id and price.
    retry = await _submit_manual_limit(
        env, operation_id, lifecycle=restarted, price_raw=LIMIT_PRICE
    )
    assert retry.status is OrderMutationStatus.DEDUPLICATED, (
        "the same-operation-id retry after resolution must report the "
        f"resolved typed outcome, not a stale awaiting result; got {retry!r}"
    )
    assert retry.applied is True
    assert retry.exchange_order_id == accepted["id"]
    assert len(env.client.submissions) == 1, (
        "exactly one exchange order may exist across submit-timeout-restart-retry"
    )
    assert await model.PlacementIntent.all().count() == 1, (
        "the whole sequence must produce exactly one durable placement"
    )
    await _assert_fill_accounted_exactly_once(
        env, order_id=accepted["id"], order_type="limit"
    )

    # The receipt carrier resolves truthfully from the resolved durable intent.
    receipt = assemble_manual_buy_receipt(intent)
    assert receipt is not None, (
        "the resolved intent must yield receipt figures from durable state"
    )
    assert receipt["intended_spend"] == pytest.approx(REQUESTED_ORDERSIZE)
    assert receipt["filled_quantity"] == pytest.approx(FILL_AMOUNT)
    assert receipt["average_price"] == pytest.approx(LIMIT_FILL_PRICE)
    assert receipt["fee"] == pytest.approx(FILL_FEE)
    assert receipt["executed_cost"] == pytest.approx(FILL_AMOUNT * LIMIT_FILL_PRICE)
    assert receipt["exchange_order_id"] == accepted["id"]


# ---------------------------------------------------------------------------
# Criterion 2: the post-restart retry with a DIFFERENT payload.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_market_proof_post_restart_retry_with_different_payload_never_places_a_second_order(
    env: _ProofEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2 (market flavor): a mismatched retry is typed, never booked."""
    operation_id = "op-proof-market-c2"

    # Phase 1 — submit + timeout after exchange acceptance.
    first = await _submit_manual_market(env, operation_id, lifecycle=env.lifecycle)
    assert first.status is OrderMutationStatus.INDETERMINATE
    accepted = env.client.sole_exchange_side_order()
    assert (
        accepted["clientOrderId"]
        == (await model.PlacementIntent.get(operation_id=operation_id)).client_order_id
    )

    # The order fills on the exchange side while the app is down.
    env.client.settle_exchange_side_order(
        accepted["id"],
        amount=FILL_AMOUNT,
        price=MARKET_FILL_PRICE,
        fee=FILL_FEE,
        requested_ordersize=REQUESTED_ORDERSIZE,
    )

    # Phase 2 — restart + startup recovery books the fill exactly once.
    restarted = _lifecycle_with_client(env.client, monkeypatch)
    summary = await PlacementRecoveryEntry(
        lifecycle=restarted
    ).reconcile_placement_intents(env.config_service.snapshot())
    assert summary.ready is True
    await _assert_fill_accounted_exactly_once(
        env, order_id=accepted["id"], order_type="market"
    )

    # Phase 3 — the post-restart retry uses the SAME operation id but a
    # DIFFERENT payload: typed mismatch, zero second-order effect.
    mismatch = await _submit_manual_market(
        env, operation_id, lifecycle=restarted, ordersize=MISMATCH_ORDERSIZE
    )
    assert mismatch.status is OrderMutationStatus.REJECTED, (
        "a different payload under the same operation id must surface as a "
        f"typed mismatch, not a silent dedup success; got {mismatch!r}"
    )
    assert mismatch.applied is False
    assert len(env.client.submissions) == 1, (
        "a mismatched retry must never place a second exchange order"
    )
    assert await model.PlacementIntent.all().count() == 1, (
        "a mismatched retry must never create a second durable placement"
    )
    await _assert_fill_accounted_exactly_once(
        env, order_id=accepted["id"], order_type="market"
    )
    intent = await model.PlacementIntent.get(operation_id=operation_id)
    assert intent.state == PlacementIntentState.COMPLETED.value
    assert intent.exchange_order_id == accepted["id"]


@pytest.mark.asyncio
async def test_limit_proof_post_restart_retry_with_different_payload_never_places_a_second_order(
    env: _ProofEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2 (limit flavor): a mismatched limit retry is typed, not booked."""
    operation_id = "op-proof-limit-c2"

    # Phase 1 — submit + timeout after exchange acceptance.
    first = await _submit_manual_limit(env, operation_id, lifecycle=env.lifecycle)
    assert first.status is OrderMutationStatus.INDETERMINATE
    accepted = env.client.sole_exchange_side_order()
    assert (
        accepted["clientOrderId"]
        == (await model.PlacementIntent.get(operation_id=operation_id)).client_order_id
    )

    # The limit fills on the exchange side while the app is down.
    env.client.settle_exchange_side_order(
        accepted["id"],
        amount=FILL_AMOUNT,
        price=LIMIT_FILL_PRICE,
        fee=FILL_FEE,
        requested_ordersize=REQUESTED_ORDERSIZE,
    )

    # Phase 2 — restart + startup recovery books the fill exactly once.
    restarted = _lifecycle_with_client(env.client, monkeypatch)
    summary = await PlacementRecoveryEntry(
        lifecycle=restarted
    ).reconcile_placement_intents(env.config_service.snapshot())
    assert summary.ready is True
    await _assert_fill_accounted_exactly_once(
        env, order_id=accepted["id"], order_type="limit"
    )

    # Phase 3 — the post-restart retry uses the SAME operation id but a
    # DIFFERENT limit price: typed mismatch, zero second-order effect.
    mismatch = await _submit_manual_limit(
        env, operation_id, lifecycle=restarted, price_raw=MISMATCH_LIMIT_PRICE
    )
    assert mismatch.status is OrderMutationStatus.REJECTED, (
        "a different payload under the same operation id must surface as a "
        f"typed mismatch, not a silent dedup success; got {mismatch!r}"
    )
    assert mismatch.applied is False
    assert len(env.client.submissions) == 1, (
        "a mismatched retry must never place a second exchange order"
    )
    assert await model.PlacementIntent.all().count() == 1, (
        "a mismatched retry must never create a second durable placement"
    )
    await _assert_fill_accounted_exactly_once(
        env, order_id=accepted["id"], order_type="limit"
    )
    intent = await model.PlacementIntent.get(operation_id=operation_id)
    assert intent.state == PlacementIntentState.COMPLETED.value
    assert intent.exchange_order_id == accepted["id"]
