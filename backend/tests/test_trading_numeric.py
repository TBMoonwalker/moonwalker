"""Unit tests for the shared trading numeric helpers."""

from decimal import Decimal

import pytest
from service.trading import (
    coerce_finite_number,
    decimal_error_tolerance,
    float_error_tolerance,
    is_finite_number,
    operand_ulp,
    positive_finite_number,
)


def test_is_finite_number_rejects_bool_and_non_numbers() -> None:
    assert is_finite_number(1)
    assert is_finite_number(0.5)
    assert not is_finite_number(True)
    assert not is_finite_number(False)
    assert not is_finite_number(float("inf"))
    assert not is_finite_number(float("nan"))
    assert not is_finite_number("5.0")
    assert not is_finite_number(None)


def test_positive_finite_number_rejects_zero_negative_and_bool() -> None:
    assert positive_finite_number(0.00001)
    assert not positive_finite_number(0)
    assert not positive_finite_number(-1.0)
    assert not positive_finite_number(True)


def test_float_error_tolerance_is_ulp_scaled_with_floor() -> None:
    assert float_error_tolerance(1.0) == pytest.approx(max(1e-12, 8 * 2.22e-16))
    assert float_error_tolerance(0.0) == 1e-12


def test_decimal_error_tolerance_matches_float_form() -> None:
    assert decimal_error_tolerance(Decimal("2.0")) == Decimal(
        str(float_error_tolerance(2.0))
    )


def test_coerce_finite_number_accepts_strings_rejects_bool() -> None:
    assert coerce_finite_number("10.0") == 10.0
    assert coerce_finite_number(2) == 2.0
    assert coerce_finite_number(True) is None
    assert coerce_finite_number("not-a-number") is None
    assert coerce_finite_number(float("inf")) is None


def test_operand_ulp_uses_largest_operand() -> None:
    assert operand_ulp(0.3, 0.29963) == pytest.approx(5.55e-17, rel=1e-3)
    assert operand_ulp() == 0.0
