"""Trade-ledger public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve
on first attribute access, while deep paths serve internal arrows,
tests, and guards. Internal modules import their siblings directly;
production code outside this context reaches the ledger through this
public surface (backend/tests/test_ledger_package_guards.py).
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.ledger.realized import completed_sale_trades as completed_sale_trades
    from service.ledger.realized import (
        has_unverified_manual_stop_profit as has_unverified_manual_stop_profit,
    )
    from service.ledger.realized import realized_closed_trades as realized_closed_trades
    from service.ledger.trades import Trades as Trades
    from service.ledger.trades import (
        TradeStateUnavailableError as TradeStateUnavailableError,
    )

__all__ = [
    "TradeStateUnavailableError",
    "Trades",
    "completed_sale_trades",
    "has_unverified_manual_stop_profit",
    "realized_closed_trades",
]

_LAZY_EXPORTS = {
    "TradeStateUnavailableError": "service.ledger.trades",
    "Trades": "service.ledger.trades",
    "completed_sale_trades": "service.ledger.realized",
    "has_unverified_manual_stop_profit": "service.ledger.realized",
    "realized_closed_trades": "service.ledger.realized",
}


def __getattr__(name: str) -> object:
    """Load a curated ledger export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
