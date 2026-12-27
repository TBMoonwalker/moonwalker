"""Orchestration public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated name resolves
on first attribute access, while deep paths serve internal arrows,
tests, and guards. Internal modules import their siblings directly;
only the composition root (``backend/app.py``) reaches orchestration
through this public surface (backend/tests/test_orchestration_package_guards.py).
Queue helpers and mutable runtime state stay internal to the context.
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.orchestration.engine import Watcher as Watcher

__all__ = ["Watcher"]

_LAZY_EXPORTS = {
    "Watcher": "service.orchestration.engine",
}


def __getattr__(name: str) -> object:
    """Load a curated orchestration export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
