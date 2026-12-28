"""Regression tests for the ordered application migration ledger."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import model
import pytest
import pytest_asyncio
from model import ConfigMigration, SchemaMigration, UnsellableTrades
from service.config.migrations import SIGNAL_SETTINGS_MIGRATION_VERSION
from service.infra.database import (
    INERT_CONFIG_MIGRATION_ROW,
    Database,
    _is_provably_pre_era,
)
from service.infra.msv import FLOOR_CONFIG_MIGRATION_ROW
from service.infra.schema_migrations import (
    EXPAND_ONLY_COMPATIBILITY,
    LEDGER_PRUNE_VERSION,
    MIGRATION_STATUS_APPLIED,
    MIGRATION_STATUS_FAILED,
    MigrationDefinition,
    bootstrap_sqlite_migration_ledger,
    run_schema_migrations,
)
from tortoise import Tortoise

FIXTURE_DIR = Path(__file__).parent / "fixtures"


@pytest.mark.asyncio
async def test_closed_trade_mode_backfill_requires_matching_deal_evidence(
    _migration_database,
) -> None:
    activation = await model.AccumulationActivation.create(
        symbol="BTC/USDC", account_scope="test"
    )
    placement = await model.PlacementIntent.create(
        operation_id="backfill",
        symbol="BTC/USDC",
        exchange_name="test",
        side="buy",
        action="buy",
        order_type="market",
        state="accepted",
    )
    await model.AccumulationFillCheckpoint.create(
        activation=activation, placement=placement, deal_id="known", evidence_json="{}"
    )
    known = await model.ClosedTrades.create(symbol="BTC/USDC", deal_id="known")
    wrong_symbol = await model.ClosedTrades.create(symbol="ETH/USDC", deal_id="wrong")
    unknown = await model.ClosedTrades.create(symbol="SOL/USDC", deal_id="unknown")
    explicit = await model.ClosedTrades.create(
        symbol="BTC/USDC", deal_id="explicit", lifecycle_mode="classic_dca"
    )
    other = await model.PlacementIntent.create(
        operation_id="backfill-wrong",
        symbol="BTC/USDC",
        exchange_name="test",
        side="buy",
        action="buy",
        order_type="market",
        state="accepted",
    )
    await model.AccumulationFillCheckpoint.create(
        activation=activation, placement=other, deal_id="wrong", evidence_json="{}"
    )
    explicit_placement = await model.PlacementIntent.create(
        operation_id="backfill-explicit",
        symbol="BTC/USDC",
        exchange_name="test",
        side="buy",
        action="buy",
        order_type="market",
        state="accepted",
    )
    await model.AccumulationFillCheckpoint.create(
        activation=activation,
        placement=explicit_placement,
        deal_id="explicit",
        evidence_json="{}",
    )

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._ensure_closed_trade_mode()
    await database._ensure_closed_trade_mode()
    await known.refresh_from_db()
    await wrong_symbol.refresh_from_db()
    await unknown.refresh_from_db()
    await explicit.refresh_from_db()
    assert known.lifecycle_mode == "accumulation"
    assert wrong_symbol.lifecycle_mode is None
    assert unknown.lifecycle_mode is None
    assert explicit.lifecycle_mode == "classic_dca"


@pytest.mark.asyncio
async def test_legacy_closed_trade_attribution_when_accumulation_never_ran(
    _migration_database,
) -> None:
    """Closures on an install without activations are provably classic DCA."""
    legacy = await model.ClosedTrades.create(
        symbol="BTC/USDC", close_date="2024-05-02 09:00:00+00:00"
    )
    recent = await model.ClosedTrades.create(
        symbol="ETH/USDC", deal_id="deal-1", close_date="2026-11-01 09:00:00+00:00"
    )
    accumulation = await model.ClosedTrades.create(
        symbol="SOL/USDC", deal_id="deal-2", lifecycle_mode="accumulation"
    )
    dca = await model.ClosedTrades.create(
        symbol="XRP/USDC", deal_id="deal-3", lifecycle_mode="classic_dca"
    )

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._attribute_legacy_closed_trade_modes()
    await database._attribute_legacy_closed_trade_modes()
    await legacy.refresh_from_db()
    await recent.refresh_from_db()
    await accumulation.refresh_from_db()
    await dca.refresh_from_db()
    assert legacy.lifecycle_mode == "classic_dca"
    assert recent.lifecycle_mode == "classic_dca"
    assert accumulation.lifecycle_mode == "accumulation"
    assert dca.lifecycle_mode == "classic_dca"


@pytest.mark.asyncio
async def test_legacy_closed_trade_attribution_conservative_on_accumulation_installs(
    _migration_database,
) -> None:
    """With activations present, only closures predating accumulation are attributed."""
    await model.AccumulationActivation.create(symbol="BTC/USDC", account_scope="test")
    await model.SchemaMigration.create(
        version="2026-10-17-009-accumulation-foundation",
        phase="schema",
        description="Add accumulation identities and exact inventory totals.",
        checksum="f" * 64,
        compatibility=EXPAND_ONLY_COMPATIBILITY,
        status=MIGRATION_STATUS_APPLIED,
        applied_at=datetime(2026, 10, 18, tzinfo=timezone.utc),
    )
    old = await model.ClosedTrades.create(
        symbol="BTC/USDC", close_date="2026-10-17 00:00:00+00:00"
    )
    new = await model.ClosedTrades.create(
        symbol="ETH/USDC", deal_id="deal-1", close_date="2026-11-01 00:00:00+00:00"
    )
    undated = await model.ClosedTrades.create(symbol="SOL/USDC")
    pre_epoch = await model.ClosedTrades.create(
        symbol="BTC/USDC",
        close_date=str(int(datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp())),
    )
    pre_epoch_millis = await model.ClosedTrades.create(
        symbol="ETH/USDC",
        close_date=str(
            int(datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp() * 1000)
        ),
    )
    post_epoch = await model.ClosedTrades.create(
        symbol="SOL/USDC",
        close_date=str(int(datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp())),
    )
    # Value: protects=evidence-predicate hardening of 022 era gating:
    # ambiguous digit strings and malformed garbage never crash the
    # migration nor write a mode; fails_when=a parse failure escapes the
    # candidate loop (startup blocked on every retry) or a compact-ISO
    # digit string is attributed from its 1970-epoch misparse;
    # why_new=the epoch rows above prove the accepted formats, not the
    # rejection of ambiguous or malformed shapes; seam=none;
    # no_claim=does not exercise the never-ran branch.
    compact_iso = await model.ClosedTrades.create(
        symbol="BTC/USDC", close_date="20261101"
    )
    malformed = await model.ClosedTrades.create(symbol="ETH/USDC", close_date="9" * 309)

    era_bound = datetime(2026, 10, 18, tzinfo=timezone.utc)
    # The parser-failure guard behind the length gate: values the parser
    # itself cannot convert are unparseable, never a raise.
    assert _is_provably_pre_era("2026-10-17 00:00:00+00:00", era_bound)
    assert not _is_provably_pre_era(10**400, era_bound)

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._attribute_legacy_closed_trade_modes()
    await old.refresh_from_db()
    await new.refresh_from_db()
    await undated.refresh_from_db()
    await pre_epoch.refresh_from_db()
    await pre_epoch_millis.refresh_from_db()
    await post_epoch.refresh_from_db()
    await compact_iso.refresh_from_db()
    await malformed.refresh_from_db()
    assert old.lifecycle_mode == "classic_dca"
    assert new.lifecycle_mode is None
    assert undated.lifecycle_mode is None
    # Numeric close_date formats (epoch seconds and millis) parse through the
    # app's mixed-format parser, so pre-era closures in those shapes are
    # attributed too; post-era ones stay unattributed.
    assert pre_epoch.lifecycle_mode == "classic_dca"
    assert pre_epoch_millis.lifecycle_mode == "classic_dca"
    assert post_epoch.lifecycle_mode is None
    # Ambiguous digit strings (a compact YYYYMMDD value parses as a 1970
    # epoch) and malformed garbage are never era evidence: both rows stay
    # unattributed, and the malformed row must not abort the migration.
    assert compact_iso.lifecycle_mode is None
    assert malformed.lifecycle_mode is None


@pytest.mark.asyncio
async def test_legacy_closed_trade_attribution_when_accumulation_tables_absent(
    _migration_database,
) -> None:
    """A pre-accumulation install (no activation table) attributes every NULL closure."""
    legacy = await model.ClosedTrades.create(
        symbol="BTC/USDC", close_date="2023-08-20 12:00:00+00:00"
    )
    connection = Tortoise.get_connection("default")
    await connection.execute_query("DROP TABLE accumulation_activations")

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._attribute_legacy_closed_trade_modes()
    await legacy.refresh_from_db()
    assert legacy.lifecycle_mode == "classic_dca"


@pytest.mark.asyncio
async def test_backfill_init_steps_apply_legacy_attribution(
    _migration_database,
) -> None:
    """The attribution step runs through the startup data-migration runner."""
    await model.ClosedTrades.create(
        symbol="BTC/USDC", close_date="2025-01-01 00:00:00+00:00"
    )
    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._run_backfill_init_steps()
    row = await model.SchemaMigration.get(
        version="2026-11-04-022-legacy-closed-trade-attribution"
    )
    assert row.status == MIGRATION_STATUS_APPLIED
    trade = await model.ClosedTrades.first()
    assert trade is not None
    assert trade.lifecycle_mode == "classic_dca"


# Generated by the ship-workflow test coverage audit (generation pass 1).
@pytest.mark.asyncio
async def test_legacy_closed_trade_attribution_skips_without_applied_era_row(
    _migration_database,
) -> None:
    """Value: protects=conservative no-op of 022 attribution when activations
    exist but no applied 009 ledger row proves the accumulation era;
    fails_when=attribution runs without era evidence and closures with unknown
    accumulation start are written as classic_dca; why_new=the conservative
    test supplies the era row and the never-ran test bypasses the era lookup,
    so this fallback branch is unexercised; seam=none;
    no_claim=does not assert ledger bookkeeping beyond the era query result."""
    await model.AccumulationActivation.create(symbol="BTC/USDC", account_scope="test")
    old = await model.ClosedTrades.create(
        symbol="BTC/USDC", close_date="2020-01-01 00:00:00+00:00"
    )
    undated = await model.ClosedTrades.create(symbol="SOL/USDC")

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._attribute_legacy_closed_trade_modes()
    await old.refresh_from_db()
    await undated.refresh_from_db()
    assert old.lifecycle_mode is None
    assert undated.lifecycle_mode is None

    # A failed era row is not applied evidence either.
    await model.SchemaMigration.create(
        version="2026-10-17-009-accumulation-foundation",
        phase="schema",
        description="Add accumulation identities and exact inventory totals.",
        checksum="f" * 64,
        compatibility=EXPAND_ONLY_COMPATIBILITY,
        status=MIGRATION_STATUS_FAILED,
    )
    await database._attribute_legacy_closed_trade_modes()
    await old.refresh_from_db()
    await undated.refresh_from_db()
    assert old.lifecycle_mode is None
    assert undated.lifecycle_mode is None


# Generated by the ship-workflow test coverage audit (generation pass 1).
@pytest.mark.asyncio
async def test_legacy_closed_trade_attribution_is_sqlite_only(
    _migration_database,
) -> None:
    """Value: protects=SQLite-only guard of the 022 attribution (a non-SQLite
    backend must never receive this step's PRAGMA/UPDATE SQL at startup);
    fails_when=the guard is dropped and a non-SQLite install crashes on
    SQLite-specific SQL or is mutated by it; why_new=every other attribution
    test runs on a sqlite:// URL; seam=none;
    no_claim=does not open a real non-SQLite connection."""
    legacy = await model.ClosedTrades.create(
        symbol="BTC/USDC", close_date="2024-05-02 09:00:00+00:00"
    )

    database = Database()
    database.db_url = "postgres://moonwalker"
    await database._attribute_legacy_closed_trade_modes()
    await legacy.refresh_from_db()
    assert legacy.lifecycle_mode is None


# Generated by the ship-workflow test coverage audit (generation pass 2).
@pytest.mark.asyncio
async def test_legacy_closed_trade_attribution_skips_with_unparseable_era_bound(
    _migration_database,
) -> None:
    """Value: protects=022 era-gate no-op when the applied 009 ledger row's
    applied_at does not parse (garbage or NULL); no closure is attributed from
    an unprovable accumulation era; fails_when=the era_bound None guard is
    dropped and startup crashes, or a permissive fallback writes classic_dca
    without era proof; why_new=the skips test covers absent
    and failed era rows, the conservative test a parseable bound, leaving the
    unparseable-bound early return unexercised; seam=none; no_claim=fabricates
    a corrupted ledger row the ORM runner never writes; asserts no
    bookkeeping."""
    await model.AccumulationActivation.create(symbol="BTC/USDC", account_scope="test")
    old = await model.ClosedTrades.create(
        symbol="BTC/USDC", close_date="2026-10-01 00:00:00+00:00"
    )
    undated = await model.ClosedTrades.create(symbol="SOL/USDC")

    connection = Tortoise.get_connection("default")
    await connection.execute_query(
        "INSERT INTO schema_migrations "
        "(version, phase, description, checksum, compatibility, status, applied_at) "
        "VALUES (?, 'schema', 'corrupted era row', ?, ?, 'applied', ?)",
        [
            "2026-10-17-009-accumulation-foundation",
            "f" * 64,
            EXPAND_ONLY_COMPATIBILITY,
            "not-a-timestamp",
        ],
    )

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._attribute_legacy_closed_trade_modes()
    await old.refresh_from_db()
    await undated.refresh_from_db()
    assert old.lifecycle_mode is None
    assert undated.lifecycle_mode is None

    # A NULL applied_at is equally unprovable era evidence.
    await connection.execute_query(
        "UPDATE schema_migrations SET applied_at = NULL "
        "WHERE version = '2026-10-17-009-accumulation-foundation'"
    )
    await database._attribute_legacy_closed_trade_modes()
    await old.refresh_from_db()
    assert old.lifecycle_mode is None


# Generated by the ship-workflow test coverage audit (generation pass 2).
@pytest.mark.asyncio
async def test_legacy_closed_trade_attribution_spans_update_chunks(
    _migration_database,
) -> None:
    """Value: protects=022 chunked UPDATE boundary: every provably pre-era NULL
    closure is attributed even past one 500-id chunk, and a rerun changes
    nothing; fails_when=the chunk loop strides faster than its chunk width or a
    slice drops tail rows, leaving late closures NULL forever, or a rerun
    mutates attributed rows; why_new=no existing test exceeds 500 candidates,
    so the multi-chunk loop and its idempotent rerun on the accumulation
    install branch are unexercised; seam=none; no_claim=does not assert the
    logged update count or the UPDATE rowcount."""
    await model.AccumulationActivation.create(symbol="BTC/USDC", account_scope="test")
    await model.SchemaMigration.create(
        version="2026-10-17-009-accumulation-foundation",
        phase="schema",
        description="Add accumulation identities and exact inventory totals.",
        checksum="f" * 64,
        compatibility=EXPAND_ONLY_COMPATIBILITY,
        status=MIGRATION_STATUS_APPLIED,
        applied_at=datetime(2026, 10, 18, tzinfo=timezone.utc),
    )
    # 510 pre-era closures force the UPDATE across the 500-id chunk boundary;
    # 10 post-era closures must survive the same pass unattributed.
    pre_era = [
        model.ClosedTrades(symbol="BTC/USDC", close_date="2026-10-01T00:00:00+00:00")
        for _ in range(510)
    ]
    post_era = [
        model.ClosedTrades(symbol="ETH/USDC", close_date="2026-11-01T00:00:00+00:00")
        for _ in range(10)
    ]
    await model.ClosedTrades.bulk_create(pre_era + post_era)

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._attribute_legacy_closed_trade_modes()
    await database._attribute_legacy_closed_trade_modes()

    connection = Tortoise.get_connection("default")
    _, counts = await connection.execute_query(
        "SELECT lifecycle_mode AS mode, COUNT(*) AS n "
        "FROM closedtrades GROUP BY lifecycle_mode"
    )
    assert {(row["mode"], row["n"]) for row in counts} == {
        ("classic_dca", 510),
        (None, 10),
    }


@pytest_asyncio.fixture(autouse=True)
async def _migration_database(tmp_path):
    db_path = tmp_path / "migration.sqlite"
    db_url = f"sqlite://{db_path}"
    await Tortoise.init(db_url=db_url, modules={"models": ["model"]})
    await bootstrap_sqlite_migration_ledger(db_url)
    await Tortoise.generate_schemas()
    yield db_path
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_ordered_migrations_apply_once_and_keep_expand_compatibility() -> None:
    calls: list[str] = []

    async def first() -> None:
        calls.append("first")

    async def second() -> None:
        calls.append("second")

    migrations = (
        MigrationDefinition("001", "schema", "first expansion", first),
        MigrationDefinition("002", "data", "first backfill", second),
    )

    await run_schema_migrations(migrations)
    await run_schema_migrations(migrations)

    assert calls == ["first", "second"]
    rows = await SchemaMigration.all().order_by("version")
    assert [row.version for row in rows] == ["001", "002"]
    assert {row.status for row in rows} == {MIGRATION_STATUS_APPLIED}
    assert {row.compatibility for row in rows} == {EXPAND_ONLY_COMPATIBILITY}


@pytest.mark.asyncio
async def test_interrupted_migration_resumes_idempotently() -> None:
    attempts = 0
    durable_side_effects: set[str] = set()

    async def resumable() -> None:
        nonlocal attempts
        attempts += 1
        durable_side_effects.add("expanded")
        if attempts == 1:
            raise OSError("simulated process interruption")

    migration = MigrationDefinition(
        "001",
        "schema",
        "resumable expansion",
        resumable,
    )

    with pytest.raises(RuntimeError, match="restart.*resume safely"):
        await run_schema_migrations((migration,))

    failed = await SchemaMigration.get(version="001")
    assert failed.status == MIGRATION_STATUS_FAILED
    assert failed.error == "simulated process interruption"

    await run_schema_migrations((migration,))

    applied = await SchemaMigration.get(version="001")
    assert applied.status == MIGRATION_STATUS_APPLIED
    assert applied.error is None
    assert attempts == 2
    assert durable_side_effects == {"expanded"}


@pytest.mark.asyncio
async def test_changed_applied_migration_fails_closed() -> None:
    async def no_op() -> None:
        return None

    await run_schema_migrations(
        (MigrationDefinition("001", "schema", "original", no_op),)
    )

    with pytest.raises(RuntimeError, match="checksum mismatch"):
        await run_schema_migrations(
            (MigrationDefinition("001", "schema", "changed", no_op),)
        )


@pytest.mark.asyncio
async def test_migrations_reject_non_monotonic_versions() -> None:
    async def no_op() -> None:
        return None

    with pytest.raises(RuntimeError, match="ordered by version"):
        await run_schema_migrations(
            (
                MigrationDefinition("002", "schema", "second", no_op),
                MigrationDefinition("001", "schema", "first", no_op),
            )
        )


@pytest.mark.asyncio
async def test_bootstrap_ledger_exists_before_orm_schema_generation(
    tmp_path,
) -> None:
    await Tortoise.close_connections()
    db_path = tmp_path / "bootstrap.sqlite"
    db_url = f"sqlite://{db_path}"
    await Tortoise.init(db_url=db_url, modules={"models": ["model"]})

    await bootstrap_sqlite_migration_ledger(db_url)

    connection = Tortoise.get_connection("default")
    _, rows = await connection.execute_query(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'table' AND name = 'schema_migrations'"
    )
    assert [row["name"] for row in rows] == ["schema_migrations"]
    assert os.path.exists(db_path)


@pytest.mark.asyncio
async def test_prior_release_fixture_resumes_and_migrates_idempotently(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supported 4.9 database survives interruption, drop, and repeat startup."""
    await Tortoise.close_connections()
    db_path = tmp_path / "legacy-v4.9.0.sqlite"
    fixture_sql = (FIXTURE_DIR / "legacy_v4_9_0.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript(fixture_sql)
        connection.commit()

    monkeypatch.setenv("MOONWALKER_DB_URL", f"sqlite://{db_path}")
    original_backfill = Database._backfill_trade_ledger_rows
    attempts = 0

    async def interrupted_backfill(database: Database) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("simulated legacy backfill interruption")
        await original_backfill(database)

    monkeypatch.setattr(
        Database,
        "_backfill_trade_ledger_rows",
        interrupted_backfill,
    )

    interrupted_database = Database()
    with pytest.raises(RuntimeError, match="restart.*resume safely"):
        await interrupted_database.init()
    await interrupted_database.shutdown()
    await Tortoise.close_connections()

    resumed_database = Database()
    await resumed_database.init()
    await resumed_database.shutdown()
    await Tortoise.close_connections()

    repeated_database = Database()
    await repeated_database.init()
    await repeated_database.shutdown()
    await Tortoise.close_connections()

    assert attempts == 2
    with closing(sqlite3.connect(db_path)) as connection:
        ledger_rows = connection.execute(
            "SELECT version, status FROM schema_migrations ORDER BY version"
        ).fetchall()
        open_trade = connection.execute(
            "SELECT symbol, amount, cost, deal_id, execution_history_complete "
            "FROM opentrades WHERE symbol = 'BTC/USDC'"
        ).fetchone()
        accumulation_defaults = connection.execute(
            "SELECT lifecycle_mode, accumulation_net_quantity, "
            "accumulation_remaining_cost, accumulation_contributed_quote "
            "FROM opentrades WHERE symbol = 'BTC/USDC'"
        ).fetchone()
        accumulation_tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name LIKE 'accumulation_%'"
        ).fetchall()
        trade = connection.execute(
            "SELECT symbol, orderid, deal_id FROM trades WHERE symbol = 'BTC/USDC'"
        ).fetchone()
        executions = connection.execute(
            "SELECT symbol, order_id, role FROM tradeexecutions "
            "WHERE symbol = 'BTC/USDC'"
        ).fetchall()
        legacy_closed_trade = connection.execute(
            "SELECT symbol, profit, amount, cost, close_date, deal_id, close_reason, "
            "lifecycle_mode FROM closedtrades WHERE symbol = 'ETH/USDC'"
        ).fetchone()
        ai_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info('ai_trust_predictions')"
            ).fetchall()
        }
        upnl_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info('upnl_history')"
            ).fetchall()
        }
        execution_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info('tradeexecutions')"
            ).fetchall()
        }
        execution_index_columns = {
            tuple(
                column[2]
                for column in connection.execute(
                    f"PRAGMA index_info('{index_row[1]}')"
                ).fetchall()
            )
            for index_row in connection.execute(
                "PRAGMA index_list('tradeexecutions')"
            ).fetchall()
        }
        dropped_columns = {
            table: {
                row[1]
                for row in connection.execute(
                    f"PRAGMA table_info('{table}')"
                ).fetchall()
            }
            for table in (
                "opentrades",
                "trades",
                "closedtrades",
                "tradeexecutions",
                "placement_intents",
            )
        }
        remaining_indexes = {
            row[1]
            for table in ("trades", "closedtrades", "tradeexecutions")
            for row in connection.execute(f"PRAGMA index_list('{table}')").fetchall()
            if row[1]
        }
        spotcampaigns = connection.execute(
            "SELECT campaign_id, symbol, state FROM spotcampaigns"
        ).fetchall()
        placement_intent = connection.execute(
            "SELECT operation_id, client_order_id, exchange_name, symbol, "
            "deal_id, state FROM placement_intents"
        ).fetchone()
        placement_indexes = {
            tuple(
                column[2]
                for column in connection.execute(
                    f"PRAGMA index_info('{index_row[1]}')"
                ).fetchall()
            ): index_row[2]
            for index_row in connection.execute(
                "PRAGMA index_list('placement_intents')"
            ).fetchall()
            if index_row[1]
        }
        placement_triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'trigger' AND tbl_name = 'placement_intents'"
            ).fetchall()
        }
        config_rows = connection.execute(
            "SELECT version FROM config_migrations ORDER BY version"
        ).fetchall()

    # An unverified pre-floor install keeps its migration history and warning.
    assert (LEDGER_PRUNE_VERSION, MIGRATION_STATUS_APPLIED) in ledger_rows
    assert (
        "2026-10-17-009-accumulation-foundation",
        MIGRATION_STATUS_APPLIED,
    ) in ledger_rows
    assert (
        "2026-11-04-022-legacy-closed-trade-attribution",
        MIGRATION_STATUS_APPLIED,
    ) in ledger_rows
    assert all(status == MIGRATION_STATUS_APPLIED for _, status in ledger_rows)
    assert (FLOOR_CONFIG_MIGRATION_ROW,) not in config_rows
    assert accumulation_defaults == ("classic_dca", None, None, None)
    assert len(accumulation_tables) == 10
    assert open_trade is not None
    assert open_trade[:3] == ("BTC/USDC", 1.0, 100.0)
    assert open_trade[3]
    assert open_trade[4] == 1
    assert trade == ("BTC/USDC", "legacy-buy-1", open_trade[3])
    assert executions == [("BTC/USDC", "legacy-buy-1", "base_order")]
    # Extended by the ship-workflow test coverage audit (generation pass 2).
    # Value: protects=e2e data outcome of 022 on a real 4.9 database: after the
    # full startup pipeline the legacy closure is attributed to classic_dca;
    # fails_when=022 is unwired from the data-phase runner, ordered where it
    # never runs, or the no-activation branch misbehaves and the closure stays
    # NULL; why_new=the fixture test asserted ledger
    # bookkeeping only, and the unit tests call the step directly on fresh
    # schemas; seam=none; no_claim=does not assert the other closed-trade rows.
    assert legacy_closed_trade == (
        "ETH/USDC",
        4.0,
        2.0,
        100.0,
        "2024-05-02 09:00:00+00:00",
        "legacy-deal-eth-usdc",
        "take_profit",
        "classic_dca",
    )
    assert "evaluation_id" in ai_columns
    assert "funds_locked" in upnl_columns
    assert {"strategy_slug", "strategy_version"} <= execution_columns
    assert ("strategy_slug", "strategy_version") in execution_index_columns
    # The contract migration dropped the campaign channel from every table.
    for table, columns in dropped_columns.items():
        assert "campaign_id" not in columns, table
    assert not (
        {
            "reserved_reentry_quote",
            "waiting_reference_price",
            "waiting_reference_amount",
            "waiting_reference_quote",
            "virtual_waiting_profit",
            "virtual_waiting_profit_percent",
            "last_transition_at",
        }
        & dropped_columns["opentrades"]
    )
    assert "exposure_state" in dropped_columns["opentrades"]
    assert "lifecycle_mode" in dropped_columns["opentrades"]
    # Campaign indexes died with their tables; named survivors were recreated.
    assert not any("campaign" in name for name in remaining_indexes)
    assert "idx_trades_deal_id_timestamp" in remaining_indexes
    assert "idx_closedtrades_close_reason" in remaining_indexes
    assert "idx_tradeexecutions_deal_time" in remaining_indexes
    # The orphan campaign table and its rows are intentionally untouched.
    assert spotcampaigns == [("campaign-eth-usdc-2024", "ETH/USDC", "exited")]
    # A populated placement_intents survives the rebuild with its row data,
    # unique constraints and named indexes intact.
    assert placement_intent == (
        "op-legacy-1",
        "cli-legacy-1",
        "binance",
        "BTC/USDC",
        "legacy-deal-btc-usdc",
        "submitted",
    )
    assert placement_indexes[("operation_id",)] == 1
    assert placement_indexes[("client_order_id",)] == 1
    assert ("state", "symbol") in placement_indexes
    assert ("exchange_order_id",) in placement_indexes
    assert ("deal_id",) in placement_indexes
    # The history-revision trigger created by the accumulation migrations
    # survives the rebuild: real installs carry it, and the drop must not
    # silently lose it.
    assert "history_revision_placement_intents_identity" in placement_triggers


@pytest.mark.asyncio
async def test_contract_drop_migration_resumes_after_interruption(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interrupted contract drop re-runs cleanly and keeps every row."""
    await Tortoise.close_connections()
    db_path = tmp_path / "legacy-v4.9.0.sqlite"
    fixture_sql = (FIXTURE_DIR / "legacy_v4_9_0.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript(fixture_sql)
        connection.commit()

    monkeypatch.setenv("MOONWALKER_DB_URL", f"sqlite://{db_path}")
    original_drop = Database._drop_legacy_campaign_columns
    attempts = 0

    async def interrupted_drop(database: Database) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("simulated contract migration interruption")
        await original_drop(database)

    monkeypatch.setattr(Database, "_drop_legacy_campaign_columns", interrupted_drop)

    interrupted_database = Database()
    with pytest.raises(RuntimeError, match="restart.*resume safely"):
        await interrupted_database.init()
    await interrupted_database.shutdown()
    await Tortoise.close_connections()

    # The interrupted drop was recorded as failed and nothing was rebuilt.
    with closing(sqlite3.connect(db_path)) as connection:
        failed_row = connection.execute(
            "SELECT status, error FROM schema_migrations "
            "WHERE version = '2026-11-01-021-campaign-column-drop'"
        ).fetchone()
        open_trade_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info('opentrades')").fetchall()
        }
    assert failed_row == ("failed", "simulated contract migration interruption")
    assert "campaign_id" in open_trade_columns

    resumed_database = Database()
    await resumed_database.init()
    await resumed_database.shutdown()
    await Tortoise.close_connections()

    assert attempts == 2
    with closing(sqlite3.connect(db_path)) as connection:
        ledger_rows = connection.execute(
            "SELECT version, status FROM schema_migrations ORDER BY version"
        ).fetchall()
        open_trade_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info('opentrades')").fetchall()
        }
        open_trade = connection.execute(
            "SELECT symbol, deal_id, lifecycle_mode, exposure_state "
            "FROM opentrades WHERE symbol = 'BTC/USDC'"
        ).fetchone()
        closed_trade = connection.execute(
            "SELECT symbol, deal_id, close_reason FROM closedtrades "
            "WHERE symbol = 'ETH/USDC'"
        ).fetchone()
    # The interrupted drop completed; pre-floor migration history is retained.
    assert (
        "2026-11-01-021-campaign-column-drop",
        MIGRATION_STATUS_APPLIED,
    ) in ledger_rows
    assert (LEDGER_PRUNE_VERSION, MIGRATION_STATUS_APPLIED) in ledger_rows
    assert all(status == MIGRATION_STATUS_APPLIED for _, status in ledger_rows)
    assert "campaign_id" not in open_trade_columns
    assert open_trade == (
        "BTC/USDC",
        "legacy-deal-btc-usdc",
        "classic_dca",
        "long_exposed",
    )
    assert closed_trade == (
        "ETH/USDC",
        "legacy-deal-eth-usdc",
        "take_profit",
    )


@pytest.mark.asyncio
async def test_open_trade_campaign_residue_aborts_startup(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live open-trade campaign residue blocks startup until it is cleared."""
    await Tortoise.close_connections()
    db_path = tmp_path / "legacy-v4.9.0.sqlite"
    fixture_sql = (FIXTURE_DIR / "legacy_v4_9_0.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript(fixture_sql)
        connection.execute(
            "UPDATE opentrades SET campaign_id = 'campaign-residue-1' "
            "WHERE symbol = 'BTC/USDC'"
        )
        connection.commit()

    monkeypatch.setenv("MOONWALKER_DB_URL", f"sqlite://{db_path}")

    blocked_database = Database()
    with pytest.raises(RuntimeError, match="restart.*resume safely") as excinfo:
        await blocked_database.init()
    await blocked_database.shutdown()
    await Tortoise.close_connections()

    cause_message = str(excinfo.value.__cause__)
    assert "opentrades" in cause_message
    assert "BTC/USDC" in cause_message
    assert "Moonwalker will not start until this is resolved" in cause_message
    assert "docs/operations.md" in cause_message

    # The failed drop rolled back: the residue and the columns are intact.
    with closing(sqlite3.connect(db_path)) as connection:
        open_trade_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info('opentrades')").fetchall()
        }
        residue = connection.execute(
            "SELECT symbol, campaign_id FROM opentrades WHERE symbol = 'BTC/USDC'"
        ).fetchone()
        failed_row = connection.execute(
            "SELECT status FROM schema_migrations "
            "WHERE version = '2026-11-01-021-campaign-column-drop'"
        ).fetchone()
    assert "campaign_id" in open_trade_columns
    assert residue == ("BTC/USDC", "campaign-residue-1")
    assert failed_row == ("failed",)

    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute(
            "UPDATE opentrades SET campaign_id = NULL WHERE symbol = 'BTC/USDC'"
        )
        connection.commit()

    resumed_database = Database()
    await resumed_database.init()
    await resumed_database.shutdown()
    await Tortoise.close_connections()

    with closing(sqlite3.connect(db_path)) as connection:
        open_trade_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info('opentrades')").fetchall()
        }
        open_trade = connection.execute(
            "SELECT symbol, deal_id FROM opentrades WHERE symbol = 'BTC/USDC'"
        ).fetchone()
    assert "campaign_id" not in open_trade_columns
    assert open_trade is not None


@pytest.mark.asyncio
async def test_initial_entry_column_is_added_idempotently(_migration_database):
    """An existing accumulation installation gets a false default without data loss."""
    connection = Tortoise.get_connection("default")
    await connection.execute_script(
        "ALTER TABLE accumulation_opportunities DROP COLUMN is_initial_entry;"
    )
    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._ensure_accumulation_initial_entry_schema()
    await database._ensure_accumulation_initial_entry_schema()
    _, columns = await connection.execute_query(
        "PRAGMA table_info('accumulation_opportunities')"
    )
    column = next(row for row in columns if row["name"] == "is_initial_entry")
    assert column["notnull"] == 1 and column["dflt_value"] == "0"


@pytest.mark.asyncio
async def test_startup_migrates_archive_column_when_old_migrations_already_applied(
    _migration_database,
):
    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._run_schema_init_steps()
    # Reproduce an installation that completed every pre-archive migration.
    # Earlier callbacks have run, but this installation has not applied 015.
    await SchemaMigration.filter(
        version="2026-10-23-015-accumulation-dust-archive"
    ).delete()
    connection = Tortoise.get_connection("default")
    await UnsellableTrades.create(symbol="BTC/USDC", amount=0.01, cost=1)
    await connection.execute_script(
        "ALTER TABLE unsellabletrades DROP COLUMN accumulation_inventory_json;"
    )
    await database._run_schema_init_steps()
    await database._run_schema_init_steps()
    row = await UnsellableTrades.get(symbol="BTC/USDC")
    assert row.amount == 0.01 and row.cost == 1
    assert row.accumulation_inventory_json is None
    ledger = await SchemaMigration.get(
        version="2026-10-23-015-accumulation-dust-archive"
    )
    assert ledger.status == "applied"


@pytest.mark.asyncio
async def test_contract_drop_rebuild_refuses_foreign_keys_and_triggers(
    tmp_path,
) -> None:
    """Value: protects=destructive-migration guard (the 021 table rebuild
    refuses foreign keys and triggers that reference dropped columns, while
    preserving triggers that reference only kept columns);
    fails_when=a rebuild silently drops FK/trigger constraints or partially
    rebuilds a table; why_new=the 4.9 fixture tables never carry foreign keys
    or triggers, so both refusal branches and the trigger-preservation path
    are unexercised; seam=none;
    no_claim=does not assert production table shapes."""
    await Tortoise.close_connections()
    db_path = tmp_path / "contract-drop-refusals.sqlite"
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript(
            """
            CREATE TABLE fk_parent (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL
            );
            CREATE TABLE fk_child (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL,
                parent_id INTEGER NOT NULL,
                FOREIGN KEY (parent_id) REFERENCES fk_parent(id)
            );
            INSERT INTO fk_parent (id, campaign_id) VALUES (1, 'parent-1');
            INSERT INTO fk_child (id, campaign_id, parent_id) VALUES (1, 'child-1', 1);
            CREATE TABLE triggered (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL
            );
            CREATE TRIGGER trg AFTER INSERT ON triggered BEGIN SELECT 1; END;
            CREATE TABLE triggered_dropped_ref (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL
            );
            CREATE TRIGGER trg_dropped_ref AFTER UPDATE OF campaign_id
            ON triggered_dropped_ref BEGIN SELECT 1; END;
            CREATE TABLE triggered_mixed_case_ref (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL
            );
            CREATE TRIGGER trg_mixed_case_ref AFTER UPDATE
            ON triggered_mixed_case_ref
            WHEN OLD.Campaign_Id IS NOT NULL BEGIN SELECT 1; END;
            """
        )
        connection.commit()

    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    conn = Tortoise.get_connection("default")
    try:
        with pytest.raises(RuntimeError, match="foreign keys"):
            await Database._rebuild_table_without_columns(
                conn, "fk_child", ("campaign_id",)
            )
        with pytest.raises(RuntimeError, match="trigger.*campaign_id"):
            await Database._rebuild_table_without_columns(
                conn, "triggered_dropped_ref", ("campaign_id",)
            )
        # SQLite identifiers are case-insensitive and trigger column
        # references are only checked at fire time, so a mixed-case
        # reference to a dropped column must refuse as well.
        with pytest.raises(RuntimeError, match="trigger.*campaign_id"):
            await Database._rebuild_table_without_columns(
                conn, "triggered_mixed_case_ref", ("campaign_id",)
            )
        # A trigger that references no dropped column survives the rebuild.
        await Database._rebuild_table_without_columns(
            conn, "triggered", ("campaign_id",)
        )
    finally:
        await Tortoise.close_connections()

    # The refusals left both refused tables untouched: no partial rebuild.
    with closing(sqlite3.connect(db_path)) as connection:
        child_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info('fk_child')").fetchall()
        }
        dropped_ref_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info('triggered_dropped_ref')"
            ).fetchall()
        }
        triggered_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info('triggered')").fetchall()
        }
        triggered_triggers = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'trigger' AND tbl_name = 'triggered'"
            ).fetchall()
        }
        child_rows = connection.execute(
            "SELECT id, campaign_id FROM fk_child"
        ).fetchall()
    assert "campaign_id" in child_columns
    assert "campaign_id" in dropped_ref_columns
    assert "campaign_id" not in triggered_columns
    assert "trg" in triggered_triggers
    assert child_rows == [(1, "child-1")]


@pytest.mark.asyncio
async def test_contract_drop_rebuild_preserves_incoming_foreign_key_references(
    tmp_path,
) -> None:
    """Value: protects=incoming-FK safety of the 021 table rebuild
    (a table referenced by other tables' foreign keys is rebuilt without
    firing their ON DELETE actions, so child rows keep their references);
    fails_when=the rebuild drops the parent while foreign-key enforcement is
    on and incoming references are silently SET NULL or the rebuild is
    refused by a RESTRICT child; why_new=the accumulation tables carry
    incoming keys into opentrades/placement_intents, which real installs
    always have, while the 4.9 fixture's child tables are empty; seam=none;
    no_claim=does not assert production table shapes."""
    await Tortoise.close_connections()
    db_path = tmp_path / "contract-drop-incoming-fk.sqlite"
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript(
            """
            CREATE TABLE fk_parent (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL
            );
            CREATE TABLE fk_child_setnull (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                parent_id INTEGER NULL,
                FOREIGN KEY (parent_id) REFERENCES fk_parent(id)
                ON DELETE SET NULL
            );
            CREATE TABLE fk_child_restrict (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                parent_id INTEGER NULL,
                FOREIGN KEY (parent_id) REFERENCES fk_parent(id)
                ON DELETE RESTRICT
            );
            INSERT INTO fk_parent (id, campaign_id) VALUES (1, 'parent-1');
            INSERT INTO fk_parent (id, campaign_id) VALUES (2, 'parent-2');
            INSERT INTO fk_child_setnull (parent_id) VALUES (1);
            INSERT INTO fk_child_restrict (parent_id) VALUES (2);
            """
        )
        connection.commit()

    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    conn = Tortoise.get_connection("default")
    try:
        await Database._rebuild_table_without_columns(
            conn, "fk_parent", ("campaign_id",)
        )
    finally:
        await Tortoise.close_connections()

    with closing(sqlite3.connect(db_path)) as connection:
        parent_ids = [row[0] for row in connection.execute("SELECT id FROM fk_parent")]
        setnull_refs = connection.execute(
            "SELECT parent_id FROM fk_child_setnull"
        ).fetchall()
        restrict_refs = connection.execute(
            "SELECT parent_id FROM fk_child_restrict"
        ).fetchall()
    assert parent_ids == [1, 2]
    # Both incoming references survive the rebuild untouched: with foreign
    # key enforcement on, the DROP would have SET NULL the first reference
    # and refused the rebuild because of the RESTRICT child.
    assert setnull_refs == [(1,)]
    assert restrict_refs == [(2,)]


@pytest.mark.asyncio
async def test_contract_drop_rebuild_preserves_autoincrement_high_water_mark(
    tmp_path,
) -> None:
    """Value: protects=AUTOINCREMENT high-water mark across the 021 table
    rebuild (the rebuild cannot reset sqlite_sequence and reuse deleted row
    IDs); fails_when=a rebuild leaves the sequence row missing so the next
    insert reuses the ID of a row deleted before the upgrade; why_new=the
    copy/drop/rename dance drops the sqlite_sequence row with the old
    table; seam=none; no_claim=does not assert production table shapes."""
    await Tortoise.close_connections()
    db_path = tmp_path / "contract-drop-sequence.sqlite"
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript(
            """
            CREATE TABLE seq_parent (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL
            );
            INSERT INTO seq_parent (id, campaign_id)
            VALUES (1, NULL), (2, NULL), (3, NULL);
            DELETE FROM seq_parent WHERE id = 3;
            """
        )
        connection.commit()

    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    conn = Tortoise.get_connection("default")
    try:
        await Database._rebuild_table_without_columns(
            conn, "seq_parent", ("campaign_id",)
        )
        await conn.execute_query("INSERT INTO seq_parent DEFAULT VALUES")
    finally:
        await Tortoise.close_connections()

    with closing(sqlite3.connect(db_path)) as connection:
        rows = connection.execute("SELECT id FROM seq_parent ORDER BY id").fetchall()
    # Without the preservation, the rebuilt table's max ID is 2 and the new
    # row would reuse the deleted ID 3.
    assert [row[0] for row in rows] == [1, 2, 4]


@pytest.mark.asyncio
async def test_contract_drop_rebuild_refuses_expression_and_partial_indexes(
    tmp_path,
) -> None:
    """Value: protects=explicit refusal of index shapes the 021 table
    rebuild cannot redeclare (expression indexes and partial WHERE
    predicates), instead of a late confusing failure mid-rebuild;
    fails_when=a rebuild silently drops an index predicate or aborts with
    an unactionable error after starting the copy; why_new=the rebuild
    redeclares indexes from column names alone; seam=none;
    no_claim=does not assert production table shapes."""
    await Tortoise.close_connections()
    db_path = tmp_path / "contract-drop-index-refusals.sqlite"
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript(
            """
            CREATE TABLE expr_indexed (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL,
                label TEXT NULL
            );
            CREATE INDEX idx_expr ON expr_indexed (length(label));
            CREATE TABLE partial_indexed (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL,
                label TEXT NULL
            );
            CREATE INDEX idx_partial ON partial_indexed (label)
            WHERE label IS NOT NULL;
            """
        )
        connection.commit()

    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    conn = Tortoise.get_connection("default")
    try:
        with pytest.raises(RuntimeError, match="expression index"):
            await Database._rebuild_table_without_columns(
                conn, "expr_indexed", ("campaign_id",)
            )
        with pytest.raises(RuntimeError, match="partial"):
            await Database._rebuild_table_without_columns(
                conn, "partial_indexed", ("campaign_id",)
            )
    finally:
        await Tortoise.close_connections()

    # The refusals happened before the destructive DDL: both tables are
    # untouched, campaign column and indexes intact.
    with closing(sqlite3.connect(db_path)) as connection:
        for table in ("expr_indexed", "partial_indexed"):
            columns = {
                row[1]
                for row in connection.execute(
                    f"PRAGMA table_info('{table}')"
                ).fetchall()
            }
            indexes = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    f"WHERE type = 'index' AND tbl_name = '{table}'"
                ).fetchall()
            }
            assert "campaign_id" in columns
            assert ("idx_expr" if table == "expr_indexed" else "idx_partial") in indexes


@pytest.mark.asyncio
async def test_contract_drop_rebuild_rolls_back_when_ddl_fails_mid_dance(
    tmp_path,
) -> None:
    """Value: protects=atomicity of the 021 table rebuild (a statement
    failure or killed process mid-dance must roll the whole dance back and
    leave the original table intact); fails_when=the mutation phase
    autocommits each statement so a failure between DROP TABLE and the
    rename-back orphans every row in the side table and the next startup
    silently loses them; why_new=the FK pragma toggle requires the rebuild
    to run outside in_transaction(), so atomicity must come from an explicit
    BEGIN...COMMIT; seam=none; no_claim=does not assert production table
    shapes."""
    await Tortoise.close_connections()
    db_path = tmp_path / "contract-drop-rollback.sqlite"
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript(
            """
            CREATE TABLE rollback_victim (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NULL,
                symbol TEXT NOT NULL
            );
            INSERT INTO rollback_victim (campaign_id, symbol)
            VALUES (NULL, 'A/USDT'), (NULL, 'B/USDT');
            """
        )
        connection.commit()

    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    conn = Tortoise.get_connection("default")
    original_execute = conn.execute_query

    async def failing_execute(query: str, *args: Any, **kwargs: Any):
        result = await original_execute(query, *args, **kwargs)
        # Simulate a failure (disk error, killed process) right after the
        # real drop commits its statement but before the rename-back.
        if "DROP TABLE" in query and "IF EXISTS" not in query:
            raise RuntimeError("simulated mid-ddl failure")
        return result

    conn.execute_query = failing_execute  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="simulated mid-ddl failure"):
            await Database._rebuild_table_without_columns(
                conn, "rollback_victim", ("campaign_id",)
            )
        # Foreign-key enforcement is restored even on the failure path.
        fk_state = (await conn.execute_query("PRAGMA foreign_keys"))[1]
        assert fk_state[0][0] == 1
    finally:
        await Tortoise.close_connections()

    with closing(sqlite3.connect(db_path)) as connection:
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info('rollback_victim')"
            ).fetchall()
        }
        rows = connection.execute(
            "SELECT symbol FROM rollback_victim ORDER BY id"
        ).fetchall()
        side_table = connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE name = 'rollback_victim_campaign_drop_rebuild'"
        ).fetchall()
    # The rollback restored the original state: the table is intact with its
    # rows and campaign column, and the side table is gone.
    assert "campaign_id" in columns
    assert [row[0] for row in rows] == ["A/USDT", "B/USDT"]
    assert side_table == []


@pytest.mark.asyncio
async def test_contract_drop_refuses_orphaned_rebuild_side_table(tmp_path) -> None:
    """Value: protects=the rows of a table whose 021 rebuild crashed between
    DROP TABLE and the rename-back (a non-atomic build committed each
    statement, so a kill in that window strands the rows in the side table);
    fails_when=the next startup treats the missing table as a silent no-op,
    applies the migration and loses the rows; why_new=the fail-closed
    refusal turns an unrecoverable silent loss into an actionable error that
    names the side table; seam=none; no_claim=does not assert production
    table shapes."""
    await Tortoise.close_connections()
    db_path = tmp_path / "contract-drop-orphan.sqlite"
    with closing(sqlite3.connect(db_path)) as connection:
        # The orphan state: the side table holds the rows and the original
        # table is missing — exactly what a crash between DROP TABLE and the
        # rename-back leaves behind.
        connection.executescript(
            """
            CREATE TABLE orphan_victim_campaign_drop_rebuild (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL
            );
            INSERT INTO orphan_victim_campaign_drop_rebuild (symbol)
            VALUES ('A/USDT'), ('B/USDT');
            """
        )
        connection.commit()

    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    conn = Tortoise.get_connection("default")
    try:
        with pytest.raises(RuntimeError, match="orphan_victim_campaign_drop_rebuild"):
            await Database._rebuild_table_without_columns(
                conn, "orphan_victim", ("campaign_id",)
            )
    finally:
        await Tortoise.close_connections()

    with closing(sqlite3.connect(db_path)) as connection:
        rows = connection.execute(
            "SELECT symbol FROM orphan_victim_campaign_drop_rebuild ORDER BY id"
        ).fetchall()
    # The refusal left the stranded rows in place for manual recovery.
    assert [row[0] for row in rows] == ["A/USDT", "B/USDT"]


@pytest.mark.asyncio
async def test_retire_rule_skips_only_missing_retired_rows() -> None:
    """After an applied prune, missing old rows stay retired.

    Rows that exist (even failed ones) are still retried, and newer
    versions migrate normally: the retire rule never masks a truly
    un-migrated step.
    """
    calls: list[str] = []

    async def no_op() -> None:
        return None

    async def retried() -> None:
        calls.append("retried")

    async def current() -> None:
        calls.append("current")

    failed_def = MigrationDefinition("002", "schema", "failed older migration", retried)
    # The database is pruned: the prune row is applied and one older
    # migration still sits as a failed row.
    await SchemaMigration.create(
        version=LEDGER_PRUNE_VERSION,
        phase="data",
        description="Prune applied ledger rows older than the MSV floor.",
        checksum="f" * 64,
        compatibility=EXPAND_ONLY_COMPATIBILITY,
        status=MIGRATION_STATUS_APPLIED,
    )
    await SchemaMigration.create(
        version="002",
        phase="schema",
        description="failed older migration",
        checksum=failed_def.checksum,
        compatibility=EXPAND_ONLY_COMPATIBILITY,
        status=MIGRATION_STATUS_FAILED,
    )

    await run_schema_migrations(
        (
            MigrationDefinition("001", "schema", "retired expansion", no_op),
            failed_def,
            MigrationDefinition("999", "schema", "current expansion", current),
        )
    )

    assert calls == ["retried", "current"]
    assert await SchemaMigration.filter(version="001").exists() is False
    assert (await SchemaMigration.get(version="002")).status == MIGRATION_STATUS_APPLIED
    assert await SchemaMigration.filter(version="999").exists()


@pytest.mark.asyncio
async def test_prune_keeps_full_history_without_floor_marker(
    _migration_database,
) -> None:
    """A pre-floor install (no floor marker) keeps its entire ledger."""
    await SchemaMigration.create(
        version="2026-07-28-001-open-trades-expand",
        phase="schema",
        description="Add backward-compatible open-trade runtime columns.",
        checksum="f" * 64,
        compatibility=EXPAND_ONLY_COMPATIBILITY,
        status=MIGRATION_STATUS_APPLIED,
    )
    await ConfigMigration.create(version=INERT_CONFIG_MIGRATION_ROW, backup_json="[]")

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._run_backfill_init_steps()

    versions = {row.version for row in await SchemaMigration.all()}
    assert "2026-07-28-001-open-trades-expand" in versions
    assert "2026-11-04-022-legacy-closed-trade-attribution" in versions
    # The prune row itself is recorded: the step ran and gated off.
    assert (
        await SchemaMigration.get(version=LEDGER_PRUNE_VERSION)
    ).status == MIGRATION_STATUS_APPLIED
    assert await ConfigMigration.filter(version=INERT_CONFIG_MIGRATION_ROW).exists()


@pytest.mark.asyncio
async def test_prune_deletes_pre_floor_rows_once_and_stays_put(
    _migration_database,
) -> None:
    """At the floor, the prune deletes older rows once and keeps live rows."""
    await ConfigMigration.create(version=FLOOR_CONFIG_MIGRATION_ROW, backup_json="[]")
    await ConfigMigration.create(
        version=SIGNAL_SETTINGS_MIGRATION_VERSION, backup_json="[]"
    )
    await ConfigMigration.create(version=INERT_CONFIG_MIGRATION_ROW, backup_json="[]")
    await SchemaMigration.create(
        version="2026-07-28-001-open-trades-expand",
        phase="schema",
        description="Add backward-compatible open-trade runtime columns.",
        checksum="f" * 64,
        compatibility=EXPAND_ONLY_COMPATIBILITY,
        status=MIGRATION_STATUS_APPLIED,
    )

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._run_backfill_init_steps()

    rows = await SchemaMigration.all()
    assert [row.version for row in rows] == [LEDGER_PRUNE_VERSION]
    assert rows[0].status == MIGRATION_STATUS_APPLIED
    # The live config rows survive; the inert pre-4.9 residue is gone.
    config_versions = {row.version for row in await ConfigMigration.all()}
    assert FLOOR_CONFIG_MIGRATION_ROW in config_versions
    assert SIGNAL_SETTINGS_MIGRATION_VERSION in config_versions
    assert INERT_CONFIG_MIGRATION_ROW not in config_versions

    # A second startup is byte-stable: the retire rule keeps the retired
    # 007/022 definitions from re-creating their rows.
    await database._run_backfill_init_steps()
    rows = await SchemaMigration.all()
    assert [row.version for row in rows] == [LEDGER_PRUNE_VERSION]
    assert {row.version for row in await ConfigMigration.all()} == config_versions


@pytest.mark.asyncio
async def test_prune_resumes_after_interruption(
    _migration_database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prune that dies before its applied save converges to the pruned state."""
    await ConfigMigration.create(version=FLOOR_CONFIG_MIGRATION_ROW, backup_json="[]")
    await SchemaMigration.create(
        version="2026-07-28-001-open-trades-expand",
        phase="schema",
        description="Add backward-compatible open-trade runtime columns.",
        checksum="f" * 64,
        compatibility=EXPAND_ONLY_COMPATIBILITY,
        status=MIGRATION_STATUS_APPLIED,
    )
    database = Database()
    database.db_url = f"sqlite://{_migration_database}"

    original_prune = Database._prune_legacy_ledger_rows
    attempts = 0

    async def interrupted_prune(self: Database) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("simulated ledger prune interruption")
        await original_prune(self)

    monkeypatch.setattr(Database, "_prune_legacy_ledger_rows", interrupted_prune)

    with pytest.raises(RuntimeError, match="restart.*resume safely"):
        await database._run_backfill_init_steps()
    # The failed prune is recorded and nothing was deleted.
    assert attempts == 1
    assert await SchemaMigration.filter(
        version=LEDGER_PRUNE_VERSION, status=MIGRATION_STATUS_FAILED
    ).exists()
    assert await SchemaMigration.filter(
        version="2026-07-28-001-open-trades-expand"
    ).exists()

    await database._run_backfill_init_steps()
    assert attempts == 2
    rows = await SchemaMigration.all()
    assert [row.version for row in rows] == [LEDGER_PRUNE_VERSION]
    assert rows[0].status == MIGRATION_STATUS_APPLIED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("interruption", "expected"),
    [(SystemExit, SystemExit), (OSError, RuntimeError)],
)
async def test_prune_commit_survives_interruption_before_runner_save(
    _migration_database, monkeypatch: pytest.MonkeyPatch, interruption, expected
) -> None:
    """A crash after pruning cannot replace the accumulation-era timestamp."""
    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._run_schema_init_steps()
    await SchemaMigration.filter(
        version="2026-10-17-009-accumulation-foundation"
    ).update(applied_at=datetime(2020, 1, 1, tzinfo=timezone.utc))
    await model.AccumulationActivation.create(symbol="BTC/USDC", account_scope="test")
    closed = await model.ClosedTrades.create(
        symbol="ETH/USDC", close_date="2021-01-01 00:00:00+00:00"
    )
    await ConfigMigration.create(version=FLOOR_CONFIG_MIGRATION_ROW, backup_json="[]")

    original_prune = Database._prune_legacy_ledger_rows

    async def crash_after_commit(self: Database) -> None:
        await original_prune(self)
        raise interruption("simulated crash after prune commit")

    monkeypatch.setattr(Database, "_prune_legacy_ledger_rows", crash_after_commit)
    with pytest.raises(expected):
        await database._run_backfill_init_steps()
    assert (await SchemaMigration.get(version=LEDGER_PRUNE_VERSION)).status == (
        MIGRATION_STATUS_APPLIED
    )

    monkeypatch.setattr(Database, "_prune_legacy_ledger_rows", original_prune)
    await database._run_schema_init_steps()
    await database._run_backfill_init_steps()
    await closed.refresh_from_db()
    assert closed.lifecycle_mode is None
    assert not await SchemaMigration.filter(
        version="2026-10-17-009-accumulation-foundation"
    ).exists()


@pytest.mark.asyncio
async def test_fresh_install_ledger_is_pruned_on_first_startup(
    _migration_database,
) -> None:
    """A fresh install marks the floor, migrates, and prunes in one boot."""
    # record_msv_floor_marker runs before the schema steps on a fresh DB.
    await ConfigMigration.create(version=FLOOR_CONFIG_MIGRATION_ROW, backup_json="[]")

    database = Database()
    database.db_url = f"sqlite://{_migration_database}"
    await database._run_schema_init_steps()
    await database._run_backfill_init_steps()

    rows = await SchemaMigration.all()
    # The pre-boundary rows are pruned in the same boot; the post-boundary
    # custody steps and the prune marker are the surviving history.
    assert {row.version for row in rows} == {
        "2026-11-30-022-accumulation-custody-expand",
        "2026-12-03-023-accumulation-custody-recognized-fees",
        "2026-12-04-024-accumulation-custody-review-revision",
        "2026-12-16-025-manual-order-schema",
        "2026-12-16-026-manual-order-exposure",
        "2026-12-26-027-csv-import-identity",
        LEDGER_PRUNE_VERSION,
    }
    assert all(row.status == MIGRATION_STATUS_APPLIED for row in rows)

    # The second startup keeps the pruned state: the retire rule holds the
    # retired schema and data definitions off the ledger.
    await database._run_schema_init_steps()
    await database._run_backfill_init_steps()
    rows = await SchemaMigration.all()
    assert {row.version for row in rows} == {
        "2026-11-30-022-accumulation-custody-expand",
        "2026-12-03-023-accumulation-custody-recognized-fees",
        "2026-12-04-024-accumulation-custody-review-revision",
        "2026-12-16-025-manual-order-schema",
        "2026-12-16-026-manual-order-exposure",
        "2026-12-26-027-csv-import-identity",
        LEDGER_PRUNE_VERSION,
    }


@pytest.mark.asyncio
async def test_custody_table_expand_migration_adds_missing_columns(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A custody ledger table in the pre-attestation shape is expanded in
    place on the first post-upgrade startup: the ordered migration ledger
    records the step, every row survives, and the new columns default."""
    await Tortoise.close_connections()
    db_path = tmp_path / "custody-expand.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    version = await model.StrategyVersion.create(
        strategy_slug="accumulation",
        version=1,
        ir_json="{}",
        validation_json="{}",
        explanation="fixture",
    )
    activation = await model.AccumulationActivation.create(
        symbol="BTC/USDC",
        account_scope="account-1",
        state="enabled",
        explicitly_paused=False,
        strategy_version=version,
    )
    row = await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="2.5",
        custody_fee_base="0.1",
        dust_tolerance="0.0003",
        state="active",
        ledger_json="[]",
    )
    connection = Tortoise.get_connection("default")
    # Downgrade the table to the exact shape every pre-upgrade install has.
    await connection.execute_script(
        "ALTER TABLE accumulation_custody DROP COLUMN key_scope_attested; "
        "ALTER TABLE accumulation_custody DROP COLUMN attested_at_ms; "
        "ALTER TABLE accumulation_custody DROP COLUMN cross_check_force; "
        "ALTER TABLE accumulation_custody DROP COLUMN recognized_fees_json; "
        "ALTER TABLE accumulation_custody DROP COLUMN cross_check_acknowledged_at_ms; "
        "ALTER TABLE accumulation_custody DROP COLUMN revision;"
    )
    _, columns = await connection.execute_query(
        "PRAGMA table_info('accumulation_custody')"
    )
    assert {c["name"] for c in columns} == {
        "id",
        "activation_id",
        "venue",
        "scope",
        "off_exchange_base",
        "custody_fee_base",
        "dust_tolerance",
        "last_seen_cursor",
        "state",
        "latched_since_ms",
        "ledger_json",
        "dust_tolerance_source",
        "last_cross_check",
        "last_cross_check_ms",
        "updated_at",
    }
    await Tortoise.close_connections()

    monkeypatch.setenv("MOONWALKER_DB_URL", f"sqlite://{db_path}")
    database = Database()
    await database.init()
    await database.shutdown()
    await Tortoise.close_connections()

    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    applied_022 = await SchemaMigration.filter(
        version="2026-11-30-022-accumulation-custody-expand"
    )
    assert len(applied_022) == 1
    applied_023 = await SchemaMigration.filter(
        version="2026-12-03-023-accumulation-custody-recognized-fees"
    )
    assert len(applied_023) == 1
    applied_024 = await SchemaMigration.filter(
        version="2026-12-04-024-accumulation-custody-review-revision"
    )
    assert len(applied_024) == 1
    updated = await model.AccumulationCustody.get(id=row.id)
    assert updated.off_exchange_base == "2.5"
    assert updated.key_scope_attested is False
    assert updated.attested_at_ms is None
    assert updated.cross_check_force is False
    assert updated.recognized_fees_json == "[]"
    assert updated.cross_check_acknowledged_at_ms is None
    # The pre-revision counter starts from a fresh zero on every row.
    assert updated.revision == 0
    await Tortoise.close_connections()
