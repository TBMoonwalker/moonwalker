from datetime import datetime, timezone

from service.orders.contracts.flow import (
    build_buy_monitor_payload,
    build_buy_trade_payload,
    build_closed_trade_payloads,
    build_final_sell_executions,
    build_manual_buy_open_trade_payload,
    build_manual_buy_trade_payload,
    calculate_trade_duration,
)


def test_final_sell_executions_inherit_missing_strategy_identity() -> None:
    """Final executions retain the immutable strategy used by the deal."""
    result = build_final_sell_executions(
        {
            "symbol": "BTC/USDC",
            "strategy_name": "EMA Swing",
            "strategy_slug": "ema_swing",
            "strategy_version": 4,
            "timeframe": "15m",
            "executions": [
                {
                    "symbol": "BTC/USDC",
                    "side": "sell",
                    "role": "final_sell",
                    "strategy_name": None,
                    "strategy_slug": None,
                    "strategy_version": None,
                    "timeframe": None,
                },
                {
                    "symbol": "BTC/USDC",
                    "side": "sell",
                    "role": "partial_sell",
                    "strategy_name": "Historical",
                    "strategy_slug": "historical",
                    "strategy_version": 0,
                    "timeframe": "4h",
                },
            ],
        },
        closed_at=datetime(2026, 8, 2, tzinfo=timezone.utc),
    )

    assert result[0]["strategy_name"] == "EMA Swing"
    assert result[0]["strategy_slug"] == "ema_swing"
    assert result[0]["strategy_version"] == 4
    assert result[0]["timeframe"] == "15m"
    assert result[1]["strategy_name"] == "Historical"
    assert result[1]["strategy_slug"] == "historical"
    assert result[1]["strategy_version"] == 0
    assert result[1]["timeframe"] == "4h"


def test_synthesized_final_sell_execution_keeps_strategy_identity() -> None:
    result = build_final_sell_executions(
        {
            "symbol": "BTC/USDC",
            "side": "sell",
            "total_amount": 0.5,
            "price": 110.0,
            "strategy_name": "EMA Swing",
            "strategy_slug": "ema_swing",
            "strategy_version": 4,
        },
        closed_at=datetime(2026, 8, 2, tzinfo=timezone.utc),
    )

    assert result == [
        {
            "symbol": "BTC/USDC",
            "side": "sell",
            "role": "final_sell",
            "timestamp": "1785628800000",
            "price": 110.0,
            "amount": 0.5,
            "ordersize": 55.0,
            "fee": 0.0,
            "order_id": None,
            "order_type": None,
            "strategy_name": "EMA Swing",
            "strategy_slug": "ema_swing",
            "strategy_version": 4,
        }
    ]


def test_calculate_trade_duration_returns_json_payload() -> None:
    duration = calculate_trade_duration(0, 90_000)

    assert duration == '{"days": 0, "hours": 0, "minutes": 1, "seconds": 30}'


def test_calculate_trade_duration_decomposes_days_hours_minutes_seconds() -> None:
    """Value: protects=calculate_trade_duration's divmod decomposition
    across all four units; fails_when=days and hours are swapped or
    seconds are not split into minutes; why_new=the only prior case
    (90_000 ms) has days=0 and hours=0, so a swapped decomposition
    passed; seam=none; no_claim=negative durations (timedelta.days
    normalization is pre-existing and unpinned)."""
    assert (
        calculate_trade_duration(0, ((1 * 24 + 2) * 60 + 3) * 60_000 + 4_000)
        == '{"days": 1, "hours": 2, "minutes": 3, "seconds": 4}'
    )
    assert calculate_trade_duration(0, 3_661_000) == (
        '{"days": 0, "hours": 1, "minutes": 1, "seconds": 1}'
    )


def test_final_sell_executions_synthesized_uses_status_fallbacks() -> None:
    """Value: protects=synthesized final-sell executions carrying
    metadata_json, base_fee precedence over amount_fee, an explicit
    ordersize, order id/type, and the closed_at timestamp fallback;
    fails_when=any fallback field is dropped or fee precedence is
    reversed; why_new=the prior synthesized case set none of these
    fields, so dropping them all passed; seam=none;
    no_claim=price-derived ordersize (pinned by the prior case)."""
    closed_at = datetime(2026, 8, 2, tzinfo=timezone.utc)
    result = build_final_sell_executions(
        {
            "symbol": "BTC/USDC",
            "total_amount": 0.5,
            "price": 110.0,
            "ordersize": 60.0,
            "base_fee": 0.11,
            "amount_fee": 0.99,
            "orderid": "sell-42",
            "ordertype": "limit",
            "metadata_json": '{"fill": "market"}',
            "strategy_name": "EMA Swing",
        },
        closed_at=closed_at,
    )

    assert result == [
        {
            "symbol": "BTC/USDC",
            "side": "sell",
            "role": "final_sell",
            "metadata_json": '{"fill": "market"}',
            "timestamp": str(int(closed_at.timestamp() * 1000)),
            "price": 110.0,
            "amount": 0.5,
            "ordersize": 60.0,
            "fee": 0.11,
            "order_id": "sell-42",
            "order_type": "limit",
            "strategy_name": "EMA Swing",
            "strategy_slug": None,
            "strategy_version": None,
        }
    ]
    # amount_fee is used only when base_fee is absent.
    fallback = build_final_sell_executions(
        {"symbol": "BTC/USDC", "total_amount": 0.5, "price": 110.0, "amount_fee": 0.07},
        closed_at=closed_at,
    )
    assert fallback[0]["fee"] == 0.07
    assert "metadata_json" not in fallback[0]


def test_build_manual_buy_open_trade_payload_zero_tp_and_existing_so_count_wins() -> (
    None
):
    """Value: protects=build_manual_buy_open_trade_payload's falsy
    tp_percent guard (tp_price stays 0.0) and max() so_count (an
    existing higher so_count is not overwritten by order_count);
    fails_when=tp_price is computed for tp_percent=0 or so_count is
    set to order_count unconditionally; why_new=prior cases used
    tp_percent=1.0 and order_count above the existing so_count;
    seam=none; no_claim=zero-total average (covered by the falsy
    guard in the same expression family)."""
    payload = build_manual_buy_open_trade_payload(
        open_trade={"so_count": 5, "amount": 1.0, "cost": 100.0},
        amount=0.5,
        ordersize=40.0,
        order_count=2,
        tp_percent=0.0,
    )

    assert payload["so_count"] == 5
    assert payload["amount"] == 1.5
    assert payload["cost"] == 140.0
    assert payload["avg_price"] == 140.0 / 1.5
    assert payload["tp_price"] == 0.0


def test_build_buy_monitor_payload_exact_dict() -> None:
    """Value: protects=build_buy_monitor_payload's full key set and
    values, including that strategy_slug/strategy_version are
    intentionally omitted; fails_when=a field is dropped, renamed,
    or a strategy field leaks into the monitor payload;
    why_new=the prior case asserted only four monitor fields;
    seam=none; no_claim=trade-payload shape (pinned separately)."""
    order_status = {
        "timestamp": "1739400000000",
        "ordersize": 25.0,
        "fees": 0.001,
        "precision": 8,
        "amount_fee": 0.0,
        "amount": 0.001,
        "price": 25000.0,
        "symbol": "BTC/USDT",
        "orderid": "buy-1",
        "botname": "asap_BTC/USDT",
        "ordertype": "market",
        "baseorder": True,
        "safetyorder": False,
        "order_count": 0,
        "so_percentage": None,
        "direction": "long",
        "side": "buy",
        "signal_name": "asap",
        "strategy_name": "ema20_swing",
        "strategy_slug": "ema20_swing",
        "strategy_version": 3,
        "timeframe": "15m",
        "metadata_json": '{"entry_sizing":{"applied":true}}',
    }

    assert build_buy_monitor_payload(order_status) == {
        "symbol": "BTC/USDT",
        "side": "buy",
        "timestamp": "1739400000000",
        "ordersize": 25.0,
        "price": 25000.0,
        "amount": 0.001,
        "bot": "asap_BTC/USDT",
        "ordertype": "market",
        "baseorder": True,
        "safetyorder": False,
        "order_count": 0,
        "so_percentage": None,
        "signal_name": "asap",
        "strategy_name": "ema20_swing",
        "timeframe": "15m",
        "metadata_json": '{"entry_sizing":{"applied":true}}',
    }


def test_build_closed_trade_payloads_includes_partial_sell_proceeds() -> None:
    result = build_closed_trade_payloads(
        {
            "symbol": "BTC/USDC",
            "total_cost": 100.0,
            "total_amount": 1.0,
            "price": 120.0,
        },
        so_count=2,
        open_timestamp_ms=1_000.0,
        partial_amount=0.5,
        partial_proceeds=55.0,
        closed_at=datetime(2026, 3, 13, 12, 0, 0),
    )

    payload = result["payload"]
    monitor_payload = result["monitor_payload"]

    assert payload["amount"] == 1.5
    assert payload["cost"] == 100.0
    assert payload["tp_price"] == (55.0 + 120.0) / 1.5
    assert payload["profit"] == 75.0
    assert monitor_payload["amount"] == 1.5
    assert monitor_payload["so_count"] == 2


def test_build_closed_trade_payloads_zero_total_keeps_reported_values() -> None:
    result = build_closed_trade_payloads(
        {
            "symbol": "BTC/USDC",
            "total_cost": 0.0,
            "total_amount": 0.0,
            "price": 0.0,
            "tp_price": 0.0,
            "avg_price": 0.0,
        },
        so_count=0,
        open_timestamp_ms=1_000.0,
        closed_at=datetime(2026, 3, 13, 12, 0, 0, tzinfo=timezone.utc),
    )

    assert result["payload"]["amount"] == 0.0
    assert result["payload"]["profit"] == 0.0
    assert result["payload"]["profit_percent"] == 0.0
    assert result["payload"]["tp_price"] == 0.0
    assert result["payload"]["avg_price"] == 0.0
    assert result["payload"]["sell_executions"] == []


def test_final_sell_executions_without_executions_and_nonpositive_amount() -> None:
    assert (
        build_final_sell_executions(
            {"symbol": "BTC/USDC", "total_amount": 0.0},
            closed_at=datetime(2026, 8, 2, tzinfo=timezone.utc),
        )
        == []
    )
    assert (
        build_final_sell_executions(
            {"symbol": "BTC/USDC", "total_amount": -1.0},
            closed_at=datetime(2026, 8, 2, tzinfo=timezone.utc),
        )
        == []
    )


def test_build_closed_trade_payloads_stores_timezone_explicit_dates() -> None:
    opened_at = datetime(2026, 4, 26, 19, 57, 41, tzinfo=timezone.utc)
    closed_at = datetime(2026, 4, 26, 20, 12, 41, tzinfo=timezone.utc)

    result = build_closed_trade_payloads(
        {
            "symbol": "BTC/USDC",
            "total_cost": 100.0,
            "total_amount": 1.0,
            "price": 101.0,
            "timestamp": int(closed_at.timestamp() * 1000),
        },
        so_count=0,
        open_timestamp_ms=opened_at.timestamp() * 1000,
    )

    payload = result["payload"]

    assert payload["open_date"] == "2026-04-26 19:57:41+00:00"
    assert payload["close_date"] == "2026-04-26 20:12:41+00:00"


def test_build_manual_buy_payload_helpers_return_expected_values() -> None:
    trade_payload = build_manual_buy_trade_payload(
        normalized_symbol="BTC/USDC",
        timestamp_ms=3_000_000,
        price=80.0,
        amount=0.5,
        ordersize=40.0,
        amount_precision=1,
        order_count=2,
        so_percentage=-11.11,
        trade_data={"bot": "asap_BTC/USDC", "ordertype": "market", "direction": "long"},
    )
    open_trade_payload = build_manual_buy_open_trade_payload(
        open_trade={"so_count": 1, "amount": 1.0, "cost": 100.0},
        amount=0.5,
        ordersize=40.0,
        order_count=2,
        tp_percent=1.0,
    )

    assert trade_payload["symbol"] == "BTC/USDC"
    assert trade_payload["order_count"] == 2
    assert trade_payload["orderid"] == "manual-add-BTCUSDC-3000000-2"
    assert open_trade_payload["so_count"] == 2
    assert open_trade_payload["amount"] == 1.5
    assert open_trade_payload["cost"] == 140.0
    assert open_trade_payload["tp_price"] == (140.0 / 1.5) * 1.01


def test_build_buy_payload_helpers_return_expected_values() -> None:
    order_status = {
        "timestamp": "1739400000000",
        "ordersize": 25.0,
        "fees": 0.001,
        "precision": 8,
        "amount_fee": 0.0,
        "amount": 0.001,
        "price": 25000.0,
        "symbol": "BTC/USDT",
        "orderid": "buy-1",
        "botname": "asap_BTC/USDT",
        "ordertype": "market",
        "baseorder": True,
        "safetyorder": False,
        "order_count": 0,
        "so_percentage": None,
        "direction": "long",
        "side": "buy",
        "signal_name": "asap",
        "strategy_name": "ema20_swing",
        "timeframe": "15m",
        "metadata_json": '{"entry_sizing":{"applied":true}}',
    }

    trade_payload = build_buy_trade_payload(order_status)
    monitor_payload = build_buy_monitor_payload(order_status)

    assert trade_payload["symbol"] == "BTC/USDT"
    assert trade_payload["bot"] == "asap_BTC/USDT"
    assert trade_payload["fee"] == 0.001
    assert trade_payload["direction"] == "long"
    assert trade_payload["signal_name"] == "asap"
    assert trade_payload["timeframe"] == "15m"
    assert trade_payload["metadata_json"] == '{"entry_sizing":{"applied":true}}'
    assert monitor_payload["symbol"] == "BTC/USDT"
    assert monitor_payload["side"] == "buy"
    assert monitor_payload["ordertype"] == "market"
    assert monitor_payload["signal_name"] == "asap"
