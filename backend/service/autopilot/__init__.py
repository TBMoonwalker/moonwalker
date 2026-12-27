"""Autopilot public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve
on first attribute access, while deep paths serve internal arrows,
tests, and guards. Internal modules import their siblings directly;
production code outside this context reaches autopilot and AI Trust
through this public surface (backend/tests/test_autopilot_package_guards.py).
The ``trust`` subpackage is internal: it has no public surface of its
own, and its members are exported here instead.
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.autopilot.green_phase import (
        AVAILABLE_QUOTE_UNSET as AVAILABLE_QUOTE_UNSET,
    )
    from service.autopilot.green_phase import GreenPhaseService as GreenPhaseService
    from service.autopilot.green_phase_logic import (
        GreenPhaseAnalysisResult as GreenPhaseAnalysisResult,
    )
    from service.autopilot.green_phase_logic import (
        GreenPhaseSettings as GreenPhaseSettings,
    )
    from service.autopilot.green_phase_logic import (
        analyze_green_phase_rows as analyze_green_phase_rows,
    )
    from service.autopilot.green_phase_logic import (
        apply_green_phase_guardrails as apply_green_phase_guardrails,
    )
    from service.autopilot.green_phase_logic import (
        build_green_phase_override_base as build_green_phase_override_base,
    )
    from service.autopilot.green_phase_logic import (
        build_green_phase_settings as build_green_phase_settings,
    )
    from service.autopilot.green_phase_logic import (
        build_green_phase_state as build_green_phase_state,
    )
    from service.autopilot.green_phase_logic import (
        is_green_phase_enabled as is_green_phase_enabled,
    )
    from service.autopilot.green_phase_logic import (
        should_evaluate_green_phase_guardrails as should_evaluate_green_phase_guardrails,
    )
    from service.autopilot.memory import (
        AutopilotMemoryService as AutopilotMemoryService,
    )
    from service.autopilot.memory import ClosedTradeMemoryRow as ClosedTradeMemoryRow
    from service.autopilot.memory import MemoryEventCandidate as MemoryEventCandidate
    from service.autopilot.memory import (
        SymbolAdmissionProfile as SymbolAdmissionProfile,
    )
    from service.autopilot.memory import SymbolMemorySnapshot as SymbolMemorySnapshot
    from service.autopilot.mode import Autopilot as Autopilot
    from service.autopilot.mode import ResolvedTradingPolicy as ResolvedTradingPolicy
    from service.autopilot.mode_runtime import (
        AutopilotRuntimeState as AutopilotRuntimeState,
    )
    from service.autopilot.mode_runtime import (
        get_shared_autopilot_runtime_state as get_shared_autopilot_runtime_state,
    )
    from service.autopilot.trust.analytics import (
        AiTrustAnalyticsRows as AiTrustAnalyticsRows,
    )
    from service.autopilot.trust.analytics import (
        bump_analytics_revision as bump_analytics_revision,
    )
    from service.autopilot.trust.analytics import (
        load_analytics_rows as load_analytics_rows,
    )
    from service.autopilot.trust.calibration import (
        AiTrustCalibrationPolicy as AiTrustCalibrationPolicy,
    )
    from service.autopilot.trust.calibration import (
        CalibrationPrediction as CalibrationPrediction,
    )
    from service.autopilot.trust.calibration import (
        build_calibration_payload as build_calibration_payload,
    )
    from service.autopilot.trust.calibration import (
        prediction_to_api as prediction_to_api,
    )
    from service.autopilot.trust.calibration import rate as rate
    from service.autopilot.trust.provider import AiProviderClient as AiProviderClient
    from service.autopilot.trust.provider import (
        ai_provider_client as ai_provider_client,
    )
    from service.autopilot.trust.trust import AiTrustConfig as AiTrustConfig
    from service.autopilot.trust.trust import AiTrustEntryGate as AiTrustEntryGate
    from service.autopilot.trust.trust import (
        AiTrustResponseError as AiTrustResponseError,
    )
    from service.autopilot.trust.trust import (
        attribute_closed_outcome as attribute_closed_outcome,
    )
    from service.autopilot.trust.trust import (
        build_analytics_payload as build_analytics_payload,
    )
    from service.autopilot.trust.trust import (
        build_entry_feature_bundle as build_entry_feature_bundle,
    )
    from service.autopilot.trust.trust import (
        enrich_entry_feature_bundle as enrich_entry_feature_bundle,
    )
    from service.autopilot.trust.trust import (
        evaluate_entry_enforcement as evaluate_entry_enforcement,
    )
    from service.autopilot.trust.trust import get_ai_trust_config as get_ai_trust_config
    from service.autopilot.trust.trust import (
        has_prediction_for_deal as has_prediction_for_deal,
    )
    from service.autopilot.trust.trust import (
        is_entry_observation_enabled as is_entry_observation_enabled,
    )
    from service.autopilot.trust.trust import observe_new_deal as observe_new_deal
    from service.autopilot.trust.trust import (
        persist_entry_evaluation as persist_entry_evaluation,
    )
    from service.autopilot.trust.trust import (
        recover_pending_outcome_attributions as recover_pending_outcome_attributions,
    )
    from service.autopilot.trust.trust import (
        schedule_entry_observation as schedule_entry_observation,
    )
    from service.autopilot.trust.trust import (
        schedule_outcome_attribution as schedule_outcome_attribution,
    )
    from service.autopilot.trust.trust import (
        validate_ai_trust_output as validate_ai_trust_output,
    )
    from service.autopilot.trust.work_queue import AiWorkQueue as AiWorkQueue
    from service.autopilot.trust.work_queue import ai_work_queue as ai_work_queue

__all__ = [
    "AVAILABLE_QUOTE_UNSET",
    "AiProviderClient",
    "AiTrustAnalyticsRows",
    "AiTrustCalibrationPolicy",
    "AiTrustConfig",
    "AiTrustEntryGate",
    "AiTrustResponseError",
    "AiWorkQueue",
    "Autopilot",
    "AutopilotMemoryService",
    "AutopilotRuntimeState",
    "CalibrationPrediction",
    "ClosedTradeMemoryRow",
    "GreenPhaseAnalysisResult",
    "GreenPhaseService",
    "GreenPhaseSettings",
    "MemoryEventCandidate",
    "ResolvedTradingPolicy",
    "SymbolAdmissionProfile",
    "SymbolMemorySnapshot",
    "ai_provider_client",
    "ai_work_queue",
    "analyze_green_phase_rows",
    "apply_green_phase_guardrails",
    "attribute_closed_outcome",
    "build_analytics_payload",
    "build_calibration_payload",
    "build_entry_feature_bundle",
    "build_green_phase_override_base",
    "build_green_phase_settings",
    "build_green_phase_state",
    "bump_analytics_revision",
    "enrich_entry_feature_bundle",
    "evaluate_entry_enforcement",
    "get_ai_trust_config",
    "get_shared_autopilot_runtime_state",
    "has_prediction_for_deal",
    "is_entry_observation_enabled",
    "is_green_phase_enabled",
    "load_analytics_rows",
    "observe_new_deal",
    "persist_entry_evaluation",
    "prediction_to_api",
    "rate",
    "recover_pending_outcome_attributions",
    "schedule_entry_observation",
    "schedule_outcome_attribution",
    "should_evaluate_green_phase_guardrails",
    "validate_ai_trust_output",
]

_LAZY_EXPORTS = {
    "AVAILABLE_QUOTE_UNSET": "service.autopilot.green_phase",
    "AiProviderClient": "service.autopilot.trust.provider",
    "AiTrustAnalyticsRows": "service.autopilot.trust.analytics",
    "AiTrustCalibrationPolicy": "service.autopilot.trust.calibration",
    "AiTrustConfig": "service.autopilot.trust.trust",
    "AiTrustEntryGate": "service.autopilot.trust.trust",
    "AiTrustResponseError": "service.autopilot.trust.trust",
    "AiWorkQueue": "service.autopilot.trust.work_queue",
    "Autopilot": "service.autopilot.mode",
    "AutopilotMemoryService": "service.autopilot.memory",
    "AutopilotRuntimeState": "service.autopilot.mode_runtime",
    "CalibrationPrediction": "service.autopilot.trust.calibration",
    "ClosedTradeMemoryRow": "service.autopilot.memory",
    "GreenPhaseAnalysisResult": "service.autopilot.green_phase_logic",
    "GreenPhaseService": "service.autopilot.green_phase",
    "GreenPhaseSettings": "service.autopilot.green_phase_logic",
    "MemoryEventCandidate": "service.autopilot.memory",
    "ResolvedTradingPolicy": "service.autopilot.mode",
    "SymbolAdmissionProfile": "service.autopilot.memory",
    "SymbolMemorySnapshot": "service.autopilot.memory",
    "ai_provider_client": "service.autopilot.trust.provider",
    "ai_work_queue": "service.autopilot.trust.work_queue",
    "analyze_green_phase_rows": "service.autopilot.green_phase_logic",
    "apply_green_phase_guardrails": "service.autopilot.green_phase_logic",
    "attribute_closed_outcome": "service.autopilot.trust.trust",
    "build_analytics_payload": "service.autopilot.trust.trust",
    "build_calibration_payload": "service.autopilot.trust.calibration",
    "build_entry_feature_bundle": "service.autopilot.trust.trust",
    "build_green_phase_override_base": "service.autopilot.green_phase_logic",
    "build_green_phase_settings": "service.autopilot.green_phase_logic",
    "build_green_phase_state": "service.autopilot.green_phase_logic",
    "bump_analytics_revision": "service.autopilot.trust.analytics",
    "enrich_entry_feature_bundle": "service.autopilot.trust.trust",
    "evaluate_entry_enforcement": "service.autopilot.trust.trust",
    "get_ai_trust_config": "service.autopilot.trust.trust",
    "get_shared_autopilot_runtime_state": "service.autopilot.mode_runtime",
    "has_prediction_for_deal": "service.autopilot.trust.trust",
    "is_entry_observation_enabled": "service.autopilot.trust.trust",
    "is_green_phase_enabled": "service.autopilot.green_phase_logic",
    "load_analytics_rows": "service.autopilot.trust.analytics",
    "observe_new_deal": "service.autopilot.trust.trust",
    "persist_entry_evaluation": "service.autopilot.trust.trust",
    "prediction_to_api": "service.autopilot.trust.calibration",
    "rate": "service.autopilot.trust.calibration",
    "recover_pending_outcome_attributions": "service.autopilot.trust.trust",
    "schedule_entry_observation": "service.autopilot.trust.trust",
    "schedule_outcome_attribution": "service.autopilot.trust.trust",
    "should_evaluate_green_phase_guardrails": "service.autopilot.green_phase_logic",
    "validate_ai_trust_output": "service.autopilot.trust.trust",
}


def __getattr__(name: str) -> object:
    """Load a curated autopilot export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
