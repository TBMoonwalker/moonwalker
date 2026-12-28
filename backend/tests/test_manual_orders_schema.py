"""Schema + marking foundation for real manual orders (task t2-schema).

Frozen from the acceptance criteria of docs/designs/manual-order-both-modes.md
(APPROVED 2026-12-11) plus the owner restart decision of 2026-12-16:

1. Migration 025 adds the OpenTrades ``manual_limit_order_id/price/amount/
   armed_at`` single-slot columns on a fresh database AND on a legacy SQLite
   database predating 025, and the ledger records 025 as applied (both paths
   asserted).
2. A real manual market buy persists with the ``manual_order`` execution role
   and order type ``market`` (the persisted row carries both).
3. A real manual limit buy persists with the ``manual_order`` execution role
   and order type ``limit`` (the persisted row carries both).
4. All four role resolutions hold together in one completeness assertion
   set: real manual market -> manual_order/market, real manual limit ->
   manual_order/limit, ledger Record-buy add -> manual_buy, strategy safety
   buy -> safety_order.
5. GET /trades/executions/{deal_id} carries role ``manual_order`` and the
   order type (market|limit) alongside the existing fields for a real
   manual-order row.

Marking contract (frozen here): a real manual buy is encoded as a filled buy
payload carrying the top-level marker ``manual_order_type`` with value
``"market"`` or ``"limit"``, alongside the exchange ``ordertype``. The
acceptance criteria describe real manual buys as carrying an order-type
marker but do not name its key, so this file fixes that key as the contract
the implementation must honor. The marker does not exist in production today:
criteria 2-5 therefore fail on the role assertion until role resolution
honors it, while the ledger-add (``manual_buy``) and strategy-safety
(``safety_order``) entries of the same set guard against regressions of the
existing resolutions.
"""

from __future__ import annotations

import re
from typing import Any
from uuid import uuid4

import model
import pytest
import pytest_asyncio
from controller import trades as trades_controller
from service.infra.database import Database
from service.infra.schema_migrations import (
    MIGRATION_STATUS_APPLIED,
    bootstrap_sqlite_migration_ledger,
)
from service.ledger import Trades
from service.orders.contracts.order_payloads import (
    build_manual_buy_open_trade_payload,
    build_manual_buy_trade_payload,
)
from service.orders.contracts.order_persistence import (
    persist_buy_trade,
    persist_manual_buy_add,
)
from tortoise import Tortoise

# The single-slot manual limit columns migration 025 must add to OpenTrades,
# mirroring the tp_limit_order_* pattern.
MANUAL_LIMIT_ORDER_COLUMNS = (
    "manual_limit_order_id",
    "manual_limit_order_price",
    "manual_limit_order_amount",
    "manual_limit_order_armed_at",
)

# Migration 025 lands after 2026-12-04-024. The date prefix is deliberately
# not pinned (the plan named 2026-12-11, the restart runs 2026-12-16): the
# contract is the ordinal 025 in the ordered ledger.
MANUAL_ORDER_025_VERSION = re.compile(r"^\d{4}-\d{2}-\d{2}-025-")
LEDGER_024_VERSION = "2026-12-04-024-accumulation-custody-review-revision"


@pytest_asyncio.fixture(autouse=True)
async def _manual_order_database(tmp_path):
    """Give every test a fresh, schema-generated SQLite database."""
    db_path = tmp_path / "manual-orders.sqlite"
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


async def _migration_025_rows() -> list[model.SchemaMigration]:
    """Return every ledger row whose version is migration 025."""
    rows = await model.SchemaMigration.all()
    return [row for row in rows if MANUAL_ORDER_025_VERSION.match(row.version)]


async def _strip_migration_025() -> None:
    """Roll the database back to a state predating migration 025.

    Deletes the 025 ledger rows and drops the manual limit columns if they
    exist, reproducing a legacy install that has not applied 025 yet.
    """
    for row in await _migration_025_rows():
        await row.delete()
    connection = Tortoise.get_connection("default")
    existing = await _opentrades_column_names()
    for name in MANUAL_LIMIT_ORDER_COLUMNS:
        if name in existing:
            await connection.execute_script(
                f"ALTER TABLE opentrades DROP COLUMN {name};"
            )


def _buy_payload(symbol: str, **overrides: Any) -> dict[str, Any]:
    """Return the canonical filled-buy payload used by these scenarios."""
    payload: dict[str, Any] = {
        "timestamp": "1714726800000",
        "ordersize": 100.0,
        "fee": 0.0,
        "precision": 8,
        "amount": 1.0,
        "amount_fee": 0.0,
        "price": 100.0,
        "symbol": symbol,
        "orderid": f"exchange-buy-{symbol.replace('/', '').lower()}",
        "bot": "test",
        "ordertype": "market",
        "baseorder": False,
        "safetyorder": True,
        "order_count": 1,
        "so_percentage": None,
        "direction": "long",
        "side": "buy",
    }
    payload.update(overrides)
    return payload


def _real_manual_buy_payload(symbol: str, order_type: str) -> dict[str, Any]:
    """Return the persisted payload shape of a real manual market/limit buy.

    Per the frozen marking contract, a real manual buy records as a
    safety-order row (safetyorder=True) and carries its order type as the
    ``manual_order_type`` marker; the exchange ``ordertype`` matches it, so
    the persisted execution row can carry both the role and the order type.
    """
    return _buy_payload(
        symbol,
        orderid=f"exchange-manual-{order_type}-1",
        ordertype=order_type,
        manual_order_type=order_type,
    )


def _strategy_safety_buy_payload(symbol: str) -> dict[str, Any]:
    """Return the persisted payload shape of a strategy safety-order fill."""
    return _buy_payload(
        symbol,
        orderid=f"exchange-strategy-so-{symbol.replace('/', '').lower()}",
        baseorder=False,
        safetyorder=True,
        order_count=2,
    )


async def _persist_one_execution_row(
    symbol: str,
    payload: dict[str, Any],
) -> model.TradeExecutions:
    """Persist a buy fill onto the symbol's open deal and return its row."""
    await persist_buy_trade(symbol, payload, create_open_trade=False)
    open_trade = await model.OpenTrades.get(symbol=symbol)
    rows = await model.TradeExecutions.filter(deal_id=open_trade.deal_id)
    assert len(rows) == 1, f"{symbol} must persist exactly one execution row"
    return rows[0]


@pytest.mark.asyncio
async def test_fresh_database_gets_manual_limit_columns_and_ledger_025(
    _manual_order_database,
) -> None:
    """Criterion 1 (fresh path): columns exist and 025 is recorded applied."""
    database = Database()
    database.db_url = f"sqlite://{_manual_order_database}"
    await database._run_schema_init_steps()

    columns = await _opentrades_column_names()
    missing = [name for name in MANUAL_LIMIT_ORDER_COLUMNS if name not in columns]
    assert not missing, f"fresh database is missing manual-order columns: {missing}"

    ledger_025 = await _migration_025_rows()
    assert ledger_025, "the migration ledger has no 025 entry"
    assert {row.status for row in ledger_025} == {MIGRATION_STATUS_APPLIED}

    # 025 must land after 024 and the whole chain must stay applied.
    ledger_024 = await model.SchemaMigration.get_or_none(version=LEDGER_024_VERSION)
    assert ledger_024 is not None
    assert all(row.version > ledger_024.version for row in ledger_025)
    all_rows = await model.SchemaMigration.all()
    assert {row.status for row in all_rows} == {MIGRATION_STATUS_APPLIED}


@pytest.mark.asyncio
async def test_legacy_database_upgrade_applies_migration_025(
    _manual_order_database,
) -> None:
    """Criterion 1 (legacy path): a pre-025 install upgrades to the columns."""
    database = Database()
    database.db_url = f"sqlite://{_manual_order_database}"
    # Bring the install fully up to date, then roll it back to a state
    # predating 025: existing data plus no manual-order columns/ledger row.
    await database._run_schema_init_steps()
    deal_id = str(uuid4())
    await model.OpenTrades.create(symbol="BTC/USDC", deal_id=deal_id)
    await _strip_migration_025()

    columns = await _opentrades_column_names()
    assert not any(name in columns for name in MANUAL_LIMIT_ORDER_COLUMNS), (
        "legacy simulation failed: manual-order columns are still present"
    )

    # The runner must re-add the columns on the legacy database, idempotently.
    await database._run_schema_init_steps()
    await database._run_schema_init_steps()

    columns = await _opentrades_column_names()
    missing = [name for name in MANUAL_LIMIT_ORDER_COLUMNS if name not in columns]
    assert not missing, f"legacy upgrade is missing manual-order columns: {missing}"
    ledger_025 = await _migration_025_rows()
    assert ledger_025, "the upgraded ledger has no 025 entry"
    assert {row.status for row in ledger_025} == {MIGRATION_STATUS_APPLIED}

    # The upgrade must not damage pre-existing open-trade data.
    legacy_trade = await model.OpenTrades.get(symbol="BTC/USDC")
    assert legacy_trade.deal_id == deal_id


@pytest.mark.asyncio
async def test_real_manual_market_buy_persists_manual_order_role(
    _manual_order_database,
) -> None:  # noqa: E501 diff-guard-ok: long wrapped signature; E501 suppressed intentionally
    """Criterion 2: a real manual market buy persists role + order type."""
    symbol = "BTC/USDC"
    deal_id = str(uuid4())
    await model.OpenTrades.create(symbol=symbol, deal_id=deal_id)

    execution = await _persist_one_execution_row(
        symbol,
        _real_manual_buy_payload(symbol, "market"),
    )

    assert execution.deal_id == deal_id
    assert execution.role == "manual_order"
    assert execution.order_type == "market"


@pytest.mark.asyncio
async def test_real_manual_limit_buy_persists_manual_order_role(
    _manual_order_database,
) -> None:  # noqa: E501 diff-guard-ok: long wrapped signature; E501 suppressed intentionally
    """Criterion 3: a real manual limit buy persists role + order type."""
    symbol = "ETH/USDC"
    deal_id = str(uuid4())
    await model.OpenTrades.create(symbol=symbol, deal_id=deal_id)

    execution = await _persist_one_execution_row(
        symbol,
        _real_manual_buy_payload(symbol, "limit"),
    )

    assert execution.deal_id == deal_id
    assert execution.role == "manual_order"
    assert execution.order_type == "limit"


@pytest.mark.asyncio
async def test_buy_execution_role_resolution_covers_all_four_inputs(
    _manual_order_database,
) -> None:
    """Criterion 4: all four resolutions hold in one completeness set.

    The dict equality is the completeness assertion: a silently skipped
    input, a wrong role, or a lost order type fails the run.
    """
    scenarios = (
        ("manual_market", "BTC/USDC"),
        ("manual_limit", "ETH/USDC"),
        ("ledger_add", "SOL/USDC"),
        ("strategy_safety", "XRP/USDC"),
    )
    for _label, symbol in scenarios:
        await model.OpenTrades.create(symbol=symbol, deal_id=str(uuid4()))

    for label, symbol in scenarios:
        if label == "manual_market":
            await _persist_one_execution_row(
                symbol,
                _real_manual_buy_payload(symbol, "market"),
            )
        elif label == "manual_limit":
            await _persist_one_execution_row(
                symbol,
                _real_manual_buy_payload(symbol, "limit"),
            )
        elif label == "ledger_add":
            trade_payload = build_manual_buy_trade_payload(
                normalized_symbol=symbol,
                timestamp_ms=1714726800000,
                price=80.0,
                amount=0.5,
                ordersize=40.0,
                amount_precision=3,
                order_count=2,
                so_percentage=-10.0,
                trade_data={"ordertype": "market", "direction": "long"},
            )
            open_trade_payload = build_manual_buy_open_trade_payload(
                open_trade={"amount": 1.0, "cost": 100.0, "so_count": 1},
                amount=0.5,
                ordersize=40.0,
                order_count=2,
                tp_percent=1.0,
            )
            await persist_manual_buy_add(symbol, trade_payload, open_trade_payload)
        elif label == "strategy_safety":
            await _persist_one_execution_row(
                symbol,
                _strategy_safety_buy_payload(symbol),
            )
        else:  # pragma: no cover - the scenario set is fixed above.
            raise AssertionError(f"unknown role-resolution scenario: {label}")

    resolutions: dict[str, tuple[str | None, str | None]] = {}
    for label, symbol in scenarios:
        open_trade = await model.OpenTrades.get(symbol=symbol)
        rows = await model.TradeExecutions.filter(deal_id=open_trade.deal_id)
        assert len(rows) == 1, f"{label} must persist exactly one execution row"
        resolutions[label] = (rows[0].role, rows[0].order_type)

    assert resolutions == {
        "manual_market": ("manual_order", "market"),
        "manual_limit": ("manual_order", "limit"),
        "ledger_add": ("manual_buy", "market"),
        "strategy_safety": ("safety_order", "market"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("order_type", ["market", "limit"])
async def test_executions_endpoint_payload_carries_manual_order_role_and_type(
    _manual_order_database, monkeypatch, order_type: str
) -> None:
    """Criterion 5: the executions endpoint payload carries role + type."""
    symbol = "BTC/USDC"
    deal_id = str(uuid4())
    await model.OpenTrades.create(symbol=symbol, deal_id=deal_id)
    await persist_buy_trade(
        symbol,
        _real_manual_buy_payload(symbol, order_type),
        create_open_trade=False,
    )

    # The endpoint handler is the GET /trades/executions/{deal_id} body; it
    # serves the persisted rows verbatim under "result".
    monkeypatch.setattr(trades_controller, "trades", Trades())
    payload = await trades_controller.trade_executions.fn(deal_id)

    rows = payload["result"]
    assert len(rows) == 1
    row = rows[0]
    assert row["role"] == "manual_order"
    assert row["order_type"] == order_type
    assert {"deal_id", "symbol", "side", "timestamp", "price", "amount"} <= set(row)
