from datetime import datetime
from typing import cast

import pytest
from service.orders.contracts.flow import (
    build_unsellable_remainder_context,
    build_unsellable_status_snapshot,
)
from service.orders.exchange.evidence_types import PartialSellStatus


def test_build_unsellable_status_snapshot_normalizes_values() -> None:
    snapshot = build_unsellable_status_snapshot(
        cast(
            PartialSellStatus,
            {
                "symbol": "LPT/USDC",
                "partial_filled_amount": -1.0,
                "partial_proceeds": "11.64288",
                "remaining_amount": "0.01",
                "unsellable_reason": None,
                "unsellable_min_notional": "10.0",
                "unsellable_estimated_notional": "0.02274",
            },
        )
    )

    assert snapshot.symbol == "LPT/USDC"
    assert snapshot.partial_amount == 0.0
    assert snapshot.partial_proceeds == pytest.approx(11.64288)
    assert snapshot.remaining_amount == pytest.approx(0.01)
    assert snapshot.reason == "minimum_notional"
    assert snapshot.min_notional == pytest.approx(10.0)
    assert snapshot.estimated_notional == pytest.approx(0.02274)


def test_build_unsellable_status_snapshot_rejects_boolean_evidence() -> None:
    """JSON ``true`` must never coerce to a lot step or minimum of 1.0."""
    snapshot = build_unsellable_status_snapshot(
        cast(
            PartialSellStatus,
            {
                "symbol": "LPT/USDC",
                "partial_filled_amount": 0.0,
                "partial_proceeds": 0.0,
                "remaining_amount": 0.01,
                "unsellable_min_notional": True,
                "unsellable_estimated_notional": True,
                "lot_step": True,
            },
        )
    )

    assert snapshot.min_notional is None
    assert snapshot.estimated_notional is None
    assert snapshot.lot_step is None


def test_reference_price_snaps_float_reconstruction_error() -> None:
    """Reconstructing price from a float estimated notional must
    not land one ULP below the classification price: 0.72 at 7.50
    gives a float notional of 5.3999999999999995, whose quotient
    is 7.499999999999999 — exactly at the 5.40 minimum."""
    snapshot = build_unsellable_status_snapshot(
        cast(
            PartialSellStatus,
            {
                "symbol": "BTC/USDC",
                "partial_filled_amount": 0.0,
                "partial_avg_price": 0.0,
                "partial_proceeds": 0.0,
                "remaining_amount": 0.72,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 5.4,
                "unsellable_estimated_notional": 5.3999999999999995,
            },
        )
    )
    assert snapshot.reference_price == 7.5


def test_reference_price_outside_snap_tolerance_remains_unsnapped() -> None:
    """A reconstruction materially below the classification price must not
    be snapped up to it: only float-representation error (<= 1e-12) is
    corrected, so 7.499999 stays 7.499999 rather than becoming 7.5."""
    snapshot = build_unsellable_status_snapshot(
        cast(
            PartialSellStatus,
            {
                "symbol": "BTC/USDC",
                "partial_filled_amount": 0.0,
                "partial_proceeds": 0.0,
                "remaining_amount": 0.72,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 5.4,
                "unsellable_estimated_notional": 0.72 * 7.499999,
            },
        )
    )
    assert snapshot.reference_price == pytest.approx(7.499999)
    assert snapshot.reference_price != 7.5


def test_build_unsellable_remainder_context_returns_close_and_archive_payloads() -> (
    None
):
    snapshot = build_unsellable_status_snapshot(
        {
            "symbol": "LPT/USDC",
            "partial_filled_amount": 5.12,
            "partial_proceeds": 11.64288,
            "remaining_amount": 0.01,
            "unsellable_reason": "minimum_notional",
            "unsellable_min_notional": 10.0,
            "unsellable_estimated_notional": 0.02274,
        }
    )

    context = build_unsellable_remainder_context(
        snapshot,
        open_trade={
            "amount": 5.13,
            "cost": 11.98,
            "current_price": 2.274,
            "open_date": "1773580000000",
            "unsellable_notice_sent": False,
        },
        so_count=0,
        open_timestamp_ms=1_773_580_000_000.0,
        closed_at=datetime(2026, 3, 14, 12, 0, 0),
        unsellable_since="2026-03-18T12:34:56",
    )

    assert context.already_notified is False
    assert context.closed_trade_payload is not None
    assert context.closed_trade_payload["symbol"] == "LPT/USDC"
    assert context.closed_trade_payload["open_date"] == "2026-03-15 13:06:40+00:00"
    assert context.closed_trade_payload["close_date"] == "2026-03-14 12:00:00+00:00"
    assert context.closed_trade_payload["amount"] == pytest.approx(5.12)
    assert context.closed_trade_payload["cost"] == pytest.approx(11.95664717)
    assert context.closed_trade_payload["tp_price"] == pytest.approx(2.274)
    assert context.unsellable_payload["amount"] == pytest.approx(0.01)
    assert context.unsellable_payload["cost"] == pytest.approx(0.02335283)
    assert context.unsellable_payload["current_price"] == pytest.approx(2.274)
    assert context.unsellable_payload["avg_price"] == pytest.approx(2.33528265)
    assert context.unsellable_payload["unsellable_since"] == "2026-03-18T12:34:56"
    assert context.monitor_payload["symbol"] == "LPT/USDC"
    assert context.monitor_payload["partial_filled_amount"] == pytest.approx(5.12)
    assert context.monitor_payload["remaining_amount"] == pytest.approx(0.01)


def test_build_unsellable_remainder_context_accounts_prior_partial_sale() -> None:
    """Prior sold totals reduce remaining cost and produce a close summary."""
    snapshot = build_unsellable_status_snapshot(
        {
            "symbol": "LPT/USDC",
            "partial_filled_amount": 0.0,
            "partial_proceeds": 0.0,
            "remaining_amount": 1.0,
            "unsellable_reason": "minimum_notional",
        }
    )

    context = build_unsellable_remainder_context(
        snapshot,
        open_trade={
            "amount": 10.0,
            "cost": 100.0,
            "current_price": 10.0,
            "open_date": "1773580000000",
            "sold_amount": 9.0,
            "sold_proceeds": 90.0,
            "unsellable_notice_sent": False,
        },
        so_count=0,
        open_timestamp_ms=1_773_580_000_000.0,
        closed_at=datetime(2026, 3, 14, 12, 0, 0),
        unsellable_since="2026-03-18T12:34:56",
    )

    assert context.closed_trade_payload is not None
    assert context.closed_trade_payload["amount"] == pytest.approx(9.0)
    assert context.closed_trade_payload["cost"] == pytest.approx(90.0)
    assert context.closed_trade_payload["profit"] == pytest.approx(0.0)
    assert context.closed_trade_payload["tp_price"] == pytest.approx(10.0)
    assert context.unsellable_payload["amount"] == pytest.approx(1.0)
    assert context.unsellable_payload["cost"] == pytest.approx(10.0)
    assert context.unsellable_payload["avg_price"] == pytest.approx(10.0)


def test_build_unsellable_remainder_context_skips_close_payload_without_partial_fill() -> (
    None
):
    snapshot = build_unsellable_status_snapshot(
        {
            "symbol": "BTC/USDT",
            "partial_filled_amount": 0.0,
            "partial_proceeds": 0.0,
            "remaining_amount": 0.001,
            "unsellable_reason": "minimum_notional",
        }
    )

    context = build_unsellable_remainder_context(
        snapshot,
        open_trade=None,
        so_count=0,
        open_timestamp_ms=None,
        unsellable_since="2026-03-18T12:34:56",
    )

    assert context.closed_trade_payload is None
    assert context.unsellable_payload["amount"] == pytest.approx(0.001)
    assert context.unsellable_payload["cost"] == pytest.approx(0.0)
    assert context.unsellable_payload["avg_price"] == pytest.approx(0.0)


# Value: protects=unsellable remainder context after both a prior partial
# sale and a current partial fill summarizes the combined sale, not either
# fill alone; fails_when=only the current fill or only the prior sale is
# summed; why_new=prior-only and current-only cases existed, combined did not;
# seam=none; no_claim=pure unit test, no DB
def test_build_unsellable_remainder_context_combines_prior_and_current_sales() -> None:
    snapshot = build_unsellable_status_snapshot(
        {
            "symbol": "LPT/USDC",
            "partial_filled_amount": 1.0,
            "partial_proceeds": 11.0,
            "remaining_amount": 1.0,
            "unsellable_reason": "minimum_notional",
        }
    )

    context = build_unsellable_remainder_context(
        snapshot,
        open_trade={
            "amount": 11.0,
            "cost": 110.0,
            "current_price": 10.0,
            "open_date": "1773580000000",
            "sold_amount": 9.0,
            "sold_proceeds": 90.0,
            "unsellable_notice_sent": False,
        },
        so_count=0,
        open_timestamp_ms=1_773_580_000_000.0,
        closed_at=datetime(2026, 3, 14, 12, 0, 0),
        unsellable_since="2026-03-18T12:34:56",
    )

    assert context.closed_trade_payload is not None
    assert context.closed_trade_payload["amount"] == pytest.approx(10.0)
    assert context.closed_trade_payload["cost"] == pytest.approx(100.0)
    assert context.closed_trade_payload["profit"] == pytest.approx(1.0)
    assert context.closed_trade_payload["profit_percent"] == pytest.approx(1.0)
    assert context.closed_trade_payload["tp_price"] == pytest.approx(10.1)
    assert context.unsellable_payload["amount"] == pytest.approx(1.0)
    assert context.unsellable_payload["cost"] == pytest.approx(10.0)
    assert context.unsellable_payload["avg_price"] == pytest.approx(10.0)


def test_reference_price_precedence_and_unusable_evidence() -> None:
    # Value: protects=sell-time reference price prefers the
    # classification price, then the fill average, and fails closed
    # (None) instead of trusting stale entry price when neither is
    # usable; fails_when=precedence is reversed or None becomes 0;
    # why_new=precedence/None branches untested; seam=none
    base = {
        "symbol": "BTC/USDC",
        "partial_filled_amount": 0.0,
        "partial_proceeds": 0.0,
        "remaining_amount": 0.1,
        "unsellable_reason": "minimum_notional",
    }
    classified = build_unsellable_status_snapshot(
        cast(
            PartialSellStatus,
            {
                **base,
                "partial_avg_price": 99.0,
                "_unsellable_reference_price": 100.0,
            },
        )
    )
    assert classified.reference_price == pytest.approx(100.0)

    averaged = build_unsellable_status_snapshot(
        cast(PartialSellStatus, {**base, "partial_avg_price": 99.0})
    )
    assert averaged.reference_price == pytest.approx(99.0)

    unusable = build_unsellable_status_snapshot(
        cast(
            PartialSellStatus,
            {**base, "partial_avg_price": 0.0, "_unsellable_reference_price": True},
        )
    )
    assert unusable.reference_price is None
