"""Docs-sync contract tests for the manual-orders run (task t10-docs).

Frozen from the acceptance criteria of the 20261216-manual-orders-dca
implement run (brief t10-docs), which themselves derive from the APPROVED
design record docs/designs/manual-order-both-modes.md. These tests pin the
REQUIRED CONTENT of the maintained docs; they never read production code and
never import application modules. Every pin is a contract identifier that the
shipped code or the shipped frontend vocabulary uses verbatim (endpoint paths,
typed reason codes, parameter names, role names, rendered labels, required
phrases) — not full-sentence pins — so natural documentation prose can satisfy
them.

Criteria and their enforcing tests:

1. docs/api.md documents the extended buy-endpoint contract: the
   ``type=market|limit`` selection, the limit price field, the typed
   mutation-result outcomes, the operation-id replay/mismatch behavior, the
   rejection reasons (``manual_limit_armed``, the pause, denylist, and
   venue-mismatch rejections), the cancel endpoint
   ``POST /orders/cancel-manual-limit/{symbol}``, and the notice feed
   ``GET /orders/manual-order-notices/{symbol}``.
   -> test_api_md_documents_the_extended_manual_order_endpoint_contract
2. docs/howto-operate-dca.md covers the operator workflow: Manual buy
   (market and limit), armed monitoring with the explicit Cancel action
   ("Cancel remainder" as shipped), the close-while-armed block (operator
   sell/stop refused until cancel), the engine cancel-before-sell behavior
   with its announcement, the Record buy rename, and the
   awaiting-reconciliation state with "do not resend" guidance.
   -> test_howto_documents_the_manual_order_operator_workflow
3. docs/reference-trade-ledger.md distinguishes the ``manual_order`` role
   (rendered "Manual buy (market/limit)"), the ``manual_buy`` role
   (rendered "Recorded buy"), and ``safety_order`` — matching the shipped
   frontend rendering.
   -> test_trade_ledger_reference_distinguishes_the_manual_order_roles
4. An exhaustive scan of EVERY tracked ``.md`` file (discovered via
   ``git ls-files``) shows no retired "Add manual buy" label anywhere.
   -> test_no_tracked_doc_keeps_the_retired_add_manual_buy_label

Criterion 4 scans every tracked markdown file. One file is excluded by
design: docs/designs/manual-order-both-modes.md is the APPROVED design
record whose four mentions of "Add manual buy" are historical quotations of
the retired label (the problem statement and the decision that the label
disappears). AGENTS.md requires preserving durable decisions in their
original record, and the run's file scope does not include the design
record, so rewriting those quotations would falsify history. The test
asserts the record is still tracked so the exclusion premise cannot rot;
any OTHER tracked doc (maintained docs, CHANGELOG, README, root notes)
carrying the retired label fails the scan.

What fails today (the RED observation of 2026-12-17):

- Criterion 1: api.md lacks the cancel endpoint path, the notice-feed path
  and its ``notices``/``engine_cancel`` keys, the ``manual_limit_armed``,
  ``operation_payload_mismatch``, ``blocked_global_pause``,
  ``blocked_mission_pause``, ``pair_denylisted``, and
  ``venue_environment_mismatch`` reason codes, and the "manual limit" /
  "limit price" contract vocabulary. The buy endpoint row, the operation-id
  header, the mutation statuses, and the bare ``market``/``limit``/``price``/
  ``type`` tokens are guards that stay green.
- Criterion 2: howto-operate-dca.md lacks the shipped vocabulary: the
  "Manual buy" and "Record buy" labels, the "Cancel remainder" action
  wording, the "Awaiting reconciliation" state, the "manual limit" concept,
  and any announcement wording for the engine cancel-before-sell behavior.
  The existing "do not resend" guidance, the ``/orders/buy/manual``
  endpoint, and the bare market/limit/armed tokens are guards.
- Criterion 3: reference-trade-ledger.md lacks the ``manual_order`` role,
  the "Manual buy" and "Recorded buy" rendered labels, and the market/limit
  suffix notation. The ``safety_order`` and ``manual_buy`` rows are guards.
- Criterion 4: guard only — no tracked doc outside the approved design
  record currently carries the retired label; the test fails if one is
  reintroduced anywhere.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
API_DOC = REPO_ROOT / "docs" / "api.md"
HOWTO_DOC = REPO_ROOT / "docs" / "howto-operate-dca.md"
LEDGER_DOC = REPO_ROOT / "docs" / "reference-trade-ledger.md"
DESIGN_RECORD = REPO_ROOT / "docs" / "designs" / "manual-order-both-modes.md"

RETIRED_LABEL = "Add manual buy"


def _read_doc(path: Path) -> str:
    """Return one doc's text, failing loudly when the doc is missing."""
    assert path.is_file(), f"missing documentation file: {path}"
    return path.read_text(encoding="utf-8")


def _missing_pins(text: str, pins: list[tuple[str, bool]]) -> list[str]:
    """Return the pins absent from the text (pin = needle, case-insensitive)."""
    missing: list[str] = []
    for needle, case_insensitive in pins:
        haystack = text.lower() if case_insensitive else text
        probe = needle.lower() if case_insensitive else needle
        if probe not in haystack:
            missing.append(needle)
    return missing


def test_api_md_documents_the_extended_manual_order_endpoint_contract() -> None:
    """Criterion 1: the extended buy/cancel/notices contract is in api.md.

    Fails if api.md stops documenting any contract identifier the shipped
    handler uses: the cancel endpoint path, the notice-feed path and its
    response keys, the typed rejection reasons (manual_limit_armed plus the
    pause, denylist and venue-mismatch codes), the operation-id mismatch
    code, or the manual-limit order-type vocabulary. The mutation-status and
    operation-header pins are guards: they were already documented and must
    stay documented.
    """
    text = _read_doc(API_DOC)
    pins: list[tuple[str, bool]] = [
        # Guards: already documented; the sync must not regress them.
        ("/orders/buy/{symbol}/{ordersize}", False),
        ("X-Moonwalker-Operation-Id", False),
        ("applied", False),
        ("deduplicated", False),
        ("rejected", False),
        ("stale", False),
        ("indeterminate", False),
        ("quarantined", False),
        # Order-type and limit-price parameter vocabulary (shipped handler:
        # query ``type``/``price`` or JSON body of the same names).
        ("market", False),
        ("limit", False),
        ("price", False),
        ("type", False),
        ("manual limit", True),
        ("limit price", True),
        # Typed rejection reason codes the shipped lifecycle emits.
        ("manual_limit_armed", False),
        ("blocked_global_pause", False),
        ("blocked_mission_pause", False),
        ("pair_denylisted", False),
        ("venue_environment_mismatch", False),
        # Operation-id replay/mismatch contract.
        ("operation_payload_mismatch", False),
        # Review-fix refinement: a mismatch over a definitively resolved
        # recorded placement reports the release-eligible variant.
        ("operation_payload_mismatch_resolved", False),
        # Confirmed-arm vs unconfirmed arming outcomes (review fix): the
        # confirmed-arm code is reserved for a verified durable slot write.
        ("manual_limit_arming_pending", False),
        ("manual_limit_arming_unconfirmed", False),
        # Re-review P1: the unconfirmed outcome's quarantine routing into
        # the placement-recovery machinery must be documented.
        ("quarantined for placement recovery", False),
        # Re-review round 8 P2: the engine-exit story must not overstate
        # freedom — an unconfirmed arm has no slot to cancel through, and
        # the journal guard blocks engine sells until the quarantined
        # placement resolves. Both cases are documented phrases.
        ("no slot to cancel", True),
        ("blocks engine sells", True),
        # Cancel endpoint and notice feed (shipped routes and response keys).
        ("/orders/cancel-manual-limit/{symbol}", False),
        ("/orders/manual-order-notices/{symbol}", False),
        ("notices", False),
        ("engine_cancel", False),
    ]
    missing = _missing_pins(text, pins)
    assert not missing, (
        "docs/api.md is missing the extended manual-order contract pins: "
        f"{missing}. Every pin is a shipped contract identifier (endpoint "
        "path, reason code, parameter name, or response key); document them "
        "in natural prose."
    )


def test_howto_documents_the_manual_order_operator_workflow() -> None:
    """Criterion 2: the operator workflow is documented with shipped wording.

    Fails if howto-operate-dca.md stops covering Manual buy (market and
    limit), armed monitoring with the explicit Cancel action, the
    close-while-armed block, the engine cancel-before-sell behavior with its
    announcement, the Record buy rename, or the awaiting-reconciliation
    state. The "do not resend" guidance and the ``/orders/buy/manual``
    endpoint pins are guards: they already exist and must survive the sync.
    """
    text = _read_doc(HOWTO_DOC)
    pins: list[tuple[str, bool]] = [
        # Shipped UI vocabulary (useOpenTradeColumns menu rows,
        # ManualLimitMonitor, ManualOrderReceipt).
        ("Manual buy", False),
        ("Record buy", False),
        ("Cancel remainder", False),
        ("Awaiting reconciliation", False),
        # The armed manual limit is the noun phrase the shipped close-block
        # message and engine-cancel announcement build on.
        ("manual limit", True),
        # The engine cancel-before-sell behavior is always announced; the
        # docs must carry that announcement in some wording.
        ("announce", True),
        # Guards: existing contract content the sync must not regress.
        ("/orders/buy/manual", False),
        ("resend", True),
        ("armed", True),
        ("market", False),
        ("limit", False),
    ]
    missing = _missing_pins(text, pins)
    assert not missing, (
        "docs/howto-operate-dca.md is missing the manual-order workflow "
        f"pins: {missing}. Document Manual buy (market and limit), armed "
        "monitoring with the explicit Cancel action, the close-while-armed "
        "block, the engine cancel-before-sell behavior with its "
        "announcement, the Record buy rename, and the awaiting-"
        "reconciliation state with its do-not-resend guidance."
    )


def test_trade_ledger_reference_distinguishes_the_manual_order_roles() -> None:
    """Criterion 3: the role table distinguishes all three buy roles.

    Fails if reference-trade-ledger.md stops distinguishing ``manual_order``
    (rendered "Manual buy (market/limit)"), ``manual_buy`` (rendered
    "Recorded buy"), and ``safety_order``. The rendered labels and the
    market/limit suffix notation must match the shipped frontend rendering
    (OpenTradeExpandedRow/ClosedTradeExpandedRow render
    ``manual_order`` as "Manual buy (market)"/"Manual buy (limit)" and
    ``manual_buy`` as "Recorded buy").
    """
    text = _read_doc(LEDGER_DOC)
    pins: list[tuple[str, bool]] = [
        ("manual_order", False),
        ("Manual buy", False),
        ("Recorded buy", False),
        # Guards: the pre-existing role rows must survive the sync.
        ("safety_order", False),
        ("manual_buy", False),
    ]
    missing = _missing_pins(text, pins)
    assert not missing, (
        "docs/reference-trade-ledger.md is missing the manual-order role "
        f"pins: {missing}."
    )
    # The market/limit suffix notation, in either the combined
    # "Manual buy (market/limit)" form or the per-type rendered form.
    assert "market/limit" in text or ("(market)" in text and "(limit)" in text), (
        "docs/reference-trade-ledger.md must show the market/limit suffix of "
        'the manual_order rendering ("Manual buy (market/limit)", matching '
        "the shipped frontend rendering)."
    )


def test_no_tracked_doc_keeps_the_retired_add_manual_buy_label() -> None:
    """Criterion 4: exhaustive scan — no retired label in any tracked doc.

    Walks every tracked ``.md`` file via ``git ls-files`` so a leftover
    anywhere fails, and asserts the scan universe still contains the synced
    docs plus the approved design record (the exclusion premise). The design
    record is excluded because its mentions of the retired label are
    historical quotations of the decision that removed it; see the module
    docstring.
    """
    result = subprocess.run(
        ["git", "ls-files"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    tracked_markdown = sorted(
        path for path in result.stdout.splitlines() if path.endswith(".md")
    )
    # Completeness: the scan universe is real and covers the docs this run
    # syncs plus the excluded design record.
    required = [
        "docs/api.md",
        "docs/howto-operate-dca.md",
        "docs/reference-trade-ledger.md",
        str(DESIGN_RECORD.relative_to(REPO_ROOT)),
    ]
    absent = [path for path in required if path not in tracked_markdown]
    assert not absent, f"tracked markdown scan universe is missing {absent}"
    assert DESIGN_RECORD.is_file(), "the approved design record must remain"

    violations: list[str] = []
    for rel_path in tracked_markdown:
        if rel_path == str(DESIGN_RECORD.relative_to(REPO_ROOT)):
            continue
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        if RETIRED_LABEL in text:
            violations.append(rel_path)
    assert not violations, (
        f"the retired label {RETIRED_LABEL!r} remains in tracked docs: "
        f"{violations}. The shipped vocabulary is 'Manual buy' (real order) "
        "and 'Record buy' (ledger-only record)."
    )


def test_api_md_engine_exit_paragraph_is_single_and_accurate() -> None:
    """Re-review round-9 P3 (P-DOCS closure): the engine-exit contract
    appears exactly once — the T26 mutant-restore artifact duplicated the
    engine-cancel sentence — and the unconfirmed-arm shape is described
    as the slot-write persistence failure it is (the exchange order id
    was already recorded; the durable armed-slot write is what failed)."""
    text = _read_doc(API_DOC)
    normalized = " ".join(text.split())
    # Completeness: the engine-cancel sentence count equals 1 — the
    # count fails on the duplicate (the artifact's shape) and on a
    # removal.
    engine_cancel_sentence = (
        "Engine sells first cancel an armed manual limit "
        "through the confirmed-cancel path"
    )
    assert normalized.count(engine_cancel_sentence) == 1, (
        "the engine-cancel sentence must appear exactly once (the T26 "
        "mutant-restore artifact duplicated it)"
    )
    # The unconfirmed-arm shape names the durable armed-slot write
    # failure; the 'acknowledgement was lost' misdescription is gone.
    assert "armed-slot write failed" in text, (
        "the unconfirmed arm must be described as the slot-write "
        "persistence failure it is"
    )
    assert "acknowledgement was lost before the slot write" not in text, (
        "the slot-write failure must not be misdescribed as a lost "
        "acknowledgement — the exchange order id was already recorded"
    )
    # The T26 case pins survive the rewrap (the pins are raw substring
    # checks: the phrases stay on single markdown source lines).
    missing = _missing_pins(
        text,
        [("no slot to cancel", True), ("blocks engine sells", True)],
    )
    assert not missing, f"the round-8 engine-exit case pins regressed: {missing}"
