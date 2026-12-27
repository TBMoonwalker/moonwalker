"""Operations public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve
on first attribute access, while deep paths serve internal arrows,
tests, and guards. Internal modules import their siblings directly;
production code outside this context reaches operations through this
public surface (backend/tests/test_operations_package_guards.py).
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.operations.backup import BackupService as BackupService
    from service.operations.logs import LogViewerService as LogViewerService

__all__ = [
    "BackupService",
    "LogViewerService",
]

_LAZY_EXPORTS = {
    "BackupService": "service.operations.backup",
    "LogViewerService": "service.operations.logs",
}


def __getattr__(name: str) -> object:
    """Load a curated operations export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
