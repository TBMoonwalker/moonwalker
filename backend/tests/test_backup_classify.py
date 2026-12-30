"""Regression tests for the read-only backup classification preview.

The classifier is a collect-all projection of the restore's own validation
primitives; these fixtures pin every finding code and the classification
summary against actual payload shapes.
"""

import copy
import json

from service.operations.backup import (
    RECOVERY_MANIFEST_DISPOSITION,
    RECOVERY_MANIFEST_SCHEMA_VERSION,
    TRADE_TABLE_MODELS,
    BackupService,
)


def _empty_trade_data() -> dict:
    return {table_name: [] for table_name in TRADE_TABLE_MODELS}


def _config_payload(rows: list[dict]) -> dict:
    return {"schema_version": 3, "config": rows}


def _full_payload(config_rows: list[dict], trade_data: dict | None = None) -> dict:
    payload = _config_payload(config_rows)
    payload["trade_data"] = (
        trade_data if trade_data is not None else _empty_trade_data()
    )
    return payload


def _row(key: str, value: str | bool, value_type: str) -> dict:
    return {"key": key, "value": value, "value_type": value_type}


def _finding_codes(result: dict) -> list[str]:
    return [finding["code"] for finding in result["findings"]]


def _finding_by_code(result: dict, code: str) -> dict | None:
    return next((f for f in result["findings"] if f["code"] == code), None)


def _sealed_manifest(intents: list[dict]) -> dict:
    body = {
        "schema_version": RECOVERY_MANIFEST_SCHEMA_VERSION,
        "disposition": RECOVERY_MANIFEST_DISPOSITION,
        "intents": intents,
    }
    return {**body, "sha256": BackupService._recovery_manifest_digest(body)}


def test_classify_reports_pre_4_9_bridge_keys_as_blocking() -> None:
    """Pre-4.9 bridge keys mirror the restore refusal with the replacement."""
    result = BackupService().classify_backup(
        _config_payload(
            [
                _row("timezone", "UTC", "str"),
                _row("trade_lifecycle_mode", "classic_dca", "str"),
                _row("dynamic_dca", True, "bool"),
            ]
        ),
        restore_trade_data=False,
    )

    classification = result["classification"]
    assert classification["trade_mode_era"] == "legacy_unspecified"
    assert "pre_4_9_bridge_keys" not in classification
    assert _finding_by_code(result, "legacy_bridge_keys_dropped") is None
    removed = [
        finding
        for finding in result["findings"]
        if finding["code"] == "removed_config_key"
    ]
    assert [finding["detail"]["key"] for finding in removed] == [
        "trade_lifecycle_mode",
        "dynamic_dca",
    ]
    assert all(finding["severity"] == "blocking" for finding in removed)
    assert "trade_mode" in removed[0]["message"]
    assert "forced_dry_run_pause" in _finding_codes(result)


def test_classify_reports_removed_config_key_as_blocking() -> None:
    """Removed config keys mirror the restore refusal with the replacement."""
    result = BackupService().classify_backup(
        _config_payload([_row("autopilot_max_fund", "300", "int")]),
        restore_trade_data=False,
    )

    finding = _finding_by_code(result, "removed_config_key")
    assert finding is not None
    assert finding["severity"] == "blocking"
    assert "capital_max_fund" in finding["message"]


def test_classify_reports_campaign_residue_as_blocking() -> None:
    """Sidestep-era open-trade residue is blocking and names the symbols."""
    trade_data = _empty_trade_data()
    trade_data["open_trades"] = [
        {"id": 1, "symbol": "AAA/USDC", "campaign_id": 7},
        {"id": 2, "symbol": "BBB/USDC", "campaign_id": 7},
        {"id": 3, "symbol": "CCC/USDC", "campaign_id": None},
    ]
    result = BackupService().classify_backup(
        _full_payload([], trade_data), restore_trade_data=True
    )

    finding = _finding_by_code(result, "campaign_residue")
    assert finding is not None
    assert finding["severity"] == "blocking"
    assert finding["detail"]["count"] == 2
    assert finding["detail"]["symbols"] == ["AAA/USDC", "BBB/USDC"]
    assert "AAA/USDC" in finding["message"]


def test_classify_reports_dropped_columns_as_warning() -> None:
    """Rows carrying 021-dropped columns are named with era context."""
    trade_data = _empty_trade_data()
    trade_data["open_trades"] = [
        {
            "id": 1,
            "symbol": "AAA/USDC",
            "waiting_reference_price": "1.5",
            "last_transition_at": "2026-01-01T00:00:00+00:00",
        },
        {"id": 2, "symbol": "BBB/USDC", "waiting_reference_price": "2.5"},
    ]
    trade_data["trades"] = [
        {"id": 10, "symbol": "AAA/USDC", "campaign_id": 4},
    ]
    result = BackupService().classify_backup(
        _full_payload([], trade_data), restore_trade_data=True
    )

    finding = _finding_by_code(result, "dropped_trade_columns")
    assert finding is not None
    assert finding["severity"] == "warning"
    assert finding["detail"] == {
        "open_trades": {
            "waiting_reference_price": 2,
            "last_transition_at": 1,
        },
        "trades": {"campaign_id": 1},
    }
    assert "legacy sidestep-era" in finding["message"]
    assert "open_trades.waiting_reference_price (2)" in finding["message"]


def test_classify_reports_quarantined_intents_as_warning() -> None:
    """A valid sealed manifest surfaces the quarantine count pre-restore."""
    payload = _full_payload([])
    payload["sealed_recovery_manifest"] = _sealed_manifest(
        [
            {
                "id": 1,
                "operation_id": "op-1",
                "symbol": "AAA/USDC",
                "state": "persisted",
                "action": "limit_sell",
            },
            {
                "id": 2,
                "operation_id": "op-2",
                "symbol": "BBB/USDC",
                "state": "accepted",
                "action": "buy",
            },
        ]
    )
    result = BackupService().classify_backup(payload, restore_trade_data=True)

    finding = _finding_by_code(result, "quarantined_intents")
    assert finding is not None
    assert finding["severity"] == "warning"
    assert finding["detail"]["count"] == 2
    assert finding["next_action"]


def test_classify_reports_manifest_checksum_mismatch_as_blocking() -> None:
    """A corrupted manifest mirrors the restore refusal."""
    manifest = _sealed_manifest(
        [
            {
                "id": 1,
                "operation_id": "op-1",
                "symbol": "AAA/USDC",
                "state": "persisted",
                "action": "limit_sell",
            }
        ]
    )
    manifest = {**manifest, "sha256": "0" * 64}
    payload = _full_payload([])
    payload["sealed_recovery_manifest"] = manifest
    result = BackupService().classify_backup(payload, restore_trade_data=True)

    finding = _finding_by_code(result, "manifest_invalid")
    assert finding is not None
    assert finding["severity"] == "blocking"
    assert "checksum" in finding["message"]
    assert _finding_by_code(result, "quarantined_intents") is None


def test_classify_reports_accumulation_without_ownership_tables_as_blocking() -> None:
    """Accumulation rows without the full ownership set are blocking."""
    trade_data = _empty_trade_data()
    for name in (
        "accumulation_strategy_states",
        "accumulation_opportunities",
        "accumulation_attempts",
        "accumulation_lifecycle_operations",
        "accumulation_fill_checkpoints",
    ):
        del trade_data[name]
    trade_data["accumulation_activations"] = [
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "symbol": "AAA/USDC",
        }
    ]
    result = BackupService().classify_backup(
        _full_payload([], trade_data), restore_trade_data=True
    )

    finding = _finding_by_code(result, "accumulation_incomplete")
    assert finding is not None
    assert finding["severity"] == "blocking"
    assert "missing ownership tables" in finding["message"]


def test_classify_reports_nonterminal_portable_intents_as_blocking() -> None:
    """Nonterminal rows in the portable table mirror the restore refusal."""
    trade_data = _empty_trade_data()
    trade_data["placement_intents"] = [
        {"id": 1, "symbol": "AAA/USDC", "state": "accepted"},
    ]
    result = BackupService().classify_backup(
        _full_payload([], trade_data), restore_trade_data=True
    )

    finding = _finding_by_code(result, "invalid_placement_intents")
    assert finding is not None
    assert finding["severity"] == "blocking"


def test_classify_reports_full_restore_without_trade_data_as_blocking() -> None:
    result = BackupService().classify_backup(
        _config_payload([]), restore_trade_data=True
    )

    finding = _finding_by_code(result, "invalid_trade_data")
    assert finding is not None
    assert finding["severity"] == "blocking"


def test_classify_reports_config_only_version_id_drop_as_warning() -> None:
    """Config-only restore drops the local pin; full restore keeps it."""
    rows = [_row("accumulation_strategy_version_id", "42", "int")]

    config_only = BackupService().classify_backup(
        _config_payload(rows), restore_trade_data=False
    )
    finding = _finding_by_code(config_only, "accumulation_version_id_dropped")
    assert finding is not None
    assert finding["severity"] == "warning"

    full = BackupService().classify_backup(_full_payload(rows), restore_trade_data=True)
    assert _finding_by_code(full, "accumulation_version_id_dropped") is None


def test_classify_trade_mode_era_variants() -> None:
    """The era replaces the obsolete three-way trade-mode bucket."""
    service = BackupService()

    dynamic = service.classify_backup(
        _config_payload([_row("trade_mode", "dynamic_dca", "str")]),
        restore_trade_data=False,
    )
    assert dynamic["classification"]["trade_mode_era"] == "dynamic_dca"

    accumulation = service.classify_backup(
        _config_payload([_row("trade_mode", "accumulation", "str")]),
        restore_trade_data=False,
    )
    assert accumulation["classification"]["trade_mode_era"] == "accumulation"

    legacy = service.classify_backup(
        _config_payload([_row("timezone", "UTC", "str")]),
        restore_trade_data=False,
    )
    assert legacy["classification"]["trade_mode_era"] == "legacy_unspecified"

    accumulation_by_rows = service.classify_backup(
        _full_payload([]), restore_trade_data=True
    )
    trade_data = _empty_trade_data()
    trade_data["open_trades"] = [
        {"id": 1, "symbol": "AAA/USDC", "lifecycle_mode": "accumulation"}
    ]
    accumulation_by_holdings = service.classify_backup(
        _full_payload([], trade_data), restore_trade_data=True
    )
    assert (
        accumulation_by_holdings["classification"]["trade_mode_era"] == "accumulation"
    )
    assert accumulation_by_holdings["classification"]["includes_accumulation"] is True
    assert accumulation_by_rows["classification"]["includes_accumulation"] is False


def test_empty_strategy_bundle_does_not_reclassify_dca_backup() -> None:
    payload = _full_payload([_row("trade_mode", "dynamic_dca", "str")])
    payload["accumulation_strategies"] = {"definitions": [], "versions": []}
    result = BackupService().classify_backup(payload, restore_trade_data=True)
    assert result["classification"]["includes_accumulation"] is False
    assert result["classification"]["trade_mode_era"] == "dynamic_dca"


def test_classify_reports_unsupported_schema_version_as_blocking() -> None:
    result = BackupService().classify_backup(
        {"schema_version": 99, "config": []}, restore_trade_data=False
    )

    finding = _finding_by_code(result, "unsupported_schema_version")
    assert finding is not None
    assert finding["severity"] == "blocking"
    assert result["classification"]["trade_mode_era"] is None
    assert _finding_by_code(result, "forced_dry_run_pause") is not None


def test_classify_orders_blocking_findings_first() -> None:
    trade_data = _empty_trade_data()
    trade_data["open_trades"] = [
        {"id": 1, "symbol": "AAA/USDC", "campaign_id": 1},
    ]
    payload = _full_payload(
        [_row("trade_lifecycle_mode", "classic_dca", "str")],
        trade_data,
    )
    result = BackupService().classify_backup(payload, restore_trade_data=True)

    severities = [f["severity"] for f in result["findings"]]
    assert severities == sorted(
        severities, key={"blocking": 0, "warning": 1, "info": 2}.get
    )


def test_classify_does_not_mutate_the_payload() -> None:
    """The preview is a read projection: the operator's file must stay intact."""
    payload = _full_payload([_row("trade_lifecycle_mode", "classic_dca", "str")])
    original = copy.deepcopy(payload)

    BackupService().classify_backup(payload, restore_trade_data=True)

    assert payload == original
    assert json.loads(json.dumps(payload)) == original


# Value: protects=the backup helpers' edge semantics:
#     campaign_residue_rows keeps only non-null campaign_id rows (missing
#     and null are clean, while falsy non-null values such as zero and
#     the empty string are residue), and campaign_residue_symbols sorts,
#     de-duplicates, and falls back to "<unknown>" for missing symbols;
#     fails_when=a rewrite of the backup helpers preserves
#     input order/duplicates, drops symbol-less rows, or treats falsy
#     campaign_id values as clean, which the classify test (distinct,
#     already-sorted, present symbols) misses;
#     why_new=no direct test of service.operations.backup;
#     seam=none (pure functions); no_claim=restore/classify integration,
#     already covered by the classify and restore residue tests.
def test_backup_residue_helpers_sort_dedupe_and_fall_back() -> None:
    """Residue filtering and symbol display are stable for messy rows."""
    from service.operations.backup import (
        campaign_residue_rows,
        campaign_residue_symbols,
    )

    rows = [
        {"symbol": "ZZZ/USDC", "campaign_id": 7},
        {"symbol": "AAA/USDC", "campaign_id": "legacy-1"},
        {"symbol": "ZERO/USDC", "campaign_id": 0},
        {"symbol": "EMPTY/USDC", "campaign_id": ""},
        {"symbol": "ZZZ/USDC", "campaign_id": 9},
        {"symbol": "", "campaign_id": 3},
        {"campaign_id": 4},
        {"symbol": "CLEAN/USDC", "campaign_id": None},
        {"symbol": "CLEAN2/USDC"},
    ]

    residue = campaign_residue_rows(rows)

    assert residue == rows[:7]
    assert campaign_residue_symbols(residue) == [
        "<unknown>",
        "AAA/USDC",
        "EMPTY/USDC",
        "ZERO/USDC",
        "ZZZ/USDC",
    ]
    assert campaign_residue_symbols([]) == []


# Value: protects=SIDESTEP_WAITING_STATE_COLUMNS is exactly the seven
#     migration-021 waiting-state columns, as an immutable frozenset;
#     fails_when=a consolidation renames, drops, or adds a member (the
#     classify dropped-columns test samples only two of the seven, so a
#     typo in any other member would still pass);
#     why_new=no test pinned the constant's contents or type;
#     seam=none (module constant); no_claim=migration 021's own drop
#     list, pinned separately in test_schema_migrations.py.
def test_sidestep_waiting_state_columns_are_exactly_the_seven() -> None:
    """The sidestep set names every dropped waiting-state column, once."""
    from service.operations.backup import SIDESTEP_WAITING_STATE_COLUMNS

    assert isinstance(SIDESTEP_WAITING_STATE_COLUMNS, frozenset)
    assert SIDESTEP_WAITING_STATE_COLUMNS == frozenset(
        {
            "reserved_reentry_quote",
            "waiting_reference_price",
            "waiting_reference_amount",
            "waiting_reference_quote",
            "virtual_waiting_profit",
            "virtual_waiting_profit_percent",
            "last_transition_at",
        }
    )


# Value: protects=_dropped_columns_finding adds the legacy sidestep-era
#     context only when a dropped column is in SIDESTEP_WAITING_STATE_COLUMNS;
#     fails_when=the membership gate is dropped or hard-coded, so every
#     dropped column (or none) gets the legacy explanation;
#     why_new=the classify dropped-columns test mixes sidestep and
#     non-sidestep columns, so the suffix is expected either way;
#     seam=none (pure staticmethod); no_claim=full classify integration,
#     already covered by test_classify_reports_dropped_columns_as_warning.
def test_dropped_columns_finding_legacy_context_only_for_sidestep_columns() -> None:
    """Non-sidestep drops get no legacy context; a sidestep drop does."""
    non_legacy = BackupService._dropped_columns_finding(
        {"trades": {"campaign_id": 1}, "open_trades": {"unknown_column": 2}}
    )
    assert non_legacy["code"] == "dropped_trade_columns"
    assert non_legacy["severity"] == "warning"
    assert non_legacy["detail"] == {
        "trades": {"campaign_id": 1},
        "open_trades": {"unknown_column": 2},
    }
    assert "legacy sidestep-era" not in non_legacy["message"]

    legacy = BackupService._dropped_columns_finding(
        {"open_trades": {"reserved_reentry_quote": 1}}
    )
    assert "legacy sidestep-era" in legacy["message"]


# Value: protects=campaign_residue_symbols always returns strings, so a
#     malformed (non-string) symbol in a hand-edited backup cannot crash
#     the classify/restore message join or leak a non-string into the
#     finding detail;
#     fails_when=str() coercion is dropped (join raises TypeError on an
#     int symbol) or the ``or`` fallback is lost (0 renders as ``0``
#     instead of ``<unknown>``);
#     why_new=the direct helper test uses only string, missing, and
#     empty symbols;
#     seam=none (pure function); no_claim=restore/classify integration,
#     already covered by the classify and restore residue tests.
def test_campaign_residue_symbols_coerces_non_string_symbols() -> None:
    """Numeric and null symbols become display strings, not raw values."""
    from service.operations.backup import campaign_residue_symbols

    assert campaign_residue_symbols(
        [
            {"symbol": 123, "campaign_id": 1},
            {"symbol": 0, "campaign_id": 2},
            {"symbol": None, "campaign_id": 3},
        ]
    ) == ["123", "<unknown>"]
