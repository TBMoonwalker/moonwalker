"""Behavior tests for pure helpers relocated to ``service.trading``.

The timestamp helpers and ``resolve_mission_pause_fields`` moved verbatim
from ``order_payloads``/``trading_controls`` into the trading leaf; the
package guard pins where they resolve, but nothing pinned what they do.
"""

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from service.orders.admission.trading_controls import (
    resolve_mission_pause_fields as resolve_mission_pause_fields_controls,
)
from service.orders.contracts import order_payloads
from service.trading import (
    format_trade_datetime,
    normalize_trade_datetime,
    resolve_mission_pause_fields,
    trade_datetime_from_ms,
)


# Value: protects=trade timestamps normalize to UTC at the trading leaf:
# naive inputs are treated as UTC, aware non-UTC inputs are converted, the
# formatted text carries an explicit UTC offset, and millisecond timestamps
# decode to UTC; fails_when=normalize/format drops tzinfo handling or
# converts to the wrong zone, or trade_datetime_from_ms mis-scales or drops
# sub-second precision; why_new=existing payload tests stage only UTC-aware
# datetimes and assert only UTC output, so the naive and non-UTC branches
# are unpinned; seam=none; no_claim=exchange timestamp formats (unit only,
# fixed inputs).
@pytest.mark.parametrize(
    ("value", "expected_dt", "expected_text"),
    [
        (
            datetime(2026, 3, 14, 12, 0, 0),
            datetime(2026, 3, 14, 12, 0, 0, tzinfo=timezone.utc),
            "2026-03-14 12:00:00+00:00",
        ),
        (
            datetime(2026, 3, 14, 12, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 3, 14, 12, 0, 0, tzinfo=timezone.utc),
            "2026-03-14 12:00:00+00:00",
        ),
        (
            datetime(2026, 3, 14, 14, 0, 0, tzinfo=timezone(timedelta(hours=2))),
            datetime(2026, 3, 14, 12, 0, 0, tzinfo=timezone.utc),
            "2026-03-14 12:00:00+00:00",
        ),
        (
            datetime(2026, 3, 14, 7, 0, 0, tzinfo=timezone(timedelta(hours=-5))),
            datetime(2026, 3, 14, 12, 0, 0, tzinfo=timezone.utc),
            "2026-03-14 12:00:00+00:00",
        ),
    ],
)
def test_timestamp_helpers_normalize_to_utc(
    value: datetime, expected_dt: datetime, expected_text: str
) -> None:
    assert normalize_trade_datetime(value) == expected_dt
    assert format_trade_datetime(value) == expected_text
    assert trade_datetime_from_ms(expected_dt.timestamp() * 1000) == expected_dt
    assert trade_datetime_from_ms(0.0) == datetime(1970, 1, 1, tzinfo=timezone.utc)
    assert trade_datetime_from_ms(1_500.0) == datetime(
        1970, 1, 1, 0, 0, 1, 500000, tzinfo=timezone.utc
    )
    assert trade_datetime_from_ms(1_773_580_000_000.0) == datetime(
        2026, 3, 15, 13, 6, 40, tzinfo=timezone.utc
    )


# Value: protects=mission pause fields normalize persistence truth for the
# ledger: missing/None open trades yield unpaused defaults with no source,
# present trades coerce the flag, strip pause timestamps, and blank values to
# None; fails_when=resolve_mission_pause_fields in service.trading drifts
# from the trading_controls copy trades.py now imports, or stops stripping
# or source-tagging; why_new=no test calls the trading copy directly; the
# trading_controls copy and UI-level pause flows do not cover its branches;
# seam=none; no_claim=pause/resume persistence (pure normalization only).
@pytest.mark.parametrize(
    ("open_trade", "expected"),
    [
        (
            None,
            {
                "automation_paused": False,
                "automation_paused_at": None,
                "automation_pause_source": None,
            },
        ),
        (
            {},
            {
                "automation_paused": False,
                "automation_paused_at": None,
                "automation_pause_source": None,
            },
        ),
        (
            {
                "automation_paused": True,
                "automation_paused_at": " 2026-03-14T12:00:00 ",
            },
            {
                "automation_paused": True,
                "automation_paused_at": "2026-03-14T12:00:00",
                "automation_pause_source": "open_trade",
            },
        ),
        (
            {"automation_paused": 1, "automation_paused_at": "   "},
            {
                "automation_paused": True,
                "automation_paused_at": None,
                "automation_pause_source": "open_trade",
            },
        ),
        (
            {"automation_paused_at": "2026-03-14T12:00:00"},
            {
                "automation_paused": False,
                "automation_paused_at": "2026-03-14T12:00:00",
                "automation_pause_source": "open_trade",
            },
        ),
    ],
)
def test_resolve_mission_pause_fields_normalizes_open_trade_truth(
    open_trade: dict[str, Any] | None, expected: dict[str, Any]
) -> None:
    assert resolve_mission_pause_fields(open_trade=open_trade) == expected


# Value: protects=the two resolve_mission_pause_fields definitions (trading
# leaf and the trading_controls copy still consumed at admission) agree on
# every input until the copy is removed; fails_when=one copy drifts from the
# other, so ledger and admission decisions disagree without violating the
# import guards; why_new=the normalization test exercises only the trading
# copy, so a one-sided edit passes it; seam=none; no_claim=single ownership
# (the copy remains; this pins agreement, not removal).
@pytest.mark.parametrize(
    "open_trade",
    [
        None,
        {},
        {"automation_paused": True, "automation_paused_at": " 2026-03-14T12:00:00 "},
        {"automation_paused": 1, "automation_paused_at": "   "},
        {"automation_paused_at": "2026-03-14T12:00:00"},
    ],
)
def test_resolve_mission_pause_fields_copies_agree(
    open_trade: dict[str, Any] | None,
) -> None:
    assert resolve_mission_pause_fields(open_trade=open_trade) == (
        resolve_mission_pause_fields_controls(open_trade=open_trade)
    )


# Value: protects=order_payloads re-exports the trading-leaf timestamp
# helpers by identity, so payload builders and the trading surface cannot
# silently diverge after the move; fails_when=order_payloads regrows local
# definitions of normalize/format/from_ms instead of importing them;
# why_new=the package guard pins trading owners only, and payload tests pin
# UTC output only, so a divergent local copy would pass both;
# seam=none; no_claim=helper behavior (pinned by the tests above).
def test_order_payloads_reexports_trading_timestamp_helpers_by_identity() -> None:
    assert order_payloads.normalize_trade_datetime is normalize_trade_datetime
    assert order_payloads.format_trade_datetime is format_trade_datetime
    assert order_payloads.trade_datetime_from_ms is trade_datetime_from_ms
