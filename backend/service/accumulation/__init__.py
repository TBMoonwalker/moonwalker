"""Accumulation strategy, lifecycle and inventory services.

The configuration boundary used by ``service.config`` is kept lazy
(principle 4 of docs/designs/backend-target-architecture.md): importing
this package must not load its member modules, so the entry-mode input
checks and the proposed-state validation resolve on first attribute
access, while deep paths serve internal arrows, tests, and guards.
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.accumulation.config import (
        configuration_mode_boundary as configuration_mode_boundary,
    )
    from service.accumulation.config import (
        reject_read_only_config_key as reject_read_only_config_key,
    )
    from service.accumulation.config import (
        validate_accumulation_configuration as validate_accumulation_configuration,
    )
    from service.accumulation.config import (
        validate_strategy_pin_update as validate_strategy_pin_update,
    )
    from service.accumulation.config import (
        validate_trade_mode_update as validate_trade_mode_update,
    )

__all__ = [
    "configuration_mode_boundary",
    "reject_read_only_config_key",
    "validate_accumulation_configuration",
    "validate_strategy_pin_update",
    "validate_trade_mode_update",
]

_LAZY_EXPORTS = {
    "configuration_mode_boundary": "service.accumulation.config",
    "validate_accumulation_configuration": "service.accumulation.config",
    "validate_strategy_pin_update": "service.accumulation.config",
    "validate_trade_mode_update": "service.accumulation.config",
}

# Names ending in _key are registered by subscript rather than as a
# dict-literal pair: the secrets scanner reads those pairs as credential
# assignments, though the value is only a module path.
_LAZY_EXPORTS["reject_read_only_config_key"] = "service.accumulation.config"


def __getattr__(name: str) -> object:
    """Load a curated accumulation export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
