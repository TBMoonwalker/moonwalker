"""Regression coverage for required persistence record contracts."""

from service.orders.contracts.persistence import (
    ClosedTradePayloadBundle,
    ClosedTradePersistenceRecord,
    ClosedTradeSummaryRecord,
    OpenTradeBuyDefaults,
    OpenTradeCreateRecord,
    OpenTradeDcaDefaults,
    OpenTradeLifecycleDefaults,
    OpenTradeUpdateRecord,
    TradeExecutionRecord,
    TradePersistenceRecord,
    UnsellableTradePersistenceRecord,
)


def test_trade_persistence_record_key_sets() -> None:
    """Filled buy rows keep required fields and optional metadata distinct."""
    assert TradePersistenceRecord.__required_keys__ == {
        "timestamp",
        "ordersize",
        "fee",
        "precision",
        "amount",
        "amount_fee",
        "price",
        "symbol",
        "orderid",
        "bot",
        "ordertype",
        "baseorder",
        "safetyorder",
        "order_count",
        "so_percentage",
        "direction",
        "side",
    }
    assert TradePersistenceRecord.__optional_keys__ == {
        "cost_includes_fees",
        "deal_id",
        "manual_order_type",
        "metadata_json",
        "order_id",
        "order_type",
        "signal_name",
        "strategy_name",
        "strategy_slug",
        "strategy_version",
        "timeframe",
        "total_amount",
    }


def test_trade_execution_record_key_sets() -> None:
    """Canonical execution ledger rows carry every field as required."""
    assert TradeExecutionRecord.__required_keys__ == {
        "deal_id",
        "symbol",
        "side",
        "role",
        "timestamp",
        "price",
        "amount",
        "ordersize",
        "fee",
        "order_id",
        "order_type",
        "order_count",
        "so_percentage",
        "signal_name",
        "strategy_name",
        "strategy_slug",
        "strategy_version",
        "timeframe",
        "metadata_json",
    }
    assert TradeExecutionRecord.__optional_keys__ == set()


def test_open_trade_default_key_sets() -> None:
    """Open-trade defaults keep their required fields and inheritance exact."""
    assert OpenTradeDcaDefaults.__required_keys__ == {
        "dca_sizing_mode",
        "dca_policy_json",
        "dca_reference_price",
        "dca_reference_atr_percent",
        "dca_next_trigger_price",
        "dca_last_decision_json",
    }
    assert OpenTradeDcaDefaults.__optional_keys__ == set()
    assert OpenTradeLifecycleDefaults.__required_keys__ == {
        "deal_id",
        "lifecycle_mode",
        "exposure_state",
    }
    assert OpenTradeLifecycleDefaults.__optional_keys__ == set()
    assert OpenTradeBuyDefaults.__required_keys__ == (
        OpenTradeDcaDefaults.__required_keys__
        | {
            "so_count",
            "profit",
            "profit_percent",
            "amount",
            "cost",
            "current_price",
            "tp_price",
            "avg_price",
            "open_date",
        }
    )
    assert OpenTradeBuyDefaults.__optional_keys__ == set()
    assert OpenTradeCreateRecord.__required_keys__ == (
        OpenTradeLifecycleDefaults.__required_keys__
        | OpenTradeBuyDefaults.__required_keys__
        | {"symbol", "execution_history_complete"}
    )
    assert OpenTradeCreateRecord.__optional_keys__ == set()


def test_update_record_is_explicitly_partial() -> None:
    """Partial active-trade updates must remain distinct from create records."""
    assert OpenTradeUpdateRecord.__required_keys__ == set()
    assert OpenTradeUpdateRecord.__optional_keys__ == {
        "deal_id",
        "lifecycle_mode",
        "exposure_state",
        "execution_history_complete",
        "so_count",
        "profit",
        "profit_percent",
        "amount",
        "cost",
        "current_price",
        "tp_price",
        "avg_price",
        "open_date",
        "sold_amount",
        "sold_proceeds",
        "unsellable_amount",
        "unsellable_reason",
        "unsellable_min_notional",
        "unsellable_estimated_notional",
        "unsellable_since",
        "unsellable_notice_sent",
        "tp_limit_order_id",
        "tp_limit_order_price",
        "tp_limit_order_amount",
        "tp_limit_order_armed_at",
        "dca_sizing_mode",
        "dca_policy_json",
        "dca_reference_price",
        "dca_reference_atr_percent",
        "dca_next_trigger_price",
        "dca_last_decision_json",
        "automation_paused",
        "automation_paused_at",
    }


def test_closed_trade_record_key_sets() -> None:
    """Closed summaries keep required fields and optional metadata distinct."""
    assert ClosedTradeSummaryRecord.__required_keys__ == {
        "symbol",
        "so_count",
        "profit",
        "profit_percent",
        "amount",
        "cost",
        "tp_price",
        "avg_price",
        "open_date",
        "close_date",
        "duration",
    }
    assert ClosedTradeSummaryRecord.__optional_keys__ == {
        "deal_id",
        "execution_history_complete",
        "close_reason",
        "valuation_quantity",
        "valuation_price",
    }
    assert ClosedTradePersistenceRecord.__required_keys__ == (
        ClosedTradeSummaryRecord.__required_keys__ | {"sell_executions"}
    )
    assert (
        ClosedTradePersistenceRecord.__optional_keys__
        == ClosedTradeSummaryRecord.__optional_keys__
    )


def test_unsellable_record_key_sets() -> None:
    """Archived remainders carry every field as required."""
    assert UnsellableTradePersistenceRecord.__required_keys__ == {
        "symbol",
        "deal_id",
        "execution_history_complete",
        "so_count",
        "profit",
        "profit_percent",
        "amount",
        "cost",
        "current_price",
        "avg_price",
        "open_date",
        "unsellable_reason",
        "unsellable_min_notional",
        "unsellable_estimated_notional",
        "reference_price",
        "unsellable_since",
    }
    assert UnsellableTradePersistenceRecord.__optional_keys__ == set()


def test_payload_bundle_key_sets() -> None:
    """The closed-trade payload bundle pairs persistence and monitor views."""
    assert ClosedTradePayloadBundle.__required_keys__ == {"payload", "monitor_payload"}
    assert ClosedTradePayloadBundle.__optional_keys__ == set()
