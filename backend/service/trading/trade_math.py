"""Shared trading math and timestamp helpers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y",
)


def has_fee_inclusive_cost(order: Mapping[str, Any]) -> bool:
    """Honor the explicit cost provenance recorded at purchase time.

    Rows predating the ``cost_includes_fees`` column carry no flag and retain
    the legacy fee estimation; MSV 6.3.0.0 removed the order-id inference
    fallback, so an explicit ``False`` and a missing flag behave alike.
    """
    return order.get("cost_includes_fees") is True


def calculate_order_size(price: float, amount: float) -> float:
    """Calculate order size in quote currency."""
    return float(price) * float(amount)


def calculate_so_percentage(
    price: float,
    previous_price: float | None,
    *,
    is_base: bool = False,
) -> float:
    """Calculate signed percentage change versus previous order price."""
    if is_base or previous_price is None or previous_price <= 0:
        return 0.0
    return round(((price - previous_price) / previous_price) * 100, 2)


def parse_date_to_ms(value: str) -> int | None:
    """Parse date-like values to Unix milliseconds."""
    normalized_value = value.strip()
    if not normalized_value:
        return None

    if normalized_value.isdigit():
        numeric = int(normalized_value)
        if numeric > 10_000_000_000:
            return numeric
        return numeric * 1000

    iso_value = normalized_value.replace("Z", "+00:00")
    try:
        iso_dt = datetime.fromisoformat(iso_value)
        return int(iso_dt.timestamp() * 1000)
    except ValueError:
        pass

    for date_format in DATE_FORMATS:
        try:
            parsed = datetime.strptime(normalized_value, date_format)
            return int(parsed.timestamp() * 1000)
        except ValueError:
            continue

    return None


def normalize_trade_datetime(value: datetime) -> datetime:
    """Normalize trade timestamps to timezone-aware UTC datetimes."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def trade_datetime_from_ms(timestamp_ms: float) -> datetime:
    """Return a UTC datetime for a Unix millisecond timestamp."""
    return datetime.fromtimestamp(timestamp_ms / 1000.0, tz=timezone.utc)


def format_trade_datetime(value: datetime) -> str:
    """Return a stable text timestamp with an explicit UTC offset."""
    return normalize_trade_datetime(value).isoformat(sep=" ")


def count_decimal_places(value: str) -> int:
    """Count decimal places for a numeric string."""
    if "." not in value:
        return 0
    return len(value.split(".", maxsplit=1)[1].rstrip("0"))
