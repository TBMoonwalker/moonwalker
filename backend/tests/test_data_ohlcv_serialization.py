import json
import warnings
from datetime import UTC, datetime

import pandas as pd
import pytest
import service.marketdata.data as data_module
from dateutil import tz
from pandas.errors import Pandas4Warning
from service.marketdata.data import (
    Data,
    build_archived_ohlcv_payload,
    build_live_candle_payload,
    build_pair_ohlcv_payload,
    build_resampled_ohlcv_payload,
    resample_ohlcv_data,
    rows_to_dataframe,
    serialize_ohlcv_dataframe,
    timestamp_to_unix_seconds,
)


@pytest.mark.parametrize(
    "timestamp_dtype",
    ["datetime64[ns, UTC]", "datetime64[ms, UTC]", "datetime64[s, UTC]"],
)
def test_serialize_ohlcv_dataframe_uses_epoch_seconds_for_all_resolutions(
    timestamp_dtype: str,
) -> None:
    base_timestamps = pd.to_datetime(
        [1_700_000_000_000, 1_700_000_060_000], unit="ms", utc=True
    ).astype(timestamp_dtype)

    frame = pd.DataFrame(
        {
            "timestamp": base_timestamps,
            "open": [1.0, 2.0],
            "high": [1.2, 2.2],
            "low": [0.8, 1.8],
            "close": [1.1, 2.1],
            "volume": [10.0, 20.0],
        }
    )

    payload = serialize_ohlcv_dataframe(frame, offset=0)
    records = json.loads(payload)

    assert [record["time"] for record in records] == [
        pytest.approx(1_700_000_000.0),
        pytest.approx(1_700_000_060.0),
    ]


def test_serialize_ohlcv_dataframe_applies_offset_in_minutes() -> None:
    frame = pd.DataFrame(
        {
            "timestamp": pd.to_datetime([1_700_000_000_000], unit="ms", utc=True),
            "open": [1.0],
            "high": [1.2],
            "low": [0.8],
            "close": [1.1],
            "volume": [10.0],
        }
    )

    payload = serialize_ohlcv_dataframe(frame, offset=60)
    records = json.loads(payload)

    assert records[0]["time"] == pytest.approx(1_700_003_600.0)


def test_get_live_candle_for_symbol_uses_watcher_snapshot_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = Data()
    captured: list[str] = []

    def fake_get_live_candle_snapshot(symbol: str):
        captured.append(symbol)
        return [1_700_000_120_000, 1.0, 1.2, 0.8, 1.1, 10.0]

    monkeypatch.setattr(
        data_module, "get_live_candle_snapshot", fake_get_live_candle_snapshot
    )

    live = data._Data__get_live_candle_for_symbol("BTC/USDT", 1_700_000_000_000)

    assert captured == ["BTC/USDT"]
    assert live == {
        "timestamp": 1_700_000_120_000.0,
        "symbol": "BTC/USDT",
        "open": 1.0,
        "high": 1.2,
        "low": 0.8,
        "close": 1.1,
        "volume": 10.0,
    }


@pytest.mark.parametrize(
    ("live_candle", "start_timestamp", "end_timestamp"),
    [
        # Equal timestamps are excluded: the rule is strictly after start.
        ([1_700_000_000_000, 1.0, 1.2, 0.8, 1.1, 10.0], 1_700_000_000_000, None),
        # Short rows are excluded even when their timestamp is in range.
        ([1_700_000_120_000, 1.0, 1.2], 1_700_000_000_000, None),
        # Bounded requests never include the live candle.
        (
            [1_700_000_120_000, 1.0, 1.2, 0.8, 1.1, 10.0],
            1_700_000_000_000,
            1_700_000_060_000,
        ),
    ],
)
def test_get_live_candle_for_symbol_excludes_out_of_rule_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    live_candle: list[float],
    start_timestamp: float,
    end_timestamp: float | None,
) -> None:
    monkeypatch.setattr(
        data_module, "get_live_candle_snapshot", lambda _symbol: live_candle
    )

    assert (
        Data()._Data__get_live_candle_for_symbol(
            "BTC/USDT", start_timestamp, end_timestamp=end_timestamp
        )
        is None
    )


def test_build_live_candle_payload_filters_outdated_snapshot() -> None:
    payload = build_live_candle_payload(
        [1_700_000_000_000, 1.0, 1.2, 0.8, 1.1, 10.0],
        "BTC/USDT",
        1_700_000_000_000,
    )

    assert payload is None


def test_resample_ohlcv_data_returns_expected_closed_candle_frame() -> None:
    frame = pd.DataFrame(
        {
            "timestamp": [
                1_699_999_980_000,
                1_700_000_040_000,
                1_700_000_100_000,
            ],
            "open": [1.0, 2.0, 3.0],
            "high": [1.2, 2.2, 3.2],
            "low": [0.8, 1.8, 2.8],
            "close": [1.1, 2.1, 3.1],
            "volume": [10.0, 20.0, 30.0],
        }
    )

    resampled = resample_ohlcv_data(frame, "2m")

    assert resampled is not None
    assert len(resampled.index) == 2
    assert list(resampled["open"]) == [1.0, 2.0]
    assert list(resampled["close"]) == [1.1, 3.1]
    assert list(resampled["volume"]) == [10.0, 50.0]


def test_resample_ohlcv_data_uses_fixed_duration_weekly_buckets() -> None:
    frame = pd.DataFrame(
        {
            "timestamp": [
                1_704_326_400_000,
                1_704_412_800_000,
                1_704_499_200_000,
                1_704_585_600_000,
                1_704_672_000_000,
                1_704_758_400_000,
                1_704_844_800_000,
                1_704_931_200_000,
            ],
            "open": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0],
            "high": [1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5, 8.5],
            "low": [0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5],
            "close": [1.1, 2.1, 3.1, 4.1, 5.1, 6.1, 7.1, 8.1],
            "volume": [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0],
        }
    )

    resampled = resample_ohlcv_data(frame, "1W")

    assert resampled is not None
    assert list(resampled["timestamp"]) == list(
        pd.to_datetime(
            ["2024-01-01T00:00:00Z", "2024-01-08T00:00:00Z"],
            utc=True,
        )
    )
    assert list(resampled["open"]) == [1.0, 5.0]
    assert list(resampled["close"]) == [4.1, 8.1]
    assert list(resampled["volume"]) == [100.0, 260.0]


@pytest.mark.asyncio
async def test_get_ohlcv_for_pair_merges_stored_rows_with_live_candle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = Data()

    async def fake_get_dataframe_for_symbol_since(
        _symbol: str,
        _start_timestamp: float,
        *,
        end_timestamp: float | None = None,
        fields: tuple[str, ...] | None = None,
    ) -> pd.DataFrame:
        assert end_timestamp is None
        assert fields == ("timestamp", "open", "high", "low", "close", "volume")
        return pd.DataFrame(
            {
                "timestamp": [1_700_000_000_000, 1_700_000_060_000],
                "open": [1.0, 2.0],
                "high": [1.2, 2.2],
                "low": [0.8, 1.8],
                "close": [1.1, 2.1],
                "volume": [10.0, 20.0],
            }
        )

    monkeypatch.setattr(
        data,
        "_Data__get_dataframe_for_symbol_since",
        fake_get_dataframe_for_symbol_since,
    )
    monkeypatch.setattr(
        data_module,
        "get_live_candle_snapshot",
        lambda _symbol: [1_700_000_120_000, 3.0, 3.2, 2.8, 3.1, 30.0],
    )

    payload = await data.get_ohlcv_for_pair("BTC/USDT", "1m", 1_700_000_000_000, 0)
    records = json.loads(payload)

    assert [record["time"] for record in records] == [
        pytest.approx(1_700_000_000.0),
        pytest.approx(1_700_000_060.0),
        pytest.approx(1_700_000_120.0),
    ]
    assert records[-1]["open"] == pytest.approx(3.0)
    assert records[-1]["close"] == pytest.approx(3.1)


@pytest.mark.asyncio
async def test_get_ohlcv_for_pair_skips_live_candle_for_bounded_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = Data()

    async def fake_get_dataframe_for_symbol_since(
        _symbol: str,
        _start_timestamp: float,
        *,
        end_timestamp: float | None = None,
        fields: tuple[str, ...] | None = None,
    ) -> pd.DataFrame:
        assert end_timestamp == 1_700_000_060_000
        assert fields == ("timestamp", "open", "high", "low", "close", "volume")
        return pd.DataFrame(
            {
                "timestamp": [1_700_000_000_000, 1_700_000_060_000],
                "open": [1.0, 2.0],
                "high": [1.2, 2.2],
                "low": [0.8, 1.8],
                "close": [1.1, 2.1],
                "volume": [10.0, 20.0],
            }
        )

    monkeypatch.setattr(
        data,
        "_Data__get_dataframe_for_symbol_since",
        fake_get_dataframe_for_symbol_since,
    )
    monkeypatch.setattr(
        data_module,
        "get_live_candle_snapshot",
        lambda _symbol: [1_700_000_120_000, 3.0, 3.2, 2.8, 3.1, 30.0],
    )

    payload = await data.get_ohlcv_for_pair(
        "BTC/USDT",
        "1m",
        1_700_000_000_000,
        0,
        timestamp_end=1_700_000_060_000,
    )
    records = json.loads(payload)

    assert [record["time"] for record in records] == [
        pytest.approx(1_700_000_000.0),
        pytest.approx(1_700_000_060.0),
    ]


@pytest.mark.parametrize(
    ("local_times", "utc_times"),
    [
        (
            [(2026, 10, 25, 2, 30, 0), (2026, 10, 25, 2, 30, 1)],
            [(2026, 10, 25, 0, 30), (2026, 10, 25, 1, 30)],
        ),
        (
            [(2040, 7, 1, 12, 0, 0)],
            [(2040, 7, 1, 10, 0)],
        ),
    ],
    ids=["repeated-autumn-hour", "summer-after-2038"],
)
def test_candle_serialization_preserves_timezone_instants(
    local_times: list[tuple[int, int, int, int, int, int]],
    utc_times: list[tuple[int, int, int, int, int]],
) -> None:
    """Keep distinct exchange instants through dateutil's timezone conversion."""
    timezone = tz.gettz("Europe/Vienna")
    assert timezone is not None
    timestamps = [
        datetime(*parts[:5], fold=parts[5], tzinfo=timezone) for parts in local_times
    ]
    frame = pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": 1.0,
            "high": 1.2,
            "low": 0.8,
            "close": 1.1,
            "volume": 10.0,
        }
    )
    records = json.loads(serialize_ohlcv_dataframe(frame, offset=0))
    assert [row["time"] for row in records] == [
        datetime(*parts, tzinfo=UTC).timestamp() for parts in utc_times
    ]


def test_serialize_ohlcv_dataframe_falls_back_when_reanchor_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ``AttributeError`` from re-anchoring falls back to native UTC conversion.

    Value: protects=``serialize_ohlcv_dataframe`` from leaking the
    pandas >= 3.1 ``get_dst_info`` ``AttributeError`` raised while
    materialising a dateutil/pytz tzfile column; fails_when=the
    exception escapes or the fallback produces a different instant than
    native UTC conversion; why_new=no existing test drives the
    ``except AttributeError`` branch (the real trigger is
    pandas-version-dependent, so the branch is driven deterministically
    through the re-anchor seam); seam=monkeypatched
    ``_reanchor_stale_tz``; no_claim=real pandas >= 3.1 tzfile
    materialisation behaviour, only the fallback control flow.
    """

    def boom(_value: object) -> object:
        raise AttributeError("simulated pandas >= 3.1 get_dst_info failure")

    monkeypatch.setattr(data_module, "_reanchor_stale_tz", boom)

    timezone = tz.gettz("Europe/Vienna")
    assert timezone is not None
    frame = pd.DataFrame(
        {
            "timestamp": [datetime(2040, 7, 1, 12, 0, 0, tzinfo=timezone)],
            "open": [1.0],
            "high": [1.2],
            "low": [0.8],
            "close": [1.1],
            "volume": [10.0],
        }
    )

    records = json.loads(serialize_ohlcv_dataframe(frame, offset=0))

    assert [row["time"] for row in records] == [
        datetime(2040, 7, 1, 10, 0, 0, tzinfo=UTC).timestamp()
    ]


def test_ohlcv_helpers_emit_no_pandas4_deprecations() -> None:
    """The OHLCV helpers must not call pandas APIs removed in pandas 4.x."""
    rows = [
        {
            "timestamp": 1_700_000_000_000,
            "open": 1.0,
            "high": 1.2,
            "low": 0.8,
            "close": 1.1,
            "volume": 10.0,
        },
        {
            "timestamp": 1_700_000_060_000,
            "open": 2.0,
            "high": 2.2,
            "low": 1.8,
            "close": 2.1,
            "volume": 20.0,
        },
    ]

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        frame = rows_to_dataframe(rows)
        resampled = resample_ohlcv_data(frame, "2m")
        serialize_ohlcv_dataframe(resampled, offset=0)

    deprecated = [
        warning for warning in caught if issubclass(warning.category, Pandas4Warning)
    ]
    assert deprecated == []


def test_serialize_ohlcv_dataframe_removes_duplicate_timestamps_first_wins() -> None:
    """Rows sharing a timestamp must collapse to the first occurrence."""
    timestamp = pd.to_datetime(1_700_000_000_000, unit="ms", utc=True)
    frame = pd.DataFrame(
        {
            "timestamp": [timestamp, timestamp],
            "open": [1.0, 9.0],
            "high": [1.2, 9.2],
            "low": [0.8, 9.4],
            "close": [1.1, 9.1],
            "volume": [10.0, 90.0],
        }
    )

    records = json.loads(serialize_ohlcv_dataframe(frame, offset=0))

    assert len(records) == 1
    assert records[0]["time"] == pytest.approx(1_700_000_000.0)
    assert records[0]["open"] == pytest.approx(1.0)
    assert records[0]["high"] == pytest.approx(1.2)
    assert records[0]["close"] == pytest.approx(1.1)


def test_resample_ohlcv_data_drops_partial_candles_before_aggregation() -> None:
    """Rows missing any field must not contaminate their resampled bucket."""
    rows = [
        {
            "timestamp": 1_699_999_990_000,
            "open": 1.0,
            "high": 6.0,
            "low": 0.8,
            "close": 6.0,
            "volume": 20.0,
        },
        {
            "timestamp": 1_700_000_020_000,
            "open": None,
            "high": 9.0,
            "low": 0.9,
            "close": 9.0,
            "volume": 50.0,
        },
    ]

    frame = rows_to_dataframe(rows)
    resampled = resample_ohlcv_data(frame, "1m")

    assert resampled is not None
    assert len(resampled.index) == 1
    assert resampled["open"].iloc[0] == pytest.approx(1.0)
    assert resampled["high"].iloc[0] == pytest.approx(6.0)
    assert resampled["close"].iloc[0] == pytest.approx(6.0)
    assert resampled["volume"].iloc[0] == pytest.approx(20.0)


def test_ohlcv_payload_builders_return_empty_for_empty_sources() -> None:
    """Merged payload builders return ``{}`` for empty, missing, or all-null sources.

    Value: protects=``build_resampled_ohlcv_payload``,
    ``build_pair_ohlcv_payload`` and ``build_archived_ohlcv_payload``
    from emitting malformed chart JSON for empty sources or for sources
    whose rows are all dropped during resampling; fails_when=any empty
    or all-null source returns a non-empty payload instead of ``{}``;
    why_new=no existing test calls these builders directly with empty or
    all-null sources; seam=none (pure DataFrame helpers).
    """
    assert build_resampled_ohlcv_payload(pd.DataFrame(), "1m", 0) == {}
    assert build_pair_ohlcv_payload(None, "1m", 0) == {}
    assert build_pair_ohlcv_payload(pd.DataFrame(), "1m", 0) == {}
    assert build_archived_ohlcv_payload(None, "1m", 0) == {}
    assert build_archived_ohlcv_payload(pd.DataFrame(), "1m", 0) == {}

    all_null = pd.DataFrame(
        {
            "timestamp": [1_700_000_000_000],
            "open": [None],
            "high": [1.2],
            "low": [0.8],
            "close": [1.1],
            "volume": [10.0],
        }
    )
    assert build_resampled_ohlcv_payload(all_null, "1m", 0) == {}


def test_timestamp_to_unix_seconds_handles_missing_and_invalid_values() -> None:
    """Merged ``timestamp_to_unix_seconds`` maps missing/invalid values to ``None``.

    Value: protects=``timestamp_to_unix_seconds`` from raising or
    fabricating a time for ``None``/``NaT``/non-timestamp inputs while
    still converting valid instants; fails_when=any missing or invalid
    input raises or returns a number, or a valid instant converts
    incorrectly; why_new=no existing test calls the helper directly;
    seam=none (pure conversion).
    """
    assert timestamp_to_unix_seconds(None) is None
    assert timestamp_to_unix_seconds(pd.NaT) is None
    assert timestamp_to_unix_seconds(float("nan")) is None
    assert timestamp_to_unix_seconds("not-a-timestamp") is None
    assert timestamp_to_unix_seconds(
        pd.Timestamp(1_700_000_000_000, unit="ms", tz="UTC")
    ) == pytest.approx(1_700_000_000.0)


def test_resample_ohlcv_data_hourly_daily_empty_and_clamped_intervals() -> None:
    """Merged ``resample_ohlcv_data`` aggregates hourly/daily buckets and guards empty input.

    Value: protects=``resample_ohlcv_data`` from mis-bucketing hourly and
    daily ranges, returning a frame instead of ``None`` for empty input,
    treating a zero interval as a zero-width bucket, or breaking
    non m/h/d/w rules, excessive intervals and over-cap spans; fails_when=hourly
    or daily aggregation sums incorrectly, empty input does not return
    ``None``, ``"0m"`` does not behave as a one-minute bucket, a rule such
    as ``"1MS"`` is passed to pandas instead of being rejected, or an
    over-cap span is resampled; why_new=no existing test
    exercises the hourly or daily branches, the empty-input return, the
    zero-interval clamp, or invalid-rule and over-cap rejection; seam=none (pure
    DataFrame helper).
    """
    base = 1_699_920_000_000  # 2023-11-14T00:00:00Z, a UTC day boundary

    def frame(timestamps: list[int], volumes: list[float]) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "timestamp": timestamps,
                "open": [1.0] * len(timestamps),
                "high": [1.2] * len(timestamps),
                "low": [0.8] * len(timestamps),
                "close": [1.1] * len(timestamps),
                "volume": volumes,
            }
        )

    hourly = resample_ohlcv_data(
        frame([base, base + 1_800_000, base + 3_600_000], [10.0, 20.0, 40.0]), "1h"
    )
    assert hourly is not None
    assert len(hourly.index) == 2
    assert list(hourly["volume"]) == [30.0, 40.0]

    daily = resample_ohlcv_data(frame([base, base + 43_200_000], [10.0, 20.0]), "1d")
    assert daily is not None
    assert len(daily.index) == 1
    assert list(daily["volume"]) == [30.0]

    assert resample_ohlcv_data(pd.DataFrame(), "1m") is None

    clamped = resample_ohlcv_data(frame([base, base + 60_000], [10.0, 20.0]), "0m")
    assert clamped is not None
    assert len(clamped.index) == 2
    assert list(clamped["volume"]) == [10.0, 20.0]

    # Rules outside the m/h/d/w pattern are rejected instead of being
    # passed verbatim to pandas: lowercasing "1MS" yields "1ms", and a
    # sub-minute rule over a long span makes pandas materialise one bin
    # per unit. An excessive interval or estimated bin count is likewise
    # rejected before pandas sees the frame.
    for invalid in ("1MS", "1s", "1us", "1", "garbage", ""):
        assert (
            resample_ohlcv_data(frame([base, base + 1_000], [10.0, 20.0]), invalid)
            is None
        )
    assert (
        resample_ohlcv_data(frame([base, base + 1_000], [10.0, 20.0]), "999999999d")
        is None
    )
    assert (
        resample_ohlcv_data(frame([base, base + 1_000], [10.0, 20.0]), "9" * 5000 + "m")
        is None
    )
    over_cap = frame([base, base + (5_000_001 * 60_000)], [10.0, 20.0])
    assert resample_ohlcv_data(over_cap, "1m") is None
    # Zero padding does not count toward the significant-digit bound.
    zero_padded = resample_ohlcv_data(
        frame([base, base + 300_000], [10.0, 20.0]), "0000000010m"
    )
    assert zero_padded is not None
    assert list(zero_padded["volume"]) == [30.0]


def test_fresh_iana_zone_and_reanchor_stale_tz_fall_back_safely() -> None:
    """Unresolvable tzinfo and failing ``replace`` fall back to the original value.

    Value: protects=``_fresh_iana_zone`` and ``_reanchor_stale_tz`` from
    raising or dropping the original value when a tzinfo has no usable
    ``key``/``_filename``, names an unknown zone, or rejects re-anchoring;
    fails_when=an unknown or missing zone name raises, a ``_filename``
    without a ``zoneinfo/`` segment is guessed at, or a ``replace``
    ``TypeError``/``ValueError`` escapes; why_new=existing tests only
    exercise the dateutil ``tzfile`` success path through serialization;
    seam=none (duck-typed fake tzinfo values, no exchange);
    no_claim=fake tzinfo objects stand in for dateutil/pytz tzinfo
    objects; only the ``getattr``-based resolution and fallback behavior
    is claimed, not real tzinfo internals.
    """
    import types

    fresh = data_module._fresh_iana_zone
    assert fresh(types.SimpleNamespace(key="Europe/Vienna")).key == "Europe/Vienna"
    assert (
        fresh(
            types.SimpleNamespace(key="", _filename="/usr/share/zoneinfo/Europe/Vienna")
        ).key
        == "Europe/Vienna"
    )
    assert fresh(types.SimpleNamespace(key="Not/AZone")) is None
    assert fresh(types.SimpleNamespace()) is None
    assert fresh(types.SimpleNamespace(key=None, _filename=None)) is None
    assert fresh(types.SimpleNamespace(_filename="/tmp/Europe/Vienna")) is None
    assert (
        fresh(types.SimpleNamespace(_filename="/usr/share/zoneinfo/Not/AZone")) is None
    )

    reanchor = data_module._reanchor_stale_tz
    naive = datetime(2024, 1, 1, 12, 0, 0)
    assert reanchor(naive) is naive

    aware = datetime(2026, 10, 25, 2, 30, 0, fold=1, tzinfo=tz.gettz("Europe/Vienna"))
    reanchored = reanchor(aware)
    assert reanchored.tzinfo.key == "Europe/Vienna"
    assert reanchored.replace(tzinfo=None) == aware.replace(tzinfo=None)
    assert reanchored.fold == 1

    class Unresolvable:
        tzinfo = types.SimpleNamespace(key="Not/AZone")

        def replace(self, **kwargs):  # pragma: no cover - must not be called
            raise AssertionError("replace must not be called for unknown zones")

    unresolvable = Unresolvable()
    assert reanchor(unresolvable) is unresolvable

    class ExplodingReplace:
        tzinfo = types.SimpleNamespace(key="Europe/Vienna")

        def __init__(self, error: type[Exception]) -> None:
            self._error = error

        def replace(self, **kwargs):
            raise self._error("simulated replace failure")

    for error in (TypeError, ValueError):
        exploding = ExplodingReplace(error)
        assert reanchor(exploding) is exploding


def test_column_should_reanchor_covers_numeric_and_object_dtypes() -> None:
    """Numeric columns skip the scan; object columns are scanned for aware values.

    Value: protects=``_column_should_reanchor`` from re-anchoring numeric
    columns (which would disturb pandas unit inference) and from missing
    a single tz-aware value hidden in an otherwise naive object column;
    fails_when=a numeric, bool, naive, empty or string-only column
    returns True, or an object column containing an aware datetime
    returns False; why_new=no existing test calls the helper directly
    with numeric or object-dtype columns; seam=none (pure pandas
    inspection).
    """
    should = data_module._column_should_reanchor
    assert should(pd.Series([1, 2, 3])) is False
    assert should(pd.Series([1.0, 2.0])) is False
    assert should(pd.Series([1], dtype="uint64")) is False
    assert should(pd.Series([True, False])) is False
    assert should(pd.to_datetime(["2024-01-01", "2024-01-02"])) is False
    assert should(pd.to_datetime(["2024-01-01"], utc=True)) is True
    assert should(pd.Series([], dtype=object)) is False
    assert should(pd.Series(["2024-01-01"], dtype=object)) is False
    assert (
        should(pd.Series([datetime(2024, 1, 1), datetime(2024, 1, 2)], dtype=object))
        is False
    )
    assert (
        should(
            pd.Series(
                [
                    datetime(2024, 1, 1),
                    datetime(2040, 7, 1, 12, 0, 0, tzinfo=tz.gettz("Europe/Vienna")),
                ],
                dtype=object,
            )
        )
        is True
    )


@pytest.mark.parametrize(
    "snapshot",
    [
        ["bad", 1.0, 1.2, 0.8, 1.1, 10.0],
        [None, 1.0, 1.2, 0.8, 1.1, 10.0],
        [1_700_000_120_000, "bad", 1.2, 0.8, 1.1, 10.0],
        [1_700_000_120_000, None, 1.2, 0.8, 1.1, 10.0],
        [1_700_000_120_000, 1.0, 1.2, 0.8, 1.1, object()],
        ("bad", 1.0, 1.2, 0.8, 1.1, 10.0),
    ],
)
def test_build_live_candle_payload_rejects_non_numeric_snapshots(
    snapshot: list | tuple,
) -> None:
    """Non-numeric snapshot fields map to ``None`` instead of raising.

    Value: protects=``build_live_candle_payload`` from propagating
    ``TypeError``/``ValueError`` raised by ``float()`` on malformed
    watcher snapshots; fails_when=any non-numeric timestamp, price or
    volume returns a payload or raises instead of ``None``; why_new=
    existing tests only cover outdated and short snapshots; seam=none
    (pure conversion).
    """
    assert build_live_candle_payload(snapshot, "BTC/USDT", 1_700_000_000_000) is None
    assert build_live_candle_payload(
        [1_700_000_120_000, 1.0, 1.2, 0.8, 1.1, 10.0], "BTC/USDT", 1_700_000_000_000
    ) == {
        "timestamp": 1_700_000_120_000.0,
        "symbol": "BTC/USDT",
        "open": 1.0,
        "high": 1.2,
        "low": 0.8,
        "close": 1.1,
        "volume": 10.0,
    }
