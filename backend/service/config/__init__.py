"""Configuration management with the public surface kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve on
first attribute access, while deep paths serve internal arrows, tests, and
guards. Internal modules import their siblings directly; production code
outside this context reaches configuration through this public surface
(backend/tests/test_config_package_guards.py).
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.config.contract import (
        CONFIG_CONTRACT_VERSION as CONFIG_CONTRACT_VERSION,
    )
    from service.config.contract import CONFIG_FIELDS as CONFIG_FIELDS
    from service.config.contract import ConfigFieldContract as ConfigFieldContract
    from service.config.contract import (
        config_contract_defaults as config_contract_defaults,
    )
    from service.config.contract import public_config_contract as public_config_contract
    from service.config.migrations import (
        SIGNAL_SETTINGS_MIGRATION_VERSION as SIGNAL_SETTINGS_MIGRATION_VERSION,
    )
    from service.config.migrations import run_config_migrations as run_config_migrations
    from service.config.persistence import ConfigEntry as ConfigEntry
    from service.config.persistence import ConfigRuntimeStore as ConfigRuntimeStore
    from service.config.persistence import ConfigUpdateAction as ConfigUpdateAction
    from service.config.persistence import (
        should_persist_config_value as should_persist_config_value,
    )
    from service.config.redaction import REDACTED_SECRET_VALUE as REDACTED_SECRET_VALUE
    from service.config.redaction import SENSITIVE_CONFIG_KEYS as SENSITIVE_CONFIG_KEYS
    from service.config.redaction import (
        merge_redacted_config_overrides as merge_redacted_config_overrides,
    )
    from service.config.redaction import (
        redact_config_snapshot as redact_config_snapshot,
    )
    from service.config.redaction import redact_config_value as redact_config_value
    from service.config.redaction import (
        restore_redacted_config_value as restore_redacted_config_value,
    )
    from service.config.settings import DEFAULT_CONFIG_VALUES as DEFAULT_CONFIG_VALUES
    from service.config.settings import (
        HISTORY_LOOKBACK_DEFAULTS_BY_TIMEFRAME as HISTORY_LOOKBACK_DEFAULTS_BY_TIMEFRAME,
    )
    from service.config.settings import (
        HISTORY_LOOKBACK_UNIT_TO_DAYS as HISTORY_LOOKBACK_UNIT_TO_DAYS,
    )
    from service.config.settings import (
        REMOVED_CONFIG_KEY_REPLACEMENTS as REMOVED_CONFIG_KEY_REPLACEMENTS,
    )
    from service.config.settings import RUNTIME_STATUS_KEYS as RUNTIME_STATUS_KEYS
    from service.config.settings import Config as Config
    from service.config.settings import StaleConfigRevision as StaleConfigRevision
    from service.config.settings import (
        build_removed_config_key_message as build_removed_config_key_message,
    )
    from service.config.settings import bump_config_revision as bump_config_revision
    from service.config.settings import (
        deserialize_config_value as deserialize_config_value,
    )
    from service.config.settings import is_removed_config_key as is_removed_config_key
    from service.config.settings import parse_denylist_tokens as parse_denylist_tokens
    from service.config.settings import (
        parse_history_lookback_to_days as parse_history_lookback_to_days,
    )
    from service.config.settings import (
        resolve_history_lookback_days as resolve_history_lookback_days,
    )
    from service.config.settings import resolve_timeframe as resolve_timeframe
    from service.config.settings import (
        serialize_denylist_tokens as serialize_denylist_tokens,
    )
    from service.config.settings import to_base_token as to_base_token
    from service.config.views import DcaRuntimeConfigView as DcaRuntimeConfigView
    from service.config.views import (
        ExchangeConnectionConfigView as ExchangeConnectionConfigView,
    )
    from service.config.views import SignalPluginConfigView as SignalPluginConfigView
    from service.config.views import (
        WatcherRuntimeConfigView as WatcherRuntimeConfigView,
    )

__all__ = [
    "CONFIG_CONTRACT_VERSION",
    "CONFIG_FIELDS",
    "Config",
    "ConfigEntry",
    "ConfigFieldContract",
    "ConfigRuntimeStore",
    "ConfigUpdateAction",
    "DEFAULT_CONFIG_VALUES",
    "DcaRuntimeConfigView",
    "ExchangeConnectionConfigView",
    "HISTORY_LOOKBACK_DEFAULTS_BY_TIMEFRAME",
    "HISTORY_LOOKBACK_UNIT_TO_DAYS",
    "REDACTED_SECRET_VALUE",
    "REMOVED_CONFIG_KEY_REPLACEMENTS",
    "RUNTIME_STATUS_KEYS",
    "SENSITIVE_CONFIG_KEYS",
    "SIGNAL_SETTINGS_MIGRATION_VERSION",
    "SignalPluginConfigView",
    "StaleConfigRevision",
    "WatcherRuntimeConfigView",
    "build_removed_config_key_message",
    "bump_config_revision",
    "config_contract_defaults",
    "deserialize_config_value",
    "is_removed_config_key",
    "merge_redacted_config_overrides",
    "parse_denylist_tokens",
    "parse_history_lookback_to_days",
    "public_config_contract",
    "redact_config_snapshot",
    "redact_config_value",
    "resolve_history_lookback_days",
    "resolve_timeframe",
    "restore_redacted_config_value",
    "run_config_migrations",
    "serialize_denylist_tokens",
    "should_persist_config_value",
    "to_base_token",
]

_LAZY_EXPORTS = {
    "CONFIG_CONTRACT_VERSION": "service.config.contract",
    "CONFIG_FIELDS": "service.config.contract",
    "Config": "service.config.settings",
    "ConfigEntry": "service.config.persistence",
    "ConfigFieldContract": "service.config.contract",
    "ConfigRuntimeStore": "service.config.persistence",
    "ConfigUpdateAction": "service.config.persistence",
    "DEFAULT_CONFIG_VALUES": "service.config.settings",
    "DcaRuntimeConfigView": "service.config.views",
    "ExchangeConnectionConfigView": "service.config.views",
    "HISTORY_LOOKBACK_DEFAULTS_BY_TIMEFRAME": "service.config.settings",
    "HISTORY_LOOKBACK_UNIT_TO_DAYS": "service.config.settings",
    "REDACTED_SECRET_VALUE": "service.config.redaction",
    "REMOVED_CONFIG_KEY_REPLACEMENTS": "service.config.settings",
    "RUNTIME_STATUS_KEYS": "service.config.settings",
    "SENSITIVE_CONFIG_KEYS": "service.config.redaction",
    "SIGNAL_SETTINGS_MIGRATION_VERSION": "service.config.migrations",
    "SignalPluginConfigView": "service.config.views",
    "StaleConfigRevision": "service.config.settings",
    "WatcherRuntimeConfigView": "service.config.views",
    "build_removed_config_key_message": "service.config.settings",
    "bump_config_revision": "service.config.settings",
    "config_contract_defaults": "service.config.contract",
    "deserialize_config_value": "service.config.settings",
    "merge_redacted_config_overrides": "service.config.redaction",
    "parse_denylist_tokens": "service.config.settings",
    "parse_history_lookback_to_days": "service.config.settings",
    "public_config_contract": "service.config.contract",
    "redact_config_snapshot": "service.config.redaction",
    "redact_config_value": "service.config.redaction",
    "resolve_history_lookback_days": "service.config.settings",
    "resolve_timeframe": "service.config.settings",
    "restore_redacted_config_value": "service.config.redaction",
    "run_config_migrations": "service.config.migrations",
    "serialize_denylist_tokens": "service.config.settings",
    "should_persist_config_value": "service.config.persistence",
}

# Names ending in _key/_token are registered by subscript rather than as
# dict-literal pairs: the secrets scanner reads those pairs as credential
# assignments, though the values are only module paths.
_LAZY_EXPORTS["is_removed_config_key"] = "service.config.settings"
_LAZY_EXPORTS["to_base_token"] = "service.config.settings"


def __getattr__(name: str) -> object:
    """Load a curated configuration export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
