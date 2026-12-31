"""Regression tests for recovery-target DCA math."""

import pytest
from service.dca.recovery_sizing import (
    DEFAULT_RECOVERY_MAX_DEAL_QUOTE,
    RECOVERY_TARGET_MODE,
    RecoverySizingPolicy,
    build_recovery_sizing_policy,
    calculate_recovery_execution_ceiling,
    calculate_recovery_execution_drift_percent,
    calculate_recovery_sizing,
    calculate_recovery_spacing_percent,
    calculate_recovery_trigger_price,
)
from service.trading import resolve_recovery_atr_timeframe


def _policy(**overrides: float | str) -> RecoverySizingPolicy:
    values = {
        "mode": RECOVERY_TARGET_MODE,
        "atr_timeframe": "4h",
        "atr_length": 14,
        "spacing_atr_multiplier": 3.0,
        "minimum_spacing_percent": 5.0,
        "spacing_step_scale": 1.6,
        "recovery_atr_multiplier": 5.5,
        "minimum_recovery_percent": 12.0,
        "maximum_recovery_percent": 30.0,
        "maximum_deal_quote": 250.0,
        "minimum_tp_improvement_percent": 5.0,
    }
    values.update(overrides)
    return RecoverySizingPolicy.from_dict(values)


def test_0g_first_candidate_is_rejected_by_atr_spacing() -> None:
    policy = _policy()
    spacing = calculate_recovery_spacing_percent(1.789269, 0, policy)
    trigger = calculate_recovery_trigger_price(0.568, spacing)

    assert spacing == pytest.approx(5.367807)
    assert trigger == pytest.approx(0.53751086)
    assert 0.556 > trigger


def test_execution_guard_uses_atr_scaled_drift_with_clamps() -> None:
    policy = _policy()

    assert calculate_recovery_execution_drift_percent(0.1, policy) == pytest.approx(
        0.15
    )
    assert calculate_recovery_execution_drift_percent(0.929589, policy) == (
        pytest.approx(0.23239725)
    )
    assert calculate_recovery_execution_drift_percent(5.0, policy) == pytest.approx(0.5)


def test_cvc_execution_ceiling_rejects_rebound_fill() -> None:
    policy = _policy()
    trigger_price = 0.0195491789563
    ceiling = calculate_recovery_execution_ceiling(
        trigger_price,
        0.929589,
        policy,
    )

    assert ceiling == pytest.approx(0.01959461324)
    assert 0.02008 > ceiling


def test_execution_guard_can_be_explicitly_disabled() -> None:
    policy = _policy(execution_guard_enabled="false")

    assert policy.execution_guard_enabled is False
    assert calculate_recovery_execution_ceiling(0.01955, 1.0, policy) == 0.0


def test_0g_recovery_target_counterfactual_preserves_deep_capital() -> None:
    policy = _policy()
    base_cost = 11.99048
    base_amount = 21.0899455

    first = calculate_recovery_sizing(
        total_cost=base_cost,
        total_amount=base_amount,
        fill_price=0.495,
        take_profit_percent=1.0,
        fee_ratio=0.0,
        atr_percent=1.5880084343,
        policy=policy,
    )
    assert first.should_place is True
    assert first.final_quote == pytest.approx(3.80108195)
    assert first.projected_tp_price == pytest.approx(0.5544)

    second = calculate_recovery_sizing(
        total_cost=base_cost + first.final_quote,
        total_amount=base_amount + (first.final_quote / 0.495),
        fill_price=0.306,
        take_profit_percent=1.0,
        fee_ratio=0.0,
        atr_percent=3.1376532711,
        policy=policy,
    )
    assert second.should_place is True
    assert second.final_quote == pytest.approx(34.61260727)
    assert second.projected_tp_price == pytest.approx(0.35880670)

    third = calculate_recovery_sizing(
        total_cost=base_cost + first.final_quote + second.final_quote,
        total_amount=(
            base_amount + (first.final_quote / 0.495) + (second.final_quote / 0.306)
        ),
        fill_price=0.175,
        take_profit_percent=1.0,
        fee_ratio=0.0,
        atr_percent=2.7412909853,
        policy=policy,
    )
    assert third.should_place is True
    assert third.final_quote == pytest.approx(158.66418016)
    assert third.projected_tp_price == pytest.approx(0.20138493)
    assert base_cost + first.final_quote + second.final_quote + third.final_quote == (
        pytest.approx(209.06834938)
    )


def test_sizing_skips_when_tp_is_already_inside_recovery_target() -> None:
    result = calculate_recovery_sizing(
        total_cost=11.99048,
        total_amount=21.0899455,
        fill_price=0.556,
        take_profit_percent=1.0,
        fee_ratio=0.0,
        atr_percent=1.8022608275,
        policy=_policy(),
    )

    assert result.should_place is False
    assert result.final_quote == 0.0
    assert result.reason == "tp_already_reachable"
    assert result.current_recovery_percent == pytest.approx(3.27797018)


def test_sizing_rejects_budget_cap_with_too_little_tp_improvement() -> None:
    result = calculate_recovery_sizing(
        total_cost=249.0,
        total_amount=500.0,
        fill_price=0.2,
        take_profit_percent=1.0,
        fee_ratio=0.0,
        atr_percent=3.0,
        policy=_policy(minimum_tp_improvement_percent=10.0),
    )

    assert result.capped is True
    assert result.final_quote == pytest.approx(1.0)
    assert result.should_place is False
    assert result.reason == "insufficient_tp_improvement"


def test_live_recovery_target_fails_closed_without_deal_budget() -> None:
    result = calculate_recovery_sizing(
        total_cost=12.0,
        total_amount=24.0,
        fill_price=0.3,
        take_profit_percent=1.0,
        fee_ratio=0.0,
        atr_percent=3.0,
        policy=_policy(maximum_deal_quote=0.0),
    )

    assert result.should_place is False
    assert result.final_quote == 0.0
    assert result.reason == "missing_deal_budget"


def test_policy_round_trip_normalizes_invalid_values() -> None:
    policy = RecoverySizingPolicy.from_dict(
        {
            "mode": "recovery_target",
            "atr_length": 1,
            "spacing_step_scale": 0,
            "minimum_recovery_percent": 20,
            "maximum_recovery_percent": 10,
        }
    )

    assert policy.mode == RECOVERY_TARGET_MODE
    assert policy.atr_length == 2
    assert policy.spacing_step_scale == 1.0
    assert policy.maximum_recovery_percent == 20.0


def test_shared_policy_definitions_are_one_object() -> None:
    # Value: protects=all twelve trading recovery-sizing definitions re-exported
    # by service.dca.recovery_sizing (policy class, normalizer, ATR resolver
    # and every sizing-mode/default constant) against a silent redefinition
    # or dropped re-export; fails_when=any dca name is a different object,
    # its value drifts from the trading literal, it disappears from
    # dca.__all__, or a shared name is bound locally instead of imported from
    # service.trading (an `is` check alone cannot catch a locally redefined
    # interned string constant such as LEGACY_SIZING_MODE);
    # why_new=the previous check covered only three of the eleven names, so
    # forking e.g. RECOVERY_SIZING_MODES or a drift default passed green;
    # seam=none; no_claim=runtime wiring beyond identity and literal values.
    import service.trading
    from service.dca import recovery_sizing as dca_recovery_sizing

    shared_names = [
        "DEFAULT_EXECUTION_DRIFT_ATR_FRACTION",
        "DEFAULT_EXECUTION_DRIFT_MAX_PERCENT",
        "DEFAULT_EXECUTION_DRIFT_MIN_PERCENT",
        "DEFAULT_RECOVERY_MAX_DEAL_QUOTE",
        "LEGACY_SIZING_MODE",
        "RECOVERY_SHADOW_MODE",
        "RECOVERY_SIZING_MODES",
        "RECOVERY_TARGET_MODE",
        "TRADING_ATR_TIMEFRAME",
        "RecoverySizingPolicy",
        "normalize_recovery_sizing_mode",
        "resolve_recovery_atr_timeframe",
    ]
    for name in shared_names:
        assert getattr(dca_recovery_sizing, name) is getattr(service.trading, name), (
            name
        )
        assert name in dca_recovery_sizing.__all__, name
    assert service.trading.LEGACY_SIZING_MODE == "legacy_factors"
    assert service.trading.RECOVERY_SHADOW_MODE == "recovery_shadow"
    assert service.trading.RECOVERY_TARGET_MODE == "recovery_target"
    assert service.trading.TRADING_ATR_TIMEFRAME == "trading"
    assert service.trading.DEFAULT_RECOVERY_MAX_DEAL_QUOTE == 250.0
    assert service.trading.DEFAULT_EXECUTION_DRIFT_ATR_FRACTION == 0.25
    assert service.trading.DEFAULT_EXECUTION_DRIFT_MIN_PERCENT == 0.15
    assert service.trading.DEFAULT_EXECUTION_DRIFT_MAX_PERCENT == 0.5
    assert service.trading.RECOVERY_SIZING_MODES == frozenset(
        {"legacy_factors", "recovery_shadow", "recovery_target"}
    )
    # Identity alone cannot catch a locally redefined interned string
    # constant, so pin the import shape: every shared name must be imported
    # from service.trading and never assigned locally.
    import ast
    from pathlib import Path

    module_path = Path(dca_recovery_sizing.__file__)
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "service.trading"
        for alias in node.names
    }
    assert set(shared_names) <= imported, set(shared_names) - imported

    def _bound_names(target: ast.AST) -> set[str]:
        if isinstance(target, ast.Name):
            return {target.id}
        if isinstance(target, (ast.Tuple, ast.List)):
            return set().union(*(_bound_names(elt) for elt in target.elts))
        return set()

    locally_bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                locally_bound |= _bound_names(target)
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            locally_bound |= _bound_names(node.target)
    assert not (set(shared_names) & locally_bound)


def test_trading_policy_from_dict_normalizes_nonfinite_and_bool_strings() -> None:
    # Value: protects=RecoverySizingPolicy.from_dict on the trading public
    # surface against non-finite/non-numeric persisted values and string
    # booleans leaking into a snapshotted policy; fails_when=_float_value
    # accepts inf/nan or text, _bool_value misses "off"/"yes", drift
    # max/min ordering or the blank-timeframe fallback breaks;
    # why_new=existing round-trip coverage exercised only atr_length,
    # spacing_step_scale and recovery-percent clamps;
    # seam=none; no_claim=config-to-policy building (covered by
    # build_recovery_sizing_policy tests).
    from service.trading import RecoverySizingPolicy

    defaults = RecoverySizingPolicy.from_dict(None)
    assert defaults.mode == "legacy_factors"
    assert defaults.atr_length == 14
    assert defaults.maximum_deal_quote == 250.0

    policy = RecoverySizingPolicy.from_dict(
        {
            "mode": "recovery_target",
            "atr_length": "bad",
            "atr_timeframe": "   ",
            "maximum_deal_quote": float("inf"),
            "spacing_atr_multiplier": "bogus",
            "spacing_step_scale": float("nan"),
            "minimum_recovery_percent": -5.0,
            "execution_guard_enabled": " OFF ",
            "execution_drift_min_percent": -1.0,
            "execution_drift_max_percent": 0.1,
        }
    )
    assert policy.atr_length == 14
    assert policy.atr_timeframe == "1h"
    assert policy.maximum_deal_quote == 250.0
    assert policy.spacing_atr_multiplier == 3.0
    assert policy.spacing_step_scale == 1.6
    assert policy.minimum_recovery_percent == 0.0
    assert policy.execution_guard_enabled is False
    assert policy.execution_drift_min_percent == 0.0
    assert policy.execution_drift_max_percent == 0.1

    ordered = RecoverySizingPolicy.from_dict(
        {
            "execution_guard_enabled": "yes",
            "execution_drift_min_percent": 0.4,
            "execution_drift_max_percent": 0.1,
        }
    )
    assert ordered.execution_guard_enabled is True
    assert ordered.execution_drift_max_percent == 0.4


def test_normalize_recovery_sizing_mode_rejects_non_string_values() -> None:
    # Value: protects=normalize_recovery_sizing_mode against non-string
    # persisted values and the legacy passthrough; fails_when=a truthy
    # non-string (e.g. 123 or True) is accepted as a mode or
    # "legacy_factors" itself is rewritten;
    # why_new=existing coverage checked only strings, None and "";
    # seam=none; no_claim=case/whitespace handling (covered separately).
    from service.trading import normalize_recovery_sizing_mode

    assert normalize_recovery_sizing_mode("legacy_factors") == "legacy_factors"
    assert normalize_recovery_sizing_mode("Recovery_Shadow") == "recovery_shadow"
    assert normalize_recovery_sizing_mode(123) == "legacy_factors"
    assert normalize_recovery_sizing_mode(True) == "legacy_factors"


def test_normalize_recovery_sizing_mode_falls_back_to_legacy() -> None:
    from service.trading import normalize_recovery_sizing_mode

    assert normalize_recovery_sizing_mode("recovery_shadow") == "recovery_shadow"
    assert normalize_recovery_sizing_mode(" RECOVERY_TARGET ") == "recovery_target"
    assert normalize_recovery_sizing_mode("bogus") == "legacy_factors"
    assert normalize_recovery_sizing_mode(None) == "legacy_factors"
    assert normalize_recovery_sizing_mode("") == "legacy_factors"


def test_policy_inherits_trading_timeframe_and_recovery_step_default() -> None:
    inherited = build_recovery_sizing_policy(
        {
            "timeframe": "30m",
            "dynamic_so_atr_timeframe": "trading",
        }
    )
    backtest_override = build_recovery_sizing_policy(
        {"dynamic_so_atr_timeframe": "trading"},
        trading_timeframe="4h",
    )
    explicit = build_recovery_sizing_policy(
        {
            "timeframe": "30m",
            "dynamic_so_atr_timeframe": "1d",
        }
    )

    assert inherited.atr_timeframe == "30m"
    assert inherited.spacing_step_scale == 1.6
    assert inherited.maximum_deal_quote == DEFAULT_RECOVERY_MAX_DEAL_QUOTE
    assert backtest_override.atr_timeframe == "4h"
    assert explicit.atr_timeframe == "1d"


@pytest.mark.parametrize(
    ("config", "trading_timeframe", "expected"),
    [
        # Missing, null, blank, and inherit spellings use the trading interval.
        ({}, None, "1h"),
        ({"timeframe": "30m"}, None, "30m"),
        ({"dynamic_so_atr_timeframe": None, "timeframe": "30m"}, None, "30m"),
        ({"dynamic_so_atr_timeframe": "", "timeframe": "30m"}, None, "30m"),
        ({"dynamic_so_atr_timeframe": "   ", "timeframe": "30m"}, None, "30m"),
        ({"dynamic_so_atr_timeframe": "trading", "timeframe": "30m"}, None, "30m"),
        ({"dynamic_so_atr_timeframe": " Trading ", "timeframe": "30m"}, None, "30m"),
        ({"dynamic_so_atr_timeframe": "TRADING", "timeframe": "30m"}, None, "30m"),
        ({"dynamic_so_atr_timeframe": "inherit", "timeframe": "30m"}, None, "30m"),
        ({"dynamic_so_atr_timeframe": " INHERIT ", "timeframe": "30m"}, None, "30m"),
        (
            {"dynamic_so_atr_timeframe": "same_as_trading", "timeframe": "30m"},
            None,
            "30m",
        ),
        (
            {"dynamic_so_atr_timeframe": " Same_As_Trading ", "timeframe": "30m"},
            None,
            "30m",
        ),
        # Missing or blank inherited intervals default to 1h.
        ({"dynamic_so_atr_timeframe": "inherit"}, None, "1h"),
        ({"dynamic_so_atr_timeframe": "inherit", "timeframe": "   "}, None, "1h"),
        ({"dynamic_so_atr_timeframe": "inherit", "timeframe": ""}, None, "1h"),
        ({"dynamic_so_atr_timeframe": "inherit", "timeframe": None}, None, "1h"),
        # An explicit value is returned trimmed, even with a backtest override.
        ({"dynamic_so_atr_timeframe": " 4H ", "timeframe": "30m"}, "2h", "4H"),
        ({"dynamic_so_atr_timeframe": "1d", "timeframe": "30m"}, "2h", "1d"),
        # For inherited values the override beats the stored timeframe.
        ({"dynamic_so_atr_timeframe": "trading", "timeframe": "30m"}, "2h", "2h"),
        ({"dynamic_so_atr_timeframe": "inherit"}, " 2h ", "2h"),
        # An empty override falls through to the stored timeframe.
        ({"dynamic_so_atr_timeframe": "trading", "timeframe": "30m"}, "", "30m"),
        # A whitespace-only override wins before trimming, then defaults to 1h.
        ({"dynamic_so_atr_timeframe": "trading", "timeframe": "30m"}, "   ", "1h"),
        # Values are string-converted before the inherit check.
        ({"dynamic_so_atr_timeframe": 0, "timeframe": "30m"}, None, "30m"),
        ({"dynamic_so_atr_timeframe": 123}, None, "123"),
        # The inherited stored timeframe is string-converted and falls back
        # on falsy values too, exactly like the configured key above.
        # Value: protects=the inherited branch's str()/`or` handling
        #     against dropping the conversion or the falsy fallback;
        #     fails_when=a truthy non-string stored timeframe errors or a
        #     falsy one leaks through instead of defaulting to "1h";
        #     why_new=the table covered non-string values only on the
        #     configured key, not on the inherited source; seam=none;
        #     no_claim=non-string trading_timeframe (typed str | None).
        ({"dynamic_so_atr_timeframe": "inherit", "timeframe": 123}, None, "123"),
        ({"dynamic_so_atr_timeframe": "inherit", "timeframe": 0}, None, "1h"),
    ],
)
def test_resolve_recovery_atr_timeframe_table(
    config: dict[str, object],
    trading_timeframe: str | None,
    expected: str,
) -> None:
    assert (
        resolve_recovery_atr_timeframe(config, trading_timeframe=trading_timeframe)
        == expected
    )


def test_resolve_recovery_atr_timeframe_override_is_keyword_only() -> None:
    with pytest.raises(TypeError):
        resolve_recovery_atr_timeframe(
            {}, "2h"
        )  # diff-guard-ok: positional call intentionally proves trading_timeframe is keyword-only  # type: ignore[call-arg]


def test_policy_backtest_override_is_separate_from_view_snapshot() -> None:
    # The explicit backtest override only affects policy construction; a
    # snapshot without it still inherits the stored timeframe.
    snapshot = {"timeframe": "30m", "dynamic_so_atr_timeframe": "trading"}

    assert build_recovery_sizing_policy(snapshot).atr_timeframe == "30m"
    assert (
        build_recovery_sizing_policy(snapshot, trading_timeframe="2h").atr_timeframe
        == "2h"
    )
    assert (
        build_recovery_sizing_policy(
            {"dynamic_so_atr_timeframe": " 4H "}, trading_timeframe="2h"
        ).atr_timeframe
        == "4H"
    )
