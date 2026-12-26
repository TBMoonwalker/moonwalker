"""Market-path regression coverage for real manual orders (task t3-market-path).

Frozen from the acceptance criteria of docs/designs/manual-order-both-modes.md
(APPROVED 2026-12-11) plus the owner restart decision of 2026-12-16 recorded in
the run log:

1. Market (or no type) preserves the existing market-buy behavior for operator
   and signal callers alike, and the endpoint response maps to the typed
   mutation-result contract.
2. A denylisted symbol is rejected before any exchange effect, and a denylist
   entry added while the buy waits for the symbol lock is seen by a targeted
   fresh under-lock read (never the request-time frozen snapshot).
3. A dry_run/venue flip in place between request receipt and submission is
   refused with a typed rejection instead of routing to the changed venue; the
   venue is bound from Config.snapshot_with_revision, not the mutable singleton.
4. The global trading pause and the DCA mission pause reject a manual buy with
   a typed result before any exchange effect.
5. A manual market fill is accounted with the endpoint's safety-order math
   (safetyorder=True, so_percentage from actual PnL) and the recorded row
   carries the t2 manual-order marking (role ``manual_order``, order type
   ``market``).
6. Resubmitting one operation id replays exactly one exchange order; the same
   id with a different payload places no second order and returns a typed
   mismatch result instead of a silent dedup.
7. The accepted+filled manual buy exposes assembled receipt data (intended
   spend, filled quantity, average price, fee, exchange order id) derived from
   placement/fill evidence; requested-amount values never leak as fill figures.

The tests drive the ``receive_buy_signal_result`` boundary (the service entry
the POST /orders/buy/{symbol}/{ordersize} handler calls) and the handler
itself; they never import the not-yet-existing shared manual-order service.
Marking follows the t2 contract: a real manual buy persists with the
``manual_order`` execution role and the ``market`` order type.

What fails today:

- Criterion 1 (endpoint handler): ``buy_order`` hands the mutable ``Config``
  singleton to the lifecycle, which the capital-admission check rejects
  (``"capital_max_fund" in config`` raises), so the operator path never
  completes and no typed response is produced. The service-level market path
  (dict config) stays green for both caller kinds.
- Criteria 2 and 3: no deny gate and no venue re-check exist in the order
  path, so a denylisted symbol and an in-place venue flip both still reach
  the exchange stub.
- Criterion 5 (marking): the fill records without the t2 ``manual_order_type``
  marking, so the row resolves to the ``safety_order`` role; the SO math
  itself (safetyorder=True, so_percentage from actual PnL) stays green.
- Criterion 6 (payload mismatch): a different payload under a completed
  operation id silently replays as ``deduplicated`` instead of a typed
  mismatch; the same-payload replay guard stays green.
- Criterion 7: the typed result carries no receipt figures at all.

Criterion 4 guards (both pause rejections typed and pre-exchange) stay green.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import model
import pytest
import pytest_asyncio
import service.config.settings as config_module
from controller import orders as orders_controller
from service.config import Config, parse_denylist_tokens
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.admission.capital_budget import CapitalBudgetService
from service.orders.contracts.lifecycle_mutation import lifecycle_mutation_coordinator
from service.orders.contracts.order_mutation_result import OrderMutationStatus
from service.orders.placement.intents import PlacementIntentState
from tortoise import Tortoise

SYMBOL = "BTC/USDC"
BASE_TOKEN = "BTC"

# The default fill evidence a stubbed exchange returns: the order fields are
# inherited from the submitted intent (mirroring the real adapter, which
# merges the original order into the returned status), and these are the
# actual fill values.
DEFAULT_FILL = {
    "timestamp": "1778000100000",
    "amount": 0.001,
    "price": 25000.0,
    "fees": 0.001,
    "precision": 8,
    "amount_fee": 0.0,
    "orderid": "exchange-manual-default-1",
    "id": "exchange-manual-default-1",
}


class _StubRedis:
    async def publish(self, _channel, _message) -> int:
        return 1


async def _pinned_config_instance(cls) -> Config:
    """Return the fixture config singleton without the class-level lock."""
    if cls._instance is None:
        cls._instance = Config()
    return cls._instance


@dataclass
class _ManualOrderEnv:
    """One isolated manual-order scenario: DB, config, lifecycle, stub."""

    lifecycle: DcaOrderLifecycle
    config_service: Config
    submissions: list[dict[str, Any]]
    fill: dict[str, Any]
    deal_id: str


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    """Real SQLite DB, Config singleton, and a recording exchange stub.

    The seeded position buys 1.0 base for 100.0 quote at 100.0 and is marked
    at 95.0, so the endpoint's actual-PnL evaluation is exactly -5.0%: a
    distinctive value no requested amount can produce by accident.
    """
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "manual-orders-market.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", _StubRedis())
    config_service = Config()
    await config_service.load_all()
    # Demo venue by default; venue-flip tests change it in place. A funded
    # capital budget keeps the budget gate from masking the gated criteria.
    await config_service.set("dry_run", {"value": True, "type": "bool"})
    await config_service.set("exchange", {"value": "binance", "type": "str"})
    await config_service.set("capital_max_fund", {"value": 1000.0, "type": "float"})
    Config._instance = config_service
    monkeypatch.setattr(Config, "instance", classmethod(_pinned_config_instance))
    CapitalBudgetService._leases.clear()

    lifecycle = DcaOrderLifecycle()
    env = _ManualOrderEnv(
        lifecycle=lifecycle,
        config_service=config_service,
        submissions=[],
        fill=dict(DEFAULT_FILL),
        deal_id=str(uuid4()),
    )

    async def create_spot_market_buy(
        order: dict[str, Any], _config: dict[str, Any]
    ) -> dict[str, Any]:
        env.submissions.append(dict(order))
        return {**order, **env.fill}

    async def noop_close() -> None:
        return None

    monkeypatch.setattr(
        lifecycle.exchange, "create_spot_market_buy", create_spot_market_buy
    )
    monkeypatch.setattr(lifecycle.exchange, "close", noop_close)

    await model.OpenTrades.create(
        symbol=SYMBOL, deal_id=env.deal_id, current_price=95.0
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
        deal_id=env.deal_id,
        orderid="seed-base-1",
        bot="test",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        direction="long",
        side="buy",
    )
    try:
        yield env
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


async def _wait_for_symbol_lock_waiter(symbol: str) -> None:
    """Yield until the per-symbol mutation lock shows a queued waiter.

    The buy task is guaranteed to reach the lock; polling for the queued
    waiter makes the "deny lands while the buy waits" staging deterministic
    instead of sleep-based.
    """
    for _ in range(10_000):
        lock = lifecycle_mutation_coordinator._locks.get(symbol)
        if lock is not None and lock._waiters:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"no caller ever queued on the {symbol} mutation lock")


def _collect_scalars(value: Any) -> list[Any]:
    """Flatten nested payload values into a list of scalars."""
    if isinstance(value, dict):
        scalars: list[Any] = []
        for item in value.values():
            scalars.extend(_collect_scalars(item))
        return scalars
    if isinstance(value, (list, tuple)):
        scalars = []
        for item in value:
            scalars.extend(_collect_scalars(item))
        return scalars
    return [value]


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["operator", "signal"])
async def test_market_manual_buy_preserves_the_existing_path_for_every_caller(
    env: _ManualOrderEnv, caller: str
) -> None:
    """Criterion 1: market/no type keeps one market path per caller kind."""
    config = env.config_service.snapshot()

    if caller == "operator":
        result = await env.lifecycle.receive_buy_signal_result(
            SYMBOL, 25.0, config, operation_id="op-market-c1"
        )
        assert result.status is OrderMutationStatus.APPLIED
        assert result.applied is True
        operation_id = "op-market-c1"
    else:
        accepted = await env.lifecycle.receive_buy_signal(SYMBOL, 25.0, config)
        assert accepted is True
        intent = await model.PlacementIntent.first()
        assert intent is not None
        operation_id = intent.operation_id

    assert len(env.submissions) == 1, (
        "a market manual buy must place exactly one exchange order"
    )
    submitted = env.submissions[0]
    assert submitted["symbol"] == SYMBOL
    assert submitted["ordersize"] == 25.0
    assert submitted["safetyorder"] is True
    assert submitted["baseorder"] is False
    assert submitted["client_order_id"].startswith("mw-")
    intent_row = await model.PlacementIntent.get(operation_id=operation_id)
    assert intent_row.state == PlacementIntentState.COMPLETED.value
    assert intent_row.exchange_order_id == DEFAULT_FILL["orderid"]
    assert await model.Trades.filter(orderid=DEFAULT_FILL["orderid"]).count() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("order_type", [None, "market"])
async def test_buy_endpoint_maps_the_manual_market_result_to_the_typed_contract(
    env: _ManualOrderEnv,
    monkeypatch: pytest.MonkeyPatch,
    order_type: str | None,
) -> None:
    """Criterion 1: the endpoint response carries the typed contract."""
    monkeypatch.setattr(orders_controller, "order_lifecycle", env.lifecycle)
    headers = {"x-moonwalker-operation-id": "op-endpoint-c1"}
    query = {} if order_type is None else {"type": order_type}
    body = {} if order_type is None else {"type": order_type}
    request = _FakeBuyRequest(headers, query_params=query, body=body)

    response = await orders_controller.buy_order.fn(SYMBOL, "25.0", request)

    assert response["result"] == "new_so"
    mutation = response["mutation"]
    assert mutation["status"] == "applied"
    assert mutation["operation_id"] == "op-endpoint-c1"
    assert mutation["symbol"] == SYMBOL
    assert len(env.submissions) == 1


@pytest.mark.asyncio
async def test_denylisted_symbol_is_rejected_before_any_exchange_effect(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 2: a denylisted manual buy never reaches the exchange."""
    await env.config_service.append_denylist_token(SYMBOL)
    config = env.config_service.snapshot()
    assert BASE_TOKEN in parse_denylist_tokens(config.get("pair_denylist"))

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-deny-static"
    )

    assert env.submissions == [], (
        "a denylisted symbol must not produce any exchange order"
    )
    assert result.status is OrderMutationStatus.REJECTED
    assert result.applied is False


@pytest.mark.asyncio
async def test_denylist_entry_added_while_waiting_for_the_symbol_lock_is_seen(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 2: the under-lock recheck reads the denylist fresh."""
    # Frozen at request time: no deny entry exists yet.
    config = env.config_service.snapshot()
    assert parse_denylist_tokens(config.get("pair_denylist")) == []

    release = asyncio.Event()
    acquired = asyncio.Event()

    async def hold_symbol_lock() -> None:
        async with lifecycle_mutation_coordinator.mutation(SYMBOL):
            acquired.set()
            await release.wait()

    holder = asyncio.create_task(hold_symbol_lock())
    await asyncio.wait_for(acquired.wait(), timeout=10)
    buy_task = asyncio.create_task(
        env.lifecycle.receive_buy_signal_result(
            SYMBOL, 25.0, config, operation_id="op-deny-race"
        )
    )
    try:
        # The buy has passed request processing and queues on the symbol
        # lock; the deny now lands inside the lock-wait window.
        await _wait_for_symbol_lock_waiter(SYMBOL)
        await env.config_service.append_denylist_token(SYMBOL)
        release.set()
        result = await asyncio.wait_for(buy_task, timeout=30)
        await asyncio.wait_for(holder, timeout=10)
    finally:
        if not buy_task.done():
            buy_task.cancel()
        if not holder.done():
            holder.cancel()

    assert env.submissions == [], (
        "the under-lock deny recheck must block the exchange order"
    )
    assert result.status is OrderMutationStatus.REJECTED
    assert result.applied is False


@pytest.mark.asyncio
async def test_in_place_venue_flip_between_receipt_and_submission_is_refused(
    env: _ManualOrderEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 3: a mid-request venue flip refuses submission."""
    config = env.config_service.snapshot()
    assert config["dry_run"] is True  # demo venue at request receipt

    original_reject = env.lifecycle.routing.reject_legacy_lifecycle
    flipped = asyncio.Event()

    async def reject_after_venue_flip(
        symbol: str, action: str, operation_id: str | None = None
    ) -> Any:
        # The request is received; flip the live venue in place exactly in
        # the request-receipt -> submission window the venue binding covers.
        await env.config_service.set("dry_run", {"value": False, "type": "bool"})
        flipped.set()
        return await original_reject(symbol, action, operation_id=operation_id)

    monkeypatch.setattr(
        env.lifecycle.routing,
        "reject_legacy_lifecycle",
        reject_after_venue_flip,
    )

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-venue-flip"
    )

    assert flipped.is_set(), "the venue flip never landed inside the request"
    assert env.submissions == [], (
        "no order may reach the exchange after the venue flipped in place"
    )
    assert result.status is OrderMutationStatus.REJECTED
    assert result.applied is False


@pytest.mark.asyncio
async def test_global_pause_rejects_the_manual_buy_before_any_exchange_effect(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 4: the global trading pause blocks manual buys, typed."""
    await env.config_service.set("trading_paused", {"value": True, "type": "bool"})
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-global-pause"
    )

    assert env.submissions == []
    assert result.status is OrderMutationStatus.REJECTED
    assert result.applied is False


@pytest.mark.asyncio
async def test_mission_pause_rejects_the_manual_buy_before_any_exchange_effect(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 4: the DCA mission pause blocks manual buys, typed."""
    await model.OpenTrades.filter(symbol=SYMBOL).update(automation_paused=True)
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-mission-pause"
    )

    assert env.submissions == []
    assert result.status is OrderMutationStatus.REJECTED
    assert result.applied is False


@pytest.mark.asyncio
async def test_manual_fill_is_accounted_with_actual_pnl_so_math_and_manual_marking(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 5: SO math derives from actuals; the row is marked manual."""
    # The fill evidence deliberately differs from the requested 25.0 quote.
    env.fill.update(
        {
            "amount": 0.002,
            "price": 25000.0,
            "fees": 0.0005,
            "orderid": "exchange-manual-c5",
            "id": "exchange-manual-c5",
        }
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-so-math"
    )
    assert result.status is OrderMutationStatus.APPLIED

    row = await model.Trades.get(orderid="exchange-manual-c5")
    assert row.safetyorder is True
    assert row.baseorder is False
    # The position's actual PnL at evaluation is -5.0% (100 quote / 1.0 base
    # at 100, marked at 95). The recorded SO percentage must derive from that
    # actual PnL, never from the requested 25.0 quote amount.
    assert float(row.so_percentage) == pytest.approx(-5.0)

    executions = await model.TradeExecutions.filter(deal_id=env.deal_id)
    assert len(executions) == 1
    execution = executions[0]
    assert execution.role == "manual_order"
    assert execution.order_type == "market"


@pytest.mark.asyncio
async def test_same_operation_id_replays_without_a_second_exchange_order(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 6: resubmission replays the durable result, no second order."""
    config = env.config_service.snapshot()

    first = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-replay"
    )
    second = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-replay"
    )

    assert first.status is OrderMutationStatus.APPLIED
    assert second.status is OrderMutationStatus.DEDUPLICATED
    assert second.applied is True
    assert second.exchange_order_id == DEFAULT_FILL["orderid"]
    assert len(env.submissions) == 1


@pytest.mark.asyncio
async def test_same_operation_id_with_a_different_payload_is_a_typed_mismatch(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 6: a different payload under one id is a typed mismatch."""
    config = env.config_service.snapshot()

    first = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-replay-mismatch"
    )
    second = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 50.0, config, operation_id="op-replay-mismatch"
    )

    assert first.status is OrderMutationStatus.APPLIED
    assert len(env.submissions) == 1, (
        "a resubmitted operation id must never place a second exchange order"
    )
    assert second.status is OrderMutationStatus.REJECTED
    assert second.applied is False


@pytest.mark.asyncio
async def test_receipt_data_is_derived_from_fill_evidence_not_requested_amounts(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 7: the receipt carries evidence-derived figures."""
    # Evidence differs from the request: 0.002 base at 25000.0 (cost 50.0),
    # fee 0.0005, exchange order id "exchange-receipt-1". A request-derived
    # fill figure at this average price would be 25.0/25000.0 = 0.001.
    env.fill.update(
        {
            "amount": 0.002,
            "price": 25000.0,
            "fees": 0.0005,
            "orderid": "exchange-receipt-1",
            "id": "exchange-receipt-1",
        }
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-receipt"
    )
    assert result.status is OrderMutationStatus.APPLIED

    scalars = _collect_scalars(result.to_dict())
    numbers = [
        item
        for item in scalars
        if isinstance(item, (int, float)) and not isinstance(item, bool)
    ]
    strings = [str(item) for item in scalars if isinstance(item, str)]

    def exposes(expected: float) -> bool:
        return any(
            abs(float(value) - expected) <= abs(expected) * 1e-9 + 1e-12
            for value in numbers
        )

    assert exposes(25.0), "the receipt must expose the intended spend"
    assert exposes(0.002), "the receipt must expose the evidence filled quantity"
    assert exposes(25000.0), "the receipt must expose the evidence average price"
    assert exposes(0.0005), "the receipt must expose the evidence fee"
    assert "exchange-receipt-1" in strings, (
        "the receipt must expose the exchange order id"
    )
    assert not exposes(0.001), (
        "requested-amount-derived fill figures must not leak into the receipt"
    )
