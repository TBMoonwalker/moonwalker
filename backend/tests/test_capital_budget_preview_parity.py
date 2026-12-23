"""Cross-language parity pin for the capital-budget preview.

The frontend helper ``frontend/src/helpers/capitalBudgetPreview.ts`` mirrors the
baseline reserve, incremental base-order budget, and buffer normalization of
``service.orders.admission.capital_budget_logic`` so the capital-settings
preview stays in lockstep
with the admission gate in ``evaluate_capital_budget``.

This contract test recomputes the same shared numeric vectors the frontend test
(``frontend/tests-vitest/capital-budget-preview.test.ts``) asserts, using the
backend primitives. If a future edit changes the backend math, this test fails,
signaling that the frontend mirror must be updated; the frontend's own test fails
on its side if it drifts. The two together pin the shared formula.

Documented boundaries (intentional, not defects):
- Rounding: JS Math.round(x*1e8)/1e8 (half-up) and Python round(x, 8) (banker's)
   agree on every realistic money value; they can disagree only on exact
   8th-decimal ties, which these vectors deliberately avoid.
- Data source: the preview reads the live ``openTrades`` feed, whereas the gate
   reads ``model.OpenTrades``. The preview is display-only and never gates
   execution; on disconnect it shows "unavailable" instead of a stale reserve.
- Gate vs preview: the frontend applies the buffer only while dynamic DCA is on,
   but the config load flow forces the buffer to 0 when dynamic DCA is off, so
   the two agree for every value the preview can show.
"""

import json
import os

import model
import pytest
import service.orders.admission.capital_budget_logic as cb
from service.orders.admission.capital_budget import (
    CapitalBudgetService,
    load_pending_capital,
)
from service.trading import AccumulationStateError
from tortoise import Tortoise

# Shared draft, matching frontend/tests-vitest/capital-budget-preview.test.ts:
# base order 12 USDC, max safety orders 5, reserve on, buffer 30% (API ratio 0.30),
# dynamic DCA on. "bo" mirrors the frontend baseOrderSize used for open-deal
# reserves; the new-deal vectors pass the base explicitly.
_DRAFT_CONFIG = {
    "capital_max_fund": 2500.0,
    "capital_reserve_safety_orders": True,
    "capital_budget_buffer_pct": 30,
    "dynamic_dca": True,
    "bo": 12.0,
    "mstc": 5,
}
_BASE = 12.0
_MIXED_OPEN_TRADES = [
    {"so_count": 2},
    {"so_count": 5},
    {"so_count": 6},
    {"so_count": 0, "unsellable_amount": 1.0, "unsellable_reason": "dust"},
]


def _requirement(buffer_value: object, reserve: bool) -> float:
    """Return the backend required_quote for a base order at the given buffer."""
    config = {
        **_DRAFT_CONFIG,
        "capital_budget_buffer_pct": buffer_value,
        "capital_reserve_safety_orders": reserve,
    }
    check = cb.evaluate_capital_budget(
        config,
        {"symbol": "NIL/USDC", "ordersize": _BASE, "baseorder": True},
        funds_locked=0.0,
        open_trade_reserve=0.0,
        pending_quote=0.0,
        closed_profit=0.0,
    )
    assert check.required_quote is not None
    return check.required_quote


def test_new_deal_reserve_matches_frontend_field() -> None:
    # newDealReserve = base * maxSafetyOrders
    assert (
        cb.estimate_remaining_trade_reserve(_DRAFT_CONFIG, 0, base_order_size=_BASE)
        == 60.0
    )


def test_new_deal_baseline_matches_frontend_field() -> None:
    # newDealBaseline = base + reserve = base * (1 + maxSafetyOrders)
    assert cb.estimate_full_trade_budget(_DRAFT_CONFIG, _BASE) == 72.0


def test_new_deal_requirement_with_buffer_matches_frontend_field() -> None:
    # newDealRequirement = round(72 * 1.30, 8); 30 and 0.3 both normalize to 0.3.
    assert _requirement(30, True) == 93.6
    assert _requirement(0.3, True) == 93.6


def test_disabled_reserve_requirement_matches_frontend_field() -> None:
    # reserve off -> requirement is the buffered baseline only: round(12 * 1.30, 8)
    assert _requirement(30, False) == 15.6


def test_open_deal_reserve_matches_frontend_field() -> None:
    # openDealReserve = base * sum(max(0, mstc - so_count)) over 30 live deals.
    assert (
        cb.estimate_open_trade_reserve(
            _DRAFT_CONFIG, [{"so_count": 0} for _ in range(30)]
        )
        == 1800.0
    )


def test_open_deal_reserve_skips_used_exhausted_and_unsellable() -> None:
    # remaining = (5-2) only; unsellable dust row is skipped; reserve = 12 * 3.
    assert cb.estimate_open_trade_reserve(_DRAFT_CONFIG, _MIXED_OPEN_TRADES) == 36.0


def test_zero_deals_reserve_is_zero() -> None:
    assert cb.estimate_open_trade_reserve(_DRAFT_CONFIG, []) == 0.0


def test_disabled_reserve_open_deal_reserve_is_zero() -> None:
    assert (
        cb.estimate_open_trade_reserve(
            {**_DRAFT_CONFIG, "capital_reserve_safety_orders": False},
            [{"so_count": 0} for _ in range(30)],
        )
        == 0.0
    )


def test_buffer_normalization_matches_frontend_convention() -> None:
    # 30 and 0.3 both normalize to a 0.30 buffer; "2" is 0.02.
    assert cb.normalize_buffer_pct(30) == 0.3
    assert cb.normalize_buffer_pct(0.3) == 0.3
    assert cb.normalize_buffer_pct("2") == 0.02


def test_negative_buffer_clamps_like_frontend() -> None:
    # The frontend clamps a negative buffer to no buffer; normalize_buffer_pct
    # does the same, keeping the two in lockstep.
    assert _requirement(-5, True) == 72.0
    assert cb.normalize_buffer_pct(-5.0) == 0.0
    assert cb.normalize_buffer_pct(0) == 0.0


async def _seed_pending_checkpoint(tmp_path, monkeypatch, *, quote_cost: str):
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'test.sqlite'}", modules={"models": ["model"]}
    )
    await Tortoise.generate_schemas()
    placement = await model.PlacementIntent.create(
        operation_id="parity-op",
        exchange_name="test",
        symbol="BTC/USDC",
        action="buy",
        side="buy",
        order_type="market",
        state="accepted",
        reserved_quote=200.0,
    )
    activation = await model.AccumulationActivation.create(
        symbol="BTC/USDC", account_scope="test-account"
    )
    await model.AccumulationFillCheckpoint.create(
        placement=placement,
        activation=activation,
        quote_cost=quote_cost,
        fees_json=json.dumps({"USDC": "0.5"}),
        evidence_json="{}",
    )


@pytest.mark.asyncio
async def test_pending_checkpoint_feeds_gate_like_preview_formula(
    tmp_path, monkeypatch
):
    # Value: protects=Phase 4 #5's checkpoint arithmetic feeding the
    # execution gate the same pending_quote the preview formula would
    # use; fails_when=fee totals or quote cost change the pending
    # commitment the gate sees, or the gate ignores durable pending;
    # why_new=checkpoints now validate through the trading leaf;
    # seam=DB row + CapitalBudgetService.check_order/acquire_order_lease.
    # Note: the preview itself has no pending-checkpoint input; the
    # parity claim is that the gate's pending_quote (139.5) matches the
    # checkpoint arithmetic the preview formula would compute.
    await _seed_pending_checkpoint(tmp_path, monkeypatch, quote_cost="60")
    CapitalBudgetService._leases.clear()
    service = CapitalBudgetService()
    try:
        pending = float(next(iter((await load_pending_capital()).values())))
        assert pending == 139.5
        config = {
            "capital_max_fund": 200.0,
            "capital_reserve_safety_orders": False,
        }
        # funds_locked + open_trade_reserve + pending + order vs limit.
        allowed = await service.check_order(
            {"symbol": "BTC/USDC", "ordersize": 50.0}, config
        )
        blocked = await service.check_order(
            {"symbol": "BTC/USDC", "ordersize": 70.0}, config
        )
        assert allowed.ok is True and allowed.pending_quote == 139.5
        assert blocked.ok is False and blocked.reason == "capital_budget_exceeded"
        assert blocked.pending_quote == 139.5
        # The same decisions through the leasing entry point, and a
        # rejected order must not reserve capital.
        lease, lease_check = await service.acquire_order_lease(
            {"symbol": "BTC/USDC", "ordersize": 50.0}, config
        )
        try:
            assert lease_check.ok is True and lease_check.pending_quote == 139.5
            assert CapitalBudgetService.reservation_snapshot()
        finally:
            await lease.release()
        rejected_lease, rejected_check = await service.acquire_order_lease(
            {"symbol": "BTC/USDC", "ordersize": 70.0}, config
        )
        try:
            assert rejected_check.ok is False
            assert rejected_check.reason == "capital_budget_exceeded"
            # Assert before releasing: a rejected order that reserved
            # capital must not be masked by the cleanup release.
            assert CapitalBudgetService.reservation_snapshot() == ()
        finally:
            await rejected_lease.release()
    finally:
        CapitalBudgetService._leases.clear()
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_malformed_checkpoint_never_reaches_gate_as_zero_pending(
    tmp_path, monkeypatch
):
    # Value: protects=malformed checkpoints blocking admission instead
    # of silently becoming a zero pending_quote in the gate; fails_when=
    # a bad quote cost is coerced and the gate admits on stale budget;
    # why_new=Phase 4 #5 moved the validator to the trading leaf;
    # seam=load_pending_capital raises; check_order/acquire_order_lease
    # fail closed with capital_budget_unavailable and no lease.
    await _seed_pending_checkpoint(tmp_path, monkeypatch, quote_cost="bad")
    CapitalBudgetService._leases.clear()
    service = CapitalBudgetService()
    config = {
        "capital_max_fund": 200.0,
        "capital_reserve_safety_orders": False,
    }
    try:
        with pytest.raises(AccumulationStateError):
            await load_pending_capital()
        check = await service.check_order(
            {"symbol": "BTC/USDC", "ordersize": 50.0}, config
        )
        assert check.ok is False
        assert check.reason == "capital_budget_unavailable"
        lease, lease_check = await service.acquire_order_lease(
            {"symbol": "BTC/USDC", "ordersize": 50.0}, config
        )
        try:
            assert lease_check.ok is False
            assert lease_check.reason == "capital_budget_unavailable"
            # Assert before releasing: a fail-closed rejection that
            # reserved capital must not be masked by the cleanup.
            assert CapitalBudgetService.reservation_snapshot() == ()
        finally:
            await lease.release()
    finally:
        CapitalBudgetService._leases.clear()
        await Tortoise.close_connections()
