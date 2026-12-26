"""HTTP cancel-endpoint regression coverage (task t5b-cancel-endpoint).

Frozen from the acceptance criteria of docs/designs/manual-order-both-modes.md
(APPROVED 2026-12-11) plus the owner restart decision of 2026-12-16 recorded in
the run log:

1. WHEN the cancel endpoint is called for a deal with an armed manual limit
   THEN the response maps to the typed mutation contract: a confirmed cancel
   returns applied (slot cleared, reserved capital released, derived CANCEL
   journal row), and an uncertain outcome returns indeterminate or
   quarantined - never applied, slot kept.
2. WHEN a cancel request carrying an operation id is replayed with the same
   payload THEN it deduplicates without a second cancel effect; WHEN the
   replay payload differs THEN a typed mismatch result is returned (never
   applied), consistent with the buy path.
3. WHEN the cancel endpoint is called for a symbol with no armed manual limit
   THEN a typed rejected result naming the condition is returned with no
   journal side effects.
4. WHEN the endpoint handler runs THEN it honors the existing operation-id
   header convention (X-Moonwalker-Operation-Id) and returns the typed
   mutation result shape the other order endpoints return.

Boundaries: the tests discover the cancel route handler in
``controller.orders.route_handlers`` - the single handler whose function name
or path identifies it as the manual-limit cancel (the URL and the function
name are the implementer's choice within the endpoint conventions) - and
drive it at the ``.fn`` boundary with a fake request, like the frozen t3
endpoint tests. The handler convention is frozen with the deal-scoped order
endpoints (``sell_order``/``buy_order``/``stop_order``): it takes the target
``symbol`` and the HTTP ``request`` that carries the operation-id header; the
argument order is free, the parameter names follow the module convention. The
lifecycle cancel service entry (``cancel_manual_limit_order``, landed in t5)
is reached through the controller's ``order_lifecycle`` seam, which the tests
bind to the scenario lifecycle. Exchange interaction is stubbed at the ccxt
client boundary (the established t4/t5 pattern), so the contract is asserted
through the HTTP-shaped response, durable state (OpenTrades slot, placement
journal, pending capital), and the exchange-effect log - never through
implementation-specific adapter names.

What fails today: no cancel endpoint exists at all - no handler registered in
``controller.orders.route_handlers`` identifies as the manual-limit cancel, so
every test here fails on the discovery assertion before any behavior is
driven.
"""

from __future__ import annotations

import copy
import inspect
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import model
import pytest
import pytest_asyncio
import service.config.settings as config_module
from controller import orders as orders_controller
from service.config import Config
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.admission.capital_budget import (
    CapitalBudgetService,
    load_pending_capital,
)
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentState,
    build_derived_operation_id,
    is_terminal_placement_state,
)
from tortoise import Tortoise

SYMBOL = "BTC/USDC"
SYMBOL_B = "ETH/USDC"
LIMIT_PRICE_FLOAT = 95.0

# The seeded position buys 1.0 base for 100.0 quote at 100.0 and is marked at
# 95.0 (the frozen t3/t5 seed).
MARK_PRICE = 95.0

# The reserved quote the armed manual limit holds in the placement journal.
RESERVATION_QUOTE = 25.0

# The operation-id header convention of the order endpoints
# (controller.orders.OPERATION_ID_HEADER).
OPERATION_ID_HEADER = "x-moonwalker-operation-id"


class _StubRedis:
    async def publish(self, _channel, _message) -> int:
        return 1


async def _pinned_config_instance(cls) -> Config:
    """Return the fixture config singleton without the class-level lock."""
    if cls._instance is None:
        cls._instance = Config()
    return cls._instance


def _resting_evidence(order_id: str, symbol: str) -> dict[str, Any]:
    """Return fetch evidence for a resting, unfilled limit order."""
    return {
        "id": order_id,
        "orderid": order_id,
        "symbol": symbol,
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


def _canceled_evidence(order_id: str, symbol: str) -> dict[str, Any]:
    """Return fetch evidence for a canceled limit order (cancel confirmation)."""
    return {
        **_resting_evidence(order_id, symbol),
        "status": "canceled",
        "filled": 0.0,
        "remaining": 0.0,
    }


def _market_entry(market_id: str, symbol: str) -> dict[str, Any]:
    """Return one stub market entry for the client double."""
    return {
        "id": market_id,
        "symbol": symbol,
        "spot": True,
        "active": True,
        "precision": {"price": 0.01, "amount": 0.001},
        "limits": {"cost": {"min": 5}, "amount": {"min": 0.001, "max": 100}},
    }


class _ManualLimitClient:
    """A ccxt client double recording evidence lookups and cancels.

    Stubs at the transport boundary (the established t4/t5 pattern): the real
    exchange adapters run against this client, so the tests assert the
    contract through the HTTP-shaped response, durable state, and the typed
    mutation contract instead of adapter method names.
    """

    id = "binance"

    def __init__(self) -> None:
        self.markets = {
            SYMBOL: _market_entry("BTCUSDC", SYMBOL),
            SYMBOL_B: _market_entry("ETHUSDC", SYMBOL_B),
        }
        self.balance = {"free": {"USDC": "10000", "BTC": "0"}, "used": {"USDC": "0"}}
        self.submissions: list[dict[str, Any]] = []
        self.fetch_calls: list[tuple[str, str]] = []
        self.cancellations: list[tuple[str, str]] = []
        # One ordered log of exchange effects (kinds: "cancel", "fetch").
        self.events: list[tuple[str, str]] = []
        # order_id -> base fetch_order status (persisted script).
        self.order_statuses: dict[str, dict[str, Any]] = {}
        # order_id -> fetch status served once cancel_order took effect.
        self.cancel_effects: dict[str, dict[str, Any]] = {}
        self.cancelled_ids: set[str] = set()
        self.clock = "1778000100000"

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
        if order_id in self.cancel_effects:
            self.cancelled_ids.add(order_id)
        return {"id": order_id, "symbol": symbol, "status": "open"}

    async def close(self) -> None:
        return None


@dataclass
class _CancelEndpointEnv:
    """One isolated manual-limit cancel scenario: DB, config, lifecycle, stub."""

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
    db_path = tmp_path / "manual-orders-cancel-endpoint.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", _StubRedis())
    config_service = Config()
    await config_service.load_all()
    # Demo venue by default. A funded capital budget keeps the budget gate
    # from masking the gated criteria.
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

    scenario = _CancelEndpointEnv(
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


class _FakeCancelRequest:
    """Minimal request double for the cancel endpoint handler.

    Mirrors the frozen t3 endpoint-test pattern: the handler reads the
    operation-id header off the request; the plain-dict headers carry the
    lowercase header key the order-endpoint convention reads.
    """

    def __init__(
        self,
        headers: dict[str, str],
        query_params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        self.headers = headers
        self.query_params = dict(query_params or {})
        self.scope: dict[str, Any] = {}
        self._body = dict(body or {})

    async def json(self) -> dict[str, Any]:
        return dict(self._body)


def _request_with_operation_id(operation_id: str) -> _FakeCancelRequest:
    """Return one fake request carrying the durable operation id header."""
    return _FakeCancelRequest({OPERATION_ID_HEADER: operation_id})


async def _seed_deal(
    env: _CancelEndpointEnv, *, symbol: str, deal_id: str, seed_orderid: str
) -> None:
    """Seed one classic-DCA deal (OpenTrades row + base Trades row)."""
    await model.OpenTrades.create(
        symbol=symbol, deal_id=deal_id, current_price=MARK_PRICE
    )
    await model.Trades.create(
        timestamp="1778000000000",
        ordersize=100.0,
        fee=0.0,
        precision=8,
        amount=1.0,
        amount_fee=0.0,
        price=100.0,
        symbol=symbol,
        deal_id=deal_id,
        orderid=seed_orderid,
        bot="test",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        direction="long",
        side="buy",
    )


async def _stage_armed_manual_limit(
    env: _CancelEndpointEnv,
    *,
    symbol: str,
    deal_id: str,
    order_id: str,
    price: float = LIMIT_PRICE_FLOAT,
    amount: float = 1.0,
    reserved_quote: float = RESERVATION_QUOTE,
) -> model.PlacementIntent:
    """Stage a resting armed manual limit as durable state.

    Mirrors what a successful arming leaves behind (the frozen t5 staging):
    the OpenTrades single slot occupied and one non-terminal buy placement in
    the journal bound to the exchange order id, holding the reserved quote.
    """
    await model.OpenTrades.filter(symbol=symbol).update(
        manual_limit_order_id=order_id,
        manual_limit_order_price=price,
        manual_limit_order_amount=amount,
        manual_limit_order_armed_at=datetime.now(timezone.utc).isoformat(),
    )
    intent = await model.PlacementIntent.create(
        operation_id=f"op-armed-{order_id}",
        symbol=symbol,
        action="buy",
        side="buy",
        order_type="limit",
        state=PlacementIntentState.ACCEPTED.value,
        exchange_order_id=order_id,
        exchange_name="binance",
        requested_quote=reserved_quote,
        reserved_quote=reserved_quote,
        deal_id=deal_id,
    )
    await env.lifecycle.trades.invalidate_trade_caches()
    return intent


# ---------------------------------------------------------------------------
# Handler discovery: the endpoint contract is behavior-based, so the URL and
# the function name are the implementer's choice. The discovery rule is the
# frozen convention: exactly one handler registered in the orders controller
# route table whose name or path identifies it as the manual-limit cancel.
# ---------------------------------------------------------------------------


def _handler_identity(handler: Any) -> str:
    """Return the searchable identity (function name + route paths)."""
    fn = getattr(handler, "fn", handler)
    name = str(getattr(fn, "__name__", "") or "")
    paths = getattr(handler, "paths", None) or set()
    path_text = " ".join(str(path) for path in paths)
    return f"{name} {path_text}".strip()


def _discover_cancel_handler() -> Any:
    """Return the manual-limit cancel route handler from the route table."""
    candidates = [
        handler
        for handler in orders_controller.route_handlers
        if "cancel" in _handler_identity(handler).lower()
    ]
    assert len(candidates) == 1, (
        "expected exactly one manual-limit cancel route handler registered in "
        "controller.orders.route_handlers (identified by 'cancel' in its "
        f"function name or path); found {[_handler_identity(h) for h in candidates]!r} "
        "- the HTTP surface for the explicit operator cancel of an armed "
        "manual limit does not exist (or is ambiguous)"
    )
    handler = candidates[0]
    fn = getattr(handler, "fn", handler)
    assert callable(fn), (
        "the manual-limit cancel route handler exposes no callable function; "
        f"identity: {_handler_identity(handler)!r}"
    )
    return fn


def _drive_cancel_handler(handler_fn: Any, symbol: str, request: Any) -> Any:
    """Drive the discovered cancel handler at its .fn boundary.

    The deal-scoped order-endpoint convention (sell_order/buy_order/
    stop_order) is frozen: the handler takes the target ``symbol`` and the
    HTTP ``request`` that carries the operation-id header. The argument order
    is the implementer's choice; the parameter names follow the module
    convention.
    """
    signature = inspect.signature(handler_fn)
    kwargs: dict[str, Any] = {}
    for name, value in (("symbol", symbol), ("request", request)):
        if name in signature.parameters:
            kwargs[name] = value
    missing = sorted({"symbol", "request"} - set(kwargs))
    assert not missing, (
        "the manual-limit cancel handler must accept the deal-scoped order "
        "convention parameters (symbol, request); missing "
        f"{missing} in signature {signature}"
    )
    return handler_fn(**kwargs)


def _mutation_payload(response: Any) -> dict[str, Any]:
    """Extract the typed mutation payload the order endpoints return."""
    assert isinstance(response, dict), (
        "the cancel endpoint must return the order-endpoint response "
        f"shape (a dict), got {type(response).__name__}: {response!r}"
    )
    assert "mutation" in response, (
        "the cancel endpoint must return the typed mutation result shape the "
        f"other order endpoints return; response keys: {sorted(response)!r}"
    )
    mutation = response["mutation"]
    assert isinstance(mutation, dict), (
        f"the typed mutation result must be a mapping, got {mutation!r}"
    )
    return mutation


def _names_manual_limit_condition(mutation: dict[str, Any]) -> bool:
    """Return whether a typed rejection names the no-armed-limit condition."""
    text = (
        f"{mutation.get('reason_code', '')} {mutation.get('user_message', '')}".lower()
    )
    return "manual" in text and ("armed" in text or "limit" in text)


# ---------------------------------------------------------------------------
# Discovery anchor (RED staging): the endpoint must exist before any behavior
# is driven. Every behavior test below fails here until the handler lands.
# ---------------------------------------------------------------------------


def test_the_manual_limit_cancel_endpoint_exists_and_is_registered() -> None:
    """RED anchor: the cancel route handler is registered in the route table."""
    handler_fn = _discover_cancel_handler()
    assert callable(handler_fn), (
        "the registered manual-limit cancel handler must be callable"
    )


# ---------------------------------------------------------------------------
# Criterion 1: the typed mutation contract on cancel of an armed limit.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_endpoint_maps_a_confirmed_cancel_to_the_typed_contract(
    env: _CancelEndpointEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 1: a confirmed cancel reports applied, clears the slot,
    releases the reserved capital, and journals the derived CANCEL row."""
    monkeypatch.setattr(orders_controller, "order_lifecycle", env.lifecycle)
    order_id = "exchange-manual-cancel-endpoint-c1"
    armed_operation_id = f"op-armed-{order_id}"
    await _stage_armed_manual_limit(
        env, symbol=SYMBOL, deal_id=env.deal_id, order_id=order_id
    )
    # The cancel takes effect: the verification fetch sees the canceled order.
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id, SYMBOL)

    # Staging sanity: the armed order holds its quote reservation.
    pending_before = await load_pending_capital()
    assert float(pending_before.get(armed_operation_id, 0)) == pytest.approx(
        RESERVATION_QUOTE
    ), "staging error: the armed manual limit must hold its reserved quote"

    handler_fn = _discover_cancel_handler()
    response = await _drive_cancel_handler(
        handler_fn,
        SYMBOL,
        _request_with_operation_id("op-endpoint-c1-confirmed"),
    )

    mutation = _mutation_payload(response)
    assert mutation["status"] == "applied", (
        f"a confirmed manual-limit cancel must report applied, got {mutation!r}"
    )
    assert mutation["operation_id"] == "op-endpoint-c1-confirmed"

    # The cancel ran through the exchange: one cancel request plus the
    # verification fetch (the confirmed-cancel path).
    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "the endpoint cancel must cancel the armed order through the "
        "confirmed-cancel path"
    )
    assert any(
        recorded_order_id == order_id for recorded_order_id, _ in env.client.fetch_calls
    ), "the cancel must be confirmed by re-fetching the order evidence"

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
        "the endpoint cancel must run through the placement journal: no "
        "CANCEL operation is bound to the armed order"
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
    slot = await model.OpenTrades.get(symbol=SYMBOL)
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
async def test_cancel_endpoint_keeps_an_uncertain_cancel_fail_closed(
    env: _CancelEndpointEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 1: an uncertain cancel never reports applied and never
    silently clears the slot or releases the reservation."""
    monkeypatch.setattr(orders_controller, "order_lifecycle", env.lifecycle)
    order_id = "exchange-manual-cancel-endpoint-uncertain"
    armed_operation_id = f"op-armed-{order_id}"
    await _stage_armed_manual_limit(
        env, symbol=SYMBOL, deal_id=env.deal_id, order_id=order_id
    )
    # No cancel effect: the order stays open after the cancel request, so
    # the cancel can never be confirmed.
    env.client.order_statuses[order_id] = _resting_evidence(order_id, SYMBOL)

    handler_fn = _discover_cancel_handler()
    response = await _drive_cancel_handler(
        handler_fn,
        SYMBOL,
        _request_with_operation_id("op-endpoint-c1-uncertain"),
    )

    mutation = _mutation_payload(response)
    assert mutation["status"] in {"indeterminate", "quarantined"}, (
        "an uncertain cancel outcome must be indeterminate or quarantined "
        f"(fail-closed), never applied; got {mutation!r}"
    )

    # The slot is NOT silently cleared.
    slot = await model.OpenTrades.get(symbol=SYMBOL)
    assert slot.manual_limit_order_id == order_id, (
        "an uncertain cancel must keep the armed slot (fail-closed); silently "
        "clearing it would orphan a potentially live order"
    )

    # The reservation is NOT released while the outcome is unknown.
    pending = await load_pending_capital()
    assert float(pending.get(armed_operation_id, 0)) == pytest.approx(
        RESERVATION_QUOTE
    ), "an uncertain cancel must keep the reserved quote capital"

    # The cancel was attempted through the confirmed-cancel path.
    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "the confirmed-cancel path must have been attempted"
    )


# ---------------------------------------------------------------------------
# Criterion 2: operation-id replay (same payload dedups; different payload
# is a typed mismatch, consistent with the buy path).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_endpoint_replays_the_same_operation_id_without_a_second_cancel_effect(
    env: _CancelEndpointEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 2: a same-payload replay deduplicates, no second cancel."""
    monkeypatch.setattr(orders_controller, "order_lifecycle", env.lifecycle)
    order_id = "exchange-manual-cancel-endpoint-replay"
    await _stage_armed_manual_limit(
        env, symbol=SYMBOL, deal_id=env.deal_id, order_id=order_id
    )
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id, SYMBOL)

    handler_fn = _discover_cancel_handler()
    first = await _drive_cancel_handler(
        handler_fn,
        SYMBOL,
        _request_with_operation_id("op-endpoint-replay"),
    )
    assert _mutation_payload(first)["status"] == "applied", (
        "the first cancel must be confirmed before the replay can be judged"
    )

    second = await _drive_cancel_handler(
        handler_fn,
        SYMBOL,
        _request_with_operation_id("op-endpoint-replay"),
    )

    # No second cancel effect reached the exchange.
    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "a replayed operation id must never produce a second cancel effect; "
        f"exchange effects: {env.client.cancellations!r}"
    )
    second_mutation = _mutation_payload(second)
    # Consistent with the buy path: a replay of a completed operation reads
    # as deduplicated, never as a fresh not-armed rejection or a second apply.
    assert second_mutation["status"] == "deduplicated", (
        "a same-payload replay of a completed cancel must deduplicate "
        f"(consistent with the buy path), got {second_mutation!r}"
    )
    assert second_mutation["operation_id"] == "op-endpoint-replay"

    # The confirmed cancel's durable effects survive the replay.
    slot = await model.OpenTrades.get(symbol=SYMBOL)
    assert slot.manual_limit_order_id is None, (
        "the replay must not re-arm or restore the cleared slot"
    )


@pytest.mark.asyncio
async def test_cancel_endpoint_returns_a_typed_mismatch_for_a_different_payload_under_one_operation_id(
    env: _CancelEndpointEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 2: a different payload under one operation id is a typed
    mismatch, never applied - consistent with the buy path."""
    monkeypatch.setattr(orders_controller, "order_lifecycle", env.lifecycle)
    order_a = "exchange-manual-cancel-endpoint-mismatch-a"
    order_b = "exchange-manual-cancel-endpoint-mismatch-b"
    deal_b = str(uuid4())
    await _seed_deal(env, symbol=SYMBOL_B, deal_id=deal_b, seed_orderid="seed-base-2")
    await _stage_armed_manual_limit(
        env, symbol=SYMBOL, deal_id=env.deal_id, order_id=order_a
    )
    await _stage_armed_manual_limit(
        env, symbol=SYMBOL_B, deal_id=deal_b, order_id=order_b
    )
    env.client.cancel_effects[order_a] = _canceled_evidence(order_a, SYMBOL)
    env.client.cancel_effects[order_b] = _canceled_evidence(order_b, SYMBOL_B)

    handler_fn = _discover_cancel_handler()
    first = await _drive_cancel_handler(
        handler_fn,
        SYMBOL,
        _request_with_operation_id("op-endpoint-mismatch"),
    )
    assert _mutation_payload(first)["status"] == "applied", (
        "the first cancel must be confirmed before the mismatch can be judged"
    )

    # The same operation id now carries a different payload (a different
    # target deal): the buy-path convention refuses it as a typed mismatch.
    second = await _drive_cancel_handler(
        handler_fn,
        SYMBOL_B,
        _request_with_operation_id("op-endpoint-mismatch"),
    )
    second_mutation = _mutation_payload(second)
    assert second_mutation["status"] == "rejected", (
        "a different payload under one operation id must be a typed rejection "
        f"(never applied), got {second_mutation!r}"
    )
    text = (
        f"{second_mutation.get('reason_code', '')} "
        f"{second_mutation.get('user_message', '')}"
    ).lower()
    assert "mismatch" in text, (
        "the replay rejection must name the payload mismatch (consistent with "
        f"the buy path); got reason={second_mutation.get('reason_code')!r} "
        f"message={second_mutation.get('user_message')!r}"
    )

    # The mismatched replay never canceled the second deal's armed order.
    assert env.client.cancellations == [(order_a, SYMBOL)], (
        "the mismatched replay must never produce a second cancel effect; "
        f"exchange effects: {env.client.cancellations!r}"
    )
    slot_b = await model.OpenTrades.get(symbol=SYMBOL_B)
    assert slot_b.manual_limit_order_id == order_b, (
        "the mismatched replay must leave the second deal's armed slot intact"
    )
    pending = await load_pending_capital()
    assert float(pending.get(f"op-armed-{order_b}", 0)) == pytest.approx(
        RESERVATION_QUOTE
    ), "the mismatched replay must keep the second deal's reserved quote"


# ---------------------------------------------------------------------------
# Criterion 3: no armed manual limit -> typed rejected naming the condition,
# no journal side effects.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_endpoint_without_an_armed_manual_limit_is_typed_rejected_with_no_journal_side_effects(
    env: _CancelEndpointEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 3: an unarmed cancel is a typed rejection that names the
    condition and leaves the journal untouched."""
    monkeypatch.setattr(orders_controller, "order_lifecycle", env.lifecycle)
    # No staging: the seeded deal has no armed manual limit and no journal rows.

    handler_fn = _discover_cancel_handler()
    response = await _drive_cancel_handler(
        handler_fn,
        SYMBOL,
        _request_with_operation_id("op-endpoint-c3"),
    )

    mutation = _mutation_payload(response)
    assert mutation["status"] == "rejected", (
        "a cancel with no armed manual limit must be a typed rejection, got "
        f"{mutation!r}"
    )
    assert _names_manual_limit_condition(mutation), (
        "the rejection must name the condition (no armed manual limit); got "
        f"reason={mutation.get('reason_code')!r} "
        f"message={mutation.get('user_message')!r}"
    )

    # No journal side effects and no exchange effect.
    assert await model.PlacementIntent.filter(symbol=SYMBOL).count() == 0, (
        "an unarmed cancel must not create any placement journal row"
    )
    assert env.client.cancellations == [], (
        "an unarmed cancel must never reach the exchange"
    )


# ---------------------------------------------------------------------------
# Criterion 4: the operation-id header convention and the typed mutation
# result shape the other order endpoints return.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_endpoint_honors_the_operation_id_header_and_returns_the_typed_mutation_shape(
    env: _CancelEndpointEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 4: the header operation id is honored and echoed through the
    typed mutation shape of the other order endpoints."""
    monkeypatch.setattr(orders_controller, "order_lifecycle", env.lifecycle)
    order_id = "exchange-manual-cancel-endpoint-shape"
    await _stage_armed_manual_limit(
        env, symbol=SYMBOL, deal_id=env.deal_id, order_id=order_id
    )
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id, SYMBOL)

    handler_fn = _discover_cancel_handler()
    response = await _drive_cancel_handler(
        handler_fn,
        SYMBOL,
        _request_with_operation_id("op-endpoint-c4-shape"),
    )

    assert isinstance(response, dict), (
        "the cancel endpoint must return the order-endpoint response shape "
        f"(a dict), got {type(response).__name__}: {response!r}"
    )
    # The legacy companion key of the order-endpoint shape is present; its
    # value is the implementer's choice.
    assert "result" in response, (
        "the cancel endpoint must carry the legacy result companion key the "
        f"other order endpoints return; keys: {sorted(response)!r}"
    )
    mutation = _mutation_payload(response)
    assert mutation["status"] == "applied"
    assert mutation["operation_id"] == "op-endpoint-c4-shape", (
        "the X-Moonwalker-Operation-Id header must be honored and echoed "
        f"through the typed mutation result; got {mutation!r}"
    )
    assert mutation["symbol"] == SYMBOL
    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "the header-carrying request must cancel the armed order"
    )


@pytest.mark.asyncio
async def test_cancel_endpoint_rejects_a_malformed_operation_id_before_any_cancel_effect(
    env: _CancelEndpointEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Criterion 4: the operation-id convention validates the header (400)
    before any cancel effect, like the buy/sell endpoints."""
    monkeypatch.setattr(orders_controller, "order_lifecycle", env.lifecycle)
    order_id = "exchange-manual-cancel-endpoint-badid"
    await _stage_armed_manual_limit(
        env, symbol=SYMBOL, deal_id=env.deal_id, order_id=order_id
    )
    # A confirmed cancel is available, so a handler that skips the header
    # validation would actually cancel - the effect log must stay empty.
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id, SYMBOL)

    handler_fn = _discover_cancel_handler()
    response = await _drive_cancel_handler(
        handler_fn,
        SYMBOL,
        _FakeCancelRequest({OPERATION_ID_HEADER: "not valid!"}),
    )

    assert getattr(response, "status_code", None) == 400, (
        "the operation-id convention rejects a malformed X-Moonwalker-"
        f"Operation-Id with 400 (the buy/sell endpoint contract); got "
        f"{response!r}"
    )
    assert env.client.cancellations == [], (
        "a malformed operation id must never reach the cancel"
    )
    slot = await model.OpenTrades.get(symbol=SYMBOL)
    assert slot.manual_limit_order_id == order_id, (
        "a malformed operation id must leave the armed slot untouched"
    )
