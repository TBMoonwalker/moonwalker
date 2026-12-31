"""Signal-intake public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve
on first attribute access, while deep paths serve internal arrows,
tests, and guards. Internal modules import their siblings directly;
production code outside this context reaches signal intake through this
public surface (backend/tests/test_signal_package_guards.py).
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.signals.admission import CommonSignalRuntime as CommonSignalRuntime
    from service.signals.admission import PendingAdmissionView as PendingAdmissionView
    from service.signals.admission import SignalAdmissionBatch as SignalAdmissionBatch
    from service.signals.admission import (
        SignalAdmissionDecision as SignalAdmissionDecision,
    )
    from service.signals.admission import SignalAdmissionLease as SignalAdmissionLease
    from service.signals.admission import (
        SignalAdmissionResolver as SignalAdmissionResolver,
    )
    from service.signals.admission import SignalBotnameFactory as SignalBotnameFactory
    from service.signals.admission import (
        SignalEntryBatchResult as SignalEntryBatchResult,
    )
    from service.signals.admission import (
        SignalEntryOrderDecision as SignalEntryOrderDecision,
    )
    from service.signals.admission import (
        SignalEntryOrderResolver as SignalEntryOrderResolver,
    )
    from service.signals.admission import SignalMetadataFactory as SignalMetadataFactory
    from service.signals.admission import SignalOrderReceiver as SignalOrderReceiver
    from service.signals.admission import SignalSymbolPreparer as SignalSymbolPreparer
    from service.signals.admission import (
        build_common_runtime_settings as build_common_runtime_settings,
    )
    from service.signals.admission import (
        build_signal_buy_intent as build_signal_buy_intent,
    )
    from service.signals.admission import (
        execute_signal_entry_batch as execute_signal_entry_batch,
    )
    from service.signals.admission import (
        get_active_open_symbols as get_active_open_symbols,
    )
    from service.signals.admission import is_max_bots_reached as is_max_bots_reached
    from service.signals.admission import (
        log_signal_admission_decisions as log_signal_admission_decisions,
    )
    from service.signals.admission import (
        log_signal_entry_order_decisions as log_signal_entry_order_decisions,
    )
    from service.signals.admission import parse_signal_settings as parse_signal_settings
    from service.signals.admission import (
        pending_admission_boundary as pending_admission_boundary,
    )
    from service.signals.admission import (
        resolve_max_bots_log_interval as resolve_max_bots_log_interval,
    )
    from service.signals.admission import (
        resolve_signal_admission_batch as resolve_signal_admission_batch,
    )
    from service.signals.admission import (
        resolve_signal_entry_orders as resolve_signal_entry_orders,
    )
    from service.signals.admission import (
        update_waiting_log_state as update_waiting_log_state,
    )
    from service.signals.csv_import import (
        CSVSignalImportService as CSVSignalImportService,
    )
    from service.signals.discovery import (
        discover_signal_plugins as discover_signal_plugins,
    )
    from service.signals.filter import Filter as Filter
    from service.signals.runner import Signal as Signal
    from service.signals.runner import (
        SignalPluginLifecycleError as SignalPluginLifecycleError,
    )
    from service.signals.runner import SignalPluginLoadError as SignalPluginLoadError
    from service.signals.runner import SignalPluginProtocol as SignalPluginProtocol
    from service.signals.settings import (
        SIGNAL_SETTINGS_SCHEMA_VERSION as SIGNAL_SETTINGS_SCHEMA_VERSION,
    )
    from service.signals.settings import SignalSettingsError as SignalSettingsError
    from service.signals.settings import (
        canonicalize_signal_settings as canonicalize_signal_settings,
    )
    from service.signals.settings import (
        serialize_signal_settings as serialize_signal_settings,
    )
    from service.signals.settings import (
        serialize_typed_signal_settings as serialize_typed_signal_settings,
    )

__all__ = [
    "CSVSignalImportService",
    "CommonSignalRuntime",
    "Filter",
    "PendingAdmissionView",
    "SIGNAL_SETTINGS_SCHEMA_VERSION",
    "Signal",
    "SignalAdmissionBatch",
    "SignalAdmissionDecision",
    "SignalAdmissionLease",
    "SignalAdmissionResolver",
    "SignalBotnameFactory",
    "SignalEntryBatchResult",
    "SignalEntryOrderDecision",
    "SignalEntryOrderResolver",
    "SignalMetadataFactory",
    "SignalOrderReceiver",
    "SignalPluginLifecycleError",
    "SignalPluginLoadError",
    "SignalPluginProtocol",
    "SignalSettingsError",
    "SignalSymbolPreparer",
    "build_common_runtime_settings",
    "build_signal_buy_intent",
    "canonicalize_signal_settings",
    "discover_signal_plugins",
    "execute_signal_entry_batch",
    "get_active_open_symbols",
    "is_max_bots_reached",
    "log_signal_admission_decisions",
    "log_signal_entry_order_decisions",
    "parse_signal_settings",
    "pending_admission_boundary",
    "resolve_max_bots_log_interval",
    "resolve_signal_admission_batch",
    "resolve_signal_entry_orders",
    "serialize_signal_settings",
    "serialize_typed_signal_settings",
    "update_waiting_log_state",
]

_LAZY_EXPORTS = {
    "CSVSignalImportService": "service.signals.csv_import",
    "CommonSignalRuntime": "service.signals.admission",
    "Filter": "service.signals.filter",
    "PendingAdmissionView": "service.signals.admission",
    "SIGNAL_SETTINGS_SCHEMA_VERSION": "service.signals.settings",
    "Signal": "service.signals.runner",
    "SignalAdmissionBatch": "service.signals.admission",
    "SignalAdmissionDecision": "service.signals.admission",
    "SignalAdmissionLease": "service.signals.admission",
    "SignalAdmissionResolver": "service.signals.admission",
    "SignalBotnameFactory": "service.signals.admission",
    "SignalEntryBatchResult": "service.signals.admission",
    "SignalEntryOrderDecision": "service.signals.admission",
    "SignalEntryOrderResolver": "service.signals.admission",
    "SignalMetadataFactory": "service.signals.admission",
    "SignalOrderReceiver": "service.signals.admission",
    "SignalPluginLifecycleError": "service.signals.runner",
    "SignalPluginLoadError": "service.signals.runner",
    "SignalPluginProtocol": "service.signals.runner",
    "SignalSettingsError": "service.signals.settings",
    "SignalSymbolPreparer": "service.signals.admission",
    "build_common_runtime_settings": "service.signals.admission",
    "build_signal_buy_intent": "service.signals.admission",
    "canonicalize_signal_settings": "service.signals.settings",
    "discover_signal_plugins": "service.signals.discovery",
    "execute_signal_entry_batch": "service.signals.admission",
    "get_active_open_symbols": "service.signals.admission",
    "is_max_bots_reached": "service.signals.admission",
    "log_signal_admission_decisions": "service.signals.admission",
    "log_signal_entry_order_decisions": "service.signals.admission",
    "parse_signal_settings": "service.signals.admission",
    "pending_admission_boundary": "service.signals.admission",
    "resolve_max_bots_log_interval": "service.signals.admission",
    "resolve_signal_admission_batch": "service.signals.admission",
    "resolve_signal_entry_orders": "service.signals.admission",
    "serialize_signal_settings": "service.signals.settings",
    "serialize_typed_signal_settings": "service.signals.settings",
    "update_waiting_log_state": "service.signals.admission",
}


def __getattr__(name: str) -> object:
    """Load a curated signal-intake export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
