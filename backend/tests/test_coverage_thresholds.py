"""Regression tests for branch-specific critical-module coverage ratchets."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
COVERAGE_SCRIPT = REPOSITORY_ROOT / "scripts" / "check_coverage_thresholds.py"


def _load_coverage_module() -> ModuleType:
    specification = importlib.util.spec_from_file_location(
        "check_coverage_thresholds",
        COVERAGE_SCRIPT,
    )
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


coverage_module = _load_coverage_module()


def _passing_payload() -> dict:
    files = {
        f"/workspace/{module}": {
            "summary": {
                "percent_covered": 100.0,
                "percent_branches_covered": floor,
            }
        }
        for module, floor in (coverage_module.CRITICAL_MODULE_BRANCH_FLOORS.items())
    }
    return {
        "totals": {
            "percent_covered": 100.0,
            "percent_branches_covered": 100.0,
        },
        "files": files,
    }


def test_critical_module_ratchet_uses_branch_coverage() -> None:
    payload = _passing_payload()
    module, floor = next(iter(coverage_module.CRITICAL_MODULE_BRANCH_FLOORS.items()))
    payload["files"][f"/workspace/{module}"]["summary"].update(
        {
            "percent_covered": 100.0,
            "percent_branches_covered": floor - 1.0,
        }
    )

    failures = coverage_module.validate_coverage(payload)

    assert failures == [
        f"{module} branch coverage {floor - 1.0:.2f}% is below {floor:.2f}%"
    ]


# Value: protects=the 100% branch floor added for the Phase 4 #4 trading
# leaf from being lowered or dropped silently; fails_when=
# backend/service/trading/accumulation_identity.py is removed from
# CRITICAL_MODULE_BRANCH_FLOORS or its floor drops below 100.0; why_new=
# the generic ratchet tests iterate the dict's first entry / build their
# payload from the current dict, so a removed or lowered new entry passed
# green; seam=none (loaded script constants only); no_claim=actual
# coverage, which the full-suite ratchet measures.
def test_accumulation_identity_branch_floor_is_100() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/trading/accumulation_identity.py"
        ]
        == 100.0
    )


# Value: protects=the 100% branch floor added for the Phase 4 #5 trading
# leaf from being lowered or dropped silently; fails_when=
# backend/service/trading/bounded_decimal.py is removed from
# CRITICAL_MODULE_BRANCH_FLOORS or its floor drops below 100.0; why_new=
# the generic ratchet tests iterate the dict's first entry / build their
# payload from the current dict, so a removed or lowered new entry passed
# green; seam=none (loaded script constants only); no_claim=actual
# coverage, which the full-suite ratchet measures.
def test_bounded_decimal_branch_floor_is_100() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/trading/bounded_decimal.py"
        ]
        == 100.0
    )


# Value: protects=the 100% branch floor for the Phase 6b merged lifecycle
# module from being lowered or dropped silently; fails_when=
# backend/service/orders/contracts/lifecycle.py is removed from
# CRITICAL_MODULE_BRANCH_FLOORS or its floor drops below 100.0 (the merged
# routing code previously had no floor of its own); why_new=the generic
# ratchet tests iterate the dict's first entry / build their payload from
# the current dict, so a removed or lowered new entry passed green;
# seam=none (loaded script constants only); no_claim=actual coverage,
# which the full-suite ratchet measures.
def test_orders_contracts_lifecycle_branch_floor_is_100() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/orders/contracts/lifecycle.py"
        ]
        == 100.0
    )
    assert "backend/service/orders/contracts/lifecycle_routing.py" not in (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS
    )


# Value: protects=the 72.0% branch floor for the Phase 5a settings module
# from being lowered, dropped, or pointed back at the pre-move flat path;
# fails_when=backend/service/config/settings.py is removed from
# CRITICAL_MODULE_BRANCH_FLOORS, its floor drops below 72.0, or the entry
# reverts to backend/service/config.py; why_new=the generic ratchet tests
# iterate the dict's first entry / build their payload from the current
# dict, so a removed or lowered renamed entry passed green; seam=none
# (loaded script constants only); no_claim=actual coverage, which the
# full-suite ratchet measures.
def test_config_settings_branch_floor_is_72() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/config/settings.py"
        ]
        == 72.0
    )


# Value: protects=the 72.0% branch floor added for the Phase 6i accumulation
# config boundary (entry-mode input checks and proposed-state validation)
# from being lowered or dropped silently; fails_when=
# backend/service/accumulation/config.py is removed from
# CRITICAL_MODULE_BRANCH_FLOORS or its floor drops below 72.0; why_new=
# the generic ratchet tests iterate the dict's first entry / build their
# payload from the current dict, so a removed or lowered new entry passed
# green; seam=none (loaded script constants only); no_claim=actual
# coverage, which the full-suite ratchet measures.
def test_accumulation_config_branch_floor_is_72() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/accumulation/config.py"
        ]
        == 72.0
    )


# Value: protects=the Phase 6f enrichment branch floor tracks the merged
# module; fails_when=backend/service/marketdata/enrichment.py is removed
# from CRITICAL_MODULE_BRANCH_FLOORS, its floor drops below 76.0, or an
# obsolete source path (coin_market_cap/ath/external_volume) reappears;
# why_new=the generic ratchet tests build their payload from the current
# dict, so a removed or lowered renamed entry passed green; seam=none
# (loaded script constants only); no_claim=actual coverage, which the
# full-suite ratchet measures.
def test_enrichment_branch_floor_is_76() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/marketdata/enrichment.py"
        ]
        == 76.0
    )
    for obsolete in (
        "backend/service/marketdata/coin_market_cap.py",
        "backend/service/marketdata/ath.py",
        "backend/service/marketdata/external_volume.py",
        "backend/service/coin_market_cap.py",
    ):
        assert obsolete not in coverage_module.CRITICAL_MODULE_BRANCH_FLOORS


# Value: protects=the Phase 5c signals/admission branch floor tracks the
#     moved module; fails_when=backend/service/signals/admission.py is
#     removed from CRITICAL_MODULE_BRANCH_FLOORS, its floor drops below
#     77.0, or the entry reverts to backend/service/signal_runtime.py;
#     why_new=the generic ratchet tests build their payload from the
#     current dict, so a removed or lowered renamed entry passed green;
#     seam=none (loaded script constants only); no_claim=actual
#     coverage, which the full-suite ratchet measures.
def test_signals_admission_branch_floor_is_77() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/signals/admission.py"
        ]
        == 77.0
    )
    assert (
        "backend/service/signal_runtime.py"
        not in coverage_module.CRITICAL_MODULE_BRANCH_FLOORS
    )


# Value: protects=the 72.0% branch floor added for the Phase 6j signals
# settings module (the typed signal_settings write helper) from being
# lowered or dropped silently; fails_when=
# backend/service/signals/settings.py is removed from
# CRITICAL_MODULE_BRANCH_FLOORS or its floor drops below 72.0; why_new=
# the generic ratchet tests iterate the dict's first entry / build their
# payload from the current dict, so a removed or lowered new entry passed
# green; seam=none (loaded script constants only); no_claim=actual
# coverage, which the full-suite ratchet measures.
def test_signals_settings_branch_floor_is_72() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/signals/settings.py"
        ]
        == 72.0
    )


# Value: protects=the 100.0% branch floor added for the Phase 6k signals
# discovery scan from being lowered or dropped silently; fails_when=
# backend/service/signals/discovery.py is removed from
# CRITICAL_MODULE_BRANCH_FLOORS or its floor drops below 100.0; why_new=
# the generic ratchet tests iterate the dict's first entry / build their
# payload from the current dict, so a removed or lowered new entry passed
# green; seam=none (loaded script constants only); no_claim=actual
# coverage, which the full-suite ratchet measures.
def test_signals_discovery_branch_floor_is_100() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/signals/discovery.py"
        ]
        == 100.0
    )


# Value: protects=the 85.0% branch floor for the Phase 5j schema_migrations
#     module from being lowered, dropped, or pointed back at the pre-move
#     flat path; fails_when=backend/service/infra/schema_migrations.py is
#     removed from CRITICAL_MODULE_BRANCH_FLOORS, its floor drops below
#     85.0, or the entry reverts to backend/service/schema_migrations.py;
#     why_new=the generic ratchet tests build their payload from the current
#     dict, so a removed or lowered renamed entry passed green; seam=none
#     (loaded script constants only); no_claim=actual coverage, which the
#     full-suite ratchet measures.
def test_infra_schema_migrations_branch_floor_is_85() -> None:
    assert (
        coverage_module.CRITICAL_MODULE_BRANCH_FLOORS[
            "backend/service/infra/schema_migrations.py"
        ]
        == 85.0
    )
    assert (
        "backend/service/schema_migrations.py"
        not in coverage_module.CRITICAL_MODULE_BRANCH_FLOORS
    )


def test_missing_critical_module_fails_the_ratchet() -> None:
    payload = _passing_payload()
    missing_module = next(iter(coverage_module.CRITICAL_MODULE_BRANCH_FLOORS))
    del payload["files"][f"/workspace/{missing_module}"]

    failures = coverage_module.validate_coverage(payload)

    assert failures == [f"coverage output is missing critical module {missing_module}"]
