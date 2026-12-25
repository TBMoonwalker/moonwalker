"""Shared finite-number and float-error helpers.

The sell/archival paths validate untrusted numeric evidence (lot
steps, minimum notionals, reference prices) and compare float
totals against each other. Both checks were previously written out
inline in every context, with the same bool-exclusion and
``max(1e-12, math.ulp(...) * 8)`` incantations drifting apart.
This stdlib-only leaf centralizes them; callers keep their own
domain thresholds and error messages.
"""

from __future__ import annotations

import math
from decimal import Decimal

_FLOOR_FLOAT = 1e-12
_FLOOR_DECIMAL = Decimal("1e-12")
_DEFAULT_ULPS = 8


def is_finite_number(value: object) -> bool:
    """Return True for a real, finite ``int``/``float`` (never a bool).

    ``bool`` is an ``int`` subclass, so ``float(True)`` would
    otherwise coerce JSON ``true`` into a proven numeric value
    (a lot step of 1.0, a minimum notional of 1.0).
    """
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def positive_finite_number(value: object) -> bool:
    """Return True for a finite, strictly positive real number."""
    return is_finite_number(value) and float(value) > 0


def coerce_finite_number(value: object) -> float | None:
    """Coerce a real number or finite numeric string to ``float``.

    Live status payloads may carry JSON strings (``"10.0"``); a
    bool still never coerces. Durable-evidence validators use
    :func:`positive_finite_number` instead and reject strings.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    if isinstance(value, str):
        try:
            parsed = float(value)
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def float_error_tolerance(
    reference: float, *, floor: float = _FLOOR_FLOAT, ulps: int = _DEFAULT_ULPS
) -> float:
    """Float-representation tolerance scaled by ``reference``.

    A fixed band reaches a whole unit at large scale and vanishes
    at small scale; eight ULPs of the reference cover conversion
    drift without ever approaching a material quantity.
    """
    return max(floor, math.ulp(float(reference)) * ulps)


def decimal_error_tolerance(
    reference: Decimal, *, floor: Decimal = _FLOOR_DECIMAL, ulps: int = _DEFAULT_ULPS
) -> Decimal:
    """Decimal form of :func:`float_error_tolerance`."""
    return max(floor, Decimal(str(math.ulp(float(reference)))) * ulps)


def operand_ulp(*operands: float) -> float:
    """Largest ULP among ``operands`` (0.0 when none are given).

    Drift from float subtraction is bounded by the ULPs of the
    *operands*, not of the (possibly much smaller) remainder:
    subtracting two ~0.3 values scaled by 1/step drifts the lot
    count by ~3e-12 even though ``math.ulp(7.0)`` is ~9e-16.
    """
    return max((math.ulp(float(operand)) for operand in operands), default=0.0)
