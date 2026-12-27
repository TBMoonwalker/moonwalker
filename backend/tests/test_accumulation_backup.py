"""Accumulation restore preserves ownership and never replays external effects."""

import asyncio
import copy
import json
from decimal import Decimal, localcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import model
import pytest
import pytest_asyncio
from service.accumulation.backup import _custody_decimal_valid
from service.accumulation.recovery import AccumulationPlacementRecovery
from service.accumulation.strategy import build_accumulation_strategy_document
from service.operations.backup import BackupService
from tortoise import Tortoise


@pytest_asyncio.fixture
async def backup_db(tmp_path, monkeypatch):
    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'backup.sqlite'}", modules={"models": ["model"]}
    )
    await Tortoise.generate_schemas()
    config = SimpleNamespace(
        reload=AsyncMock(),
        snapshot=lambda: {},
        _acquire_write_lock=AsyncMock(return_value=asyncio.Lock()),
    )
    monkeypatch.setattr(
        "service.operations.backup.Config.instance", AsyncMock(return_value=config)
    )
    monkeypatch.setattr(
        BackupService, "_refresh_required_history", AsyncMock(return_value=([], []))
    )
    yield
    await Tortoise.close_connections()


async def _seed(state="closing", placement_state="accepted"):
    await model.AppConfig.create(key="timezone", value="UTC", value_type="str")
    await model.StrategyDefinition.create(
        slug="acc", name="Accumulate", active_version=2
    )
    version = await model.StrategyVersion.create(
        id=51,
        strategy_slug="acc",
        version=1,
        ir_json='{"pinned":true}',
        validation_json="{}",
        explanation="Pinned strategy",
    )
    await model.StrategyVersion.create(
        id=52,
        strategy_slug="acc",
        version=2,
        ir_json='{"newer":true}',
        validation_json="{}",
        explanation="Not the pin",
    )
    holding = None
    if state != "stopped":
        holding = await model.OpenTrades.create(
            id=42,
            symbol="BTC/USDC",
            lifecycle_mode="accumulation",
            accumulation_net_quantity="0.000000000000000123",
            accumulation_remaining_cost=None,
            accumulation_contributed_quote="3.000000000000000007",
            accumulation_disposal_proceeds="1.000000000000000003",
            accumulation_fees_json='{"BTC":"0.000000000000000001"}',
            accumulation_basis_provenance="imported_unknown",
        )
    activation = await model.AccumulationActivation.create(
        symbol="BTC/USDC",
        account_scope="source-account",
        state=state,
        explicitly_paused=False,
        strategy_version=version,
        holding=holding,
        baseline_close_ms=1000,
        revision=7,
        observation_epoch=4,
        consumption_revision=3,
        execution_guard_json='{"anchor":"123.00000000000001"}',
    )
    await model.AccumulationStrategyState.create(
        activation=activation,
        strategy_version=version,
        observation_epoch=4,
        value_json='{"history":[1,2,3]}',
        last_processed_close_ms=1000,
    )
    opportunity = await model.AccumulationOpportunity.create(
        activation=activation,
        generation=activation.generation,
        strategy_version=version,
        observation_epoch=4,
        signal_close_ms=1000,
        expires_at_ms=2000,
        signal_price="123",
        signal_atr="3",
        status="consumed",
        consumption_revision=3,
        unresolved_slot=activation.id if placement_state == "accepted" else None,
    )
    placement = await model.PlacementIntent.create(
        id=62,
        operation_id="original-buy",
        client_order_id="original-client",
        exchange_order_id="original-exchange",
        exchange_name="binance",
        symbol="BTC/USDC",
        action="buy",
        side="buy",
        order_type="limit",
        state=placement_state,
        requested_quote=3,
        reserved_quote=3,
        request_json=json.dumps({"activation_id": str(activation.id)}),
        result_json='{"filled":"0.000000000000000123"}',
    )
    await model.AccumulationAttempt.create(opportunity=opportunity, placement=placement)
    await model.AccumulationFillCheckpoint.create(
        activation=activation,
        placement=placement,
        filled="0.000000000000000123",
        quote_cost="3.000000000000000007",
        evidence_json=placement.result_json,
    )
    await model.AccumulationLifecycleOperation.create(
        operation_id="close-command",
        activation=activation,
        action="close",
        request_json='{"action":"close"}',
        previous_state="enabled",
        previous_paused=False,
        result_state=state,
        result_revision=7,
        status="completed" if state == "stopped" else "pending",
    )
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="source-account",
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        last_seen_cursor=123456,
        state="active",
        latched_since_ms=999,
        ledger_json=json.dumps(
            [
                {
                    "amount": "1.5",
                    "counted": True,
                    "counted_ms": 900,
                    "direction": "out",
                    "fee": "0.0003",
                    "final_since_ms": 800,
                    "first_seen_ms": 700,
                    "internal": False,
                    "movement_id": "backup-m1",
                    "observed_ms": 600,
                    "status": "final",
                    "txid": "chain-tx-1",
                }
            ],
            sort_keys=True,
        ),
        recognized_fees_json=json.dumps(
            [{"date": "2026-11-20", "quote": "5"}], sort_keys=True
        ),
        dust_tolerance_source="operator",
        key_scope_attested=True,
        attested_at_ms=42,
    )
    return activation


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["enabled", "paused", "closing", "stopped"])
async def test_full_restore_preserves_graph_and_quarantines_work(backup_db, state):
    activation = await _seed(state)
    service = BackupService()
    payload = json.loads(json.dumps(await service.export_backup(True)))
    assert payload["schema_version"] == 7
    assert [v["id"] for v in payload["accumulation_strategies"]["versions"]] == [51]
    for _ in range(2):  # A restored backup remains portable without losing its graph.
        await service.restore_backup(payload, restore_trade_data=True)
        restored = await model.AccumulationActivation.get(id=activation.id)
        assert restored.generation == activation.generation
        assert restored.state == ("paused" if state == "enabled" else state)
        assert restored.explicitly_paused
        assert restored.execution_guard_json == activation.execution_guard_json
        assert restored.consumption_revision == 3
        assert restored.observation_epoch == 4
        assert restored.strategy_version_id == 51
        assert (await model.StrategyDefinition.get(slug="acc")).active_version == 2
        if state != "stopped":
            holding = await model.OpenTrades.get(id=restored.holding_id)
            assert holding.id == 42
            assert holding.accumulation_net_quantity == "0.000000000000000123"
            assert holding.accumulation_remaining_cost is None
            assert holding.automation_paused
        else:
            assert restored.holding_id is None
        attempt = await model.AccumulationAttempt.get()
        placement = await attempt.placement
        checkpoint = await model.AccumulationFillCheckpoint.get(
            placement_id=placement.id
        )
        assert placement.state == "restored_quarantined"
        assert placement.operation_id == "original-buy"
        assert placement.client_order_id == "original-client"
        assert placement.exchange_order_id == "original-exchange"
        assert checkpoint.quote_cost == "3.000000000000000007"
        command = await model.AccumulationLifecycleOperation.get()
        assert command.status == ("completed" if state == "stopped" else "quarantined")
        assert await model.AccumulationStrategyState.all().count() == 1
        custody = await model.AccumulationCustody.get(activation_id=restored.id)
        assert custody.off_exchange_base == "1.5"
        assert custody.state == "active"
        assert custody.last_seen_cursor == 123456
        assert custody.latched_since_ms == 999
        assert custody.key_scope_attested is True
        assert custody.attested_at_ms == 42
        assert [e["movement_id"] for e in json.loads(custody.ledger_json)] == [
            "backup-m1"
        ]
        assert json.loads(custody.recognized_fees_json) == [
            {"date": "2026-11-20", "quote": "5"}
        ]
        payload = json.loads(json.dumps(await service.export_backup(True)))


@pytest.mark.asyncio
async def test_restore_into_empty_catalog_keeps_exact_pin_without_publishing(backup_db):
    activation = await _seed("stopped", "completed")
    service = BackupService()
    payload = await service.export_backup(True)
    # Remove only the local catalog binding after clearing its dependent state.
    from service.accumulation.backup import ACCUMULATION_TABLE_MODELS

    for table in reversed(ACCUMULATION_TABLE_MODELS.values()):
        await table.all().delete()
    await model.StrategyVersion.all().delete()
    await model.StrategyDefinition.all().delete()
    await service.restore_backup(payload, restore_trade_data=True)
    assert (
        await model.AccumulationActivation.get(id=activation.id)
    ).strategy_version_id == 51
    assert (await model.StrategyVersion.get(id=51)).ir_json == '{"pinned":true}'
    assert (await model.StrategyDefinition.get(slug="acc")).active_version is None
    assert (await model.PlacementIntent.get(id=62)).state == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage", ["holding", "strategy", "attempt", "checkpoint", "duplicate", "orphan"]
)
async def test_broken_graph_rejected_without_changing_live_rows(backup_db, damage):
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    tables = payload["trade_data"]
    if damage == "holding":
        tables["open_trades"] = []
    elif damage == "strategy":
        payload["accumulation_strategies"]["versions"] = []
    elif damage == "attempt":
        tables["accumulation_attempts"][0]["opportunity_id"] = str(uuid4())
    elif damage == "checkpoint":
        tables["accumulation_fill_checkpoints"][0]["placement_id"] = 999
    elif damage == "duplicate":
        tables["accumulation_activations"].append(
            copy.deepcopy(tables["accumulation_activations"][0])
        )
    else:
        tables["accumulation_activations"] = []
    with pytest.raises(ValueError):
        await service.restore_backup(payload, restore_trade_data=True)
    assert (await model.AccumulationActivation.get(id=activation.id)).revision == 7
    assert (await model.PlacementIntent.get(id=62)).state == "accepted"
    assert not await model.AppConfig.filter(key="dry_run").exists()


@pytest.mark.asyncio
async def test_strategy_collision_rolls_back_all_restore_changes(backup_db):
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    payload["accumulation_strategies"]["versions"][0]["ir_json"] = '{"changed":true}'
    with pytest.raises(ValueError, match="conflicts"):
        await service.restore_backup(payload, restore_trade_data=True)
    assert (await model.AccumulationActivation.get(id=activation.id)).revision == 7
    assert (await model.StrategyVersion.get(id=51)).ir_json == '{"pinned":true}'
    assert not await model.AppConfig.filter(key="dry_run").exists()


@pytest.mark.asyncio
async def test_config_only_restore_keeps_accumulation_identity(backup_db):
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(False)
    await service.restore_backup(payload, restore_trade_data=False)
    assert (await model.AccumulationActivation.get(id=activation.id)).revision == 7
    assert (await model.PlacementIntent.get(id=62)).state == "accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["quarantined", "restored_quarantined"])
async def test_recovery_cannot_lookup_or_account_quarantined_identity(state):
    exchange = SimpleNamespace(lookup_spot_order=AsyncMock())
    scope = AsyncMock()
    recovery = AccumulationPlacementRecovery(exchange, scope)
    assert await recovery.reconcile(SimpleNamespace(state=state), {}) == state
    scope.assert_not_awaited()
    exchange.lookup_spot_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["table", "guard", "consumption"])
async def test_incomplete_snapshot_cannot_default_to_fresh_state(backup_db, missing):
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    if missing == "table":
        del payload["trade_data"]["accumulation_strategy_states"]
    else:
        field = "execution_guard_json" if missing == "guard" else "consumption_revision"
        del payload["trade_data"]["accumulation_activations"][0][field]
    with pytest.raises(ValueError):
        await service.restore_backup(payload, restore_trade_data=True)
    assert (await model.AccumulationActivation.get(id=activation.id)).revision == 7


@pytest.mark.asyncio
async def test_pre_custody_backup_preserves_the_live_custody_ledger(backup_db):
    """A 6.4-era backup predates the custody table: the ledger is newer
    data the backup has no say over, so live rows reattach to the restored
    identities instead of being wiped by the restore."""
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    # The shape those releases actually wrote: no custody section, schema 3.
    payload["schema_version"] = 3
    del payload["trade_data"]["accumulation_custody"]
    summary = await service.restore_backup(payload, restore_trade_data=True)
    # The activation comes back with the standard re-validation revision bump.
    assert (await model.AccumulationActivation.get(id=activation.id)).revision == 8
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.off_exchange_base == "1.5"
    assert custody.state == "active"
    assert [e["movement_id"] for e in json.loads(custody.ledger_json)] == ["backup-m1"]
    assert summary["custody"] == {"restored": 0, "retained_live": 1}
    # The preview agrees: absence is that era's shape, not a partial section.
    result = service.classify_backup(payload, restore_trade_data=True)
    assert not [f for f in result["findings"] if f["code"] == "accumulation_incomplete"]


@pytest.mark.asyncio
async def test_pre_custody_backup_prunes_orphan_ledgers(backup_db):
    """Only custody rows whose activation the backup does not carry are
    orphans; the surviving activation's ledger is kept."""
    activation = await _seed()
    # A second activation the backup will not carry, with its own ledger.
    version = await model.StrategyVersion.get(id=51)
    orphan = await model.AccumulationActivation.create(
        symbol="ETH/USDC",
        account_scope="source-account",
        state="paused",
        explicitly_paused=True,
        strategy_version=version,
        revision=1,
    )
    await model.AccumulationCustody.create(
        activation=orphan,
        venue="binance",
        scope="source-account",
        off_exchange_base="0",
        state="none",
        ledger_json="[]",
    )
    service = BackupService()
    payload = await service.export_backup(True)
    # The backup predates the orphan: drop its activation and the section.
    payload["schema_version"] = 3
    payload["trade_data"]["accumulation_activations"] = [
        row
        for row in payload["trade_data"]["accumulation_activations"]
        if row["id"] != str(orphan.id)
    ]
    del payload["trade_data"]["accumulation_custody"]
    summary = await service.restore_backup(payload, restore_trade_data=True)
    assert summary["custody"] == {"restored": 0, "retained_live": 1}
    assert await model.AccumulationCustody.all().count() == 1
    kept = await model.AccumulationCustody.get()
    assert kept.activation_id == activation.id


@pytest.mark.asyncio
async def test_custody_era_backup_missing_the_custody_table_is_rejected(backup_db):
    """A schema-7 backup that dropped its custody table fails closed."""
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    assert payload["schema_version"] == 7
    del payload["trade_data"]["accumulation_custody"]
    with pytest.raises(ValueError, match="missing ownership tables"):
        await service.restore_backup(payload, restore_trade_data=True)
    # All-or-nothing: the latch stays exactly as it was.
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.off_exchange_base == "1.5"
    assert custody.state == "active"
    result = service.classify_backup(payload, restore_trade_data=True)
    finding = next(
        f for f in result["findings"] if f["code"] == "accumulation_incomplete"
    )
    assert finding["severity"] == "blocking"


@pytest.mark.asyncio
async def test_two_custody_rows_for_one_activation_are_rejected(backup_db):
    """The OneToOne latch statement cannot be duplicated in a backup."""
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    rows = payload["trade_data"]["accumulation_custody"]
    duplicate = copy.deepcopy(rows[0])
    duplicate["id"] = rows[0]["id"] + 1
    payload["trade_data"]["accumulation_custody"] = rows + [duplicate]
    with pytest.raises(ValueError, match="two custody rows"):
        await service.restore_backup(payload, restore_trade_data=True)
    assert (
        await model.AccumulationCustody.get(activation_id=activation.id)
    ).off_exchange_base == "1.5"


@pytest.mark.asyncio
@pytest.mark.parametrize("schema_version", [3, 4, 5, 6])
async def test_older_custody_rows_restore_with_their_era_defaults(
    backup_db, schema_version
):
    """A custody row from an older schema never wrote the newer fields; the
    restore fills the era defaults instead of rejecting the row as
    incomplete."""
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    payload["schema_version"] = schema_version
    for row in payload["trade_data"]["accumulation_custody"]:
        if schema_version < 5:
            del row["recognized_fees_json"]
        if schema_version < 6:
            del row["cross_check_acknowledged_at_ms"]
        if schema_version < 7:
            del row["revision"]
    await service.restore_backup(payload, restore_trade_data=True)
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.off_exchange_base == "1.5"
    if schema_version < 5:
        assert custody.recognized_fees_json == "[]"
    else:
        assert json.loads(custody.recognized_fees_json) == [
            {"date": "2026-11-20", "quote": "5"}
        ]
    assert custody.cross_check_acknowledged_at_ms is None
    # The review counter is local concurrency state: an era without it
    # starts from a fresh counter.
    assert custody.revision == 0


@pytest.mark.asyncio
async def test_current_backup_preserves_the_custody_revision(backup_db):
    """The review revision is row state, not era state: a current backup
    restores the counter exactly, so a review outlived across the restore
    is still a conflict."""
    activation = await _seed()
    await model.AccumulationCustody.filter(activation_id=activation.id).update(
        revision=3
    )
    service = BackupService()
    payload = await service.export_backup(True)
    await service.restore_backup(payload, restore_trade_data=True)
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.revision == 3


@pytest.mark.asyncio
async def test_schema5_backup_restores_the_fee_record(backup_db):
    """A schema-5 row carries the fee record; it is restored, not defaulted."""
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    payload["schema_version"] = 5
    for row in payload["trade_data"]["accumulation_custody"]:
        del row["cross_check_acknowledged_at_ms"]
    await service.restore_backup(payload, restore_trade_data=True)
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert json.loads(custody.recognized_fees_json) == [
        {"date": "2026-11-20", "quote": "5"}
    ]
    assert custody.cross_check_acknowledged_at_ms is None


def test_custody_decimal_valid_bounds_the_fixed_point_expansion():
    """The dashboard expands a persisted custody quantity to fixed-point
    notation synchronously: an unbounded exponent or an oversized
    coefficient from a crafted backup must fail the restore gate, never the
    status request. The bound is the canonical writer's OUTPUT space, not
    its input length: a fold-written column can legally exceed the
    writer's 128-character input bound."""
    assert _custody_decimal_valid("1.5")
    assert _custody_decimal_valid("0")
    assert _custody_decimal_valid("1E+128")  # bounded: ~129 fixed-point digits
    assert not _custody_decimal_valid("1E+129")  # past the exponent bound
    assert _custody_decimal_valid("1" + "0" * 128 + "1")  # 130 digits: displayable
    assert _custody_decimal_valid("1" + "0" * 249)  # 250 digits: fold-written
    assert not _custody_decimal_valid("1" + "0" * 255 + "1")  # 257 digits: oversized
    assert not _custody_decimal_valid("-0.0001")
    assert not _custody_decimal_valid("NaN")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    [
        "ledger_unreadable",
        "ledger_empty_string",
        "ledger_bad_entry",
        "empty_ledger_positive_total",
        "empty_ledger_positive_fee",
        "undercounting_ledger_positive_total",
        "undercounting_ledger_positive_fee",
        "counting_ledger_zero_total",
        "counting_ledger_zero_fee",
        "fees_missing_quote",
        "fees_not_a_list",
        "negative_total",
        "total_huge_exponent",
        "total_oversized",
        "entry_huge_exponent",
        "fee_quote_huge_exponent",
        "unknown_state",
        "negative_revision",
        "boolean_revision",
    ],
)
async def test_malformed_custody_values_are_rejected_without_changing_live_rows(
    backup_db, damage
):
    """A custody row the fold or the close readers would reject fails the
    restore before any write: the backup is the last point where the
    restore can say no."""
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    row = payload["trade_data"]["accumulation_custody"][0]
    if damage == "ledger_unreadable":
        row["ledger_json"] = "{not json"
    elif damage == "ledger_empty_string":
        # A positive total carried without any serialized ledger evidence:
        # the falsy "[]" coercion would fold the row to a zero total on the
        # first poll and release the latch over coins still off-exchange.
        row["ledger_json"] = ""
    elif damage == "empty_ledger_positive_total":
        # A positive total carried by a syntactically VALID empty list: no
        # writer emits it, and the first successful fold would derive a
        # zero total from the empty ledger and release the latch over
        # coins still off-exchange.
        row["ledger_json"] = "[]"
    elif damage == "empty_ledger_positive_fee":
        # The fee twin: a positive custody fee base with no ledger
        # evidence is the same corruption through the fee column.
        row["off_exchange_base"] = "0"
        row["ledger_json"] = "[]"
    elif damage == "undercounting_ledger_positive_total":
        # A non-empty ledger whose entries count toward nothing:
        # syntactically valid, arithmetically empty. The same
        # corruption as the entry-less ledger one level below: the
        # first fold would re-derive zero and release the latch over
        # coins still off-exchange.
        entry = dict(
            json.loads(row["ledger_json"])[0],
            movement_id="backup-gone",
            counted=False,
            counted_ms=None,
        )
        row["ledger_json"] = json.dumps([entry], sort_keys=True)
    elif damage == "undercounting_ledger_positive_fee":
        # The fee twin: the entry's fee was already recognized at a
        # close, so it no longer explains the stored fee base.
        entry = dict(
            json.loads(row["ledger_json"])[0],
            fee_recognized_ms=999,
        )
        row["off_exchange_base"] = "0"
        row["ledger_json"] = json.dumps([entry], sort_keys=True)
    elif damage == "counting_ledger_zero_total":
        # The exact-agreement twin, opposite direction: the ledger
        # counts a 1.5 withdrawal while the stored total is zero. The
        # one-directional check (fold and tolerance command, whose fail
        # direction is fail-closed and self-healing) does not flag
        # stored < derived, but the restore gate has no guaranteed fold
        # behind it: a post-restore history outage keeps the
        # understated latch open indefinitely, and the exit gates read
        # the zero directly.
        row["off_exchange_base"] = "0"
    elif damage == "counting_ledger_zero_fee":
        # The fee twin: the ledger entry still carries its
        # unrecognized 0.0003 fee while the stored fee base is zero -
        # the same understatement through the fee column (a later
        # cycle would recognize it at a later price: P&L-only facet).
        row["custody_fee_base"] = "0"
    elif damage == "ledger_bad_entry":
        row["ledger_json"] = json.dumps([{"amount": "1"}])
    elif damage == "fees_missing_quote":
        row["recognized_fees_json"] = json.dumps([{"date": "2026-11-20"}])
    elif damage == "fees_not_a_list":
        row["recognized_fees_json"] = json.dumps({"date": "2026-11-20", "quote": "5"})
    elif damage == "negative_total":
        row["off_exchange_base"] = "-1"
    elif damage == "total_huge_exponent":
        # The dashboard would expand this to ~10**100000000 fixed-point digits.
        row["off_exchange_base"] = "1E+100000000"
    elif damage == "total_oversized":
        # 257 digits: past the displayable expansion bound.
        row["off_exchange_base"] = "1" + "0" * 255 + "1"
    elif damage == "entry_huge_exponent":
        # A nested entry quantity reaching the same unbounded fixed-point
        # expansion as the custody columns: the dashboard expands a
        # persisted ledger entry on an ordinary detail request.
        entry = json.loads(row["ledger_json"])[0]
        entry["amount"] = "1E+100000000"
        row["ledger_json"] = json.dumps([entry])
    elif damage == "fee_quote_huge_exponent":
        # The fee-record quote is formatted and persisted by the returns
        # rebuild: the same DoS surface through the fee facet.
        row["recognized_fees_json"] = json.dumps(
            [{"date": "2026-11-20", "quote": "1E+100000000"}]
        )
    elif damage == "negative_revision":
        row["revision"] = -1
    elif damage == "boolean_revision":
        row["revision"] = True
    else:
        row["state"] = "bogus"
    with pytest.raises(ValueError):
        await service.restore_backup(payload, restore_trade_data=True)
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.off_exchange_base == "1.5"
    assert custody.state == "active"
    assert (await model.AccumulationActivation.get(id=activation.id)).revision == 7
    # The preview reports the same damage as a blocking finding.
    result = service.classify_backup(payload, restore_trade_data=True)
    finding = next(
        f for f in result["findings"] if f["code"] == "accumulation_incomplete"
    )
    assert finding["severity"] == "blocking"


# An open-window reconciliation row: a counted 0.5 withdrawal beside a
# still-pending 28-digit withdrawal (the sum carries into a 29th
# significant digit in the detector's 28-digit context) and the
# reconciliation marker. The row persists the detector's own
# re-derivation, which differs from the operator's raw declaration -
# legitimate by construction, so the restore gate's exact agreement
# accepts it.
OPEN_WINDOW_RECONCILE_LEDGER = [
    {
        "amount": "0.5",
        "counted": True,
        "counted_ms": 900,
        "direction": "out",
        "fee": "0.0003",
        "final_since_ms": 800,
        "first_seen_ms": 700,
        "internal": False,
        "movement_id": "m1",
        "observed_ms": 600,
        "status": "final",
        "txid": "chain-tx-1",
    },
    {
        "amount": "0.7345678901234567890123456789",
        "counted": False,
        "direction": "out",
        "fee": "0",
        "final_since_ms": 750,
        "first_seen_ms": 740,
        "internal": False,
        "movement_id": "m2",
        "observed_ms": 730,
        "status": "final",
        "txid": "chain-tx-2",
    },
    {
        "amount": "0.0000000000000000000000000001",
        "counted": True,
        "counted_ms": 900,
        "covered": ["m2"],
        "declared": "1.2345678901234567890123456789",
        "direction": "in",
        "fee": "0",
        "final_since_ms": 900,
        "first_seen_ms": 900,
        "internal": False,
        "movement_id": "reconciliation-rc-1",
        "observed_ms": 900,
        "reconciliation": True,
        "status": "final",
        "txid": None,
    },
]

# The operator re-declares while the window is still open: the second
# marker stacks and the stored total is the re-derivation over the
# whole entry set.
STACKED_RECONCILE_LEDGER = [dict(entry) for entry in OPEN_WINDOW_RECONCILE_LEDGER] + [
    {
        "amount": "0.034567890123456789012345679",
        "counted": True,
        "counted_ms": 950,
        "covered": ["m2"],
        "declared": "1.2",
        "direction": "in",
        "fee": "0",
        "final_since_ms": 950,
        "first_seen_ms": 950,
        "internal": False,
        "movement_id": "reconciliation-rc-2",
        "observed_ms": 950,
        "reconciliation": True,
        "status": "final",
        "txid": None,
    }
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ledger", "stored", "declared"),
    [
        (
            OPEN_WINDOW_RECONCILE_LEDGER,
            "1.234567890123456789012345679",
            "1.2345678901234567890123456789",
        ),
        (
            STACKED_RECONCILE_LEDGER,
            "1.200000000000000000000000000",
            "1.2",
        ),
    ],
)
async def test_reconcile_rows_round_trip_through_export_and_restore(
    backup_db, ledger, stored, declared
):
    """An open-window reconciliation row stores the detector's own
    re-derivation, which the 28-digit context may round away from the
    operator's raw declaration: the row is legitimate by construction,
    so export and restore accept it and keep the declaration in the
    marker's declared field."""
    activation = await _seed()
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    custody.ledger_json = json.dumps(ledger, sort_keys=True)
    custody.off_exchange_base = stored
    custody.custody_fee_base = "0.0003"
    custody.state = "active"
    custody.revision += 1
    await custody.save()

    service = BackupService()
    payload = json.loads(json.dumps(await service.export_backup(True)))
    for _ in range(2):
        await service.restore_backup(payload, restore_trade_data=True)
        row = await model.AccumulationCustody.get(activation_id=activation.id)
        assert row.off_exchange_base == stored
        assert row.state == "active"
        assert row.custody_fee_base == "0.0003"
        entries = json.loads(row.ledger_json)
        assert [entry["movement_id"] for entry in entries] == [
            entry["movement_id"] for entry in ledger
        ]
        assert entries[-1]["declared"] == declared


@pytest.mark.asyncio
async def test_restore_accepts_a_prec512_fee_quote(backup_db):
    """The fee quote's legitimate output space is set by the 512-digit
    accounting context, not the base-quantity writer: an ordinary
    3:1-ratio close (quote_cost=100, filled=3, fee_base=0.0003) writes
    a 516-char fixed-point quote, past the base bound - a backup of
    that legitimate position must restore, never a fee-record repair.
    The unbounded vector (1E+100000000) stays rejected by the same
    gate (the fee_quote_huge_exponent damage variant)."""
    with localcontext() as context:
        context.prec = 512
        quote = Decimal("0.0003") * (Decimal("100") / Decimal("3"))
    assert len(format(quote, "f")) == 516
    activation = await _seed()
    service = BackupService()
    payload = await service.export_backup(True)
    row = payload["trade_data"]["accumulation_custody"][0]
    row["recognized_fees_json"] = json.dumps(
        [{"date": "2026-11-20", "quote": str(quote)}]
    )
    await service.restore_backup(payload, restore_trade_data=True)
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.recognized_fees_json == row["recognized_fees_json"]


@pytest.mark.asyncio
async def test_close_retry_chain_and_target_pin_survive_restore(backup_db):
    activation = await _seed("closing", "completed")
    prior = await model.PlacementIntent.create(
        operation_id="prior-sale",
        symbol=activation.symbol,
        state="completed",
        exchange_name="binance",
        action="sell",
        side="sell",
        order_type="market",
    )
    close = await model.AccumulationLifecycleOperation.get(operation_id="close-command")
    close.status = "continued"
    close.placement = prior
    await close.save()
    retry = await model.PlacementIntent.create(
        operation_id="retry-sale",
        source_operation_id=prior.operation_id,
        symbol=activation.symbol,
        state="indeterminate",
        exchange_name="binance",
        action="sell",
        side="sell",
        order_type="market",
        client_order_id="retry-client",
    )
    await model.AccumulationLifecycleOperation.create(
        operation_id="retry-command",
        activation=activation,
        action="retry_close",
        request_json='{"previous_operation_id":"close-command"}',
        previous_state="closing",
        previous_paused=True,
        result_state="closing",
        result_revision=7,
        placement=retry,
        target_version_id=52,
    )
    service = BackupService()
    payload = await service.export_backup(True)
    assert {v["id"] for v in payload["accumulation_strategies"]["versions"]} == {51, 52}
    await service.restore_backup(payload, restore_trade_data=True)
    restored = await model.AccumulationLifecycleOperation.get(
        operation_id="retry-command"
    )
    assert restored.status == "quarantined"
    assert restored.placement_id == retry.id
    assert restored.target_version_id == 52
    assert restored.request_json == '{"previous_operation_id":"close-command"}'
    placement = await restored.placement
    assert placement.source_operation_id == prior.operation_id
    assert placement.client_order_id == "retry-client"
    assert placement.state == "restored_quarantined"
    assert (
        await model.AccumulationLifecycleOperation.get(operation_id="close-command")
    ).status == "continued"


@pytest.mark.asyncio
async def test_full_backup_carries_initial_pin_without_an_activation(backup_db):
    await model.StrategyDefinition.create(
        slug="initial-pin", name="Initial accumulation", active_version=1
    )
    version = await model.StrategyVersion.create(
        id=73,
        strategy_slug="initial-pin",
        version=1,
        ir_json=json.dumps(build_accumulation_strategy_document()),
        validation_json="{}",
        explanation="test",
    )
    await model.AppConfig.create(
        key="trade_mode", value="accumulation", value_type="str"
    )
    await model.AppConfig.create(
        key="accumulation_strategy_version_id", value=str(version.id), value_type="int"
    )
    service = BackupService()
    full = await service.export_backup(True)
    assert [row["id"] for row in full["accumulation_strategies"]["versions"]] == [73]
    config_only = await service.export_backup(False)
    await service.restore_backup(config_only, restore_trade_data=False)
    assert (
        await model.AppConfig.get_or_none(key="accumulation_strategy_version_id")
        is None
    )
    assert (await model.AppConfig.get(key="trade_mode")).value == "accumulation"
    await model.StrategyVersion.filter(id=73).delete()
    await model.StrategyDefinition.filter(slug="initial-pin").delete()
    await service.restore_backup(full, restore_trade_data=True)
    assert (
        await model.AppConfig.get(key="accumulation_strategy_version_id")
    ).value == "73"
    restored = await model.StrategyVersion.get(id=73)
    assert restored.ir_json == version.ir_json
    assert not await model.AccumulationActivation.all().exists()


@pytest.mark.asyncio
async def test_missing_initial_strategy_dependency_rejects_restore_before_writes(
    backup_db,
):
    await model.StrategyDefinition.create(
        slug="initial-pin", name="Initial accumulation", active_version=1
    )
    version = await model.StrategyVersion.create(
        strategy_slug="initial-pin",
        version=1,
        ir_json=json.dumps(build_accumulation_strategy_document()),
        validation_json="{}",
        explanation="test",
    )
    await model.AppConfig.create(
        key="accumulation_strategy_version_id", value=str(version.id), value_type="int"
    )
    service = BackupService()
    payload = await service.export_backup(True)
    payload["accumulation_strategies"]["versions"] = []
    with pytest.raises(ValueError, match="missing or unrelated strategy pins"):
        await service.restore_backup(payload, restore_trade_data=True)
    assert (
        await model.AppConfig.get(key="accumulation_strategy_version_id")
    ).value == str(version.id)
    await model.StrategyVersion.filter(id=version.id).delete()
    with pytest.raises(ValueError, match="missing a selected strategy"):
        await service.export_backup(True)


@pytest.mark.asyncio
async def test_restore_preserves_audit_update_times_used_for_latest_inventory_order(
    backup_db,
):
    from datetime import datetime, timezone

    await _seed(state="paused")
    original = datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    await model.AccumulationFillCheckpoint.all().update(updated_at=original)
    await model.AccumulationLifecycleOperation.all().update(updated_at=original)
    service = BackupService()
    payload = json.loads(json.dumps(await service.export_backup(True)))
    await service.restore_backup(payload, restore_trade_data=True)
    assert (await model.AccumulationFillCheckpoint.get()).updated_at == original
    assert (await model.AccumulationLifecycleOperation.get()).updated_at == original
