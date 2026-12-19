"""Defensive-branch coverage for the manual-order notice feed and placement
journal guards.

The frozen t7b suite pins the notice-feed happy paths (a successful engine
cancel, an aborted engine cancel, a quarantined manual limit) and the safe
request-key allow-list. This module covers the remaining defensive branches
of ``service/orders/placement/intents.py``:

* notice derivation edges: the operator-cancel replay record shape (the
  top-level manual-limit cancel marker), metadata payloads that are not
  JSON strings, metadata without the cancel marker, confirmed operator
  cancels (never surfaced), accumulation-routed limit placements (never
  surfaced), fail-closed condition text for unknown and empty reason codes,
  the journal-read-failure degradation, and the empty-symbol guard;
* the engine-sell-context vocabulary mapping (empty, unmapped, and the
  idempotent pre-mapped values);
* the notice timestamp fallback when a journal row carries no timestamps;
* the durable-request sanitizer dropping non-scalar values;
* the placement-service entry guards: claim without an id, reconciliation
  without an id, quarantine release without an id, and an empty release
  reason code;
* the operation-id reuse guard across different execution scopes;
* the SUBMITTING transition stamp;
* the repair/recovery transaction guards: resolution combined with a
  startup recovery target, a recovery target without exchange identity, a
  recovery target whose durable identity changed, a resolution with the
  wrong placement set, and a resolution whose quarantined row changed
  before the repair committed.

Staging follows the landed suites' patterns: a real SQLite DB per test and
durable placement-journal state as the assertion surface.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import model
import pytest
import pytest_asyncio
from controller import orders as orders_controller
from httpx import ASGITransport, AsyncClient
from litestar import Litestar
from service.orders.exchange.capabilities import exchange_execution_scope
from service.orders.placement.intents import (
    ManualOrderNoticeReadError,
    PlacementAction,
    PlacementIntentService,
    PlacementIntentState,
    QuarantineResolution,
    RecoveryTarget,
    _manual_order_notice_from_row,
    _safe_request_payload,
    list_manual_order_notices,
    map_engine_sell_context,
    mark_placements_persisted_in_transaction,
    validate_repair_target_in_transaction,
)
from tortoise import Tortoise
from tortoise.transactions import in_transaction

SYMBOL = "BTC/USDC"

# The frozen operator-facing condition vocabulary rendered verbatim by the
# notice feed.
CONDITION_CANCEL_RESPONSE_LOST = (
    "The exchange cancel response was lost; the armed manual limit may still be live."
)
CONDITION_CANCEL_NOT_CONFIRMED = "The exchange did not confirm the manual limit cancel."
CONDITION_ENGINE_CANCEL = "An engine-driven sell canceled the armed manual limit order."
CONDITION_QUARANTINE_FILL_MISSING = "Terminal order evidence proved no fill quantity."
CONDITION_UNKNOWN_CODE = "The manual limit placement ended unresolved (weird_code)."
CONDITION_GENERIC = "The manual limit placement ended unresolved."
UNBLOCK_CANCEL = "Reconcile the unresolved manual limit cancel"
UNBLOCK_QUARANTINE = "Review and repair the quarantined manual limit placement"


@pytest_asyncio.fixture
async def db(tmp_path):
    """A real SQLite DB with the full schema, closed after each test."""
    database_path = tmp_path / "manual-order-notices.sqlite"
    await Tortoise.init(
        db_url=f"sqlite://{database_path}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


async def _create_journal_row(
    *,
    operation_id: str,
    state: str,
    action: str = PlacementAction.CANCEL.value,
    side: str = "buy",
    order_type: str = "limit",
    symbol: str = SYMBOL,
    request_payload: dict[str, Any] | None = None,
    reason_code: str | None = None,
    exchange_order_id: str | None = None,
    completed_at: datetime | None = None,
) -> model.PlacementIntent:
    """Stage one durable placement-journal row."""
    return await model.PlacementIntent.create(
        operation_id=operation_id,
        exchange_name="binance",
        symbol=symbol,
        action=action,
        side=side,
        order_type=order_type,
        state=state,
        exchange_order_id=exchange_order_id,
        reason_code=reason_code,
        request_json=json.dumps(
            request_payload if request_payload is not None else {"symbol": symbol},
            sort_keys=True,
        ),
        completed_at=completed_at,
    )


def _cancel_metadata_payload(
    *,
    canceled_by: str,
    engine_sell_reason: str | None = None,
) -> dict[str, Any]:
    """Return the derived CANCEL journal write request shape."""
    metadata: dict[str, Any] = {
        "manual_limit_cancel": True,
        "canceled_by": canceled_by,
    }
    if engine_sell_reason:
        metadata["engine_sell_reason"] = engine_sell_reason
    return {
        "symbol": SYMBOL,
        "side": "buy",
        "ordertype": "limit",
        "metadata_json": json.dumps(metadata, sort_keys=True),
    }


# ---------------------------------------------------------------------------
# Notice-feed derivation edges (DB-driven).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unresolved_operator_cancel_surfaces_a_failure_notice(db) -> None:
    """An operator cancel stuck unresolved surfaces its durable condition."""
    await _create_journal_row(
        operation_id="op-cancel-operator-unresolved",
        state=PlacementIntentState.RECONCILING.value,
        request_payload=_cancel_metadata_payload(canceled_by="operator"),
        reason_code="cancel_not_confirmed",
        exchange_order_id="exchange-order-operator",
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert len(notices) == 1
    notice = notices[0]
    assert notice["id"] == "op-cancel-operator-unresolved"
    assert notice["kind"] == "failure"
    assert notice["engine_sell_context"] is None
    assert notice["condition"] == CONDITION_CANCEL_NOT_CONFIRMED
    assert notice["unblock_label"] == UNBLOCK_CANCEL
    assert notice["exchange_order_id"] == "exchange-order-operator"


@pytest.mark.asyncio
async def test_a_lost_cancel_response_names_the_lost_response_condition(db) -> None:
    """The fail-closed lost-response code renders its own condition text."""
    await _create_journal_row(
        operation_id="op-cancel-lost-response",
        state=PlacementIntentState.INDETERMINATE.value,
        request_payload=_cancel_metadata_payload(
            canceled_by="engine", engine_sell_reason="take_profit"
        ),
        reason_code="cancel_response_lost",
        exchange_order_id="exchange-order-lost",
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert len(notices) == 1
    notice = notices[0]
    assert notice["kind"] == "failure"
    assert notice["engine_sell_context"] == "TP"
    assert notice["condition"] == CONDITION_CANCEL_RESPONSE_LOST
    assert notice["unblock_label"] == UNBLOCK_CANCEL


@pytest.mark.asyncio
async def test_a_top_level_cancel_marker_on_the_replay_record_surfaces(
    db,
) -> None:
    """The operator replay record shape carries the marker at the top level."""
    await _create_journal_row(
        operation_id="op-cancel-replay-record",
        state=PlacementIntentState.COMPLETED.value,
        request_payload={
            "symbol": SYMBOL,
            "side": "buy",
            "ordertype": "limit",
            "manual_limit_cancel": True,
            "canceled_by": "engine",
            "engine_sell_reason": "stop_loss",
        },
        exchange_order_id="exchange-order-replay",
        completed_at=datetime.now(timezone.utc),
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert len(notices) == 1
    notice = notices[0]
    assert notice["kind"] == "engine_cancel"
    assert notice["engine_sell_context"] == "SL"
    assert notice["condition"] == CONDITION_ENGINE_CANCEL
    assert notice["unblock_label"] is None
    assert notice["exchange_order_id"] == "exchange-order-replay"


@pytest.mark.asyncio
async def test_cancel_rows_without_readable_cancel_metadata_surface_nothing(
    db,
) -> None:
    """Unparseable or marker-less metadata is not a manual-limit cancel."""
    await _create_journal_row(
        operation_id="op-cancel-bad-metadata",
        state=PlacementIntentState.INDETERMINATE.value,
        request_payload={"symbol": SYMBOL, "metadata_json": "not-json"},
        exchange_order_id="exchange-order-bad",
    )
    await _create_journal_row(
        operation_id="op-cancel-marker-false",
        state=PlacementIntentState.INDETERMINATE.value,
        request_payload={
            "symbol": SYMBOL,
            "metadata_json": json.dumps(
                {"manual_limit_cancel": False, "canceled_by": "engine"},
                sort_keys=True,
            ),
        },
        exchange_order_id="exchange-order-false",
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert notices == [], (
        "a CANCEL row without proven manual-limit cancel metadata must surface nothing"
    )


@pytest.mark.asyncio
async def test_a_cancel_marker_as_a_native_dict_metadata_is_recognized(
    db,
) -> None:
    """The metadata payload may already be a mapping, not a JSON string."""
    await _create_journal_row(
        operation_id="op-cancel-dict-metadata",
        state=PlacementIntentState.COMPLETED.value,
        request_payload={
            "symbol": SYMBOL,
            "side": "buy",
            "ordertype": "limit",
            "metadata_json": {
                "manual_limit_cancel": True,
                "canceled_by": "engine",
                "engine_sell_reason": "autopilot_timeout",
            },
        },
        exchange_order_id="exchange-order-dict-metadata",
        completed_at=datetime.now(timezone.utc),
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert len(notices) == 1
    notice = notices[0]
    assert notice["kind"] == "engine_cancel"
    assert notice["engine_sell_context"] == "autopilot"
    assert notice["condition"] == CONDITION_ENGINE_CANCEL


@pytest.mark.asyncio
async def test_a_confirmed_operator_cancel_never_surfaces(db) -> None:
    """Only engine cancels and unresolved cancels surface; confirmed operator
    cancels are retired history."""
    await _create_journal_row(
        operation_id="op-cancel-operator-confirmed",
        state=PlacementIntentState.COMPLETED.value,
        request_payload=_cancel_metadata_payload(canceled_by="operator"),
        exchange_order_id="exchange-order-confirmed",
        completed_at=datetime.now(timezone.utc),
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert notices == []


@pytest.mark.asyncio
async def test_accumulation_routed_limit_placements_never_surface(db) -> None:
    """Accumulation limit placements belong to the accumulation surface."""
    await _create_journal_row(
        operation_id="op-acc-operation-id",
        state=PlacementIntentState.QUARANTINED.value,
        action=PlacementAction.BUY.value,
        request_payload={
            "symbol": SYMBOL,
            "accumulation_operation_id": "op-accumulation-1",
        },
        reason_code="buy_fill_evidence_missing",
    )
    await _create_journal_row(
        operation_id="op-acc-metadata-string",
        state=PlacementIntentState.QUARANTINED.value,
        action=PlacementAction.BUY.value,
        request_payload={
            "symbol": SYMBOL,
            "metadata_json": json.dumps(
                {"accumulation": {"phase": "entry"}}, sort_keys=True
            ),
        },
        reason_code="buy_fill_evidence_missing",
    )
    await _create_journal_row(
        operation_id="op-acc-metadata-dict",
        state=PlacementIntentState.QUARANTINED.value,
        action=PlacementAction.BUY.value,
        request_payload={
            "symbol": SYMBOL,
            "metadata_json": {"accumulation": {"phase": "entry"}},
        },
        reason_code="buy_fill_evidence_missing",
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert notices == [], (
        "accumulation limit placements must never reach the manual-order banner"
    )


@pytest.mark.asyncio
async def test_a_quarantined_limit_with_an_unknown_reason_names_the_code(
    db,
) -> None:
    """Unknown fail-closed reason codes fall back to a named condition."""
    await _create_journal_row(
        operation_id="op-quarantine-unknown-code",
        state=PlacementIntentState.QUARANTINED.value,
        action=PlacementAction.BUY.value,
        request_payload={"symbol": SYMBOL},
        reason_code="weird_code",
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert len(notices) == 1
    notice = notices[0]
    assert notice["kind"] == "failure"
    assert notice["condition"] == CONDITION_UNKNOWN_CODE
    assert notice["unblock_label"] == UNBLOCK_QUARANTINE


@pytest.mark.asyncio
async def test_a_quarantined_limit_without_a_reason_gets_the_generic_condition(
    db,
) -> None:
    """An empty reason code renders the generic unresolved condition."""
    await _create_journal_row(
        operation_id="op-quarantine-no-code",
        state=PlacementIntentState.RESTORED_QUARANTINED.value,
        action=PlacementAction.BUY.value,
        request_payload={"symbol": SYMBOL},
        reason_code=None,
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert len(notices) == 1
    notice = notices[0]
    assert notice["kind"] == "failure"
    assert notice["condition"] == CONDITION_GENERIC
    assert notice["unblock_label"] == UNBLOCK_QUARANTINE


@pytest.mark.asyncio
async def test_a_quarantined_limit_with_unparseable_metadata_still_surfaces(
    db,
) -> None:
    """Unparseable metadata degrades to non-accumulation, not to silence."""
    await _create_journal_row(
        operation_id="op-quarantine-bad-metadata",
        state=PlacementIntentState.QUARANTINED.value,
        action=PlacementAction.BUY.value,
        request_payload={"symbol": SYMBOL, "metadata_json": "not-json"},
        reason_code="buy_fill_evidence_missing",
    )

    notices = await list_manual_order_notices(SYMBOL)

    assert len(notices) == 1
    notice = notices[0]
    assert notice["kind"] == "failure"
    assert notice["condition"] == CONDITION_QUARANTINE_FILL_MISSING
    assert notice["unblock_label"] == UNBLOCK_QUARANTINE


@pytest.mark.asyncio
async def test_the_notice_feed_rejects_an_empty_symbol_without_touching_the_journal(
    db,
) -> None:
    """An empty symbol degrades to an empty feed without a journal read."""
    assert await list_manual_order_notices("") == []
    assert await list_manual_order_notices("   ") == []


@pytest.mark.asyncio
async def test_the_notice_feed_reports_a_distinguishable_read_failure(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scoped re-verification #5 P2 (T47): a journal read failure raises
    the dedicated error — never a silent empty list. A 200 + empty would
    let the client cache an erroneous empty result as a successful read
    (and the banner feed's retention would stick to it while a quarantine
    may still be active)."""
    await _create_journal_row(
        operation_id="op-feed-unreadable",
        state=PlacementIntentState.QUARANTINED.value,
        action=PlacementAction.BUY.value,
        request_payload={"symbol": SYMBOL},
        reason_code="buy_fill_evidence_missing",
    )

    original_filter = model.PlacementIntent.filter

    def journal_unavailable(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("placement journal unavailable")

    model.PlacementIntent.filter = journal_unavailable  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]
    try:
        with pytest.raises(ManualOrderNoticeReadError):
            await list_manual_order_notices(SYMBOL)
    finally:
        model.PlacementIntent.filter = original_filter  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_the_notices_endpoint_maps_a_read_failure_to_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scoped re-verification #5 P2 (T47): the endpoint maps the dedicated
    read failure to a distinguishable HTTP 503 — never 200 + empty (the
    client would cache the erroneous empty as a successful read)."""

    async def journal_unavailable(symbol: str) -> list[dict[str, Any]]:
        raise ManualOrderNoticeReadError(symbol)

    monkeypatch.setattr(
        orders_controller.intents,
        "list_manual_order_notices",
        journal_unavailable,
    )
    app = Litestar(
        route_handlers=[orders_controller.list_manual_order_notices],
        openapi_config=None,
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        response = await http.get("/orders/manual-order-notices/BTC/USDC")

    assert response.status_code == 503


@pytest.mark.asyncio
async def test_the_notices_endpoint_keeps_the_genuine_empty_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful read with no surfaced state still returns 200 + the
    empty list (the client caches it as a success, correctly)."""

    async def no_notices(symbol: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(
        orders_controller.intents,
        "list_manual_order_notices",
        no_notices,
    )
    app = Litestar(
        route_handlers=[orders_controller.list_manual_order_notices],
        openapi_config=None,
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        response = await http.get("/orders/manual-order-notices/BTC/USDC")

    assert response.status_code == 200
    assert response.json() == {"notices": []}


# ---------------------------------------------------------------------------
# Pure derivation helpers.
# ---------------------------------------------------------------------------


def test_the_engine_sell_context_vocabulary_maps_every_frozen_reason() -> None:
    """The frozen engine-sell vocabulary maps; everything else is None."""
    assert map_engine_sell_context("take_profit") == "TP"
    assert map_engine_sell_context("trailing_take_profit") == "TP"
    assert map_engine_sell_context("stop_loss") == "SL"
    assert map_engine_sell_context("autopilot_timeout") == "autopilot"
    # Pre-mapped durable values map to themselves (idempotent).
    assert map_engine_sell_context("tp") == "TP"
    assert map_engine_sell_context("sl") == "SL"
    assert map_engine_sell_context("autopilot") == "autopilot"
    # Normalization: case and surrounding whitespace are irrelevant.
    assert map_engine_sell_context("  TAKE_PROFIT ") == "TP"
    # Unmapped and empty reasons never render a context.
    assert map_engine_sell_context("mystery_reason") is None
    assert map_engine_sell_context("") is None
    assert map_engine_sell_context("   ") is None
    assert map_engine_sell_context(None) is None


def test_a_journal_row_without_any_timestamp_gets_a_live_notice_time(
    db,
) -> None:
    """The notice timestamp falls back to now when the row has none."""
    before = datetime.now(timezone.utc)
    row = SimpleNamespace(
        operation_id="op-no-timestamps",
        symbol=SYMBOL,
        state=PlacementIntentState.QUARANTINED.value,
        action=PlacementAction.BUY.value,
        side="buy",
        order_type="limit",
        exchange_order_id=None,
        reason_code="buy_fill_evidence_missing",
        request_json=json.dumps({"symbol": SYMBOL}, sort_keys=True),
        completed_at=None,
        updated_at=None,
        created_at=None,
    )

    notice = _manual_order_notice_from_row(row)

    assert notice is not None
    created_at = datetime.fromisoformat(notice["created_at"])
    assert created_at >= before - timedelta(seconds=5)


# ---------------------------------------------------------------------------
# Durable-request sanitizer and placement-service entry guards.
# ---------------------------------------------------------------------------


def test_the_safe_request_payload_drops_non_scalar_values() -> None:
    """Only JSON-scalar allow-listed keys survive the durable sanitizer."""
    payload = _safe_request_payload(
        {
            "symbol": SYMBOL,
            "side": "buy",
            "manual_order_type": "limit",
            "ordersize": 25.0,
            "metadata_json": {"not": "a string"},
            "deal_id": ["not", "a", "string"],
            "api_key": "xxxxxxxxxx",
        }
    )

    assert payload["symbol"] == SYMBOL
    assert payload["side"] == "buy"
    assert payload["manual_order_type"] == "limit"
    assert payload["ordersize"] == 25.0
    assert "metadata_json" not in payload
    assert "deal_id" not in payload
    assert "api_key" not in payload


@pytest.mark.asyncio
async def test_claiming_and_reconciling_without_an_operation_id_fail_closed(
    db,
) -> None:
    """The service entries refuse a missing durable identity."""
    service = PlacementIntentService()

    assert await service.claim_submission(None) is True

    with pytest.raises(ValueError):
        await service.mark_reconciling(None)


@pytest.mark.asyncio
async def test_releasing_quarantine_requires_an_operation_id(db) -> None:
    """A quarantine release without an id is refused."""
    service = PlacementIntentService()

    with pytest.raises(ValueError):
        await service.release_quarantine(
            "", PlacementIntentState.COMPLETED, reason_code="x"
        )


@pytest.mark.asyncio
async def test_an_empty_release_reason_code_does_not_touch_the_row(db) -> None:
    """An empty release reason is skipped, never persisted as empty."""
    row = await _create_journal_row(
        operation_id="op-release-empty-reason",
        state=PlacementIntentState.QUARANTINED.value,
        action=PlacementAction.BUY.value,
        request_payload={"symbol": SYMBOL},
        reason_code="original_reason",
    )
    service = PlacementIntentService()

    released = await service.release_quarantine(
        row.operation_id,
        PlacementIntentState.COMPLETED,
        reason_code="",
    )

    assert released is not None
    assert str(released.state) == PlacementIntentState.COMPLETED.value
    assert released.reason_code == "original_reason"
    assert released.completed_at is not None


@pytest.mark.asyncio
async def test_reusing_an_operation_id_under_another_execution_scope_is_refused(
    db,
) -> None:
    """One operation id never crosses an account/environment scope."""
    service = PlacementIntentService()
    demo_config = {"exchange": "binance", "dry_run": True}
    live_config = {"exchange": "binance", "dry_run": False}
    order = {
        "operation_id": "op-scope-guard",
        "symbol": SYMBOL,
        "side": "buy",
        "ordertype": "limit",
        "ordersize": 25.0,
    }

    await service.prepare(
        dict(order), demo_config, action="buy", side="buy", order_type="limit"
    )

    with pytest.raises(ValueError, match="another account/environment"):
        await service.prepare(
            dict(order), live_config, action="buy", side="buy", order_type="limit"
        )


@pytest.mark.asyncio
async def test_the_submitting_transition_stamps_the_submission_time(db) -> None:
    """The PREPARED -> SUBMITTING transition records when the effect submitted."""
    service = PlacementIntentService()
    config = {"exchange": "binance", "dry_run": True}
    order = {
        "operation_id": "op-submitting-stamp",
        "symbol": SYMBOL,
        "side": "buy",
        "ordertype": "limit",
        "ordersize": 25.0,
    }

    prepared = await service.prepare(
        dict(order), config, action="buy", side="buy", order_type="limit"
    )
    assert prepared.intent is not None
    assert prepared.intent.submitted_at is None

    transitioned = await service.transition(
        prepared.operation_id, PlacementIntentState.SUBMITTING
    )

    assert transitioned is not None
    assert str(transitioned.state) == PlacementIntentState.SUBMITTING.value
    assert transitioned.submitted_at is not None


# ---------------------------------------------------------------------------
# Repair/recovery transaction guards.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_recovery_target_cannot_combine_with_an_operator_resolution(
    db,
) -> None:
    """Startup recovery and operator repair never share one verification."""
    resolution = QuarantineResolution(
        operation_id="op-combined",
        request_json="{}",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        exchange_name="binance",
        exchange_order_id=None,
        expected_exchange_order_id=None,
        client_order_id=None,
        deal_id=None,
        base_buy=False,
        execution_scope="scope",
        config_provider=lambda: {"exchange": "binance", "dry_run": True},
        reason_code="operator_repair",
        result={},
    )
    target = RecoveryTarget(
        operation_id="op-combined",
        request_json="{}",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        deal_id=None,
        exchange_order_id="exchange-order-1",
        client_order_id=None,
        base_buy=False,
    )

    with pytest.raises(ValueError, match="cannot combine"):
        await validate_repair_target_in_transaction(
            resolution, None, symbol=SYMBOL, recovery_target=target
        )


@pytest.mark.asyncio
async def test_a_startup_recovery_target_without_exchange_identity_is_refused(
    db,
) -> None:
    """A recovery target lacking the exchange order identity is refused."""
    target = RecoveryTarget(
        operation_id="op-no-identity",
        request_json="{}",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        deal_id=None,
        exchange_order_id=None,
        client_order_id=None,
        base_buy=False,
    )

    with pytest.raises(ValueError, match="exchange order identity"):
        await validate_repair_target_in_transaction(
            None, None, symbol=SYMBOL, recovery_target=target
        )


@pytest.mark.asyncio
async def test_a_recovery_target_whose_durable_identity_changed_is_refused(
    db,
) -> None:
    """The recovery re-verifies the durable row inside the booking transaction."""
    await _create_journal_row(
        operation_id="op-recovery-changed",
        state=PlacementIntentState.PREPARED.value,
        action=PlacementAction.BUY.value,
        request_payload={"symbol": SYMBOL},
        exchange_order_id="exchange-order-recovery",
    )
    target = RecoveryTarget(
        operation_id="op-recovery-changed",
        request_json=json.dumps({"symbol": SYMBOL}, sort_keys=True),
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        deal_id=None,
        exchange_order_id="exchange-order-recovery",
        client_order_id=None,
        base_buy=False,
    )

    async with in_transaction() as connection:
        with pytest.raises(ValueError, match="identity changed"):
            await validate_repair_target_in_transaction(
                None, connection, symbol=SYMBOL, recovery_target=target
            )


@pytest.mark.asyncio
async def test_a_resolution_must_match_exactly_one_placement(db) -> None:
    """A repair resolution never spans multiple placements."""
    config = {"exchange": "binance", "dry_run": True}
    resolution = QuarantineResolution(
        operation_id="op-repair-one",
        request_json="{}",
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        exchange_name="binance",
        exchange_order_id="exchange-order-repair",
        expected_exchange_order_id="exchange-order-repair",
        client_order_id=None,
        deal_id=None,
        base_buy=False,
        execution_scope=exchange_execution_scope(config),
        config_provider=lambda: config,
        reason_code="operator_repair",
        result={},
    )

    async with in_transaction() as connection:
        with pytest.raises(ValueError, match="exactly one placement"):
            await mark_placements_persisted_in_transaction(
                ["op-repair-one", "op-repair-two"], connection, resolution=resolution
            )


@pytest.mark.asyncio
async def test_a_resolution_over_a_changed_quarantined_row_is_refused(db) -> None:
    """The quarantined row must still match when the repair commits."""
    request_json = json.dumps({"symbol": SYMBOL, "side": "buy"}, sort_keys=True)
    # The row exists but is no longer quarantined: the repair cannot commit.
    await _create_journal_row(
        operation_id="op-repair-drifted",
        state=PlacementIntentState.ACCEPTED.value,
        action=PlacementAction.BUY.value,
        request_payload={"symbol": SYMBOL, "side": "buy"},
        exchange_order_id="exchange-order-repair",
    )
    config = {"exchange": "binance", "dry_run": True}
    resolution = QuarantineResolution(
        operation_id="op-repair-drifted",
        request_json=request_json,
        symbol=SYMBOL,
        action=PlacementAction.BUY.value,
        exchange_name="binance",
        exchange_order_id="exchange-order-repair",
        expected_exchange_order_id="exchange-order-repair",
        client_order_id=None,
        deal_id=None,
        base_buy=False,
        execution_scope=exchange_execution_scope(config),
        config_provider=lambda: config,
        reason_code="operator_repair",
        result={"repaired": True},
    )

    async with in_transaction() as connection:
        with pytest.raises(ValueError, match="changed before repair committed"):
            await mark_placements_persisted_in_transaction(
                ["op-repair-drifted"], connection, resolution=resolution
            )
