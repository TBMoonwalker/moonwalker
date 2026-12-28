"""Backend exposure coverage for the manual-order frontend contract (task t7b-exposure).

Frozen from the acceptance criteria of the t7b-manual-order-exposure brief plus
the t7 frontend contract it stages (frozen at ccdc62f):

1. WHEN a manual limit is armed THEN the persisted fill evidence starts at 0;
   WHEN the reconcile consumes partial-fill fetch-order evidence THEN the
   persisted ``manual_limit_order_filled`` reflects the latest cumulative
   filled evidence; WHEN the open-trades payload is built THEN it carries
   ``manual_limit_order_filled`` alongside the existing ``manual_limit_*``
   fields.
2. WHEN the engine successfully cancels an armed manual limit, or an engine
   sell aborts on a failed cancel, or a fail-closed journal
   failure/quarantine occurs on a manual order THEN the notice feed surfaces a
   ManualOrderNotice record carrying the frozen shape (id, symbol, kind,
   engineSellContext, condition, unblockLabel, exchangeOrderId, createdAt) -
   the placement-recovery listing alone does not satisfy this (successful
   engine cancels retire their journal row; aborted cancels leave
   INDETERMINATE/RECONCILING rows).
3. WHEN a manual buy receipt is assembled THEN the carrier includes
   ``executed_cost`` derived from the exchange evidence ('cost', or
   filled_quantity x average_price as evidence-only arithmetic), and the t3
   frozen receipt assertions (five figures, leak checks) stay green with the
   additive field.
4. WHEN the migration runner runs on a fresh database AND on a legacy SQLite
   database predating the new migration THEN the ``manual_limit_order_filled``
   column exists on OpenTrades and the ledger records the new migration as
   applied (fresh and legacy-upgrade paths both asserted, matching the 025
   migration pattern).

Frozen surface choices (the SPEC hat's, per the brief):

- Notice-feed transport: ONE small GET endpoint on ``controller.orders`` -
  ``list_manual_order_notices``, registered in ``route_handlers``, driven at
  the ``.fn`` boundary with the symbol path argument (the
  ``repair_placement_intent`` single-path-argument precedent). It returns
  ``{"notices": [...]}`` - journal-derived ManualOrderNotice records scoped to
  the requested symbol. The record keys mirror the frozen frontend record in
  the repository's snake_case payload convention (the receipt carrier's
  intended_spend -> requestedSpend mapping precedent): id, symbol, kind,
  engine_sell_context, condition, unblock_label, exchange_order_id,
  created_at. ``kind`` is 'engine_cancel' or 'failure' (the frontend's frozen
  vocabulary); an engine cancel fired by an engine-driven take-profit sell
  carries ``engine_sell_context`` 'TP' (the frontend stages 'TP'/'SL'/
  'autopilot' verbatim in its banner text).
- Partial-fill semantics: ``manual_limit_order_filled`` is the latest
  cumulative filled evidence (CCXT fetch-order 'filled' is cumulative); 0 at
  arm; updated on each reconcile that observes fill evidence.
- Migration version: ``2026-12-16-026-manual-order-exposure`` (pinned; the
  ledger snapshot in test_schema_migrations.py and the migration-callback
  stub list in test_database_init_regression.py carry it - the IMPL hat may
  not edit tests). The 026 migration callback is pinned as the Database
  method ``_ensure_manual_limit_order_filled_column`` (the d46b6dc precedent:
  every new migration's callback is stubbed in the init regressions).

Boundaries: arming drives the lifecycle limit entry
(``receive_manual_limit_buy_result``); partial-fill persistence and the
quarantine scenario drive the reconcile entry (``reconcile_manual_limit_order``)
and the open-trades payload (``Trades.get_open_trades``); the engine-cancel
scenarios drive the DCA engine's per-ticker path (``process_ticker_data``) at
a take-profit price (the frozen t5 pattern); the receipt scenario drives the
``receive_buy_signal_result`` boundary (the frozen t3 pattern). Exchange
interaction is stubbed at the ccxt client boundary (the established t4/t5
pattern), so the contract is asserted through durable state (OpenTrades slot,
placement journal), the open-trades payload, the typed mutation contract, and
the notice-feed response - never through implementation-specific adapter
names.

What fails today (RED): the OpenTrades model carries no
``manual_limit_order_filled`` field (arming/reconcile never persist fill
evidence), the open-trades payload carries no such key, no
``list_manual_order_notices`` handler exists in ``controller.orders`` (the
journal-derived notice feed is absent: the placement-recovery listing covers
only quarantined/restored rows), the receipt carrier carries no
``executed_cost`` figure, and migration 026 is absent from the ledger (the
fresh/legacy schema tests and the pinned ledger snapshot fail until it is
registered).
"""

from __future__ import annotations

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
from controller import orders as orders_controller
from service.autopilot import ResolvedTradingPolicy
from service.config import Config
from service.dca import Dca
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.infra.database import Database
from service.infra.schema_migrations import (
    MIGRATION_STATUS_APPLIED,
    bootstrap_sqlite_migration_ledger,
)
from service.ledger import Trades
from service.orders.admission.capital_budget import CapitalBudgetService
from service.orders.contracts.order_mutation_result import OrderMutationStatus
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentService,
    PlacementIntentState,
)
from tortoise import Tortoise

SYMBOL = "BTC/USDC"
SYMBOL_B = "ETH/USDC"
ORDERSIZE = 25.0

# The 0.01 price tick of the stubbed market: 95.0 conforms.
LIMIT_PRICE = "95.0"
LIMIT_PRICE_FLOAT = 95.0

# The seeded position buys 1.0 base for 100.0 quote at 100.0 and is marked at
# 95.0 (the frozen t3/t4/t5 seed).
MARK_PRICE = 95.0

# A price above the 110.0 take-profit bound (100.0 entry * 1.10) fires the
# engine-driven take-profit sell; the stubbed exit-price guard bid matches it.
ENGINE_SELL_PRICE = 115.0

# The resting-limit order id the stubbed exchange acks submissions with.
ARMED_ORDER_ID = "exchange-manual-limit-1"

# The default fill evidence a stubbed exchange returns: the order fields are
# inherited from the submitted intent (mirroring the real adapter, which
# merges the original order into the returned status), and these are the
# actual fill values (the frozen t3 baseline).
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

# The typed statuses a successfully armed resting order may map to (frozen t4).
ARMING_SUCCESS_STATUSES = frozenset({"applied", "indeterminate"})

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

# Migration 026's ledger version - pinned by this file, the fresh-install
# ledger snapshot (test_schema_migrations.py) and the migration-callback stub
# list (test_database_init_regression.py). The IMPL hat must register EXACTLY
# this version string, and the 026 apply callback must be the Database method
# ``_ensure_manual_limit_order_filled_column``.
MANUAL_ORDER_026_VERSION = "2026-12-16-026-manual-order-exposure"
LEDGER_025_VERSION = "2026-12-16-025-manual-order-schema"
MANUAL_LIMIT_FILLED_COLUMN = "manual_limit_order_filled"

# The frozen ManualOrderNotice record shape (the t7 frontend contract, in the
# repository's snake_case payload convention). Every record the feed surfaces
# carries AT LEAST these keys; additive keys may follow.
NOTICE_RECORD_KEYS = frozenset(
    {
        "id",
        "symbol",
        "kind",
        "engine_sell_context",
        "condition",
        "unblock_label",
        "exchange_order_id",
        "created_at",
    }
)
# The frontend's frozen kind vocabulary.
NOTICE_KINDS = frozenset({"engine_cancel", "failure"})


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
    """Return fetch evidence for a partially filled, still-open limit order.

    CCXT fetch-order 'filled' is cumulative: successive evidence states carry
    ever-larger cumulative filled quantities (0.4 then 0.6 of the 1.0 order).
    """
    return {
        **_resting_evidence(order_id),
        "filled": filled,
        "remaining": 1.0 - filled,
        "average": LIMIT_PRICE_FLOAT,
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
    """Return fetch evidence for a canceled limit order (cancel confirmation)."""
    return {
        **_resting_evidence(order_id),
        "status": "canceled",
        "filled": 0.0,
        "remaining": 0.0,
    }


class _ManualLimitClient:
    """A ccxt client double recording submissions, evidence, and cancels.

    Stubs at the transport boundary (the established t4/t5 pattern): the real
    exchange adapters run against this client, so the tests assert the
    contract through durable state and the typed mutation contract instead of
    adapter method names.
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
                "limits": {
                    "cost": {"min": 5},
                    "amount": {"min": 0.001, "max": 100},
                },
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
        self.events: list[tuple[str, str]] = []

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
        self.events.append(("submit", str(symbol)))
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
        self.events.append(("cancel", str(order_id)))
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
    fill: dict[str, Any]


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
    db_path = tmp_path / "manual-orders-exposure.sqlite"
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
    # Neutralize it with the established t5 pattern so completed engine sells
    # stay deterministic and offline.
    monkeypatch.setattr(
        order_persistence_module,
        "archive_replay_candles_for_deal",
        AsyncMock(return_value=0),
    )

    client = _ManualLimitClient()
    lifecycle = _lifecycle_with_client(client, monkeypatch)

    deal_id = str(uuid4())
    scenario = _ManualOrderEnv(
        lifecycle=lifecycle,
        config_service=config_service,
        client=client,
        deal_id=deal_id,
        fill=dict(DEFAULT_FILL),
    )

    # The market-buy stub records submissions and answers with the scenario's
    # fill evidence (the frozen t3 pattern); the limit/cancel scenarios run
    # the real adapters against the client double.
    async def create_spot_market_buy(
        order: dict[str, Any], _config: dict[str, Any]
    ) -> dict[str, Any]:
        client.submissions.append(dict(order))
        return {**order, **scenario.fill}

    monkeypatch.setattr(
        lifecycle.exchange, "create_spot_market_buy", create_spot_market_buy
    )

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

    try:
        yield scenario
    finally:
        CapitalBudgetService._leases.clear()
        Config._instance = None
        await Tortoise.close_connections()


# ---------------------------------------------------------------------------
# Staging + observation helpers.
# ---------------------------------------------------------------------------


async def _stage_armed_manual_limit(
    env: _ManualOrderEnv,
    *,
    order_id: str,
    price: float = LIMIT_PRICE_FLOAT,
    amount: float = 1.0,
    armed_at: str | None = None,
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


async def _stage_foreign_engine_cancel_row(
    symbol: str,
    order_id: str,
) -> None:
    """Stage another symbol's terminal engine-cancel journal row.

    The symbol-scoping probe of the per-symbol notice feed: it mirrors the
    production CANCEL journal write shape (the request payload carries the
    manual-limit cancel metadata under ``metadata_json``), so a feed that
    forgets the symbol filter leaks it into every symbol's notices.
    """
    metadata = json.dumps(
        {"manual_limit_cancel": True, "canceled_by": "engine"},
        sort_keys=True,
    )
    await model.PlacementIntent.create(
        operation_id=f"op-foreign-cancel-{order_id}",
        symbol=symbol,
        action=PlacementAction.CANCEL.value,
        side="buy",
        order_type="limit",
        state=PlacementIntentState.COMPLETED.value,
        exchange_order_id=order_id,
        exchange_name="binance",
        request_json=json.dumps(
            {
                "symbol": symbol,
                "side": "buy",
                "ordertype": "limit",
                "metadata_json": metadata,
            },
            sort_keys=True,
        ),
    )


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


def _capture_announcements(
    env: _ManualOrderEnv, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, dict[str, Any]]]:
    """Capture the monitoring announcement channel (notify_trade)."""
    announcements: list[tuple[str, dict[str, Any]]] = []

    async def fake_notify(
        event_type: str, payload: dict[str, Any], _config: dict[str, Any]
    ) -> None:
        announcements.append((event_type, payload))

    monkeypatch.setattr(env.lifecycle.monitoring, "notify_trade", fake_notify)
    return announcements


def _stub_sell_submission(
    env: _ManualOrderEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Record every sell submission on the ordered effect log (t5 pattern)."""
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
    env: _ManualOrderEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    exit_bid_price: float = MARK_PRICE,
) -> Dca:
    """Build the DCA engine on the scenario lifecycle with faked policy."""
    dca = Dca()
    dca.order_lifecycle = env.lifecycle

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
    env: _ManualOrderEnv,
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


def _assert_notice_shape(record: Any) -> None:
    """Assert one notice record carries the frozen ManualOrderNotice shape."""
    assert isinstance(record, dict), f"a notice record must be a mapping: {record!r}"
    missing = NOTICE_RECORD_KEYS - set(record)
    assert not missing, (
        "the notice feed must carry the frozen ManualOrderNotice shape; "
        f"missing keys: {sorted(missing)} in record {record!r}"
    )
    assert record["kind"] in NOTICE_KINDS, (
        f"the notice kind must be one of the frozen vocabulary {sorted(NOTICE_KINDS)}, "
        f"got {record['kind']!r}"
    )
    assert isinstance(record["id"], str) and record["id"].strip(), (
        f"the notice id must be a non-empty string (the dismissal key): {record!r}"
    )
    created_at = record["created_at"]
    assert isinstance(created_at, str) and created_at.strip(), (
        f"the notice created_at must be a non-empty ISO-8601 string: {record!r}"
    )
    try:
        datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AssertionError(
            f"the notice created_at is not an ISO-8601 timestamp: {created_at!r}"
        ) from exc


async def _notice_feed_payload(symbol: str) -> list[dict[str, Any]]:
    """Drive the manual-order notice feed endpoint and return its notices."""
    handler = getattr(orders_controller, "list_manual_order_notices", None)
    assert callable(handler), (
        "the manual-order notice feed endpoint does not exist: "
        "controller.orders carries no list_manual_order_notices handler "
        "(the journal-derived ManualOrderNotice feed the t7 banner contract "
        "is staged against; the placement-recovery listing alone does not "
        "surface it)"
    )
    assert handler in orders_controller.route_handlers, (
        "the manual-order notice feed handler must be registered in "
        "controller.orders.route_handlers (the endpoint must be reachable)"
    )
    payload = await handler.fn(symbol)
    assert isinstance(payload, dict), (
        f"the notice feed must answer with a payload mapping: {payload!r}"
    )
    notices = payload.get("notices")
    assert isinstance(notices, list), (
        f"the notice feed must answer with a 'notices' list: {payload!r}"
    )
    for record in notices:
        _assert_notice_shape(record)
    return notices


def _notices_for_order(
    notices: list[dict[str, Any]],
    kind: str,
    order_id: str,
) -> list[dict[str, Any]]:
    """Return the feed's notices of one kind bound to one exchange order."""
    return [
        record
        for record in notices
        if record.get("kind") == kind and record.get("exchange_order_id") == order_id
    ]


async def _journal_cancel_rows(order_id: str) -> list[model.PlacementIntent]:
    """Return the CANCEL journal rows bound to one exchange order."""
    return await model.PlacementIntent.filter(
        symbol=SYMBOL,
        action=PlacementAction.CANCEL.value,
        exchange_order_id=order_id,
    ).all()


# ---------------------------------------------------------------------------
# Criterion 1: partial-fill evidence persistence.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_armed_manual_limit_starts_with_zero_persisted_fill_evidence(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 1: the persisted fill evidence starts at 0 when armed."""
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_manual_limit_buy_result(
        SYMBOL,
        ORDERSIZE,
        config,
        price_raw=LIMIT_PRICE,
        operation_id="op-exposure-arm-c1",
    )
    assert result.status.value in ARMING_SUCCESS_STATUSES, (
        f"a valid manual limit must be accepted and monitored, got {result!r}"
    )

    slot = await model.OpenTrades.get(symbol=SYMBOL)
    assert slot.manual_limit_order_id == ARMED_ORDER_ID, (
        "the manual limit must arm the OpenTrades single slot"
    )
    persisted_fill = getattr(slot, MANUAL_LIMIT_FILLED_COLUMN, None)
    assert persisted_fill is not None, (
        "the armed manual limit must persist its fill evidence "
        f"({MANUAL_LIMIT_FILLED_COLUMN}) on OpenTrades; the model does not "
        "carry the field"
    )
    assert float(persisted_fill) == pytest.approx(0.0), (
        "the persisted manual-limit fill evidence starts at 0 when a manual "
        f"limit is armed, got {persisted_fill!r}"
    )


@pytest.mark.asyncio
async def test_reconcile_persists_latest_cumulative_fill_evidence_and_the_open_trades_payload_carries_it(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 1: reconcile persists cumulative fill evidence; the payload carries it."""
    order_id = "exchange-exposure-partial-fill"
    await _stage_armed_manual_limit(env, order_id=order_id)
    config = env.config_service.snapshot()

    # First partial-fill evidence: 0.4 of the 1.0 order has filled (cumulative).
    env.client.order_statuses[order_id] = _partial_fill_evidence(order_id, 0.4)
    await env.lifecycle.reconcile_manual_limit_order({"symbol": SYMBOL}, config)

    slot = await model.OpenTrades.get(symbol=SYMBOL)
    assert slot.manual_limit_order_id == order_id, (
        "a partially filled manual limit stays armed (standard exchange behavior)"
    )
    persisted_fill = getattr(slot, MANUAL_LIMIT_FILLED_COLUMN, None)
    assert persisted_fill is not None, (
        "reconcile must persist the partial-fill evidence it consumes "
        f"({MANUAL_LIMIT_FILLED_COLUMN}); the OpenTrades model does not "
        "carry the field"
    )
    assert float(persisted_fill) == pytest.approx(0.4), (
        "the persisted fill evidence must reflect the latest cumulative "
        f"filled evidence (0.4), got {persisted_fill!r}"
    )

    # Successive evidence: CCXT fetch-order 'filled' is cumulative - the
    # persisted figure tracks the latest cumulative evidence, not the delta.
    env.client.order_statuses[order_id] = _partial_fill_evidence(order_id, 0.6)
    await env.lifecycle.reconcile_manual_limit_order({"symbol": SYMBOL}, config)

    slot = await model.OpenTrades.get(symbol=SYMBOL)
    persisted_fill = getattr(slot, MANUAL_LIMIT_FILLED_COLUMN, None)
    assert persisted_fill is not None, (
        "reconcile must persist the updated cumulative fill evidence"
    )
    assert float(persisted_fill) == pytest.approx(0.6), (
        "the persisted fill evidence must reflect the LATEST cumulative "
        f"filled evidence (0.6), got {persisted_fill!r}"
    )

    # The open-trades payload carries the field alongside the existing
    # manual_limit_* fields (the armed-state projection the frontend renders).
    rows = await Trades().get_open_trades()
    row = next((item for item in rows if item["symbol"] == SYMBOL), None)
    assert row is not None, "the seeded open deal must appear in the payload"
    assert MANUAL_LIMIT_FILLED_COLUMN in row, (
        "the open-trades payload must carry manual_limit_order_filled "
        "alongside the existing manual_limit_* fields"
    )
    assert row[MANUAL_LIMIT_FILLED_COLUMN] is not None
    assert float(row[MANUAL_LIMIT_FILLED_COLUMN]) == pytest.approx(0.6), (
        "the open-trades payload must carry the persisted cumulative fill "
        f"evidence, got {row[MANUAL_LIMIT_FILLED_COLUMN]!r}"
    )
    for key in (
        "manual_limit_order_id",
        "manual_limit_order_price",
        "manual_limit_order_amount",
        "manual_limit_order_armed_at",
    ):
        assert key in row, f"the payload must keep the existing field {key}"
    assert row["manual_limit_order_id"] == order_id


# ---------------------------------------------------------------------------
# Criterion 2: the journal-derived notice feed.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_successful_engine_cancel_surfaces_an_engine_cancel_notice(
    env: _ManualOrderEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2: a successful engine cancel surfaces the announcement record.

    The engine cancels the armed manual limit before an engine-driven
    take-profit sell; the retired CANCEL journal row is invisible to the
    placement-recovery listing (which lists only quarantined/restored rows),
    so the notice feed must surface it as an 'engine_cancel' record naming
    the TP engine-sell context.
    """
    order_id = "exchange-exposure-engine-cancel"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # The tick-start reconcile sees resting evidence (the order stays armed);
    # the sell-flow cancel then confirms against the canceled evidence.
    env.client.order_statuses[order_id] = _resting_evidence(order_id)
    env.client.cancel_effects[order_id] = _canceled_evidence(order_id)

    _capture_announcements(env, monkeypatch)
    _stub_sell_submission(env, monkeypatch)
    dca = _build_engine(env, monkeypatch, exit_bid_price=ENGINE_SELL_PRICE)
    await _drive_ticker(env, monkeypatch, dca=dca, price=ENGINE_SELL_PRICE)

    # Scenario precondition (the frozen t5 engine path): the engine cancel
    # was confirmed BEFORE the sell submitted.
    cancel_index = _first_event_index(env.client, "cancel", order_id)
    submit_index = _first_event_index(env.client, "sell_submit")
    assert cancel_index is not None, (
        "an engine-driven sell must cancel the armed manual limit first"
    )
    assert submit_index is not None, (
        "the engine sell must submit after the confirmed cancel"
    )
    assert cancel_index < submit_index, (
        "the engine cancel must happen BEFORE the sell submission"
    )

    # The placement-recovery listing alone does not satisfy the criterion:
    # the successful engine cancel retired its journal row (terminal), and
    # the listing covers only quarantined/restored rows.
    cancel_rows = await _journal_cancel_rows(order_id)
    assert cancel_rows, (
        "the engine cancel must run through the placement journal: no CANCEL "
        "operation is bound to the armed order"
    )
    listed = await PlacementIntentService.list_action_required()
    listed_ids = {str(item.operation_id) for item in listed}
    assert not any(str(row.operation_id) in listed_ids for row in cancel_rows), (
        "a successful engine cancel must NOT appear in the placement-recovery "
        "listing: the notice feed is the only surface for it"
    )

    # Symbol scoping probe: another symbol's engine-cancel row must never
    # leak into this symbol's feed.
    await _stage_foreign_engine_cancel_row(SYMBOL_B, "exchange-exposure-foreign")

    notices = await _notice_feed_payload(SYMBOL)
    engine_cancels = _notices_for_order(notices, "engine_cancel", order_id)
    assert len(engine_cancels) == 1, (
        "a successful engine cancel must surface exactly one 'engine_cancel' "
        f"notice bound to the order; got {engine_cancels!r}"
    )
    record = engine_cancels[0]
    assert record["symbol"] == SYMBOL, f"the notice must carry its symbol: {record!r}"
    assert record["engine_sell_context"] == "TP", (
        "the engine-cancel notice must name the engine-sell context that "
        "triggered the cancel ('TP' for an engine-driven take-profit sell; "
        "the frontend banner renders it verbatim); got "
        f"{record['engine_sell_context']!r}"
    )
    assert not any(record.get("symbol") == SYMBOL_B for record in notices), (
        "the per-symbol notice feed must not surface another symbol's journal rows"
    )


@pytest.mark.asyncio
async def test_aborted_engine_cancel_surfaces_a_failure_notice(
    env: _ManualOrderEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Criterion 2: an engine sell aborting on a failed cancel surfaces a failure record.

    The unconfirmable engine cancel leaves its CANCEL journal row fail-closed
    (INDETERMINATE/RECONCILING) - a state the placement-recovery listing does
    not cover - and the notice feed must surface it as a 'failure' record
    naming the condition plus its unblock action.
    """
    order_id = "exchange-exposure-engine-abort"
    await _stage_armed_manual_limit(env, order_id=order_id)
    # Resting evidence with no cancel effect: the cancel can never be
    # confirmed, so the engine sell must abort.
    env.client.order_statuses[order_id] = _resting_evidence(order_id)

    _capture_announcements(env, monkeypatch)
    _stub_sell_submission(env, monkeypatch)
    dca = _build_engine(env, monkeypatch, exit_bid_price=ENGINE_SELL_PRICE)
    await _drive_ticker(env, monkeypatch, dca=dca, price=ENGINE_SELL_PRICE)

    # Scenario precondition (the frozen t5 abort path): the cancel was
    # attempted and the sell aborted (fail-closed journal row).
    assert env.client.cancellations == [(order_id, SYMBOL)], (
        "the engine must attempt the confirmed cancel of the armed manual "
        "limit before selling"
    )
    assert _count_events(env.client, "sell_submit") == 0, (
        "the engine sell must abort when the armed manual limit cancel "
        "cannot be confirmed"
    )
    cancel_rows = await _journal_cancel_rows(order_id)
    assert cancel_rows, (
        "the attempted engine cancel must run through the placement journal"
    )
    assert all(str(row.state) in FAIL_CLOSED_JOURNAL_STATES for row in cancel_rows), (
        "an unconfirmable engine cancel must leave its journal row "
        f"fail-closed; states: {[str(row.state) for row in cancel_rows]!r}"
    )

    # The aborted cancel's row is NOT in the placement-recovery listing
    # (INDETERMINATE/RECONCILING rows are unlisted): the feed must carry it.
    listed = await PlacementIntentService.list_action_required()
    listed_ids = {str(item.operation_id) for item in listed}
    assert not any(str(row.operation_id) in listed_ids for row in cancel_rows), (
        "an aborted engine cancel must NOT appear in the placement-recovery "
        "listing: the notice feed is the only surface for it"
    )

    notices = await _notice_feed_payload(SYMBOL)
    failures = _notices_for_order(notices, "failure", order_id)
    assert len(failures) == 1, (
        "an aborted engine cancel must surface exactly one 'failure' notice "
        f"bound to the order; got {failures!r}"
    )
    record = failures[0]
    assert record["symbol"] == SYMBOL, f"the notice must carry its symbol: {record!r}"
    condition = record["condition"]
    assert isinstance(condition, str) and condition.strip(), (
        f"the failure notice must name the failure condition; got {condition!r}"
    )
    unblock_label = record["unblock_label"]
    assert isinstance(unblock_label, str) and unblock_label.strip(), (
        f"the failure notice must carry its unblock action label; got {unblock_label!r}"
    )


@pytest.mark.asyncio
async def test_quarantined_manual_limit_surfaces_a_failure_notice(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 2: a fail-closed quarantine surfaces a failure record.

    Terminal evidence without a proven fill quarantines the manual-limit
    placement (the t4 buy_fill_evidence_missing path); the notice feed must
    surface it as a 'failure' record naming the condition plus its unblock
    action - the placement-recovery listing carries the row but not the
    notice shape the banner contract needs.
    """
    order_id = "exchange-exposure-quarantine"
    await _stage_armed_manual_limit(env, order_id=order_id)
    env.client.order_statuses[order_id] = _terminal_unproven_evidence(order_id)
    config = env.config_service.snapshot()

    await env.lifecycle.reconcile_manual_limit_order({"symbol": SYMBOL}, config)

    # Scenario precondition (the frozen t4 quarantine path).
    rows = await model.PlacementIntent.filter(exchange_order_id=order_id).all()
    quarantined = [
        row
        for row in rows
        if str(row.state) == PlacementIntentState.QUARANTINED.value
        and row.reason_code == "buy_fill_evidence_missing"
    ]
    assert quarantined, (
        "terminal evidence without a proven fill must quarantine with reason "
        f"buy_fill_evidence_missing; journal rows: "
        f"{[(row.state, row.reason_code) for row in rows]!r}"
    )

    notices = await _notice_feed_payload(SYMBOL)
    failures = _notices_for_order(notices, "failure", order_id)
    assert len(failures) == 1, (
        "a quarantined manual limit must surface exactly one 'failure' "
        f"notice bound to the order; got {failures!r}"
    )
    record = failures[0]
    assert record["symbol"] == SYMBOL, f"the notice must carry its symbol: {record!r}"
    condition = record["condition"]
    assert isinstance(condition, str) and condition.strip(), (
        f"the failure notice must name the failure condition; got {condition!r}"
    )
    unblock_label = record["unblock_label"]
    assert isinstance(unblock_label, str) and unblock_label.strip(), (
        f"the failure notice must carry its unblock action label; got {unblock_label!r}"
    )


# ---------------------------------------------------------------------------
# Criterion 3: the receipt carrier's additive executed_cost.
# ---------------------------------------------------------------------------


def _collect_numbers(value: Any) -> list[float]:
    """Flatten nested receipt values into a list of floats."""
    if isinstance(value, dict):
        numbers: list[float] = []
        for item in value.values():
            numbers.extend(_collect_numbers(item))
        return numbers
    if isinstance(value, (list, tuple)):
        numbers = []
        for item in value:
            numbers.extend(_collect_numbers(item))
        return numbers
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return []
    return [float(value)]


@pytest.mark.asyncio
async def test_manual_buy_receipt_carries_evidence_derived_executed_cost(
    env: _ManualOrderEnv,
) -> None:
    """Criterion 3: the receipt carrier includes the additive executed_cost.

    The figure derives from the exchange evidence (the evidence 'cost', or
    filled_quantity x average_price as evidence-only arithmetic - 0.002 x
    25000 = 50.0 in this scenario); it must never restate the requested
    amount, and the t3 frozen receipt assertions (five figures, leak checks)
    stay green with the additive field.
    """
    # Evidence differs from the request: 0.002 base at 25000.0 (cost 50.0),
    # fee 0.0005, exchange order id "exchange-exposure-receipt-1". A
    # request-derived fill quantity at this average price would be
    # 25.0/25000.0 = 0.001, and a request-derived executed cost would be
    # 25.0 - neither may appear.
    env.fill.update(
        {
            "amount": 0.002,
            "price": 25000.0,
            "fees": 0.0005,
            "cost": 50.0,
            "orderid": "exchange-exposure-receipt-1",
            "id": "exchange-exposure-receipt-1",
        }
    )
    config = env.config_service.snapshot()

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-exposure-receipt"
    )
    assert result.status is OrderMutationStatus.APPLIED, (
        f"the manual buy must be applied for the receipt to assemble, got {result!r}"
    )

    payload = result.to_dict()
    receipt = payload.get("receipt")
    assert isinstance(receipt, dict), (
        "an accepted manual buy with fill evidence must carry the receipt "
        f"carrier; got {receipt!r}"
    )
    assert "executed_cost" in receipt, (
        "the receipt carrier must carry the additive executed_cost figure "
        f"derived from the exchange evidence; got {sorted(receipt)!r}"
    )
    assert float(receipt["executed_cost"]) == pytest.approx(50.0), (
        "the executed cost must derive from the exchange evidence (cost 50.0 "
        f"= 0.002 x 25000, evidence-only arithmetic), never from the "
        f"requested 25.0; got {receipt['executed_cost']!r}"
    )

    # The t3 frozen five figures stay green with the additive field.
    assert float(receipt["intended_spend"]) == pytest.approx(25.0)
    assert float(receipt["filled_quantity"]) == pytest.approx(0.002)
    assert float(receipt["average_price"]) == pytest.approx(25000.0)
    assert float(receipt["fee"]) == pytest.approx(0.0005)
    assert receipt["exchange_order_id"] == "exchange-exposure-receipt-1"

    # The t3 leak check stays green: no requested-amount-derived fill figure
    # (25.0/25000.0 = 0.001) leaks into the receipt.
    numbers = _collect_numbers(receipt)
    assert not any(abs(value - 0.001) <= 0.001 * 1e-9 + 1e-12 for value in numbers), (
        "requested-amount-derived fill figures must not leak into the "
        f"receipt; got {numbers!r}"
    )


# ---------------------------------------------------------------------------
# Criterion 4: migration 026 on the fresh and legacy upgrade paths.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def _exposure_database(tmp_path):
    """Give every migration test a fresh, schema-generated SQLite database."""
    db_path = tmp_path / "manual-orders-exposure-schema.sqlite"
    db_url = f"sqlite://{db_path}"
    await Tortoise.init(db_url=db_url, modules={"models": ["model"]})
    await bootstrap_sqlite_migration_ledger(db_url)
    await Tortoise.generate_schemas()
    yield db_path
    await Tortoise.close_connections()


async def _opentrades_column_names() -> set[str]:
    """Return the physical column names of the opentrades table."""
    connection = Tortoise.get_connection("default")
    _, columns = await connection.execute_query("PRAGMA table_info('opentrades')")
    return {row["name"] for row in columns}


@pytest.mark.asyncio
async def test_fresh_database_gets_manual_limit_filled_column_and_ledger_026(
    _exposure_database,
) -> None:
    """Criterion 4 (fresh path): the column exists and 026 is recorded applied."""
    database = Database()
    database.db_url = f"sqlite://{_exposure_database}"
    await database._run_schema_init_steps()

    columns = await _opentrades_column_names()
    assert MANUAL_LIMIT_FILLED_COLUMN in columns, (
        "the fresh database is missing the manual_limit_order_filled column"
    )

    ledger_026 = await model.SchemaMigration.get_or_none(
        version=MANUAL_ORDER_026_VERSION
    )
    assert ledger_026 is not None, (
        f"the migration ledger has no {MANUAL_ORDER_026_VERSION} entry"
    )
    assert ledger_026.status == MIGRATION_STATUS_APPLIED, (
        f"the {MANUAL_ORDER_026_VERSION} ledger row must be applied"
    )

    # 026 must land after 025 and the whole chain must stay applied.
    ledger_025 = await model.SchemaMigration.get_or_none(version=LEDGER_025_VERSION)
    assert ledger_025 is not None, "the 025 ledger row must be present"
    assert MANUAL_ORDER_026_VERSION > LEDGER_025_VERSION
    all_rows = await model.SchemaMigration.all()
    assert {row.status for row in all_rows} == {MIGRATION_STATUS_APPLIED}


@pytest.mark.asyncio
async def test_legacy_database_upgrade_applies_migration_026(
    _exposure_database,
) -> None:
    """Criterion 4 (legacy path): a pre-026 install upgrades to the column."""
    database = Database()
    database.db_url = f"sqlite://{_exposure_database}"
    # Bring the install fully up to date, then roll it back to a state
    # predating 026: existing data plus no filled column/ledger row.
    await database._run_schema_init_steps()
    deal_id = str(uuid4())
    await model.OpenTrades.create(symbol=SYMBOL, deal_id=deal_id)

    await model.SchemaMigration.filter(version=MANUAL_ORDER_026_VERSION).delete()
    connection = Tortoise.get_connection("default")
    columns = await _opentrades_column_names()
    if MANUAL_LIMIT_FILLED_COLUMN in columns:
        await connection.execute_script(
            f"ALTER TABLE opentrades DROP COLUMN {MANUAL_LIMIT_FILLED_COLUMN};"
        )

    columns = await _opentrades_column_names()
    assert MANUAL_LIMIT_FILLED_COLUMN not in columns, (
        "legacy simulation failed: the filled column is still present"
    )

    # The runner must re-add the column on the legacy database, idempotently.
    await database._run_schema_init_steps()
    await database._run_schema_init_steps()

    columns = await _opentrades_column_names()
    assert MANUAL_LIMIT_FILLED_COLUMN in columns, (
        "the legacy upgrade is missing the manual_limit_order_filled column"
    )
    ledger_026 = await model.SchemaMigration.get_or_none(
        version=MANUAL_ORDER_026_VERSION
    )
    assert ledger_026 is not None, (
        f"the upgraded ledger has no {MANUAL_ORDER_026_VERSION} entry"
    )
    assert ledger_026.status == MIGRATION_STATUS_APPLIED

    # The upgrade must not damage pre-existing open-trade data.
    legacy_trade = await model.OpenTrades.get(symbol=SYMBOL)
    assert legacy_trade.deal_id == deal_id
