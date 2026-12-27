"""Defensive-branch coverage for the manual-order lifecycle paths.

The frozen manual-order suites (test_manual_orders_limit.py /
test_manual_orders_cancel.py / test_manual_orders_exposure.py) pin the happy
paths and the key typed rejections. This module covers the remaining
defensive branches of the manual-order machinery in
``service/dca/order_lifecycle.py`` — the paths that keep a single-node
installation fail-closed when durable state, exchange evidence, or the
operator's request shape is unusual:

* reconcile entry edges: no symbol, maintenance drain, no armed slot,
  unreadable evidence, and the once-per-cumulative-change fill-evidence
  persistence guard;
* fill-booking crash-window replays: PERSISTED/COMPLETED/QUARANTINED
  dispositions, PREPARED/INDETERMINATE/FILLED journal rows, a slot without
  a journal row, a missing trade ledger, and evidence without a usable
  timestamp/precision/recorded size;
* retire/quarantine transitions over inactive and terminal-unproven
  evidence: missing, terminal, reconciling, filled, already-quarantined
  and completed journal rows;
* cancel edges: no request operation id, an unreadable post-cancel evidence
  read, an order that filled before the cancel, a concurrent replay record,
  engine cancel with nothing armed, and a failed monitoring announcement;
* close-block edges: a quarantined placement's typed condition and the
  legacy stop entry (no operator-exit block dict);
* arming edges: missing operation id, a vanished open deal, a refused
  capital budget, a conflicting pending placement, an acknowledgement
  without identity, an acknowledgement without amount, lifecycle-ownership
  rejection, and the operation-id replay/mismatch edges (different size,
  record without a limit price, unparseable recorded price, and the
  cross-type market/limit replays — one operation id never crosses order
  types). A mismatch splits by the recorded placement's resolution:
  resolved (COMPLETED/REJECTED) reports the release-eligible resolved
  code, unresolved (ACCEPTED/QUARANTINED) keeps the retention code;
  a failed armed-slot write fails closed with the unconfirmed arm
  code (the confirmed-arm result is reserved for a verified durable
  write) and quarantines the placement for the repair/notice recovery
  machinery, logging the incident exactly once with its traceback; a
  failing quarantine write still returns the typed unconfirmed result
  (the row stays blocking), and the zero-row slot failure names the
  order;
* TP-cancel-at-arm edges: an already-confirmed journaled cancel, an
  in-progress cancel, an unreadable cancel evidence read, and a TP limit
  that filled before the cancel;
* the maintenance drain refusing every manual-order entry before any
  exchange effect.

Staging follows the landed suites' patterns: real SQLite DB, pinned Config,
and the exchange transport stubbed at the ccxt client boundary, with
durable state (OpenTrades slot, placement journal, Trades) and the typed
mutation contract as the assertions. Direct calls target the documented
public lifecycle entries; the few adapter-level stubs (a misbehaving
place_spot_limit_buy acknowledgement, a failing monitoring channel, an ORM
read failure) simulate the exact failure each defensive branch exists for.
"""

from __future__ import annotations

import copy
import json
import logging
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
import service.ledger.trades as trades_module
import service.orders.contracts.order_persistence as order_persistence_module
from service.config import Config
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.admission.capital_budget import CapitalBudgetService
from service.orders.contracts.lifecycle_mutation import LifecycleMutationCoordinator
from service.orders.contracts.order_mutation_result import OrderMutationStatus
from service.orders.exchange.capabilities import exchange_execution_scope
from service.orders.maintenance import TradingMaintenanceBarrier
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentState,
    build_derived_operation_id,
    is_terminal_placement_state,
    list_manual_order_notices,
)
from tortoise import Tortoise
from tortoise.exceptions import IntegrityError, OperationalError

SYMBOL = "BTC/USDC"
LIMIT_PRICE_FLOAT = 95.0
ORDERSIZE = 25.0
MARK_PRICE = 95.0
# The seeded position buys 1.0 base for 100.0 quote at 100.0 and is marked at
# 95.0, so the actual-PnL evaluation is exactly -5.0% (the frozen t3/t4 seed).
EXPECTED_SO_PERCENTAGE = -5.0
ARMED_ORDER_ID = "exchange-manual-limit-1"

# The typed statuses a successfully armed resting order may map to: the order
# was placed and is monitored, but the fill outcome is not yet known.
ARMING_SUCCESS_STATUSES = frozenset({"applied", "indeterminate"})

FAIL_CLOSED_CANCEL_STATES = frozenset(
    {
        PlacementIntentState.INDETERMINATE.value,
        PlacementIntentState.RECONCILING.value,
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


def _partial_fill_evidence(order_id: str, filled: float) -> dict[str, Any]:
    """Return fetch evidence for a partially filled, still-open limit order."""
    return {
        **_resting_evidence(order_id),
        "filled": filled,
        "remaining": 1.0 - filled,
        "average": LIMIT_PRICE_FLOAT,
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


class _ManualLimitClient:
    """A ccxt client double recording submissions, evidence, and cancels.

    Stubs at the transport boundary (the established t4/t5 pattern): the real
    exchange adapters run against this client. ``order_response_id`` and
    ``ack_amount`` stage acknowledgement shapes (missing identity, missing
    amount); ``cancel_raises`` stages a lost cancel response.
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
        self.events: list[tuple[str, str]] = []
        # order_id -> base fetch_order status (persisted script).
        self.order_statuses: dict[str, dict[str, Any]] = {}
        # order_id -> fetch status served once cancel_order took effect.
        self.cancel_effects: dict[str, dict[str, Any]] = {}
        self.cancelled_ids: set[str] = set()
        self.cancel_raises: Exception | None = None
        self.order_response_id: str | None = ARMED_ORDER_ID
        self.ack_amount: float | None = None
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
        ack_amount = self.ack_amount if self.ack_amount is not None else numeric_amount
        return {
            "id": self.order_response_id,
            "clientOrderId": merged_params.get("clientOrderId")
            or merged_params.get("newClientOrderId"),
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "status": "open",
            "amount": ack_amount,
            "filled": 0.0,
            "remaining": ack_amount,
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
class _ManualOrderEnv:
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
    db_path = tmp_path / "manual-orders-branch-coverage.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", _StubRedis())
    config_service = Config()
    await config_service.load_all()
    await config_service.set("dry_run", {"value": True, "type": "bool"})
    await config_service.set("exchange", {"value": "binance", "type": "str"})
    await config_service.set("market", {"value": "spot", "type": "str"})
    await config_service.set("capital_max_fund", {"value": 1000.0, "type": "float"})
    await config_service.set("dca", {"value": False, "type": "bool"})
    Config._instance = config_service
    monkeypatch.setattr(Config, "instance", classmethod(_pinned_config_instance))
    CapitalBudgetService._leases.clear()
    # A completed close triggers the post-commit replay-archive repair, which
    # fetches candles over the network through a fresh Exchange instance;
    # neutralize it with the established pattern (test_manual_orders_cancel).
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

    scenario = _ManualOrderEnv(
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
    env: _ManualOrderEnv,
    *,
    order_id: str,
    price: float = LIMIT_PRICE_FLOAT,
    amount: float = 1.0,
    state: str = PlacementIntentState.ACCEPTED.value,
    reserved_quote: float = 25.0,
) -> model.PlacementIntent:
    """Stage a resting armed manual limit as durable state.

    Mirrors what a successful arming leaves behind: the OpenTrades single
    slot occupied and one non-terminal buy placement in the journal bound to
    the exchange order id.
    """
    await model.OpenTrades.filter(symbol=SYMBOL).update(
        manual_limit_order_id=order_id,
        manual_limit_order_price=price,
        manual_limit_order_amount=amount,
        manual_limit_order_armed_at=datetime.now(timezone.utc).isoformat(),
        manual_limit_order_filled=0.0,
    )
    intent = await model.PlacementIntent.create(
        operation_id=f"op-armed-{order_id}",
        symbol=SYMBOL,
        action="buy",
        side="buy",
        order_type="limit",
        state=state,
        exchange_order_id=order_id,
        exchange_name="binance",
        requested_quote=reserved_quote,
        reserved_quote=reserved_quote,
        deal_id=env.deal_id,
    )
    await env.lifecycle.trades.invalidate_trade_caches()
    return intent


async def _stage_journal_buy_row(
    env: _ManualOrderEnv,
    *,
    order_id: str,
    state: str,
    reason_code: str | None = None,
    request_json: str | None = None,
    requested_quote: float = 25.0,
) -> model.PlacementIntent:
    """Stage a crash-window state: an armed slot plus one journal row.

    The slot write mirrors a successful arming; the journal row carries the
    staged (unusual) disposition the reconcile/replay paths must handle.
    """
    await model.OpenTrades.filter(symbol=SYMBOL).update(
        manual_limit_order_id=order_id,
        manual_limit_order_price=LIMIT_PRICE_FLOAT,
        manual_limit_order_amount=1.0,
        manual_limit_order_armed_at=datetime.now(timezone.utc).isoformat(),
        manual_limit_order_filled=0.0,
    )
    intent = await model.PlacementIntent.create(
        operation_id=f"op-journal-{order_id}-{state}",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=state,
        exchange_order_id=order_id,
        exchange_name="binance",
        deal_id=env.deal_id,
        requested_quote=requested_quote,
        reserved_quote=requested_quote,
        reason_code=reason_code,
        request_json=(
            request_json
            if request_json is not None
            else json.dumps(
                {
                    "symbol": SYMBOL,
                    "side": "buy",
                    "ordertype": "limit",
                    "ordersize": 25.0,
                    "limit_price": LIMIT_PRICE_FLOAT,
                    "manual_order_type": "limit",
                    "order_count": 1,
                },
                sort_keys=True,
            )
        ),
    )
    await env.lifecycle.trades.invalidate_trade_caches()
    return intent


async def _manual_limit_slot() -> model.OpenTrades:
    """Return the deal's OpenTrades row carrying the manual-limit slot."""
    return await model.OpenTrades.get(symbol=SYMBOL)


async def _journal_cancel_rows(order_id: str) -> list[model.PlacementIntent]:
    """Return the CANCEL journal rows bound to one exchange order."""
    return await model.PlacementIntent.filter(
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        exchange_order_id=order_id,
    ).all()


async def _booked_rows(order_id: str) -> list[model.Trades]:
    """Return the ledger rows booked for one exchange order."""
    return await model.Trades.filter(orderid=order_id).all()


def _count_events(client: _ManualLimitClient, kind: str) -> int:
    """Return how many exchange effects of one kind were recorded."""
    return sum(1 for event in client.events if event[0] == kind)


def _scope(config: dict[str, Any]) -> str:
    """Return the execution scope fingerprint for the fixture config."""
    return exchange_execution_scope(config)


# ---------------------------------------------------------------------------
# Reconcile entry edges.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_without_a_symbol_consumes_nothing(env) -> None:
    """An empty ticker payload never reaches the journal or the exchange."""
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order({}, config)

    assert consumed is False
    assert env.client.fetch_calls == []
    assert env.client.submissions == []


@pytest.mark.asyncio
async def test_reconcile_without_an_armed_slot_never_observes_the_exchange(
    env,
) -> None:
    """A deal without an armed manual limit produces no evidence read."""
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is False
    assert env.client.fetch_calls == []


@pytest.mark.asyncio
async def test_reconcile_with_an_unreadable_evidence_keeps_the_order_armed(
    env,
) -> None:
    """A failed evidence read never drops, books, or mutates a resting order."""
    order_id = "exchange-reconcile-unreadable"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # No staged fetch status: the evidence read comes back empty.
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is False
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "a failed evidence read must keep the armed slot for the next tick"
    )
    assert await _booked_rows(order_id) == []


@pytest.mark.asyncio
async def test_reconcile_persists_fill_evidence_only_on_a_cumulative_change(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated identical partial-fill evidence does not rewrite the row."""
    order_id = "exchange-reconcile-partial"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.order_statuses[order_id] = _partial_fill_evidence(order_id, 0.4)
    config = env.config_service.snapshot()

    updates: list[dict[str, Any]] = []
    original_update = env.lifecycle.trades.update_open_trades

    async def spy_update(payload: dict[str, Any], symbol: str) -> None:
        updates.append(dict(payload))
        await original_update(payload, symbol)

    monkeypatch.setattr(env.lifecycle.trades, "update_open_trades", spy_update)

    first = await env.lifecycle.reconcile_manual_limit_order({"symbol": SYMBOL}, config)
    assert first is False
    slot = await _manual_limit_slot()
    assert float(slot.manual_limit_order_filled or 0.0) == pytest.approx(0.4)

    fill_updates = [
        payload for payload in updates if "manual_limit_order_filled" in payload
    ]
    assert len(fill_updates) == 1, (
        "the first partial-fill evidence must persist the cumulative figure"
    )

    # Same cumulative evidence again: the persistence guard must short-circuit.
    second = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )
    assert second is False
    fill_updates = [
        payload for payload in updates if "manual_limit_order_filled" in payload
    ]
    assert len(fill_updates) == 1, (
        "repeated identical cumulative evidence must not rewrite the row"
    )

    # A changed cumulative figure persists again.
    env.client.order_statuses[order_id] = _partial_fill_evidence(order_id, 0.6)
    await env.lifecycle.reconcile_manual_limit_order({"symbol": SYMBOL}, config)
    fill_updates = [
        payload for payload in updates if "manual_limit_order_filled" in payload
    ]
    assert len(fill_updates) == 2
    assert float(fill_updates[-1]["manual_limit_order_filled"]) == pytest.approx(0.6)


# ---------------------------------------------------------------------------
# Maintenance drain: every manual-order entry refuses before any effect.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_maintenance_drains_every_manual_order_entry_before_any_effect(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The maintenance drain refuses each manual-order entry fail-closed."""
    order_id = "exchange-maintenance-drain"
    await _stage_armed_manual_limit(env, order_id=order_id)
    config = env.config_service.snapshot()

    barrier = TradingMaintenanceBarrier()
    monkeypatch.setattr(
        "service.dca.order_lifecycle.lifecycle_mutation_coordinator",
        LifecycleMutationCoordinator(barrier),
    )

    async with barrier.maintenance():
        arming = await env.lifecycle.receive_manual_limit_buy_result(
            SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
        )
        cancel = await env.lifecycle.cancel_manual_limit_order(
            SYMBOL, config, operation_id="op-maintenance-cancel"
        )
        engine_cancel = await env.lifecycle.cancel_manual_limit_for_engine_sell(
            SYMBOL, config
        )
        reconciled = await env.lifecycle.reconcile_manual_limit_order(
            {"symbol": SYMBOL}, config
        )
        stopped = await env.lifecycle.receive_stop_signal(SYMBOL, config)

    assert arming.status is OrderMutationStatus.REJECTED
    assert arming.reason_code == "trading_maintenance"
    assert cancel.status is OrderMutationStatus.REJECTED
    assert cancel.reason_code == "trading_maintenance"
    assert engine_cancel is False, (
        "an engine cancel during maintenance must abort (fail-closed)"
    )
    assert reconciled is False, (
        "the per-ticker manual-limit reconcile must skip during maintenance"
    )
    assert stopped is False, "a stop during maintenance must be refused"

    # Zero exchange effects and zero durable mutations from the drain.
    assert env.client.submissions == []
    assert env.client.cancellations == []
    assert env.client.fetch_calls == []
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id


# ---------------------------------------------------------------------------
# Fill-booking crash-window replays and defensive edges.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_booking_replay_from_persisted_completes_without_booking_twice(
    env,
) -> None:
    """A PERSISTED row with fill evidence completes without a second booking."""
    order_id = "exchange-booking-persisted"
    await _stage_journal_buy_row(
        env, order_id=order_id, state=PlacementIntentState.PERSISTED.value
    )
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    assert await _booked_rows(order_id) == [], (
        "a replayed tick must never book the fill a second time"
    )
    intent = await model.PlacementIntent.get(
        operation_id=f"op-journal-{order_id}-persisted"
    )
    assert str(intent.state) == PlacementIntentState.COMPLETED.value
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None, (
        "the crash-window replay must release the slot"
    )


@pytest.mark.asyncio
async def test_booking_replay_from_completed_clears_the_slot_without_booking(
    env,
) -> None:
    """A COMPLETED row with fill evidence only clears the slot."""
    order_id = "exchange-booking-completed"
    await _stage_journal_buy_row(
        env, order_id=order_id, state=PlacementIntentState.COMPLETED.value
    )
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    assert await _booked_rows(order_id) == []
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_fill_evidence_over_a_terminal_disposition_releases_the_slot_untouched(
    env,
) -> None:
    """A terminal disposition contradicts fill evidence: the row stays put."""
    order_id = "exchange-booking-quarantined"
    await _stage_journal_buy_row(
        env,
        order_id=order_id,
        state=PlacementIntentState.QUARANTINED.value,
        reason_code="buy_fill_evidence_missing",
    )
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    assert await _booked_rows(order_id) == []
    intent = await model.PlacementIntent.get(
        operation_id=f"op-journal-{order_id}-quarantined"
    )
    assert str(intent.state) == PlacementIntentState.QUARANTINED.value, (
        "the journal disposition is left untouched for operator review"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None, (
        "the slot is released so the deal is not blocked by a dead order"
    )


@pytest.mark.asyncio
async def test_booking_from_prepared_advances_the_journal_and_books_once(
    env,
) -> None:
    """A PREPARED row with fill evidence submits the journal forward and books."""
    order_id = "exchange-booking-prepared"
    intent = await _stage_journal_buy_row(
        env, order_id=order_id, state=PlacementIntentState.PREPARED.value
    )
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    rows = await _booked_rows(order_id)
    assert len(rows) == 1, "the proven fill must be booked exactly once"
    assert rows[0].safetyorder is True
    assert float(rows[0].so_percentage) == pytest.approx(EXPECTED_SO_PERCENTAGE)
    fresh = await model.PlacementIntent.get(operation_id=intent.operation_id)
    assert str(fresh.state) == PlacementIntentState.COMPLETED.value
    assert fresh.submitted_at is not None, (
        "the PREPARED -> SUBMITTING transition must stamp submitted_at"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_booking_from_indeterminate_reconciles_before_booking(env) -> None:
    """An INDETERMINATE row routes through reconciliation before booking."""
    order_id = "exchange-booking-indeterminate"
    intent = await _stage_journal_buy_row(
        env, order_id=order_id, state=PlacementIntentState.INDETERMINATE.value
    )
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    assert len(await _booked_rows(order_id)) == 1
    fresh = await model.PlacementIntent.get(operation_id=intent.operation_id)
    assert str(fresh.state) == PlacementIntentState.COMPLETED.value
    assert int(fresh.reconciliation_attempts or 0) == 1


@pytest.mark.asyncio
async def test_booking_from_filled_proceeds_without_retransitioning(env) -> None:
    """A FILLED row (crash before persistence) proceeds to booking."""
    order_id = "exchange-booking-filled"
    intent = await _stage_journal_buy_row(
        env, order_id=order_id, state=PlacementIntentState.FILLED.value
    )
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    assert len(await _booked_rows(order_id)) == 1
    fresh = await model.PlacementIntent.get(operation_id=intent.operation_id)
    assert str(fresh.state) == PlacementIntentState.COMPLETED.value


@pytest.mark.asyncio
async def test_booking_from_a_slot_without_a_journal_row_still_books(env) -> None:
    """A slot whose placement row is missing books the proven fill."""
    order_id = "exchange-booking-no-journal"
    await model.OpenTrades.filter(symbol=SYMBOL).update(
        manual_limit_order_id=order_id,
        manual_limit_order_price=LIMIT_PRICE_FLOAT,
        manual_limit_order_amount=1.0,
        manual_limit_order_armed_at=datetime.now(timezone.utc).isoformat(),
    )
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    rows = await _booked_rows(order_id)
    assert len(rows) == 1, (
        "a slot without a journal row must still book the proven fill"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_booking_aborts_when_the_trade_ledger_cannot_be_loaded(env) -> None:
    """Without the ledger the fill cannot be booked: the slot stays armed."""
    order_id = "exchange-booking-no-ledger"
    await _stage_armed_manual_limit(env, order_id=order_id)
    await model.Trades.filter(symbol=SYMBOL).delete()
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is False
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "an unbookable fill must keep the order armed for review"
    )
    armed = await model.PlacementIntent.get(operation_id=f"op-armed-{order_id}")
    assert str(armed.state) == PlacementIntentState.FILLED.value, (
        "the journal advanced to FILLED before the ledger check aborted"
    )


@pytest.mark.asyncio
async def test_booking_uses_the_evidence_cost_when_the_recorded_size_is_missing(
    env,
) -> None:
    """A legacy row without a recorded size falls back to the evidence cost."""
    order_id = "exchange-booking-no-size"
    await _stage_journal_buy_row(
        env,
        order_id=order_id,
        state=PlacementIntentState.ACCEPTED.value,
        request_json=json.dumps({"symbol": SYMBOL, "side": "buy"}, sort_keys=True),
        requested_quote=0.0,
    )
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    rows = await _booked_rows(order_id)
    assert len(rows) == 1
    # The evidence cost (filled 1.0 x average 95.0 = 95.0) is the booked size.
    assert float(rows[0].ordersize) == pytest.approx(MARK_PRICE)


@pytest.mark.asyncio
async def test_booking_tolerates_evidence_without_a_usable_timestamp_or_precision(
    env,
) -> None:
    """Booking never depends on the evidence's timestamp/precision shape."""
    order_id = "exchange-booking-bad-evidence"
    await _stage_armed_manual_limit(env, order_id=order_id)
    evidence = {
        **_filled_evidence(order_id),
        "timestamp": "not-a-timestamp",
        "precision": "not-a-number",
    }
    env.client.order_statuses[order_id] = evidence
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    rows = await _booked_rows(order_id)
    assert len(rows) == 1
    assert int(rows[0].timestamp) > 0
    assert int(rows[0].precision) == 8


@pytest.mark.asyncio
async def test_booking_aborts_when_the_placement_journal_cannot_be_read(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable journal keeps the order armed for the next tick."""
    order_id = "exchange-booking-journal-down"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.order_statuses[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    original_filter = model.PlacementIntent.filter

    def journal_unavailable(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("placement journal unavailable")

    model.PlacementIntent.filter = journal_unavailable  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]
    try:
        consumed = await env.lifecycle.reconcile_manual_limit_order(
            {"symbol": SYMBOL}, config
        )
    finally:
        model.PlacementIntent.filter = original_filter  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]

    assert consumed is False
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "a journal read failure must fail closed and keep the order armed"
    )
    assert await _booked_rows(order_id) == []


# ---------------------------------------------------------------------------
# Retire / quarantine transitions over inactive and terminal-unproven
# evidence.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inactive_evidence_over_a_missing_journal_row_clears_the_slot(
    env,
) -> None:
    """An inactive order without a journal row just clears the slot."""
    order_id = "exchange-retire-no-journal"
    await model.OpenTrades.filter(symbol=SYMBOL).update(
        manual_limit_order_id=order_id,
        manual_limit_order_price=LIMIT_PRICE_FLOAT,
        manual_limit_order_amount=1.0,
        manual_limit_order_armed_at=datetime.now(timezone.utc).isoformat(),
    )
    env.client.order_statuses[order_id] = _canceled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_inactive_evidence_over_a_terminal_journal_row_leaves_it_untouched(
    env,
) -> None:
    """A terminal disposition is never re-transitioned by a re-tick."""
    order_id = "exchange-retire-terminal"
    intent = await _stage_journal_buy_row(
        env, order_id=order_id, state=PlacementIntentState.REJECTED.value
    )
    env.client.order_statuses[order_id] = _canceled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    fresh = await model.PlacementIntent.get(operation_id=intent.operation_id)
    assert str(fresh.state) == PlacementIntentState.REJECTED.value
    assert fresh.reason_code is None, (
        "a terminal disposition is never re-transitioned by a re-tick"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_inactive_evidence_over_a_reconciling_row_completes_the_rejection(
    env,
) -> None:
    """A reconciling row retires to REJECTED without another reconciliation."""
    order_id = "exchange-retire-reconciling"
    intent = await _stage_journal_buy_row(
        env, order_id=order_id, state=PlacementIntentState.RECONCILING.value
    )
    env.client.order_statuses[order_id] = _canceled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    fresh = await model.PlacementIntent.get(operation_id=intent.operation_id)
    assert str(fresh.state) == PlacementIntentState.REJECTED.value
    assert fresh.reason_code == "manual_limit_canceled"
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_inactive_evidence_over_a_filled_row_quarantines_for_review(
    env,
) -> None:
    """A filled order can never be rejected; it quarantines for review."""
    order_id = "exchange-retire-filled"
    intent = await _stage_journal_buy_row(
        env, order_id=order_id, state=PlacementIntentState.FILLED.value
    )
    env.client.order_statuses[order_id] = _canceled_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    fresh = await model.PlacementIntent.get(operation_id=intent.operation_id)
    assert str(fresh.state) == PlacementIntentState.QUARANTINED.value
    assert fresh.reason_code == "buy_fill_evidence_missing"
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_terminal_unproven_evidence_over_a_missing_journal_row_clears_the_slot(
    env,
) -> None:
    """Terminal unproven evidence without a journal row clears the slot."""
    order_id = "exchange-quarantine-no-journal"
    await model.OpenTrades.filter(symbol=SYMBOL).update(
        manual_limit_order_id=order_id,
        manual_limit_order_price=LIMIT_PRICE_FLOAT,
        manual_limit_order_amount=1.0,
        manual_limit_order_armed_at=datetime.now(timezone.utc).isoformat(),
    )
    env.client.order_statuses[order_id] = _terminal_unproven_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_terminal_unproven_evidence_over_an_already_quarantined_row_is_idempotent(
    env,
) -> None:
    """Re-quarantining an already quarantined row is a no-op."""
    order_id = "exchange-quarantine-already"
    intent = await _stage_journal_buy_row(
        env,
        order_id=order_id,
        state=PlacementIntentState.QUARANTINED.value,
        reason_code="buy_fill_evidence_missing",
    )
    env.client.order_statuses[order_id] = _terminal_unproven_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    fresh = await model.PlacementIntent.get(operation_id=intent.operation_id)
    assert str(fresh.state) == PlacementIntentState.QUARANTINED.value
    assert fresh.reason_code == "buy_fill_evidence_missing"
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_terminal_unproven_evidence_over_a_completed_row_is_left_untouched(
    env,
) -> None:
    """A completed disposition is never mutated by the quarantine path."""
    order_id = "exchange-quarantine-completed"
    intent = await _stage_journal_buy_row(
        env, order_id=order_id, state=PlacementIntentState.COMPLETED.value
    )
    env.client.order_statuses[order_id] = _terminal_unproven_evidence(order_id)
    config = env.config_service.snapshot()

    consumed = await env.lifecycle.reconcile_manual_limit_order(
        {"symbol": SYMBOL}, config
    )

    assert consumed is True
    fresh = await model.PlacementIntent.get(operation_id=intent.operation_id)
    assert str(fresh.state) == PlacementIntentState.COMPLETED.value
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


# ---------------------------------------------------------------------------
# Manual-limit cancel edges.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_without_a_request_operation_id_still_cancels_and_confirms(
    env,
) -> None:
    """A cancel without a request id runs the confirmed path and records none."""
    order_id = "exchange-cancel-no-opid"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id)
    config = env.config_service.snapshot()

    result = await env.lifecycle.cancel_manual_limit_order(SYMBOL, config)

    assert result.status is OrderMutationStatus.APPLIED
    assert result.applied is True
    assert env.client.cancellations == [(order_id, SYMBOL)]
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None
    cancel_rows = await _journal_cancel_rows(order_id)
    assert len(cancel_rows) == 1
    assert is_terminal_placement_state(str(cancel_rows[0].state))


@pytest.mark.asyncio
async def test_cancel_with_an_unreadable_post_cancel_read_stays_fail_closed(
    env,
) -> None:
    """A cancel whose post-cancel evidence read fails is indeterminate."""
    order_id = "exchange-cancel-unreadable"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # No staged fetch status and no cancel effect: the verification read of
    # the order after the cancel request comes back empty.
    config = env.config_service.snapshot()

    result = await env.lifecycle.cancel_manual_limit_order(
        SYMBOL, config, operation_id="op-cancel-unreadable"
    )

    assert result.status is OrderMutationStatus.INDETERMINATE
    assert result.reason_code == "cancel_not_confirmed"
    assert result.applied is False
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "an unconfirmable cancel must keep the armed slot (fail-closed)"
    )
    cancel_rows = await _journal_cancel_rows(order_id)
    assert cancel_rows
    assert all(str(row.state) in FAIL_CLOSED_CANCEL_STATES for row in cancel_rows), (
        f"journal states: {[str(row.state) for row in cancel_rows]!r}"
    )


@pytest.mark.asyncio
async def test_cancel_of_an_order_that_filled_before_the_cancel_is_rejected(
    env,
) -> None:
    """A fill-before-cancel rejects the cancel and leaves the fill to reconcile."""
    order_id = "exchange-cancel-filled-first"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.cancel_effects[order_id] = _filled_evidence(order_id)
    config = env.config_service.snapshot()

    result = await env.lifecycle.cancel_manual_limit_order(
        SYMBOL, config, operation_id="op-cancel-filled"
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "order_filled_before_cancel"
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "the fill belongs to the deal and the per-ticker reconcile owns it; "
        "the cancel must not clear the slot"
    )
    cancel_rows = await _journal_cancel_rows(order_id)
    assert len(cancel_rows) == 1
    assert str(cancel_rows[0].state) == PlacementIntentState.REJECTED.value
    assert cancel_rows[0].reason_code == "order_filled_before_cancel"


@pytest.mark.asyncio
async def test_a_concurrent_replay_record_does_not_duplicate_the_cancel_operation(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An IntegrityError on the replay record keeps the confirmed cancel."""
    order_id = "exchange-cancel-concurrent-record"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id)
    config = env.config_service.snapshot()
    request_operation_id = "op-cancel-concurrent"

    original_create = model.PlacementIntent.create

    async def concurrent_record_conflict(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("operation_id") == request_operation_id:
            # A concurrent request already recorded this operation id.
            raise IntegrityError("the replay record was already created")
        return await original_create(*args, **kwargs)

    monkeypatch.setattr(model.PlacementIntent, "create", concurrent_record_conflict)

    result = await env.lifecycle.cancel_manual_limit_order(
        SYMBOL, config, operation_id=request_operation_id
    )

    assert result.status is OrderMutationStatus.APPLIED, (
        "the first writer's durable record stands: the confirmed cancel must "
        f"not fail, got {result!r}"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None
    cancel_rows = await _journal_cancel_rows(order_id)
    assert cancel_rows
    assert all(is_terminal_placement_state(str(row.state)) for row in cancel_rows)


@pytest.mark.asyncio
async def test_engine_cancel_with_nothing_armed_allows_the_sell(env) -> None:
    """An engine sell on a deal with no armed manual limit proceeds."""
    config = env.config_service.snapshot()

    may_proceed = await env.lifecycle.cancel_manual_limit_for_engine_sell(
        SYMBOL, config, engine_sell_reason="take_profit"
    )

    assert may_proceed is True
    assert env.client.cancellations == []
    assert env.client.fetch_calls == []


@pytest.mark.asyncio
async def test_a_failed_announcement_never_undoes_a_confirmed_engine_cancel(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The confirmed engine cancel survives a broken monitoring channel."""
    order_id = "exchange-cancel-announce-down"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id)
    config = env.config_service.snapshot()
    announcements: list[str] = []

    async def failing_notify(
        event_type: str, _payload: dict[str, Any], _config: dict[str, Any]
    ) -> None:
        announcements.append(event_type)
        raise RuntimeError("monitoring channel down")

    monkeypatch.setattr(env.lifecycle.monitoring, "notify_trade", failing_notify)

    may_proceed = await env.lifecycle.cancel_manual_limit_for_engine_sell(
        SYMBOL, config, engine_sell_reason="stop_loss"
    )

    assert may_proceed is True, (
        "a failed announcement must never undo the confirmed exchange cancel"
    )
    assert announcements == ["manual_limit_engine_cancel_before_sell"]
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None
    cancel_rows = await _journal_cancel_rows(order_id)
    assert len(cancel_rows) == 1
    assert str(cancel_rows[0].state) == PlacementIntentState.COMPLETED.value


@pytest.mark.asyncio
async def test_a_completed_journal_replay_makes_the_cancel_idempotent(env) -> None:
    """A confirmed cancel already journaled is not re-run against the venue."""
    order_id = "exchange-cancel-journaled"
    await _stage_armed_manual_limit(env, order_id=order_id, amount=1.0)
    config = env.config_service.snapshot()
    derived = build_derived_operation_id(
        PlacementAction.CANCEL, "binance", SYMBOL, order_id
    )
    await model.PlacementIntent.create(
        operation_id=derived,
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.COMPLETED.value,
        exchange_order_id=order_id,
        deal_id=env.deal_id,
        requested_quote=0.0,
        requested_amount=1.0,
        maximum_price=None,
        reserved_quote=0.0,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "side": "buy",
                "ordertype": "limit",
                "deal_id": env.deal_id,
                "_execution_scope": _scope(config),
            },
            sort_keys=True,
        ),
        completed_at=datetime.now(timezone.utc),
    )

    result = await env.lifecycle.cancel_manual_limit_order(
        SYMBOL, config, operation_id="op-cancel-idempotent"
    )

    assert result.status is OrderMutationStatus.APPLIED
    assert env.client.cancellations == [], (
        "the prior confirmed cancel must not be re-run against the venue"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None, (
        "the idempotent replay must still clear the armed slot"
    )
    armed = await model.PlacementIntent.get(operation_id=f"op-armed-{order_id}")
    assert is_terminal_placement_state(str(armed.state)), (
        "the idempotent replay must retire the armed buy placement"
    )
    recorded = await model.PlacementIntent.get(operation_id="op-cancel-idempotent")
    assert recorded is not None
    assert str(recorded.state) == PlacementIntentState.COMPLETED.value


@pytest.mark.asyncio
async def test_a_cancel_already_in_progress_reports_pending_and_keeps_the_order(
    env,
) -> None:
    """An unresolved cancel in flight keeps the armed order (cancel_pending)."""
    order_id = "exchange-cancel-in-progress"
    await _stage_armed_manual_limit(env, order_id=order_id, amount=1.0)
    config = env.config_service.snapshot()
    derived = build_derived_operation_id(
        PlacementAction.CANCEL, "binance", SYMBOL, order_id
    )
    await model.PlacementIntent.create(
        operation_id=derived,
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.SUBMITTING.value,
        exchange_order_id=order_id,
        deal_id=env.deal_id,
        requested_quote=0.0,
        requested_amount=1.0,
        maximum_price=None,
        reserved_quote=0.0,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "side": "buy",
                "ordertype": "limit",
                "deal_id": env.deal_id,
                "_execution_scope": _scope(config),
            },
            sort_keys=True,
        ),
    )

    result = await env.lifecycle.cancel_manual_limit_order(
        SYMBOL, config, operation_id="op-cancel-pending"
    )

    assert result.status is OrderMutationStatus.INDETERMINATE
    assert result.reason_code == "cancel_pending"
    assert env.client.cancellations == [], (
        "a cancel already in progress must not produce a second cancel"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "a pending cancel must keep the armed order (fail-closed)"
    )


# ---------------------------------------------------------------------------
# Close-block edges.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_quarantined_manual_limit_blocks_the_close_with_its_condition(
    env,
) -> None:
    """The journal quarantine surfaces its own typed close-block condition."""
    order_id = "exchange-close-quarantined"
    await model.PlacementIntent.create(
        operation_id=f"op-quarantine-{order_id}",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.QUARANTINED.value,
        deal_id=env.deal_id,
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_stop_signal_result(
        SYMBOL, config, operation_id="op-stop-quarantined"
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "manual_limit_unresolved"
    assert "quarantined" in result.user_message.lower(), (
        "the close block must name the quarantine condition; got "
        f"{result.user_message!r}"
    )
    assert env.client.cancellations == []
    row = await model.OpenTrades.filter(symbol=SYMBOL).first()
    assert row is not None, "a refused stop must not close the deal"
    assert await model.ClosedTrades.filter(symbol=SYMBOL).count() == 0


@pytest.mark.asyncio
async def test_the_legacy_stop_entry_refuses_while_a_manual_limit_is_armed(
    env,
) -> None:
    """The legacy stop entry refuses without an operator-exit block dict."""
    order_id = "exchange-stop-legacy"
    await _stage_armed_manual_limit(env, order_id=order_id)
    config = env.config_service.snapshot()

    stopped = await env.lifecycle.receive_stop_signal(SYMBOL, config)

    assert stopped is False
    row = await model.OpenTrades.filter(symbol=SYMBOL).first()
    assert row is not None, "a refused stop must not close the deal"
    assert row.manual_limit_order_id == order_id
    assert env.client.cancellations == []


@pytest.mark.asyncio
async def test_lifecycle_sell_aborts_when_the_manual_limit_cancel_fails(
    env,
) -> None:
    """The lifecycle sell path aborts on an unconfirmable manual-limit cancel."""
    order_id = "exchange-sell-abort"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # No cancel effect: the order stays open, so the cancel-first step can
    # never confirm and the sell must abort.
    config = env.config_service.snapshot()
    sell_order = {
        "symbol": SYMBOL,
        "direction": "long",
        "side": "sell",
        "type_sell": "order_sell",
        "sell_reason": "manual_sell",
        "actual_pnl": EXPECTED_SO_PERCENTAGE,
        "total_cost": 100.0,
        "current_price": 115.0,
    }

    executed = await env.lifecycle.receive_sell_order(sell_order, config)

    assert executed is False
    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "the confirmed-cancel path must have been attempted"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id, (
        "an aborted lifecycle sell must leave the armed manual limit untouched"
    )


# ---------------------------------------------------------------------------
# Arming edges.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_arming_without_a_request_operation_id_assigns_a_fresh_identity(
    env,
) -> None:
    """A request without an operation id gets a durable generated identity."""
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status.value in ARMING_SUCCESS_STATUSES
    assert len(env.client.submissions) == 1
    journal_rows = await model.PlacementIntent.filter(
        symbol=SYMBOL, exchange_order_id=ARMED_ORDER_ID
    ).all()
    assert len(journal_rows) == 1
    assert journal_rows[0].operation_id.startswith("manual_limit_buy-")
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == ARMED_ORDER_ID


@pytest.mark.asyncio
async def test_arming_is_refused_when_the_open_deal_disappears_before_the_lock(
    env,
) -> None:
    """A vanished open deal is refused under the lock before any submission."""
    await model.OpenTrades.filter(symbol=SYMBOL).delete()
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "trade_not_found"
    assert env.client.submissions == []


@pytest.mark.asyncio
async def test_arming_is_refused_by_the_capital_budget_when_funds_are_short(
    env,
) -> None:
    """The capital budget refuses arming before any exchange effect."""
    await env.config_service.set("capital_max_fund", {"value": 1.0, "type": "float"})
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert "capital" in result.reason_code, (
        f"the refusal must name the capital budget; got {result.reason_code!r}"
    )
    assert env.client.submissions == []
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_arming_reports_the_durable_outcome_of_a_conflicting_pending_placement(
    env,
) -> None:
    """A conflicting pending placement is reported instead of a second order."""
    config = env.config_service.snapshot()
    await model.PlacementIntent.create(
        operation_id="op-conflicting-pending",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.PREPARED.value,
        deal_id=env.deal_id,
    )

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.applied is False, (
        "a conflicting pending placement must not read as an applied order"
    )
    assert result.operation_id == "op-conflicting-pending", (
        "the request must be rewritten to the conflicting durable operation"
    )
    assert env.client.submissions == [], (
        "the single-slot rule must refuse before any exchange order"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None
    conflicting = await model.PlacementIntent.get(operation_id="op-conflicting-pending")
    assert str(conflicting.state) == PlacementIntentState.PREPARED.value, (
        "the conflicting placement is reported, never mutated by the retry"
    )


@pytest.mark.asyncio
async def test_arming_is_blocked_by_a_quarantined_manual_limit_placement(
    env,
) -> None:
    """Re-review P0: the arming-failure quarantine keeps the journal guard.

    A quarantined manual-limit buy (a live venue order nothing monitors)
    must keep refusing fresh arms until repair/dismiss resolves it — the
    pre-quarantine ACCEPTED row blocked via the pending-placement query,
    and the quarantine transition must not silently drop that guard.
    """
    await model.PlacementIntent.create(
        operation_id="op-quarantined-arm-block",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.QUARANTINED.value,
        deal_id=env.deal_id,
        reason_code="manual_limit_arming_unconfirmed",
        # The t2 marking contract: the guard scopes on the manual-limit
        # marking, so the staged row carries it (round-4 P1).
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "ordersize": ORDERSIZE,
                "manual_order_type": "limit",
                "limit_price": LIMIT_PRICE_FLOAT,
            },
            sort_keys=True,
        ),
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.applied is False, (
        "a quarantined manual-limit placement must not read as an applied order"
    )
    assert result.status is OrderMutationStatus.QUARANTINED
    assert result.reason_code == "manual_limit_arming_unconfirmed"
    assert result.operation_id == "op-quarantined-arm-block", (
        "the request must be rewritten to the blocking durable operation"
    )
    assert env.client.submissions == [], (
        "the fresh arm must never reach the exchange while the quarantined "
        "placement is unresolved"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None
    blocking = await model.PlacementIntent.get(operation_id="op-quarantined-arm-block")
    assert str(blocking.state) == PlacementIntentState.QUARANTINED.value, (
        "the quarantined placement is reported, never mutated by the retry"
    )


@pytest.mark.asyncio
async def test_arming_with_an_ack_without_identity_fails_closed_as_indeterminate(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An acknowledgement without an order identity fails closed."""

    async def acknowledgement_without_identity(
        _order: dict[str, Any], _config: dict[str, Any]
    ) -> dict[str, Any]:
        # A misbehaving adapter: a non-empty acknowledgement without the
        # exchange order identity. The lifecycle must not trust it.
        return {"id": "", "status": "open", "symbol": SYMBOL}

    monkeypatch.setattr(
        env.lifecycle.exchange,
        "place_spot_limit_buy",
        acknowledgement_without_identity,
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status is OrderMutationStatus.INDETERMINATE
    assert result.reason_code == "ack_missing_identity"
    journal_rows = await model.PlacementIntent.filter(
        symbol=SYMBOL, action=PlacementAction.BUY.value
    ).all()
    assert len(journal_rows) == 1
    assert str(journal_rows[0].state) == PlacementIntentState.INDETERMINATE.value
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None, (
        "an unidentifiable acknowledgement must never arm the slot"
    )


@pytest.mark.asyncio
async def test_arming_derives_the_amount_when_the_ack_carries_none(env) -> None:
    """An acknowledgement without an amount derives it from size and price."""
    env.client.ack_amount = 0.0
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status.value in ARMING_SUCCESS_STATUSES
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == ARMED_ORDER_ID
    assert float(slot.manual_limit_order_amount or 0.0) == pytest.approx(
        ORDERSIZE / LIMIT_PRICE_FLOAT
    )


@pytest.mark.asyncio
async def test_arming_is_refused_when_lifecycle_ownership_is_invalid(env) -> None:
    """An unknown lifecycle mode refuses the manual limit before any effect."""
    await model.OpenTrades.filter(symbol=SYMBOL).update(lifecycle_mode="mystery-mode")
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "unknown_lifecycle_mode"
    assert env.client.submissions == []
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None


@pytest.mark.asyncio
async def test_cancel_is_refused_when_lifecycle_ownership_is_invalid(env) -> None:
    """An unknown lifecycle mode refuses the manual-limit cancel too."""
    order_id = "exchange-cancel-legacy"
    await _stage_armed_manual_limit(env, order_id=order_id)
    await model.OpenTrades.filter(symbol=SYMBOL).update(lifecycle_mode="mystery-mode")
    config = env.config_service.snapshot()

    result = await env.lifecycle.cancel_manual_limit_order(
        SYMBOL, config, operation_id="op-cancel-legacy"
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "unknown_lifecycle_mode"
    assert env.client.cancellations == []
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == order_id


@pytest.mark.asyncio
async def test_a_retry_with_a_different_order_size_under_one_id_is_a_mismatch(
    env,
) -> None:
    """One operation id never places a second order for another size."""
    config = env.config_service.snapshot()
    first = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL,
        ORDERSIZE,
        config,
        price_raw=str(LIMIT_PRICE_FLOAT),
        operation_id="op-limit-retry-mismatch",
    )
    assert first.status.value in ARMING_SUCCESS_STATUSES

    retry = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL,
        ORDERSIZE + 5.0,
        config,
        price_raw=str(LIMIT_PRICE_FLOAT),
        operation_id="op-limit-retry-mismatch",
    )

    assert retry.status is OrderMutationStatus.REJECTED
    assert retry.reason_code == "operation_payload_mismatch"
    assert len(env.client.submissions) == 1, (
        "a mismatched retry must never place a second order"
    )


@pytest.mark.asyncio
async def test_a_retry_over_a_record_without_a_limit_price_deduplicates(
    env,
) -> None:
    """A recorded request without the price marker replays its durable outcome."""
    await model.PlacementIntent.create(
        operation_id="op-limit-noprice",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.COMPLETED.value,
        deal_id=env.deal_id,
        request_json=json.dumps(
            {"symbol": SYMBOL, "ordersize": ORDERSIZE},
            sort_keys=True,
        ),
        completed_at=datetime.now(timezone.utc),
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL,
        ORDERSIZE,
        config,
        price_raw=str(LIMIT_PRICE_FLOAT),
        operation_id="op-limit-noprice",
    )

    assert result.status is OrderMutationStatus.DEDUPLICATED
    assert len(env.client.submissions) == 0


@pytest.mark.asyncio
async def test_a_retry_over_a_record_with_an_unparseable_price_is_not_a_dedup(
    env,
) -> None:
    """An unparseable recorded price is a mismatch, never a silent dedup."""
    await model.PlacementIntent.create(
        operation_id="op-limit-badprice",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.COMPLETED.value,
        deal_id=env.deal_id,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "ordersize": ORDERSIZE,
                "limit_price": "not-a-number",
            },
            sort_keys=True,
        ),
        completed_at=datetime.now(timezone.utc),
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL,
        ORDERSIZE,
        config,
        price_raw=str(LIMIT_PRICE_FLOAT),
        operation_id="op-limit-badprice",
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "operation_payload_mismatch_resolved"
    assert len(env.client.submissions) == 0


# ---------------------------------------------------------------------------
# Cross-type operation-id replay edges (review fix): one operation id never
# crosses order types — a market request over a recorded manual LIMIT
# placement (and the mirrored limit request over a recorded manual MARKET
# placement) is a typed mismatch, never a silent dedup against the other
# order's durable result. Same-type replays keep their contract.
#
# Review-fix refinement (re-review P1): the mismatch code splits by the
# recorded placement's resolution. A definitively resolved record
# (COMPLETED/REJECTED) reports 'operation_payload_mismatch_resolved' so the
# client may release the id and place a fresh order; an unresolved record
# (ACCEPTED/QUARANTINED/...) keeps 'operation_payload_mismatch' so the
# client retains the id. QUARANTINED is terminal but NOT resolved — the
# split must never key off TERMINAL_PLACEMENT_STATES.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_market_retry_over_a_recorded_manual_limit_is_a_mismatch(
    env,
) -> None:
    """A market request never silently replays a recorded manual limit placement."""
    await model.PlacementIntent.create(
        operation_id="op-market-over-limit",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.COMPLETED.value,
        deal_id=env.deal_id,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "ordersize": ORDERSIZE,
                "manual_order_type": "limit",
                "limit_price": LIMIT_PRICE_FLOAT,
            },
            sort_keys=True,
        ),
        completed_at=datetime.now(timezone.utc),
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, ORDERSIZE, config, operation_id="op-market-over-limit"
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "operation_payload_mismatch_resolved"
    assert env.client.submissions == [], "a cross-type retry must never place an order"


@pytest.mark.asyncio
async def test_a_market_replay_over_a_recorded_manual_market_deduplicates(
    env,
) -> None:
    """The order-type guard keeps the same-type market replay contract."""
    await model.PlacementIntent.create(
        operation_id="op-market-over-market",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="market",
        state=PlacementIntentState.COMPLETED.value,
        deal_id=env.deal_id,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "ordersize": ORDERSIZE,
                "manual_order_type": "market",
            },
            sort_keys=True,
        ),
        completed_at=datetime.now(timezone.utc),
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, ORDERSIZE, config, operation_id="op-market-over-market"
    )

    assert result.status is OrderMutationStatus.DEDUPLICATED
    assert result.applied is True
    assert env.client.submissions == []


@pytest.mark.asyncio
async def test_a_limit_retry_over_a_recorded_manual_market_is_a_mismatch(
    env,
) -> None:
    """A limit request never silently replays a recorded manual market placement."""
    await model.PlacementIntent.create(
        operation_id="op-limit-over-market",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="market",
        state=PlacementIntentState.COMPLETED.value,
        deal_id=env.deal_id,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "ordersize": ORDERSIZE,
                "manual_order_type": "market",
            },
            sort_keys=True,
        ),
        completed_at=datetime.now(timezone.utc),
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL,
        ORDERSIZE,
        config,
        price_raw=str(LIMIT_PRICE_FLOAT),
        operation_id="op-limit-over-market",
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "operation_payload_mismatch_resolved"
    assert env.client.submissions == [], "a cross-type retry must never place an order"


@pytest.mark.asyncio
async def test_a_market_retry_over_a_quarantined_manual_limit_retains_the_mismatch_code(
    env,
) -> None:
    """An unresolved recorded placement keeps the retention mismatch code.

    The re-review P0 scenario: a limit arm whose response was lost and whose
    row later quarantined for missing fill evidence. QUARANTINED is a
    terminal state but the placement is NOT resolved — the exchange order's
    fate is unknown — so the mismatch must keep 'operation_payload_mismatch'
    (the client retains the id) and never the resolved variant that would
    let a fresh order race the unresolved original.
    """
    await model.PlacementIntent.create(
        operation_id="op-market-over-quarantined",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.QUARANTINED.value,
        deal_id=env.deal_id,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "ordersize": ORDERSIZE,
                "manual_order_type": "limit",
                "limit_price": LIMIT_PRICE_FLOAT,
            },
            sort_keys=True,
        ),
        reason_code="buy_fill_evidence_missing",
        completed_at=datetime.now(timezone.utc),
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL,
        ORDERSIZE + 5.0,
        config,
        operation_id="op-market-over-quarantined",
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "operation_payload_mismatch"
    assert env.client.submissions == [], (
        "a retry over an unresolved placement must never place an order"
    )


async def _failing_slot_write(*_args: Any, **_kwargs: Any) -> int:
    """Simulate the armed-slot ORM write failing for the manual-limit arm."""
    raise OperationalError("simulated armed-slot write failure")


@pytest.mark.asyncio
async def test_arming_reports_unconfirmed_when_the_slot_write_fails(
    env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed armed-slot write must never read as a confirmed arm.

    The order is already on the exchange and the journal row tracks it, but
    without the slot nothing monitors it per-tick and the cancel endpoint
    reports not-armed. The confirmed-arm result is reserved for a verified
    durable slot write; the failure fails closed with the unconfirmed code
    (the client's conservative awaiting treatment, never the armed success)
    and quarantines the placement so the existing repair/notice recovery
    machinery owns the live-but-unmonitored order (re-review P1).
    """

    monkeypatch.setattr(
        trades_module, "run_sqlite_write_with_retry", _failing_slot_write
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status is OrderMutationStatus.INDETERMINATE
    assert result.reason_code != "manual_limit_arming_pending"
    assert result.reason_code == "manual_limit_arming_unconfirmed"
    assert result.exchange_order_id == ARMED_ORDER_ID
    assert len(env.client.submissions) == 1, (
        "the order was placed on the exchange before the slot write failed"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None, (
        "a failed slot write must leave the armed slot unset"
    )
    intent = await model.PlacementIntent.get_or_none(
        operation_id=str(result.operation_id or "")
    )
    assert intent is not None
    # Re-review P1: the row quarantines instead of stranding as ACCEPTED —
    # the repair endpoint accepts only quarantined intents, and the
    # quarantined row keeps the startup gate action-required until an
    # operator resolves it.
    assert intent.state == PlacementIntentState.QUARANTINED.value
    assert intent.reason_code == "manual_limit_arming_unconfirmed"
    assert intent.exchange_order_id == ARMED_ORDER_ID
    assert intent.completed_at is not None
    action_required = await env.lifecycle.placement_intents.list_action_required()
    assert str(result.operation_id) in [
        str(row.operation_id) for row in action_required
    ], "the quarantined row must keep the startup gate action-required"
    notices = await list_manual_order_notices(SYMBOL)
    assert len(notices) == 1
    assert notices[0]["kind"] == "failure"
    assert notices[0]["condition"] == (
        "The manual limit order was placed on the exchange, but its armed "
        "monitor could not be persisted."
    )


@pytest.mark.asyncio
async def test_slot_write_failure_logs_one_error_with_the_incident(
    env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One parameterized error carries the symbol, order id, and traceback.

    Re-review P3: the failure used to emit two error entries — the setter's
    cause log without a traceback plus the lifecycle handler's duplicate.
    The setter logs the incident once (symbol + exchange order id + the ORM
    exception traceback); the lifecycle handler stays silent.

    The service loggers are non-propagating; pytest's caplog handler is
    attached to them directly, so propagate must stay untouched (patching
    it would double-capture every record: once via the direct handler and
    once via root propagation).
    """

    caplog.set_level(logging.ERROR, logger="trades")
    caplog.set_level(logging.ERROR, logger="dca")
    monkeypatch.setattr(
        trades_module, "run_sqlite_write_with_retry", _failing_slot_write
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.reason_code == "manual_limit_arming_unconfirmed"
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    incident = [
        record
        for record in errors
        if ARMED_ORDER_ID in record.getMessage() and SYMBOL in record.getMessage()
    ]
    assert len(incident) == 1, (
        "exactly one error entry may carry the slot-write incident"
    )
    assert incident[0].name == "trades", "the setter owns the single incident log"
    assert incident[0].exc_info is not None, (
        "the incident error must carry the ORM exception traceback"
    )
    assert not any(
        record.name == "dca" and "could not be persisted" in record.getMessage()
        for record in errors
    ), "the lifecycle handler must not emit a second error entry"


@pytest.mark.asyncio
async def test_quarantine_failure_still_reports_the_unconfirmed_arm(
    env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing quarantine write must not bypass the typed result.

    Re-review P2: if the database stays unwritable after the armed-slot
    write failed, the quarantine transition raises before the handler
    returns — the client would get a server error and the row would stay
    outside the repair list. The handler must catch that failure, keep
    the blocking journal row (still ACCEPTED — still conflict-blocking),
    and return the typed unconfirmed INDETERMINATE result.
    """

    real_transition = env.lifecycle.placement_intents.transition

    async def _failing_quarantine_transition(*args: Any, **kwargs: Any) -> Any:
        # Only the QUARANTINED write fails; the flow's own transitions
        # (the ACCEPTED ack marking) must stay functional.
        target = str(args[1] if len(args) > 1 else kwargs.get("target") or "")
        if target == PlacementIntentState.QUARANTINED.value:
            raise OperationalError("simulated quarantine write failure")
        return await real_transition(*args, **kwargs)

    monkeypatch.setattr(
        trades_module, "run_sqlite_write_with_retry", _failing_slot_write
    )
    monkeypatch.setattr(
        env.lifecycle.placement_intents,
        "transition",
        _failing_quarantine_transition,
    )
    caplog.set_level(logging.ERROR, logger="dca")
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status is OrderMutationStatus.INDETERMINATE
    assert result.reason_code == "manual_limit_arming_unconfirmed"
    assert result.exchange_order_id == ARMED_ORDER_ID
    assert "record the placement for recovery" in str(result.user_message), (
        "the typed result must indicate the quarantine could not be persisted"
    )
    intent = await model.PlacementIntent.get_or_none(
        operation_id=str(result.operation_id or "")
    )
    assert intent is not None
    assert str(intent.state) == PlacementIntentState.ACCEPTED.value, (
        "the failed quarantine keeps the row in its blocking pre-transition state"
    )
    # Round-4 P3 (T8 fidelity gap): the quarantine-failure log must name
    # the journal placement by its operation id — not the exchange order
    # id under a placement label.
    quarantine_errors = [
        record
        for record in caplog.records
        if record.name == "dca"
        and record.levelno >= logging.ERROR
        and "Could not quarantine journal placement" in record.getMessage()
    ]
    assert len(quarantine_errors) == 1
    message = quarantine_errors[0].getMessage()
    assert str(result.operation_id) in message, (
        "the quarantine-failure log must carry the journal placement id"
    )
    assert ARMED_ORDER_ID in message and SYMBOL in message
    assert quarantine_errors[0].exc_info is not None


@pytest.mark.asyncio
async def test_missing_trade_slot_failure_logs_the_order_id(
    env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The zero-rows slot failure names the exchange order.

    Re-review P3: when the slot update affects zero rows (the open trade
    is missing) the log must carry the exchange order id alongside the
    symbol so operators can correlate it with the venue and the recovery
    record.
    """

    async def _zero_row_slot_write(*_args: Any, **_kwargs: Any) -> int:
        return 0

    monkeypatch.setattr(
        trades_module, "run_sqlite_write_with_retry", _zero_row_slot_write
    )
    caplog.set_level(logging.ERROR, logger="trades")
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.reason_code == "manual_limit_arming_unconfirmed"
    records = [
        record
        for record in caplog.records
        if record.name == "trades" and record.levelno >= logging.ERROR
    ]
    assert any(
        ARMED_ORDER_ID in record.getMessage() and SYMBOL in record.getMessage()
        for record in records
    ), "the missing-trade log must name the exchange order id and symbol"


# ---------------------------------------------------------------------------
# TP-cancel-at-arm edges.
# ---------------------------------------------------------------------------


async def _stage_tp_limit_slot(env: _ManualOrderEnv, *, tp_order_id: str) -> None:
    """Stage an armed proactive TP limit on the deal."""
    await model.OpenTrades.filter(symbol=SYMBOL).update(
        tp_limit_order_id=tp_order_id,
        tp_limit_order_price=LIMIT_PRICE_FLOAT,
        tp_limit_order_amount=2.0,
    )


async def _stage_completed_tp_cancel(
    env: _ManualOrderEnv, config: dict[str, Any], *, tp_order_id: str
) -> str:
    """Stage the derived TP-cancel row of a prior confirmed cancel."""
    derived = build_derived_operation_id(
        PlacementAction.CANCEL, "binance", SYMBOL, tp_order_id
    )
    await model.PlacementIntent.create(
        operation_id=derived,
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        side="sell",
        order_type="limit",
        state=PlacementIntentState.COMPLETED.value,
        exchange_order_id=tp_order_id,
        deal_id=env.deal_id,
        requested_quote=0.0,
        requested_amount=2.0,
        maximum_price=None,
        reserved_quote=0.0,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "side": "sell",
                "ordertype": "limit",
                "deal_id": env.deal_id,
                "_execution_scope": _scope(config),
            },
            sort_keys=True,
        ),
        completed_at=datetime.now(timezone.utc),
    )
    return derived


@pytest.mark.asyncio
async def test_arming_proceeds_when_the_tp_cancel_was_already_confirmed(
    env,
) -> None:
    """An already-confirmed journaled TP cancel is not re-run at arm time."""
    tp_order_id = "exchange-tp-already-cancelled"
    await _stage_tp_limit_slot(env, tp_order_id=tp_order_id)
    config = env.config_service.snapshot()
    derived = await _stage_completed_tp_cancel(env, config, tp_order_id=tp_order_id)

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status.value in ARMING_SUCCESS_STATUSES
    assert env.client.cancellations == [], (
        "the prior confirmed TP cancel must not be re-run against the venue"
    )
    assert len(env.client.submissions) == 1
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id == ARMED_ORDER_ID
    journaled = await model.PlacementIntent.get(operation_id=derived)
    assert str(journaled.state) == PlacementIntentState.COMPLETED.value


@pytest.mark.asyncio
async def test_arming_is_refused_while_a_tp_cancel_is_already_in_progress(
    env,
) -> None:
    """An unresolved TP cancel in flight refuses the arming."""
    tp_order_id = "exchange-tp-cancel-in-progress"
    await _stage_tp_limit_slot(env, tp_order_id=tp_order_id)
    config = env.config_service.snapshot()
    await model.PlacementIntent.create(
        operation_id="op-tp-cancel-in-progress",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        side="sell",
        order_type="limit",
        state=PlacementIntentState.SUBMITTING.value,
        exchange_order_id=tp_order_id,
        deal_id=env.deal_id,
    )

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "tp_limit_cancel_unconfirmed"
    assert env.client.submissions == [], (
        "arming must not submit while a TP cancel is unresolved"
    )
    slot = await _manual_limit_slot()
    assert slot.manual_limit_order_id is None
    row = await model.OpenTrades.get(symbol=SYMBOL)
    assert row.tp_limit_order_id == tp_order_id, (
        "an unconfirmable TP cancel must leave the TP slot intact"
    )


@pytest.mark.asyncio
async def test_arming_is_refused_when_the_tp_cancel_evidence_cannot_be_read(
    env,
) -> None:
    """An unreadable TP-cancel evidence read refuses the arming."""
    tp_order_id = "exchange-tp-unreadable"
    await _stage_tp_limit_slot(env, tp_order_id=tp_order_id)
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "tp_limit_cancel_unconfirmed"
    assert env.client.submissions == []
    derived = build_derived_operation_id(
        PlacementAction.CANCEL, "binance", SYMBOL, tp_order_id
    )
    journaled = await model.PlacementIntent.get(operation_id=derived)
    assert str(journaled.state) == PlacementIntentState.INDETERMINATE.value
    assert journaled.reason_code == "cancel_not_confirmed"
    row = await model.OpenTrades.get(symbol=SYMBOL)
    assert row.tp_limit_order_id == tp_order_id


@pytest.mark.asyncio
async def test_arming_is_refused_when_the_tp_limit_filled_before_the_cancel(
    env,
) -> None:
    """A TP limit that filled before the cancel refuses the arming."""
    tp_order_id = "exchange-tp-filled-first"
    await _stage_tp_limit_slot(env, tp_order_id=tp_order_id)
    env.client.cancel_effects[tp_order_id] = {
        **_resting_evidence(tp_order_id),
        "status": "closed",
        "filled": 2.0,
        "remaining": 0.0,
        "average": MARK_PRICE,
    }
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL, ORDERSIZE, config, price_raw=str(LIMIT_PRICE_FLOAT)
    )

    assert result.status is OrderMutationStatus.REJECTED
    assert result.reason_code == "tp_limit_cancel_unconfirmed"
    assert env.client.submissions == []
    derived = build_derived_operation_id(
        PlacementAction.CANCEL, "binance", SYMBOL, tp_order_id
    )
    journaled = await model.PlacementIntent.get(operation_id=derived)
    assert str(journaled.state) == PlacementIntentState.REJECTED.value
    assert journaled.reason_code == "order_filled_before_cancel"


@pytest.mark.asyncio
async def test_the_mismatch_split_carries_the_settlement_marker(
    env,
) -> None:
    """Scoped re-verification P2: the resolved mismatch variant is the
    durable terminal outcome of the recorded placement — its result
    carries the journal-resolution marker; the plain (unresolved) variant
    does not. The client's settlement predicate requires the marker, so
    an unresolved mismatch can never earn a permanent receipt dismissal.
    Both construction sites are pinned: the manual-limit entry and the
    market entry (a cross-type retry over the resolved record)."""
    await model.PlacementIntent.create(
        operation_id="op-marker-resolved",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.COMPLETED.value,
        deal_id=env.deal_id,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "ordersize": ORDERSIZE,
                "manual_order_type": "limit",
                "limit_price": "not-a-number",
            },
            sort_keys=True,
        ),
        completed_at=datetime.now(timezone.utc),
    )
    await model.PlacementIntent.create(
        operation_id="op-marker-unresolved",
        exchange_name="binance",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.QUARANTINED.value,
        deal_id=env.deal_id,
        request_json=json.dumps(
            {
                "symbol": SYMBOL,
                "ordersize": ORDERSIZE,
                "manual_order_type": "limit",
                "limit_price": LIMIT_PRICE_FLOAT,
            },
            sort_keys=True,
        ),
        reason_code="buy_fill_evidence_missing",
        completed_at=datetime.now(timezone.utc),
    )
    config = env.config_service.snapshot()

    # The limit entry's mismatch split: resolved record -> marked;
    # unresolved record -> unmarked (the retry's price differs from the
    # recorded one, so both are payload mismatches).
    resolved = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL,
        ORDERSIZE,
        config,
        price_raw=str(LIMIT_PRICE_FLOAT),
        operation_id="op-marker-resolved",
    )
    assert resolved.status is OrderMutationStatus.REJECTED
    assert resolved.reason_code == "operation_payload_mismatch_resolved"
    assert resolved.journal_resolved is True

    unresolved = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL,
        ORDERSIZE,
        config,
        price_raw=str(LIMIT_PRICE_FLOAT + 1),
        operation_id="op-marker-unresolved",
    )
    assert unresolved.status is OrderMutationStatus.REJECTED
    assert unresolved.reason_code == "operation_payload_mismatch"
    assert unresolved.journal_resolved is False

    # The market entry's resolved variant carries the marker too (a
    # cross-type retry over the resolved record is a mismatch, never a
    # silent dedup).
    market_resolved = await env.lifecycle.receive_buy_signal_result(
        SYMBOL,
        ORDERSIZE,
        config,
        operation_id="op-marker-resolved",
    )
    assert market_resolved.status is OrderMutationStatus.REJECTED
    assert market_resolved.reason_code == "operation_payload_mismatch_resolved"
    assert market_resolved.journal_resolved is True
    assert env.client.submissions == [], "the marker pins must never place an order"
