import os
import sqlite3

import pytest
from service.infra.database import (
    Database,
    _build_sqlite_corruption_message,
    _extract_added_column_names,
    _extract_corrupted_index_name,
    _extract_corrupted_index_names,
    _integrity_check_is_clean,
    _plan_additive_column_statements,
)
from service.infra.schema_migrations import MigrationDefinition
from service.infra.sqlite_timestamps import coerce_timestamp_like_to_ms
from tortoise import Tortoise


async def _noop(*_args, **_kwargs) -> None:
    return None


async def _run_migration_callbacks(
    migrations: tuple[MigrationDefinition, ...],
) -> None:
    for migration in migrations:
        await migration.apply()


class _FakeConnection:
    def __init__(
        self,
        rows: list[tuple[str]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self._rows = rows or []
        self._error = error
        self.queries: list[str] = []

    async def execute_query(self, query: str) -> tuple[int, list[tuple[str]]]:
        self.queries.append(query)
        if self._error is not None:
            raise self._error
        return len(self._rows), self._rows


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (
            [
                "row 1 missing from index idx_trades_deal_id_88bd51",
                "row 2 missing from index idx_trades_deal_id_88bd51",
            ],
            "idx_trades_deal_id_88bd51",
        ),
        (
            [
                "row 1 missing from index idx_trades_deal_id_88bd51",
                "row 2 missing from index idx_other",
            ],
            None,
        ),
        (["*** in database main ***\nPage 5 is never used"], None),
    ],
)
def test_extract_corrupted_index_name_detects_index_only_corruption(
    messages: list[str],
    expected: str | None,
) -> None:
    assert _extract_corrupted_index_name(messages) == expected


def test_extract_corrupted_index_names_detects_multi_index_corruption() -> None:
    assert _extract_corrupted_index_names(
        [
            "row 1 missing from index idx_trades_campaign_id",
            "row 2 missing from index idx_tradeexecutions_campaign_id",
        ]
    ) == [
        "idx_tradeexecutions_campaign_id",
        "idx_trades_campaign_id",
    ]


def test_integrity_check_is_clean_only_for_ok_messages() -> None:
    assert _integrity_check_is_clean(["ok"]) is True
    assert _integrity_check_is_clean([]) is False
    assert _integrity_check_is_clean(["row 1 missing from index idx_trades"]) is False


def test_plan_additive_column_statements_skips_existing_columns() -> None:
    statements = _plan_additive_column_statements(
        "opentrades",
        {"sold_amount", "unsellable_reason"},
        (
            ("sold_amount", "REAL NOT NULL DEFAULT 0.0"),
            ("sold_proceeds", "REAL NOT NULL DEFAULT 0.0"),
            ("unsellable_reason", "TEXT NULL"),
        ),
    )

    assert statements == [
        "ALTER TABLE opentrades ADD COLUMN sold_proceeds REAL NOT NULL DEFAULT 0.0;"
    ]
    assert _extract_added_column_names(statements) == ["sold_proceeds"]


def test_build_sqlite_corruption_message_prefers_reindex_guidance() -> None:
    message = _build_sqlite_corruption_message(
        "/tmp/broken.sqlite",
        [
            "row 1 missing from index idx_trades_deal_id_88bd51",
            "row 2 missing from index idx_trades_deal_id_88bd51",
        ],
    )

    assert "SQLite index corruption detected in /tmp/broken.sqlite" in message
    assert "REINDEX idx_trades_deal_id_88bd51; PRAGMA integrity_check;" in message


def test_build_sqlite_corruption_message_falls_back_to_generic_guidance() -> None:
    message = _build_sqlite_corruption_message(
        "/tmp/broken.sqlite",
        ["*** in database main ***\nPage 5 is never used"],
    )

    assert message == (
        "SQLite corruption detected in /tmp/broken.sqlite. "
        "Moonwalker cannot safely continue. "
        "Run `sqlite3 /tmp/broken.sqlite 'PRAGMA integrity_check;'` "
        "and restore from a known-good backup or recover the "
        "database before restarting."
    )


def test_build_sqlite_corruption_message_uses_full_reindex_for_multi_index_damage() -> (
    None
):
    message = _build_sqlite_corruption_message(
        "/tmp/broken.sqlite",
        [
            "row 1 missing from index idx_trades_campaign_id",
            "row 2 missing from index idx_tradeexecutions_campaign_id",
        ],
    )

    assert "SQLite index corruption detected in /tmp/broken.sqlite" in message
    assert "REINDEX; PRAGMA integrity_check;" in message


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("120000", 120_000),
        ("1712345678", 1_712_345_678_000),
        ("1712345678901", 1_712_345_678_901),
    ],
)
def test_coerce_timestamp_like_to_ms_normalizes_numeric_string_ranges(
    value: str,
    expected: int,
) -> None:
    assert coerce_timestamp_like_to_ms(value) == expected


@pytest.mark.asyncio
async def test_run_sqlite_integrity_check_returns_empty_for_non_sqlite_db() -> None:
    database = Database()
    database.db_url = "postgres://moonwalker"

    assert await database._run_sqlite_integrity_check() == []


@pytest.mark.asyncio
async def test_run_sqlite_integrity_check_returns_trimmed_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    database.db_url = "sqlite:///tmp/broken.sqlite"
    connection = _FakeConnection(
        rows=[
            (" row 1 missing from index idx_trades_deal_id_88bd51 ",),
            ("",),
            ("row 2 missing from index idx_trades_deal_id_88bd51",),
        ]
    )

    monkeypatch.setattr(
        "service.infra.database.Tortoise.get_connection",
        lambda *_args, **_kwargs: connection,
    )

    assert await database._run_sqlite_integrity_check() == [
        "row 1 missing from index idx_trades_deal_id_88bd51",
        "row 2 missing from index idx_trades_deal_id_88bd51",
    ]
    assert connection.queries == ["PRAGMA integrity_check"]


@pytest.mark.asyncio
async def test_run_sqlite_integrity_check_accepts_startup_table_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    database.db_url = "sqlite:///tmp/healthy.sqlite"
    connection = _FakeConnection(rows=[("ok",)])

    monkeypatch.setattr(
        "service.infra.database.Tortoise.get_connection",
        lambda *_args, **_kwargs: connection,
    )

    assert await database._run_sqlite_integrity_check(["trades", "opentrades"]) == [
        "ok",
        "ok",
    ]
    assert connection.queries == [
        "PRAGMA integrity_check('trades')",
        "PRAGMA integrity_check('opentrades')",
    ]


@pytest.mark.asyncio
async def test_run_sqlite_integrity_check_returns_ok_for_healthy_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    database.db_url = "sqlite:///tmp/healthy.sqlite"

    monkeypatch.setattr(
        "service.infra.database.Tortoise.get_connection",
        lambda *_args, **_kwargs: _FakeConnection(rows=[("ok",)]),
    )

    assert await database._run_sqlite_integrity_check() == ["ok"]


@pytest.mark.asyncio
async def test_run_sqlite_integrity_check_returns_empty_when_query_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    database.db_url = "sqlite:///tmp/broken.sqlite"

    monkeypatch.setattr(
        "service.infra.database.Tortoise.get_connection",
        lambda *_args, **_kwargs: _FakeConnection(
            error=RuntimeError("integrity check unavailable")
        ),
    )

    assert await database._run_sqlite_integrity_check() == []


@pytest.mark.asyncio
async def test_database_init_surfaces_actionable_sqlite_corruption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    monkeypatch.setenv("MOONWALKER_DB_URL", "sqlite:///tmp/broken.sqlite")

    async def fake_tortoise_init(*_args, **_kwargs) -> object:
        return object()

    async def raise_malformed(*_args, **_kwargs) -> None:
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr("service.infra.database.Tortoise.init", fake_tortoise_init)
    monkeypatch.setattr("service.infra.database.Tortoise.generate_schemas", _noop)
    monkeypatch.setattr(
        "service.infra.database.bootstrap_sqlite_migration_ledger",
        _noop,
    )
    monkeypatch.setattr(
        "service.infra.database.run_schema_migrations",
        _run_migration_callbacks,
    )
    monkeypatch.setattr(Database, "_apply_sqlite_pragmas", _noop)
    monkeypatch.setattr(Database, "_assert_no_orphaned_campaign_rebuild_tables", _noop)
    monkeypatch.setattr(Database, "_ensure_open_trades_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_trade_ledger_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_upnl_history_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_ai_trust_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_indexes", _noop)
    monkeypatch.setattr(Database, "_ensure_strategy_history_index", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_lifecycle_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_accounting_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_strategy_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_return_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_initial_entry_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_trade_cost_provenance", _noop)
    monkeypatch.setattr(Database, "_ensure_closed_trade_mode", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_history_revision", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_contributions", _noop)
    monkeypatch.setattr(Database, "_ensure_manual_stop_valuation", _noop)
    monkeypatch.setattr(Database, "_drop_legacy_campaign_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_custody_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_custody_recognized_fees", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_custody_review_revision", _noop)
    monkeypatch.setattr(Database, "_ensure_manual_limit_order_columns", _noop)
    # The 026 exposure migration callback (pinned by
    # test_manual_orders_exposure.py); the raising=False stub keeps this
    # regression green until the registry carries 026.
    monkeypatch.setattr(
        Database, "_ensure_manual_limit_order_filled_column", _noop, raising=False
    )
    monkeypatch.setattr(Database, "_ensure_csv_import_identity", _noop, raising=False)
    monkeypatch.setattr(Database, "_repair_index_only_corruption_if_needed", _noop)
    monkeypatch.setattr(Database, "_backfill_trade_ledger_rows", raise_malformed)
    monkeypatch.setattr(Database, "_backfill_trade_replay_candles", _noop)
    monkeypatch.setattr(Database, "_run_sqlite_integrity_check", _noop)

    with pytest.raises(
        RuntimeError, match="SQLite corruption detected in /tmp/broken.sqlite"
    ):
        await database.init()


@pytest.mark.asyncio
async def test_database_init_reraises_non_corruption_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    monkeypatch.setenv("MOONWALKER_DB_URL", "sqlite:///tmp/healthy.sqlite")

    async def fake_tortoise_init(*_args, **_kwargs) -> object:
        return object()

    async def raise_generic(*_args, **_kwargs) -> None:
        raise RuntimeError("generic init failure")

    monkeypatch.setattr("service.infra.database.Tortoise.init", fake_tortoise_init)
    monkeypatch.setattr("service.infra.database.Tortoise.generate_schemas", _noop)
    monkeypatch.setattr(
        "service.infra.database.bootstrap_sqlite_migration_ledger",
        _noop,
    )
    monkeypatch.setattr(
        "service.infra.database.run_schema_migrations",
        _run_migration_callbacks,
    )
    monkeypatch.setattr(Database, "_apply_sqlite_pragmas", _noop)
    monkeypatch.setattr(Database, "_assert_no_orphaned_campaign_rebuild_tables", _noop)
    monkeypatch.setattr(Database, "_ensure_open_trades_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_trade_ledger_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_upnl_history_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_ai_trust_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_indexes", _noop)
    monkeypatch.setattr(Database, "_ensure_strategy_history_index", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_lifecycle_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_accounting_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_strategy_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_return_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_initial_entry_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_trade_cost_provenance", _noop)
    monkeypatch.setattr(Database, "_ensure_closed_trade_mode", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_history_revision", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_contributions", _noop)
    monkeypatch.setattr(Database, "_ensure_manual_stop_valuation", _noop)
    monkeypatch.setattr(Database, "_drop_legacy_campaign_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_custody_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_custody_recognized_fees", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_custody_review_revision", _noop)
    monkeypatch.setattr(Database, "_ensure_manual_limit_order_columns", _noop)
    # The 026 exposure migration callback (pinned by
    # test_manual_orders_exposure.py); the raising=False stub keeps this
    # regression green until the registry carries 026.
    monkeypatch.setattr(
        Database, "_ensure_manual_limit_order_filled_column", _noop, raising=False
    )
    monkeypatch.setattr(Database, "_ensure_csv_import_identity", _noop, raising=False)
    monkeypatch.setattr(Database, "_repair_index_only_corruption_if_needed", _noop)
    monkeypatch.setattr(Database, "_backfill_trade_ledger_rows", raise_generic)
    monkeypatch.setattr(Database, "_backfill_trade_replay_candles", _noop)

    with pytest.raises(RuntimeError, match="generic init failure"):
        await database.init()


@pytest.mark.asyncio
async def test_database_init_surfaces_index_rebuild_guidance_for_index_only_corruption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    monkeypatch.setenv("MOONWALKER_DB_URL", "sqlite:///tmp/broken.sqlite")

    async def fake_tortoise_init(*_args, **_kwargs) -> object:
        return object()

    async def raise_malformed(*_args, **_kwargs) -> None:
        raise sqlite3.DatabaseError("database disk image is malformed")

    async def fake_integrity_check(*_args, **_kwargs) -> list[str]:
        return [
            "row 1 missing from index idx_trades_deal_id_88bd51",
            "row 2 missing from index idx_trades_deal_id_88bd51",
        ]

    monkeypatch.setattr("service.infra.database.Tortoise.init", fake_tortoise_init)
    monkeypatch.setattr("service.infra.database.Tortoise.generate_schemas", _noop)
    monkeypatch.setattr(
        "service.infra.database.bootstrap_sqlite_migration_ledger",
        _noop,
    )
    monkeypatch.setattr(
        "service.infra.database.run_schema_migrations",
        _run_migration_callbacks,
    )
    monkeypatch.setattr(Database, "_apply_sqlite_pragmas", _noop)
    monkeypatch.setattr(Database, "_assert_no_orphaned_campaign_rebuild_tables", _noop)
    monkeypatch.setattr(Database, "_ensure_open_trades_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_trade_ledger_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_upnl_history_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_ai_trust_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_indexes", _noop)
    monkeypatch.setattr(Database, "_ensure_strategy_history_index", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_lifecycle_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_accounting_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_strategy_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_return_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_initial_entry_schema", _noop)
    monkeypatch.setattr(Database, "_ensure_trade_cost_provenance", _noop)
    monkeypatch.setattr(Database, "_ensure_closed_trade_mode", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_history_revision", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_contributions", _noop)
    monkeypatch.setattr(Database, "_ensure_manual_stop_valuation", _noop)
    monkeypatch.setattr(Database, "_drop_legacy_campaign_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_custody_columns", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_custody_recognized_fees", _noop)
    monkeypatch.setattr(Database, "_ensure_accumulation_custody_review_revision", _noop)
    monkeypatch.setattr(Database, "_ensure_manual_limit_order_columns", _noop)
    # The 026 exposure migration callback (pinned by
    # test_manual_orders_exposure.py); the raising=False stub keeps this
    # regression green until the registry carries 026.
    monkeypatch.setattr(
        Database, "_ensure_manual_limit_order_filled_column", _noop, raising=False
    )
    monkeypatch.setattr(Database, "_ensure_csv_import_identity", _noop, raising=False)
    monkeypatch.setattr(Database, "_repair_index_only_corruption_if_needed", _noop)
    monkeypatch.setattr(Database, "_backfill_trade_ledger_rows", raise_malformed)
    monkeypatch.setattr(Database, "_backfill_trade_replay_candles", _noop)
    monkeypatch.setattr(Database, "_run_sqlite_integrity_check", fake_integrity_check)

    with pytest.raises(
        RuntimeError,
        match=(
            "SQLite index corruption detected in /tmp/broken.sqlite "
            r"\(idx_trades_deal_id_88bd51\)"
        ),
    ) as exc_info:
        await database.init()

    assert "REINDEX idx_trades_deal_id_88bd51; PRAGMA integrity_check;" in str(
        exc_info.value
    )


@pytest.mark.asyncio
async def test_database_init_runs_schema_steps_before_trade_ledger_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    calls: list[str] = []
    monkeypatch.setenv("MOONWALKER_DB_URL", "sqlite:///tmp/healthy.sqlite")

    async def fake_tortoise_init(*_args, **_kwargs) -> object:
        calls.append("tortoise_init")
        return object()

    async def fake_generate_schemas(*_args, **_kwargs) -> None:
        calls.append("generate_schemas")

    def _record(name: str):
        async def _step(*_args, **_kwargs) -> None:
            calls.append(name)

        return _step

    monkeypatch.setattr("service.infra.database.Tortoise.init", fake_tortoise_init)
    monkeypatch.setattr(
        "service.infra.database.Tortoise.generate_schemas", fake_generate_schemas
    )
    monkeypatch.setattr(
        "service.infra.database.bootstrap_sqlite_migration_ledger",
        _record("bootstrap_migration_ledger"),
    )
    monkeypatch.setattr(
        "service.infra.database.run_schema_migrations",
        _run_migration_callbacks,
    )
    monkeypatch.setattr(Database, "_apply_sqlite_pragmas", _record("apply_pragmas"))
    monkeypatch.setattr(
        Database,
        "_assert_no_orphaned_campaign_rebuild_tables",
        _record("assert_no_orphaned_campaign_rebuilds"),
    )
    monkeypatch.setattr(
        Database, "_ensure_open_trades_columns", _record("ensure_open_trades_columns")
    )
    monkeypatch.setattr(
        Database, "_ensure_trade_ledger_columns", _record("ensure_trade_ledger_columns")
    )
    monkeypatch.setattr(
        Database, "_ensure_upnl_history_columns", _record("ensure_upnl_history_columns")
    )
    monkeypatch.setattr(
        Database, "_ensure_ai_trust_columns", _record("ensure_ai_trust_columns")
    )
    monkeypatch.setattr(Database, "_ensure_indexes", _record("ensure_indexes"))
    monkeypatch.setattr(
        Database,
        "_ensure_strategy_history_index",
        _record("ensure_strategy_history_index"),
    )
    monkeypatch.setattr(
        Database,
        "_repair_index_only_corruption_if_needed",
        _record("repair_index_only_corruption_if_needed"),
    )
    monkeypatch.setattr(
        Database, "_backfill_trade_ledger_rows", _record("backfill_trade_ledger_rows")
    )
    monkeypatch.setattr(
        Database, "_ensure_accumulation_schema", _record("ensure_accumulation_schema")
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_lifecycle_schema",
        _record("ensure_accumulation_lifecycle_schema"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_accounting_schema",
        _record("ensure_accumulation_accounting_schema"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_strategy_schema",
        _record("ensure_accumulation_strategy_schema"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_return_schema",
        _record("ensure_accumulation_return_schema"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_initial_entry_schema",
        _record("ensure_accumulation_initial_entry_schema"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_trade_cost_provenance",
        _record("ensure_trade_cost_provenance"),
    )
    monkeypatch.setattr(
        Database, "_ensure_closed_trade_mode", _record("ensure_closed_trade_mode")
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_history_revision",
        _record("ensure_accumulation_history_revision"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_contributions",
        _record("ensure_accumulation_contributions"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_manual_stop_valuation",
        _record("ensure_manual_stop_valuation"),
    )
    monkeypatch.setattr(
        Database,
        "_drop_legacy_campaign_columns",
        _record("drop_legacy_campaign_columns"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_custody_columns",
        _record("ensure_accumulation_custody_columns"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_custody_recognized_fees",
        _record("ensure_accumulation_custody_recognized_fees"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_accumulation_custody_review_revision",
        _record("ensure_accumulation_custody_review_revision"),
    )
    monkeypatch.setattr(
        Database,
        "_ensure_manual_limit_order_columns",
        _record("ensure_manual_limit_order_columns"),
    )
    # The 026 exposure migration callback (pinned by
    # test_manual_orders_exposure.py): the raising=False stub is inert until
    # the registry carries 026, so this pinned sequence is the expected RED
    # until the IMPL hat registers the callback.
    monkeypatch.setattr(
        Database,
        "_ensure_manual_limit_order_filled_column",
        _record("ensure_manual_limit_order_filled_column"),
        raising=False,
    )
    monkeypatch.setattr(
        Database,
        "_ensure_csv_import_identity",
        _record("ensure_csv_import_identity"),
        raising=False,
    )
    monkeypatch.setattr(
        Database,
        "_attribute_legacy_closed_trade_modes",
        _record("attribute_legacy_closed_trade_modes"),
    )
    monkeypatch.setattr(
        Database,
        "_prune_legacy_ledger_rows",
        _record("prune_legacy_ledger_rows"),
    )
    await database.init()

    assert calls == [
        "tortoise_init",
        "apply_pragmas",
        "bootstrap_migration_ledger",
        "assert_no_orphaned_campaign_rebuilds",
        "generate_schemas",
        "ensure_open_trades_columns",
        "ensure_trade_ledger_columns",
        "ensure_upnl_history_columns",
        "ensure_ai_trust_columns",
        "ensure_indexes",
        "ensure_trade_ledger_columns",
        "ensure_strategy_history_index",
        "ensure_accumulation_schema",
        "ensure_accumulation_lifecycle_schema",
        "ensure_accumulation_accounting_schema",
        "ensure_accumulation_strategy_schema",
        "ensure_accumulation_return_schema",
        "ensure_accumulation_initial_entry_schema",
        "ensure_trade_ledger_columns",
        "ensure_trade_cost_provenance",
        "ensure_closed_trade_mode",
        "ensure_accumulation_history_revision",
        "ensure_accumulation_contributions",
        "ensure_manual_stop_valuation",
        "drop_legacy_campaign_columns",
        "ensure_accumulation_custody_columns",
        "ensure_accumulation_custody_recognized_fees",
        "ensure_accumulation_custody_review_revision",
        "ensure_manual_limit_order_columns",
        "ensure_manual_limit_order_filled_column",
        "ensure_csv_import_identity",
        "repair_index_only_corruption_if_needed",
        "backfill_trade_ledger_rows",
        "attribute_legacy_closed_trade_modes",
        "prune_legacy_ledger_rows",
    ]


@pytest.mark.asyncio
async def test_repair_index_only_corruption_reindexes_until_integrity_is_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    database.db_url = "sqlite:///tmp/broken.sqlite"
    quick_runs = iter([["ok"], ["ok"]])
    integrity_runs = iter(
        [
            [
                "row 1 missing from index idx_trades_campaign_id",
                "row 2 missing from index idx_tradeexecutions_campaign_id",
            ],
            ["ok"],
        ]
    )
    calls: list[str] = []

    async def fake_quick_check(*_args, **_kwargs) -> list[str]:
        calls.append("quick_check")
        return next(quick_runs)

    async def fake_integrity_check(
        _self, table_names=None, *_args, **_kwargs
    ) -> list[str]:
        calls.append("integrity_check")
        assert table_names is None
        return next(integrity_runs)

    async def fake_reindex(*_args, **_kwargs) -> None:
        calls.append("reindex")

    monkeypatch.setattr(Database, "_run_sqlite_quick_check", fake_quick_check)
    monkeypatch.setattr(Database, "_run_sqlite_integrity_check", fake_integrity_check)
    monkeypatch.setattr(Database, "_reindex_sqlite_database", fake_reindex)

    await database._repair_index_only_corruption_if_needed()

    assert calls == [
        "quick_check",
        "integrity_check",
        "reindex",
        "quick_check",
        "integrity_check",
    ]


@pytest.mark.asyncio
async def test_repair_index_only_corruption_raises_for_generic_damage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    database.db_url = "sqlite:///tmp/broken.sqlite"

    async def fake_quick_check(*_args, **_kwargs) -> list[str]:
        return ["*** in database main ***\nPage 5 is never used"]

    monkeypatch.setattr(Database, "_run_sqlite_quick_check", fake_quick_check)

    with pytest.raises(
        RuntimeError, match="SQLite corruption detected in /tmp/broken.sqlite"
    ):
        await database._repair_index_only_corruption_if_needed()


@pytest.mark.asyncio
async def test_background_replay_backfill_runs_after_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    database.db_url = "sqlite:///tmp/healthy.sqlite"
    calls: list[str] = []

    async def fake_backfill(*_args, **_kwargs) -> None:
        calls.append("backfill_trade_replay_candles")

    monkeypatch.setattr(Database, "_backfill_trade_replay_candles", fake_backfill)

    await database.backfill_trade_replay_candles_if_needed()

    assert calls == ["backfill_trade_replay_candles"]


@pytest.mark.asyncio
async def test_background_replay_backfill_allows_missing_archive_exchange_repair(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model
    import service.infra.database as database_module

    captured_kwargs: list[dict[str, object]] = []

    async def fake_archive_replay_candles_for_deal(
        deal_id: str,
        symbol: str,
        *,
        open_date,
        close_date,
        allow_missing_archive_exchange_repair: bool = False,
        allow_live_snapshot_exchange_repair: bool = False,
        conn=None,
    ) -> int:
        captured_kwargs.append(
            {
                "deal_id": deal_id,
                "symbol": symbol,
                "open_date": open_date,
                "close_date": close_date,
                "allow_missing_archive_exchange_repair": (
                    allow_missing_archive_exchange_repair
                ),
                "allow_live_snapshot_exchange_repair": (
                    allow_live_snapshot_exchange_repair
                ),
                "conn": conn,
            }
        )
        return 4

    monkeypatch.setattr(
        database_module,
        "archive_replay_candles_for_deal",
        fake_archive_replay_candles_for_deal,
    )

    await model.ClosedTrades.create(
        symbol="ABC/USDT",
        deal_id="6f6f6f6f-6666-4444-8888-666666666666",
        open_date="0",
        close_date="43200000",
    )

    database = Database()
    database.db_url = f"sqlite://{db_path}"

    await database._backfill_trade_replay_candles()

    assert captured_kwargs == [
        {
            "deal_id": "6f6f6f6f-6666-4444-8888-666666666666",
            "symbol": "ABC/USDT",
            "open_date": "0",
            "close_date": "43200000",
            "allow_missing_archive_exchange_repair": True,
            "allow_live_snapshot_exchange_repair": True,
            "conn": None,
        }
    ]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_background_replay_backfill_does_not_raise_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = Database()
    database.db_url = "sqlite:///tmp/healthy.sqlite"

    async def raise_failure(*_args, **_kwargs) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(Database, "_backfill_trade_replay_candles", raise_failure)

    await database.backfill_trade_replay_candles_if_needed()


@pytest.mark.asyncio
async def test_database_init_msv_preflight_records_baseline_and_is_report_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Value: protects=MSV preflight wiring in Database.init (baseline recorded
    before any migration callback, the floor marker recorded before the schema
    step for a fresh install, and a preflight failure never blocks startup);
    fails_when=a preflight exception aborts init or the baseline is not recorded
    for the reporting surface; why_new=the init ordering test records the
    migration steps but never exercises the preflight seam; seam=none;
    no_claim=does not assert warning-log wording."""
    from service.infra.msv import (
        evaluate_msv_baseline,
        get_msv_baseline,
        set_msv_baseline,
    )

    recorded: list[str] = []
    fresh_baseline = evaluate_msv_baseline(False, False)

    async def record_preflight() -> object:
        recorded.append("preflight")
        set_msv_baseline(fresh_baseline)
        return fresh_baseline

    async def fake_tortoise_init(*_args, **_kwargs) -> object:
        recorded.append("tortoise_init")
        return object()

    def _record(name: str):
        async def _step(*_args, **_kwargs) -> None:
            recorded.append(name)

        return _step

    monkeypatch.setenv("MOONWALKER_DB_URL", "sqlite:///tmp/msv-preflight.sqlite")
    monkeypatch.setattr("service.infra.database.Tortoise.init", fake_tortoise_init)
    monkeypatch.setattr(
        "service.infra.database.Tortoise.generate_schemas", _record("generate_schemas")
    )
    monkeypatch.setattr(
        "service.infra.database.bootstrap_sqlite_migration_ledger",
        _record("bootstrap_migration_ledger"),
    )
    monkeypatch.setattr(Database, "_apply_sqlite_pragmas", _record("apply_pragmas"))
    monkeypatch.setattr(
        Database,
        "_assert_no_orphaned_campaign_rebuild_tables",
        _record("assert_no_orphaned_campaign_rebuilds"),
    )
    monkeypatch.setattr(Database, "_run_schema_init_steps", _record("schema_steps"))
    monkeypatch.setattr(
        Database, "_repair_index_only_corruption_if_needed", _record("repair")
    )
    monkeypatch.setattr(Database, "_run_backfill_init_steps", _record("backfill"))
    monkeypatch.setattr("service.infra.database.preflight_msv", record_preflight)
    monkeypatch.setattr(
        "service.infra.database.record_msv_floor_marker", _record("record_floor_marker")
    )

    try:
        await Database().init()

        assert recorded == [
            "tortoise_init",
            "apply_pragmas",
            "bootstrap_migration_ledger",
            "assert_no_orphaned_campaign_rebuilds",
            "generate_schemas",
            "preflight",
            "record_floor_marker",
            "schema_steps",
            "repair",
            "backfill",
        ]
        assert get_msv_baseline() is fresh_baseline

        async def failing_preflight() -> object:
            raise RuntimeError("simulated ledger read failure")

        monkeypatch.setattr("service.infra.database.preflight_msv", failing_preflight)
        phase_b: list[str] = []

        def _record_b(name: str):
            async def _step_b(*_args, **_kwargs) -> None:
                phase_b.append(name)

            return _step_b

        monkeypatch.setattr(
            Database, "_run_schema_init_steps", _record_b("schema_steps")
        )
        monkeypatch.setattr(
            Database,
            "_repair_index_only_corruption_if_needed",
            _record_b("repair"),
        )
        monkeypatch.setattr(Database, "_run_backfill_init_steps", _record_b("backfill"))
        await Database().init()
        assert phase_b == ["schema_steps", "repair", "backfill"]
    finally:
        set_msv_baseline(None)


@pytest.mark.asyncio
async def test_backfill_trade_ledger_rows_keeps_execution_history_complete(
    tmp_path,
) -> None:
    """Value: protects=retired has_legacy_partial backfill guard (an open deal
    with a partial sell keeps execution_history_complete);
    fails_when=migration 007 downgrades a partially-sold open trade to
    execution_history_complete=False; why_new=existing fixture rows carry
    sold_amount=0, so the retired branch is never discriminated; seam=none;
    no_claim=does not assert execution-ledger row content."""
    import model

    db_path = tmp_path / "partial-sell-backfill.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1714726800000",
            ordersize=100.0,
            fee=0.1,
            precision=8,
            amount=1.0,
            amount_fee=0.0,
            price=100.0,
            symbol="BTC/USDC",
            orderid="legacy-buy-1",
            bot="legacy_asap",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            direction="long",
            side="buy",
        )
        await model.OpenTrades.create(symbol="BTC/USDC", sold_amount=2.5)

        database = Database()
        database.db_url = f"sqlite://{db_path}"
        await database._backfill_trade_ledger_rows()

        open_trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert open_trade.execution_history_complete is True
        assert open_trade.deal_id
        trade = await model.Trades.get(orderid="legacy-buy-1")
        assert trade.deal_id == open_trade.deal_id
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_database_init_refuses_orphaned_campaign_rebuild_side_table(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A side table left by a crashed, non-atomic 021 rebuild must abort
    startup BEFORE generate_schemas recreates the missing table empty:
    after recreation the migration would no-op silently and the stranded
    rows would be lost."""
    db_path = tmp_path / "orphan-init.sqlite"
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE opentrades_campaign_drop_rebuild (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL
        );
        INSERT INTO opentrades_campaign_drop_rebuild (symbol)
        VALUES ('A/USDT'), ('B/USDT');
        """
    )
    con.commit()
    con.close()

    database = Database()
    monkeypatch.setenv("MOONWALKER_DB_URL", f"sqlite://{db_path}")

    schemas_called = False

    async def fake_generate_schemas(*_args: object, **_kwargs: object) -> None:
        nonlocal schemas_called
        schemas_called = True

    monkeypatch.setattr(
        "service.infra.database.Tortoise.generate_schemas", fake_generate_schemas
    )

    with pytest.raises(RuntimeError, match="opentrades_campaign_drop_rebuild"):
        await database.init()

    # The refusal happens before schema generation: the original table was
    # never recreated and the stranded rows are left intact for recovery.
    assert schemas_called is False
    con = sqlite3.connect(db_path)
    recreated = con.execute(
        "SELECT name FROM sqlite_master WHERE name = 'opentrades'"
    ).fetchall()
    rows = con.execute(
        "SELECT symbol FROM opentrades_campaign_drop_rebuild ORDER BY id"
    ).fetchall()
    con.close()
    assert recreated == []
    assert [row[0] for row in rows] == ["A/USDT", "B/USDT"]
    await Tortoise.close_connections()
