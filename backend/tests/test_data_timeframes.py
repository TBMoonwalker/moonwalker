from datetime import datetime, timezone

from service.marketdata.data_timeframes import (
    calculate_min_candle_date,
    resolve_required_history_window,
    timeframe_bucket_origin_milliseconds,
    timeframe_to_milliseconds,
    timeframe_to_seconds,
)


def test_timeframe_to_seconds_supports_min_alias_and_invalid_fallback() -> None:
    assert timeframe_to_seconds("15min") == 900
    assert timeframe_to_seconds("4h") == 14_400
    assert timeframe_to_seconds("1w") == 604_800
    assert timeframe_to_seconds("invalid") == 60
    # >9 digits would raise ValueError on int() conversion; fall back.
    assert timeframe_to_seconds("9" * 5000 + "m") == 60
    # Zero padding does not count toward the significant-digit bound.
    assert timeframe_to_seconds("0000000010m") == 600


def test_timeframe_bucket_origin_milliseconds_guards_and_zero_padding() -> None:
    """Bucket-origin guard mirrors ``timeframe_to_seconds`` digit bounds.

    Value: protects=``timeframe_bucket_origin_milliseconds`` from raising
    ``ValueError`` on over-long digit strings and from treating a
    zero-padded weekly timeframe as non-weekly; fails_when=an invalid or
    >9-significant-digit notation returns the weekly origin, or a
    zero-padded ``"1w"`` does not; why_new=no existing test calls the
    helper directly with invalid, over-long, or zero-padded notations
    (only valid ``1w``/``1h`` inputs were exercised indirectly);
    seam=none (pure conversion).
    """
    weekly_origin = 345_600_000  # 1970-01-05T00:00:00Z, a Monday

    assert timeframe_bucket_origin_milliseconds("1w") == weekly_origin
    assert timeframe_bucket_origin_milliseconds("2w") == weekly_origin
    assert timeframe_bucket_origin_milliseconds(" 1W ") == weekly_origin
    # Zero padding does not count toward the significant-digit bound.
    assert timeframe_bucket_origin_milliseconds("0000000001w") == weekly_origin
    assert timeframe_bucket_origin_milliseconds("0000000010m") == 0
    assert timeframe_bucket_origin_milliseconds("15min") == 0

    for invalid in ("invalid", "1MS", "1s", "1", "", None):
        assert timeframe_bucket_origin_milliseconds(invalid) == 0  # type: ignore[arg-type]
    assert timeframe_bucket_origin_milliseconds("9" * 5000 + "w") == 0
    assert timeframe_bucket_origin_milliseconds("9" * 5000 + "m") == 0


def test_timeframe_to_milliseconds_scales_seconds() -> None:
    assert timeframe_to_milliseconds("1m") == 60_000
    assert timeframe_to_milliseconds("1d") == 86_400_000
    assert timeframe_to_milliseconds("1w") == 604_800_000


def test_calculate_min_candle_date_applies_lookback_buffer() -> None:
    now = datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)

    result = calculate_min_candle_date(
        timerange="1h",
        length=2,
        lookback_buffer_multiplier=2,
        now=now,
    )

    assert result == int(
        datetime(2023, 12, 31, 20, 0, tzinfo=timezone.utc).timestamp() * 1000
    )


def test_resolve_required_history_window_aligns_to_closed_candle_boundaries() -> None:
    now = datetime(2024, 1, 1, 12, 5, tzinfo=timezone.utc)

    required_since, required_until, timeframe_ms = resolve_required_history_window(
        history_data=30,
        timeframe="1h",
        since_ms=int(
            datetime(2024, 1, 1, 8, 30, tzinfo=timezone.utc).timestamp() * 1000
        ),
        now=now,
    )

    assert timeframe_ms == 3_600_000
    assert required_since == int(
        datetime(2024, 1, 1, 9, 0, tzinfo=timezone.utc).timestamp() * 1000
    )
    assert required_until == int(
        datetime(2024, 1, 1, 11, 0, tzinfo=timezone.utc).timestamp() * 1000
    )


def test_resolve_required_history_window_anchors_weekly_to_monday() -> None:
    now = datetime(2026, 5, 9, 5, 45, tzinfo=timezone.utc)

    required_since, required_until, timeframe_ms = resolve_required_history_window(
        history_data=2800,
        timeframe="1w",
        now=now,
    )

    assert timeframe_ms == 604_800_000
    assert required_since == int(
        datetime(2018, 9, 10, 0, 0, tzinfo=timezone.utc).timestamp() * 1000
    )
    assert required_until == int(
        datetime(2026, 4, 27, 0, 0, tzinfo=timezone.utc).timestamp() * 1000
    )
