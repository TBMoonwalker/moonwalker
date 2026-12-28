"""Regression tests for locked lifecycle snapshot revalidation."""

from __future__ import annotations

from typing import Any

import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.contracts.lifecycle import (
    LifecycleSnapshotIdentity,
    build_config_revision,
    snapshots_match,
)
from service.trading import AccumulationIdentity, AccumulationStateError


def _trade(**overrides: Any) -> dict[str, Any]:
    trade = {
        "symbol": "BTC/USDC",
        "deal_id": "deal-1",
        "execution_count": 2,
        "safetyorders_count": 1,
        "automation_paused": False,
        "exposure_state": "long_exposed",
        "tp_limit_order_id": None,
        "dca_sizing_mode": "legacy_factors",
        "dca_policy_json": None,
        "dca_reference_price": 100.0,
        "dca_reference_atr_percent": 2.0,
        "dca_next_trigger_price": 95.0,
    }
    trade.update(overrides)
    return trade


def test_snapshot_revision_is_deterministic_and_secret_opaque() -> None:
    config = {"dry_run": True, "api_secret": "do-not-expose", "bo": 25.0}

    first = build_config_revision(config)
    second = build_config_revision(
        {"bo": 25.0, "api_secret": "do-not-expose", "dry_run": True}
    )

    assert first == second
    assert "do-not-expose" not in first
    assert len(first) == 64


# Value: protects=build_config_revision serializing non-JSON config values
# deterministically via default=str; fails_when=default=str is dropped, so
# Decimal/datetime config values raise TypeError instead of producing a
# stable revision; why_new=the determinism test uses JSON-only values;
# seam=none (build_config_revision only); no_claim=JSON key ordering,
# covered by the determinism test.
def test_snapshot_revision_handles_non_json_config_values() -> None:
    from datetime import datetime, timezone
    from decimal import Decimal

    config = {
        "amount": Decimal("1.25"),
        "at": datetime(2026, 12, 28, tzinfo=timezone.utc),
    }

    first = build_config_revision(config)
    second = build_config_revision(
        {"at": datetime(2026, 12, 28, tzinfo=timezone.utc), "amount": Decimal("1.25")}
    )

    assert first == second
    assert len(first) == 64


# Value: protects=LifecycleSnapshotIdentity.from_dict defaults for a
# minimal classic-DCA payload; fails_when=a default is dropped or a key is
# read without a fallback, so a sparse boundary payload raises or restores
# wrong identity fields; why_new=the round-trip test uses a full payload and
# the error tests raise before construction; seam=none (from_dict only);
# no_claim=from_trade defaults, covered separately.
def test_snapshot_from_dict_applies_classic_defaults_for_missing_fields() -> None:
    snapshot = LifecycleSnapshotIdentity.from_dict({"symbol": "btc-usdc"})

    assert snapshot.symbol == "BTC/USDC"
    assert snapshot.deal_id is None
    assert snapshot.execution_count == 0
    assert snapshot.config_revision == ""
    assert snapshot.automation_paused is False
    assert snapshot.exposure_state is None
    assert snapshot.tp_limit_order_id is None
    assert snapshot.dca_policy_revision == ""
    assert snapshot.lifecycle_mode == "classic_dca"
    assert snapshot.accumulation_identity is None


def test_snapshot_falls_back_to_safety_order_count_and_normalizes_optional_ids() -> (
    None
):
    snapshot = LifecycleSnapshotIdentity.from_trade(
        _trade(
            execution_count=None,
            safetyorders_count=2,
            deal_id=" ",
        ),
        {"dry_run": True},
    )

    assert snapshot.execution_count == 3
    assert snapshot.deal_id is None


def test_snapshot_never_matches_a_missing_locked_trade() -> None:
    snapshot = LifecycleSnapshotIdentity.from_trade(
        _trade(),
        {"dry_run": True},
    )

    assert snapshots_match(snapshot, None, {"dry_run": True}) is False


@pytest.mark.parametrize(
    ("changed_state", "changed_config"),
    [
        ({"deal_id": "deal-2"}, None),
        ({"execution_count": 3}, None),
        ({"automation_paused": True}, None),
        ({"exposure_state": "flat_waiting_reentry"}, None),
        ({"tp_limit_order_id": "limit-1"}, None),
        ({"dca_next_trigger_price": 90.0}, None),
        ({}, {"dry_run": True, "bo": 50.0}),
    ],
)
def test_snapshot_detects_every_execution_identity_change(
    changed_state: dict[str, Any],
    changed_config: dict[str, Any] | None,
) -> None:
    config = {"dry_run": True, "bo": 25.0}
    expected = LifecycleSnapshotIdentity.from_trade(_trade(), config)

    assert not snapshots_match(
        expected,
        _trade(**changed_state),
        changed_config or config,
    )


class _FreshTradeReader:
    def __init__(self, current_trade: dict[str, Any]) -> None:
        self.current_trade = current_trade
        self.fresh_reads = 0

    async def get_trades_for_orders_fresh(
        self,
        _symbol: str,
    ) -> dict[str, Any]:
        self.fresh_reads += 1
        return self.current_trade


@pytest.mark.asyncio
async def test_stale_buy_decision_aborts_before_any_exchange_work() -> None:
    config = {"dry_run": True, "bo": 25.0}
    evaluated_trade = _trade()
    reader = _FreshTradeReader(_trade(execution_count=3))
    lifecycle = DcaOrderLifecycle()
    lifecycle.routing.trades = reader  # type: ignore[assignment]
    order = {
        "symbol": "BTC/USDC",
        "lifecycle_snapshot": LifecycleSnapshotIdentity.from_trade(
            evaluated_trade,
            config,
        ).to_dict(),
    }

    result = await lifecycle.receive_buy_order(order, config)

    assert result is False
    assert reader.fresh_reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_snapshot",
    [
        {"execution_count": "not-an-integer"},
        {
            "symbol": "BTC/USDC",
            "lifecycle_mode": "classic_dca",
            "accumulation_identity": {},
        },
    ],
)
async def test_invalid_snapshot_fails_closed_before_trade_loading(
    raw_snapshot: dict[str, Any],
) -> None:
    lifecycle = DcaOrderLifecycle()
    order = {
        "symbol": "BTC/USDC",
        "lifecycle_snapshot": raw_snapshot,
    }

    result = await lifecycle.receive_buy_order(order, {"dry_run": True})

    assert result is False


@pytest.mark.asyncio
async def test_matching_and_absent_snapshots_remain_admissible() -> None:
    config = {"dry_run": True, "bo": 25.0}
    current_trade = _trade()
    reader = _FreshTradeReader(current_trade)
    lifecycle = DcaOrderLifecycle()
    lifecycle.routing.trades = reader  # type: ignore[assignment]

    assert await lifecycle.routing.order_snapshot_is_current(
        {"symbol": "BTC/USDC"},
        config,
    )
    assert await lifecycle.routing.order_snapshot_is_current(
        {
            "symbol": "BTC/USDC",
            "lifecycle_snapshot": LifecycleSnapshotIdentity.from_trade(
                current_trade,
                config,
            ).to_dict(),
        },
        config,
    )
    assert reader.fresh_reads == 1


def _identity_payload(**overrides: Any) -> dict[str, Any]:
    payload = {
        "activation_id": "11111111-1111-4111-8111-111111111111",
        "account_scope": "test-account",
        "generation": "22222222-2222-4222-8222-222222222222",
        "state": "enabled",
        "explicitly_paused": False,
        "strategy_version_id": 3,
        "strategy_slug": "custom_accumulate",
        "strategy_version": 1,
        "observation_epoch": 0,
        "baseline_close_ms": 1000,
        "revision": 4,
        "consumption_revision": 2,
    }
    payload.update(overrides)
    return payload


def _accumulation_trade(**overrides: Any) -> dict[str, Any]:
    trade = _trade(
        lifecycle_mode="accumulation",
        accumulation_identity=_identity_payload(),
    )
    trade.update(overrides)
    return trade


def test_accumulation_snapshot_round_trips_through_the_shared_identity() -> None:
    snapshot = LifecycleSnapshotIdentity.from_trade(_accumulation_trade(), {})

    assert isinstance(snapshot.accumulation_identity, AccumulationIdentity)
    assert snapshot.accumulation_identity == AccumulationIdentity.from_dict(
        _identity_payload()
    )
    assert LifecycleSnapshotIdentity.from_dict(snapshot.to_dict()) == snapshot


@pytest.mark.parametrize(
    "changed",
    [
        {"activation_id": "33333333-3333-4333-8333-333333333333"},
        {"generation": "44444444-4444-4444-8444-444444444444"},
        {"revision": 5},
        {"consumption_revision": 3},
        {"state": "paused"},
        {"observation_epoch": 1},
        {"explicitly_paused": True},
    ],
)
def test_accumulation_snapshot_detects_identity_revision_changes(
    changed: dict[str, Any],
) -> None:
    snapshot = LifecycleSnapshotIdentity.from_trade(_accumulation_trade(), {})

    assert not snapshots_match(
        snapshot,
        _accumulation_trade(accumulation_identity=_identity_payload(**changed)),
        {},
    )


def test_accumulation_snapshot_requires_a_complete_identity() -> None:
    with pytest.raises(AccumulationStateError):
        LifecycleSnapshotIdentity.from_trade(
            _trade(lifecycle_mode="accumulation"),
            {},
        )
    with pytest.raises(AccumulationStateError):
        LifecycleSnapshotIdentity.from_dict(
            {"symbol": "BTC/USDC", "lifecycle_mode": "accumulation"}
        )


def test_dca_snapshot_rejects_a_supplied_accumulation_identity() -> None:
    with pytest.raises(ValueError, match="accumulation lifecycle mode"):
        LifecycleSnapshotIdentity.from_trade(
            _trade(accumulation_identity=_identity_payload()),
            {},
        )
    with pytest.raises(ValueError, match="accumulation lifecycle mode"):
        LifecycleSnapshotIdentity.from_dict(
            {
                "symbol": "BTC/USDC",
                "lifecycle_mode": "classic_dca",
                "accumulation_identity": _identity_payload(),
            }
        )


@pytest.mark.parametrize(
    "identity",
    [
        # Missing field.
        {k: v for k, v in _identity_payload().items() if k != "revision"},
        # Extra field.
        _identity_payload(extra_field=True),
        # Invalid lifecycle state.
        _identity_payload(state="bogus"),
        # Malformed UUID.
        _identity_payload(activation_id="not-a-uuid"),
        # Non-dict identity.
        "not-an-identity",
    ],
)
def test_accumulation_snapshot_rejects_malformed_identity(identity: Any) -> None:
    with pytest.raises(AccumulationStateError):
        LifecycleSnapshotIdentity.from_trade(
            _accumulation_trade(accumulation_identity=identity),
            {},
        )


# Value: protects=LifecycleSnapshotIdentity.from_dict rejecting malformed
# accumulation identities (the restore/boundary entry point); fails_when=
# from_dict bypasses _accumulation_identity or stores the raw payload
# instead of parsing it; why_new=the malformed parametrize exercises
# from_trade only, and the from_dict round-trip test uses only a valid
# identity, so a from_dict-only bypass passed green; seam=none
# (from_dict only); no_claim=from_trade validation (covered above).
@pytest.mark.parametrize(
    "identity",
    [
        # Missing field.
        {k: v for k, v in _identity_payload().items() if k != "revision"},
        # Extra field.
        _identity_payload(extra_field=True),
        # Invalid lifecycle state.
        _identity_payload(state="bogus"),
        # Malformed UUID.
        _identity_payload(activation_id="not-a-uuid"),
        # Non-dict identity.
        "not-an-identity",
    ],
)
def test_accumulation_snapshot_from_dict_rejects_malformed_identity(
    identity: Any,
) -> None:
    with pytest.raises(AccumulationStateError):
        LifecycleSnapshotIdentity.from_dict(
            {
                "symbol": "BTC/USDC",
                "lifecycle_mode": "accumulation",
                "accumulation_identity": identity,
            }
        )


# Value: protects=AccumulationStateError staying a ValueError so
# order_routing.expected_lifecycle_snapshot's except (TypeError,
# ValueError) fail-closed catch rejects malformed accumulation snapshots;
# fails_when=the error class loses ValueError inheritance (the
# AccumulationStateError-specific assertions elsewhere still pass while
# the boundary catch leaks); why_new=no test asserted the inheritance or
# a ValueError catch around the accumulation from_dict path; seam=none
# (class + from_dict only); no_claim=order_routing's logging/return.
def test_accumulation_state_error_remains_a_value_error_for_fail_closed() -> None:
    assert issubclass(AccumulationStateError, ValueError)
    with pytest.raises(ValueError):
        LifecycleSnapshotIdentity.from_dict(
            {
                "symbol": "BTC/USDC",
                "lifecycle_mode": "accumulation",
                "accumulation_identity": _identity_payload(state="bogus"),
            }
        )
