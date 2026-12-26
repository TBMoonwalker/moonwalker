import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import service.orders.contracts.order_persistence as persistence_module
from service.orders.contracts.persistence_records import (
    ClosedTradePersistenceRecord,
    TradePersistenceRecord,
    UnsellableTradePersistenceRecord,
)
from service.orders.placement.intents import PlacementIntentState
from tortoise import Tortoise
from tortoise.exceptions import IntegrityError


def _trade_record(**overrides: Any) -> TradePersistenceRecord:
    payload: dict[str, Any] = {
        "timestamp": "1714726800000",
        "ordersize": 100.0,
        "fee": 0.0,
        "precision": 8,
        "amount": 1.0,
        "amount_fee": 0.0,
        "price": 100.0,
        "symbol": "BTC/USDC",
        "orderid": "test-order",
        "bot": "test",
        "ordertype": "market",
        "baseorder": True,
        "safetyorder": False,
        "order_count": 0,
        "so_percentage": None,
        "direction": "long",
        "side": "buy",
    }
    payload.update(overrides)
    return cast(TradePersistenceRecord, payload)


class _StrategyDefinitionQuery:
    def using_db(self, _conn: Any) -> "_StrategyDefinitionQuery":
        return self

    async def first(self) -> SimpleNamespace:
        return SimpleNamespace(active_version=7)


class _DummyStrategyDefinitionModel:
    @classmethod
    def filter(cls, **_kwargs: Any) -> _StrategyDefinitionQuery:
        return _StrategyDefinitionQuery()


class _MissingStrategyDefinitionQuery:
    def using_db(self, _conn: Any) -> "_MissingStrategyDefinitionQuery":
        return self

    async def first(self) -> None:
        return None


class _MissingStrategyDefinitionModel:
    @classmethod
    def filter(cls, **_kwargs: Any) -> _MissingStrategyDefinitionQuery:
        return _MissingStrategyDefinitionQuery()


@pytest.mark.asyncio
async def test_execution_payload_captures_active_strategy_version(monkeypatch) -> None:
    monkeypatch.setattr(
        persistence_module.model,
        "StrategyDefinition",
        _DummyStrategyDefinitionModel,
    )

    payload = await persistence_module._build_trade_execution_payload(
        "11111111-1111-4111-8111-111111111111",
        _trade_record(strategy_name="ema_swing"),
        role="base_order",
        conn=object(),
    )

    assert payload["strategy_slug"] == "ema_swing"
    assert payload["strategy_version"] == 7


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("strategy_values", "definition_model", "expected"),
    [
        (
            {"strategy_slug": "ema_swing", "strategy_version": 4},
            _MissingStrategyDefinitionModel,
            ("ema_swing", 4),
        ),
        (
            {"strategy_slug": "ema_swing", "strategy_version": "invalid"},
            _DummyStrategyDefinitionModel,
            ("ema_swing", 7),
        ),
        (
            {"strategy_slug": "retired_strategy"},
            _MissingStrategyDefinitionModel,
            ("retired_strategy", None),
        ),
        ({}, _MissingStrategyDefinitionModel, (None, None)),
    ],
)
async def test_execution_strategy_identity_resolution_branches(
    monkeypatch: pytest.MonkeyPatch,
    strategy_values: dict[str, Any],
    definition_model: type[Any],
    expected: tuple[str | None, int | None],
) -> None:
    monkeypatch.setattr(
        persistence_module.model,
        "StrategyDefinition",
        definition_model,
    )

    resolved = await persistence_module._resolve_strategy_identity(
        _trade_record(**strategy_values),
        object(),
    )

    assert resolved == expected


class _DummyTradesModel:
    created_payload: dict[str, Any] | None = None

    @classmethod
    async def create(cls, using_db: Any = None, **kwargs: Any) -> None:
        cls.created_payload = kwargs


class _DummyOpenTradesCreateModel:
    created_symbol: str | None = None
    created_payload: dict[str, Any] | None = None

    @classmethod
    def filter(cls, **kwargs: Any) -> "_DummyMissingOpenTradesFilter":
        return _DummyMissingOpenTradesFilter()

    @classmethod
    async def create(cls, using_db: Any = None, **kwargs: Any) -> None:
        cls.created_symbol = str(kwargs.get("symbol"))
        cls.created_payload = kwargs


class _DummyMissingOpenTradesFilter:
    def using_db(self, _conn: Any) -> "_DummyMissingOpenTradesFilter":
        return self

    async def first(self) -> None:
        return None


class _DummyOpenTradesFilter:
    def __init__(self, update_result: int) -> None:
        self.update_result = update_result

    def using_db(self, _conn: Any) -> "_DummyOpenTradesFilter":
        return self

    async def update(self, **kwargs: Any) -> int:
        _DummyOpenTradesModel.updated_payload = kwargs
        return self.update_result

    async def delete(self) -> None:
        return None

    async def first(self) -> Any:
        return _DummyOpenTradeRow()


class _DummyOpenTradesModel:
    update_result = 1
    updated_payload: dict[str, Any] | None = None

    @classmethod
    def filter(cls, **kwargs: Any) -> _DummyOpenTradesFilter:
        return _DummyOpenTradesFilter(cls.update_result)


class _DummyTradeExecutionsModel:
    created_payload: dict[str, Any] | None = None

    @classmethod
    async def create(cls, using_db: Any = None, **kwargs: Any) -> None:
        cls.created_payload = kwargs


class _DummyOpenTradeRow:
    deal_id = "a2f3a070-875a-49c3-87cf-06f9514dfac0"
    execution_history_complete = True
    open_date = "2024-05-01 07:00:00+00:00"
    lifecycle_mode = "sidestep_reentry"


class _DummyTx:
    async def __aenter__(self) -> object:
        return object()

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        del exc_type, tb  # Required by the async context-manager contract.
        return False


@pytest.mark.asyncio
async def test_persist_buy_trade_creates_open_trade_when_requested(
    monkeypatch,
) -> None:
    _DummyTradesModel.created_payload = None
    _DummyOpenTradesCreateModel.created_symbol = None
    _DummyOpenTradesCreateModel.created_payload = None
    _DummyTradeExecutionsModel.created_payload = None

    async def fake_run_sqlite(operation, _name) -> None:
        await operation()

    monkeypatch.setattr(
        persistence_module, "run_sqlite_write_with_retry", fake_run_sqlite
    )
    monkeypatch.setattr(persistence_module, "in_transaction", lambda: _DummyTx())
    monkeypatch.setattr(persistence_module.model, "Trades", _DummyTradesModel)
    monkeypatch.setattr(
        persistence_module.model,
        "OpenTrades",
        _DummyOpenTradesCreateModel,
    )
    monkeypatch.setattr(
        persistence_module.model,
        "TradeExecutions",
        _DummyTradeExecutionsModel,
    )
    monkeypatch.setattr(
        persistence_module,
        "is_entry_observation_enabled",
        lambda: _async_value(False),
    )

    await persistence_module.persist_buy_trade(
        "BTC/USDC",
        _trade_record(
            signal_name="asap",
            metadata_json='{"entry_sizing":{"applied":true}}',
        ),
        create_open_trade=True,
    )

    assert _DummyTradesModel.created_payload is not None
    assert _DummyTradesModel.created_payload["symbol"] == "BTC/USDC"
    assert _DummyTradesModel.created_payload["price"] == 100.0
    assert _DummyTradesModel.created_payload["deal_id"]
    assert "signal_name" not in _DummyTradesModel.created_payload
    assert "metadata_json" not in _DummyTradesModel.created_payload
    assert _DummyOpenTradesCreateModel.created_symbol == "BTC/USDC"
    assert _DummyOpenTradesCreateModel.created_payload is not None
    assert _DummyOpenTradesCreateModel.created_payload["deal_id"]
    assert (
        _DummyOpenTradesCreateModel.created_payload["dca_sizing_mode"]
        == "legacy_factors"
    )
    assert _DummyOpenTradesCreateModel.created_payload["dca_reference_price"] == 100.0
    assert (
        _DummyOpenTradesCreateModel.created_payload["execution_history_complete"]
        is True
    )
    assert _DummyTradeExecutionsModel.created_payload is not None
    assert _DummyTradeExecutionsModel.created_payload["role"] == "base_order"
    assert _DummyTradeExecutionsModel.created_payload["signal_name"] == "asap"
    assert (
        _DummyTradeExecutionsModel.created_payload["metadata_json"]
        == '{"entry_sizing":{"applied":true}}'
    )


def test_open_trade_dca_defaults_preserve_recovery_policy_snapshot() -> None:
    policy = {
        "mode": "recovery_target",
        "atr_timeframe": "4h",
        "atr_length": 14,
        "maximum_deal_quote": 250.0,
    }

    defaults = persistence_module._build_open_trade_dca_defaults(
        {
            "price": 0.568,
            "metadata_json": json.dumps({"dca_policy": policy}),
        }
    )

    assert defaults["dca_sizing_mode"] == "recovery_target"
    assert defaults["dca_reference_price"] == 0.568
    assert json.loads(defaults["dca_policy_json"])["maximum_deal_quote"] == 250.0


def test_open_trade_dca_defaults_normalize_invalid_policy_snapshot() -> None:
    defaults = persistence_module._build_open_trade_dca_defaults(
        {
            "price": 100.0,
            "metadata_json": json.dumps(
                {
                    "dca_policy": {
                        "mode": "bogus",
                        "atr_length": 1,
                        "maximum_recovery_percent": 10,
                    }
                }
            ),
        }
    )

    assert defaults["dca_sizing_mode"] == "legacy_factors"
    snapshot = json.loads(str(defaults["dca_policy_json"]))
    assert snapshot["atr_length"] == 2
    assert snapshot["maximum_recovery_percent"] == 12.0
    assert snapshot["maximum_deal_quote"] == 250.0


def _safety_order_payload(decision: Any) -> dict[str, Any]:
    return {
        "price": 0.495,
        "metadata_json": json.dumps({"recovery_so": decision}),
    }


@pytest.mark.parametrize(
    "decision",
    [
        {"mode": "legacy_factors", "atr_percent": 1.5},
        {"mode": "bogus", "atr_percent": 1.5},
        {"atr_percent": 1.5},
    ],
)
def test_safety_order_dca_updates_leave_legacy_decisions_untouched(
    decision: dict[str, Any],
) -> None:
    assert (
        persistence_module._build_safety_order_dca_updates(
            _safety_order_payload(decision)
        )
        == {}
    )


@pytest.mark.parametrize("mode", ["recovery_shadow", "recovery_target"])
def test_safety_order_dca_updates_persist_shadow_and_target_decisions(
    mode: str,
) -> None:
    decision = {"mode": mode, "atr_percent": 1.5, "target_recovery_percent": 12.0}

    updates = persistence_module._build_safety_order_dca_updates(
        _safety_order_payload(decision)
    )

    assert updates["dca_reference_price"] == 0.495
    assert updates["dca_reference_atr_percent"] == 1.5
    assert updates["dca_next_trigger_price"] == 0.0
    assert json.loads(str(updates["dca_last_decision_json"])) == decision


def test_safety_order_dca_updates_ignore_non_dict_decision() -> None:
    assert (
        persistence_module._build_safety_order_dca_updates(
            _safety_order_payload("recovery_target")
        )
        == {}
    )
    assert (
        persistence_module._build_safety_order_dca_updates(
            {"price": 0.495, "metadata_json": "{}"}
        )
        == {}
    )


async def _async_value(value: Any) -> Any:
    return value


@pytest.mark.asyncio
async def test_unsellable_outcome_and_placement_persist_atomically(tmp_path) -> None:
    """A failed remainder archive must roll back every sell-side mutation."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-atomic.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1778000000000",
            ordersize=10.0,
            fee=0.0,
            precision=8,
            amount=1.0,
            amount_fee=0.0,
            price=10.0,
            symbol="LINK/USDC",
            orderid="buy-before-unsellable",
            bot="atomic_test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-unsellable",
        )
        await model.OpenTrades.create(
            symbol="LINK/USDC",
            deal_id="deal-unsellable",
            amount=1.0,
            cost=10.0,
            execution_history_complete=True,
        )
        await model.PlacementIntent.create(
            operation_id="unsellable-sell",
            client_order_id="mw-unsellable-sell",
            exchange_name="binance",
            symbol="LINK/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state=PlacementIntentState.FILLED.value,
        )
        existing_archive = await model.UnsellableTrades.create(
            symbol="STALE/USDC",
            deal_id="deal-unsellable",
        )
        closed_payload = {
            "symbol": "LINK/USDC",
            "amount": 0.9,
            "cost": 9.0,
            "profit": 0.9,
        }
        unsellable_payload = {
            "symbol": "LINK/USDC",
            "amount": 0.1,
            "cost": 1.0,
            "unsellable_reason": "minimum_notional",
            "unsellable_min_notional": 1e30,
            "reference_price": 1.0,
        }

        with pytest.raises(IntegrityError):
            await persistence_module.persist_unsellable_remainder(
                "LINK/USDC",
                unsellable_payload,
                partial_amount=0.9,
                partial_proceeds=9.9,
                closed_trade_payload=closed_payload,
                placement_operation_id="unsellable-sell",
            )

        assert await model.Trades.filter(symbol="LINK/USDC").count() == 1
        assert await model.OpenTrades.filter(symbol="LINK/USDC").count() == 1
        assert await model.TradeExecutions.all().count() == 0
        assert await model.ClosedTrades.all().count() == 0
        assert await model.UnsellableTrades.all().count() == 1
        placement = await model.PlacementIntent.get(operation_id="unsellable-sell")
        assert placement.state == PlacementIntentState.FILLED.value

        await existing_archive.delete()
        await persistence_module.persist_unsellable_remainder(
            "LINK/USDC",
            unsellable_payload,
            partial_amount=0.9,
            partial_proceeds=9.9,
            closed_trade_payload=closed_payload,
            placement_operation_id="unsellable-sell",
        )

        assert await model.Trades.filter(symbol="LINK/USDC").count() == 0
        assert await model.OpenTrades.filter(symbol="LINK/USDC").count() == 0
        assert await model.TradeExecutions.all().count() == 1
        assert await model.ClosedTrades.all().count() == 1
        assert await model.UnsellableTrades.all().count() == 1
        await placement.refresh_from_db()
        assert placement.state == PlacementIntentState.PERSISTED.value
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_tp_cancel_partial_fill_and_intent_persist_atomically(tmp_path) -> None:
    """Cancel fill bookkeeping and metadata clearing share one transaction."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-cancel-atomic.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-cancel",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-limit-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        intent = await model.PlacementIntent.create(
            operation_id="cancel-tp-limit",
            client_order_id="mw-cancel-tp-limit",
            exchange_order_id="tp-limit-1",
            exchange_name="binance",
            symbol="XPL/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.REJECTED.value,
        )
        exchange_status = {
            "id": "tp-limit-1",
            "symbol": "XPL/USDC",
            "status": "canceled",
            "filled": 0.4,
            "amount": 2.0,
            "average": 11.0,
            "cost": 4.4,
            "timestamp": 1_742_000_000_123,
        }

        with pytest.raises(ValueError, match="Cannot mark placement"):
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC",
                exchange_status,
                placement_operation_id="cancel-tp-limit",
            )

        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert await model.TradeExecutions.all().count() == 0

        intent.state = PlacementIntentState.ACCEPTED.value
        await intent.save(update_fields=["state"])
        persisted = await persistence_module.persist_tp_limit_cancellation(
            "XPL/USDC",
            exchange_status,
            placement_operation_id="cancel-tp-limit",
        )

        assert persisted is True
        await open_trade.refresh_from_db()
        assert open_trade.sold_amount == pytest.approx(0.4)
        assert open_trade.sold_proceeds == pytest.approx(4.4)
        assert open_trade.tp_limit_order_id is None
        execution = await model.TradeExecutions.get(deal_id="deal-tp-cancel")
        assert execution.order_id == "tp-limit-1"
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.PERSISTED.value

        # Exactly once: a repeated cancellation attempt cannot re-book the
        # fill. The intent is already PERSISTED, so marking raises mid-
        # transaction and the committed totals stay intact.
        with pytest.raises(ValueError, match="Cannot mark placement"):
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC",
                exchange_status,
                placement_operation_id="cancel-tp-limit",
            )
        await open_trade.refresh_from_db()
        assert open_trade.sold_amount == pytest.approx(0.4)
        assert open_trade.sold_proceeds == pytest.approx(4.4)
        assert await model.TradeExecutions.filter(deal_id="deal-tp-cancel").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
# Value (extended): protects=bool / non-finite / unconvertible cost and
#     price evidence is rejected before writing, as is a non-mapping
#     status; fails_when=a bool or infinite cost/price slips through
#     float() coercion and books proceeds from a flag value.
@pytest.mark.parametrize(
    "exchange_status",
    [
        {},
        {"filled": None},
        {"filled": True},
        {"filled": -0.1},
        {"filled": "bad"},
        {"filled": float("inf")},
        {"filled": 0.4},
        {"filled": 0.4, "cost": 0.0},
        {"filled": 0.4, "cost": -1.0},
        {"filled": 0.4, "cost": True},
        {"filled": 0.4, "cost": "bad"},
        {"filled": 0.4, "cost": float("inf")},
        {"filled": 0.4, "average": 0.0},
        {"filled": 0.4, "average": True},
        {"filled": 0.4, "average": float("inf")},
        {"filled": 0.4, "average": "bad", "cost": 0.0},
        {"filled": 0.4, "average": None, "price": "bad"},
        {"filled": 0.4, "price": -11.0},
        {"filled": 0.4, "price": True},
        {"filled": 0.4, "price": 11.0},
        {"filled": 0.0, "cost": 4.4},
        {"filled": 0.0, "cost": True},
        {"filled": 0.0, "cost": -1.0},
        "not-a-mapping",  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[list-item]
    ],
)
async def test_tp_cancellation_rejects_invalid_evidence_before_writing(
    tmp_path, exchange_status
) -> None:
    """Missing, negative, or proceed-less fills must not clear TP metadata."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-cancel-invalid.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-cancel",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-limit-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        intent = await model.PlacementIntent.create(
            operation_id="cancel-tp-limit",
            client_order_id="mw-cancel-tp-limit",
            exchange_order_id="tp-limit-1",
            exchange_name="binance",
            symbol="XPL/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.ACCEPTED.value,
        )

        with pytest.raises(ValueError, match="TP cancellation evidence"):
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC",
                exchange_status,
                placement_operation_id="cancel-tp-limit",
            )

        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert open_trade.sold_proceeds == pytest.approx(0.0)
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert await model.TradeExecutions.all().count() == 0
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.ACCEPTED.value
    finally:
        await Tortoise.close_connections()


# Value: protects=a positive TP cancellation fill with no owning open
#     trade raises instead of completing the intent without booking it;
# fails_when=the missing-trade branch marks the placement persisted for
#     any fill amount and a confirmed sale is silently dropped;
# why_new=existing tests cover zero-fill clearing and recovery without
#     an open trade, never a live positive fill without one;
# seam=none (durable persistence); no_claim=exchange behavior.
@pytest.mark.asyncio
async def test_tp_cancellation_positive_fill_without_open_trade_raises(
    tmp_path,
) -> None:
    """A confirmed fill cannot be completed without a trade to book it on."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-cancel-no-trade.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        intent = await model.PlacementIntent.create(
            operation_id="cancel-tp-limit",
            client_order_id="mw-cancel-tp-limit",
            exchange_order_id="tp-limit-1",
            exchange_name="binance",
            symbol="XPL/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.ACCEPTED.value,
        )
        with pytest.raises(ValueError, match="without an open trade"):
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC",
                {"filled": 0.4, "cost": 4.4},
                placement_operation_id="cancel-tp-limit",
            )
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.ACCEPTED.value
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
# Value: protects=a zero-fill cancel whose submitted amount diverges
#     from the armed TP amount fails closed instead of clearing TP
#     metadata on amount evidence recovery would quarantine;
# fails_when=the amount check is gated on a positive fill only;
# why_new=existing amount coverage is positive-fill only;
# seam=none (durable persistence); no_claim=exchange behavior.
@pytest.mark.asyncio
async def test_tp_cancellation_zero_fill_amount_divergence_raises(tmp_path) -> None:
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-cancel-zero-divergence.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-cancel",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-limit-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        with pytest.raises(ValueError, match="conflicts with the requested amount"):
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC", {"filled": 0.0, "amount": 1.0}
            )
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.tp_limit_order_id == "tp-limit-1"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
# Value: protects=live persist rejects a fill above the armed TP amount
#     and evidence for a different order id, matching recovery's
#     identity/amount gates, before booking or clearing TP metadata;
# fails_when=the checks depend on evidence carrying 'amount' or on the
#     recovery path only, so live booking diverges from recovery;
# why_new=existing tests cover matching amounts and ids only;
# seam=none (durable persistence); no_claim=exchange behavior.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exchange_status,match",
    [
        ({"filled": 3.0, "cost": 33.0}, "exceeds the requested amount"),
        ({"filled": 0.4, "average": 11.0, "id": "other-tp"}, "different order"),
        ({"filled": 0.4, "average": 11.0, "symbol": "ETH/USDC"}, "different symbol"),
        ({"filled": 0.4, "average": 11.0, "side": "buy"}, "not a sell order"),
        ({"filled": 1e-308, "cost": 1e308}, "unusable proceeds"),
    ],
)
async def test_tp_cancellation_rejects_over_requested_and_foreign_evidence(
    tmp_path, exchange_status, match
) -> None:
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-cancel-identity.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-cancel",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-limit-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        with pytest.raises(ValueError, match=match):
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC", exchange_status
            )
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
# Value: protects=compensation evidence for a different order id than the
#     cancel intent's exchange_order_id raises even when arming never
#     persisted TP metadata, so no fill books against the wrong order;
# fails_when=the identity check is gated on tp_limit_order_id being
#     truthy and compensation (None by definition) skips it;
# why_new=existing identity coverage stages an armed TP order only;
# seam=none (durable persistence); no_claim=exchange behavior.
@pytest.mark.asyncio
async def test_tp_cancellation_compensation_identity_uses_intent_order(
    tmp_path,
) -> None:
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-cancel-comp-identity.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-cancel",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
        )
        await model.PlacementIntent.create(
            operation_id="cancel-tp-limit",
            client_order_id="mw-cancel-tp-limit",
            exchange_order_id="tp-limit-1",
            exchange_name="binance",
            symbol="XPL/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.ACCEPTED.value,
            requested_amount=2.0,
        )
        with pytest.raises(ValueError, match="different order"):
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC",
                {"id": "other-tp", "filled": 0.4, "average": 11.0},
                placement_operation_id="cancel-tp-limit",
            )
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_tp_cancellation_accepts_zero_fill_and_average_derived_proceeds(
    tmp_path,
) -> None:
    """A proven zero fill clears, and an average-derived positive fill books."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-cancel-valid.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-cancel",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-limit-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        assert (
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC", {"filled": 0.0}
            )
            is True
        )
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.tp_limit_order_id is None
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert await model.TradeExecutions.all().count() == 0

        await model.OpenTrades.filter(symbol="XPL/USDC").update(
            tp_limit_order_id="tp-limit-2",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        # Price-only evidence is not execution evidence; recovery
        # rejects it, so the live path must too.
        with pytest.raises(ValueError, match="without usable proceeds"):
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC", {"filled": 0.4, "price": 11.0}
            )
        assert await model.TradeExecutions.all().count() == 0
        assert (
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC", {"filled": 0.4, "average": 11.0}
            )
            is True
        )
        await open_trade.refresh_from_db()
        assert open_trade.tp_limit_order_id is None
        assert open_trade.sold_amount == pytest.approx(0.4)
        assert open_trade.sold_proceeds == pytest.approx(4.4)
        assert await model.TradeExecutions.all().count() == 1

        # A zero cost falls through to a usable average price.
        await model.OpenTrades.filter(symbol="XPL/USDC").update(
            tp_limit_order_id="tp-limit-3",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        assert (
            await persistence_module.persist_tp_limit_cancellation(
                "XPL/USDC", {"filled": 0.4, "cost": 0.0, "average": 11.0}
            )
            is True
        )
        await open_trade.refresh_from_db()
        assert open_trade.tp_limit_order_id is None
        assert open_trade.sold_amount == pytest.approx(0.8)
        assert open_trade.sold_proceeds == pytest.approx(8.8)
        assert await model.TradeExecutions.all().count() == 2
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_tp_cancellation_retryable_write_failure_rolls_back_and_replays_once(
    tmp_path, monkeypatch
) -> None:
    """A retryable DB failure returns False; replay books exactly once."""
    import model
    from tortoise.exceptions import OperationalError

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-cancel-retry.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-cancel",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-limit-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        intent = await model.PlacementIntent.create(
            operation_id="cancel-tp-limit",
            client_order_id="mw-cancel-tp-limit",
            exchange_order_id="tp-limit-1",
            exchange_name="binance",
            symbol="XPL/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.ACCEPTED.value,
        )
        invalidations = 0

        class _RecordingTrades:
            async def invalidate_trade_caches(self) -> None:
                nonlocal invalidations
                invalidations += 1

        original_retry = persistence_module.run_sqlite_write_with_retry
        fail_state = {"enabled": True}

        async def fail_once(operation: Any, description: str) -> Any:
            if fail_state["enabled"]:
                fail_state["enabled"] = False
                raise OperationalError("injected retryable write failure")
            return await original_retry(operation, description)

        monkeypatch.setattr(
            persistence_module, "run_sqlite_write_with_retry", fail_once
        )
        exchange_status = {
            "id": "tp-limit-1",
            "symbol": "XPL/USDC",
            "status": "canceled",
            "filled": 0.4,
            "amount": 2.0,
            "average": 11.0,
            "cost": 4.4,
            "timestamp": 1_742_000_000_123,
        }

        persisted = await persistence_module.persist_tp_limit_cancellation(
            "XPL/USDC",
            exchange_status,
            placement_operation_id="cancel-tp-limit",
            trades=_RecordingTrades(),
        )
        assert persisted is False
        assert invalidations == 0
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert await model.TradeExecutions.all().count() == 0
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.ACCEPTED.value

        # Replay after the transient failure: one booking, one invalidation.
        persisted = await persistence_module.persist_tp_limit_cancellation(
            "XPL/USDC",
            exchange_status,
            placement_operation_id="cancel-tp-limit",
            trades=_RecordingTrades(),
        )
        assert persisted is True
        assert invalidations == 1
        await open_trade.refresh_from_db()
        assert open_trade.sold_amount == pytest.approx(0.4)
        assert open_trade.sold_proceeds == pytest.approx(4.4)
        assert open_trade.tp_limit_order_id is None
        assert await model.TradeExecutions.all().count() == 1
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.PERSISTED.value
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_partial_sell_execution_clears_tp_in_same_transaction(tmp_path) -> None:
    """Booking and TP clearing commit or roll back together."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-partial-atomic.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-partial",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-limit-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        executions = [
            {
                "symbol": "XPL/USDC",
                "side": "sell",
                "role": "partial_sell",
                "timestamp": "1742000000123",
                "price": 11.0,
                "amount": 0.4,
                "ordersize": 4.4,
                "fee": 0.0,
                "order_id": "tp-limit-1",
            }
        ]

        # Clearing a different order must not book the fill.
        with pytest.raises(ValueError, match="different or already-cleared"):
            await persistence_module.persist_partial_sell_execution(
                "XPL/USDC",
                0.4,
                4.4,
                executions,
                tp_order_id_to_clear="other-tp",
            )
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert await model.TradeExecutions.all().count() == 0

        # Failure before commit (after booking and clearing) rolls both back.
        async def fail_before_commit(*_args: Any, **_kwargs: Any) -> None:
            raise ValueError("synthetic pre-commit failure")

        marker = persistence_module.mark_placements_persisted_in_transaction
        persistence_module.mark_placements_persisted_in_transaction = fail_before_commit
        try:
            with pytest.raises(ValueError, match="pre-commit"):
                await persistence_module.persist_partial_sell_execution(
                    "XPL/USDC",
                    0.4,
                    4.4,
                    executions,
                    tp_order_id_to_clear="tp-limit-1",
                )
        finally:
            persistence_module.mark_placements_persisted_in_transaction = marker
        await open_trade.refresh_from_db()
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert open_trade.sold_proceeds == pytest.approx(0.0)
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert await model.TradeExecutions.all().count() == 0

        # Retry commits the booking and the clear exactly once.
        await persistence_module.persist_partial_sell_execution(
            "XPL/USDC",
            0.4,
            4.4,
            executions,
            tp_order_id_to_clear="tp-limit-1",
        )
        await open_trade.refresh_from_db()
        assert open_trade.sold_amount == pytest.approx(0.4)
        assert open_trade.sold_proceeds == pytest.approx(4.4)
        assert open_trade.tp_limit_order_id is None
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


# Value: protects=a TP clear with no open trade, a blank order id, or an
#     already-cleared order raises before any booking;
# fails_when=the pre-write validation is dropped and a partial books
#     against a closed deal or clears nothing while reporting success;
# why_new=existing atomic test only stages a mismatch against an armed
#     trade, never a missing trade, a blank id, or a second clear;
# seam=none (durable persistence); no_claim=exchange behavior.
@pytest.mark.asyncio
async def test_partial_sell_ceiling_tolerance_bounded_by_float_error(tmp_path) -> None:
    # Value: protects=the bought-inventory ceiling stays at float
    # error scale; fails_when=a 1e-9 relative band allows a 1000-unit
    # overshoot at 1e12 bought inventory; why_new=large-scale ceiling
    # case untested; seam=none; no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'partial-ceiling-ulp.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=1e13,
            fee=0.0,
            precision=8,
            amount=1e12,
            amount_fee=0.0,
            price=10.0,
            symbol="CEIL/USDC",
            orderid="buy-ceil",
            bot="ceil_test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-ceil",
        )
        await model.OpenTrades.create(
            symbol="CEIL/USDC",
            deal_id="deal-ceil",
            amount=1e12,
            cost=1e13,
            sold_amount=1e12,
            sold_proceeds=1e13,
            execution_history_complete=True,
        )
        with pytest.raises(ValueError, match="exceeding the bought inventory"):
            await persistence_module.persist_partial_sell_execution(
                "CEIL/USDC",
                500.0,
                5000.0,
                [
                    {
                        "symbol": "CEIL/USDC",
                        "side": "sell",
                        "role": "partial_sell",
                        "timestamp": "1773580001000",
                        "price": 10.0,
                        "amount": 500.0,
                        "ordersize": 5000.0,
                        "fee": 0.0,
                        "order_id": "sell-ceil",
                    }
                ],
            )
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_partial_sell_fallback_reconciles_stale_booked_totals(tmp_path) -> None:
    # Value: protects=the unsellable fallback increments the
    # reconciled (max) sold totals, not stale bookkeeping;
    # fails_when=F() increments lagging sold_amount and the next
    # sell is offered against already-sold inventory; why_new=
    # lagging-bookkeeping fallback case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'partial-fallback-reconcile.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=1000.0,
            fee=0.0,
            precision=8,
            amount=100.0,
            amount_fee=0.0,
            price=10.0,
            symbol="FB/USDC",
            orderid="buy-fb",
            bot="fb_test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-fb",
        )
        await model.OpenTrades.create(
            symbol="FB/USDC",
            deal_id="deal-fb",
            amount=100.0,
            cost=1000.0,
            sold_amount=90.0,
            sold_proceeds=900.0,
            execution_history_complete=True,
        )
        await model.TradeExecutions.create(
            deal_id="deal-fb",
            symbol="FB/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580001000",
            price=10.0,
            amount=91.0,
            ordersize=910.0,
        )
        await persistence_module.persist_partial_sell_execution(
            "FB/USDC",
            1.0,
            10.0,
            [
                {
                    "symbol": "FB/USDC",
                    "side": "sell",
                    "role": "partial_sell",
                    "timestamp": "1773580002000",
                    "price": 10.0,
                    "amount": 1.0,
                    "ordersize": 10.0,
                    "fee": 0.0,
                    "order_id": "sell-fb",
                }
            ],
        )
        open_trade = await model.OpenTrades.get(symbol="FB/USDC")
        assert open_trade.sold_amount == pytest.approx(92.0)
        assert open_trade.sold_proceeds == pytest.approx(920.0)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_partial_sell_ceiling_uses_execution_ledger_over_bookkeeping(
    tmp_path,
) -> None:
    # Value: protects=the bought-inventory ceiling counts prior sold
    # from the execution ledger when bookkeeping lags it, so a
    # fallback booking cannot exceed what was actually bought;
    # fails_when=prior_sold reads only the stale sold_amount (0) and
    # a 1.0 sale against 9.5 already booked is accepted; why_new=
    # ledger-prior ceiling rejection untested; seam=none (temporary SQLite)
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'partial-ceiling-ledger.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=100.0,
            fee=0.0,
            precision=8,
            amount=10.0,
            amount_fee=0.0,
            price=10.0,
            symbol="LEDGER/USDC",
            orderid="buy-ledger",
            bot="ledger_test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-ledger",
        )
        await model.OpenTrades.create(
            symbol="LEDGER/USDC",
            deal_id="deal-ledger",
            amount=10.0,
            cost=100.0,
            sold_amount=0.0,
            sold_proceeds=0.0,
            execution_history_complete=True,
        )
        await model.TradeExecutions.create(
            deal_id="deal-ledger",
            symbol="LEDGER/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580001000",
            price=10.0,
            amount=9.5,
            ordersize=95.0,
        )
        with pytest.raises(ValueError, match="exceeding the bought inventory"):
            await persistence_module.persist_partial_sell_execution(
                "LEDGER/USDC",
                1.0,
                10.0,
                [
                    {
                        "symbol": "LEDGER/USDC",
                        "side": "sell",
                        "role": "partial_sell",
                        "timestamp": "1773580002000",
                        "price": 10.0,
                        "amount": 1.0,
                        "ordersize": 10.0,
                        "fee": 0.0,
                        "order_id": "sell-ledger",
                    }
                ],
            )
        assert await model.TradeExecutions.filter(order_id="sell-ledger").count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_restored_sellable_amount(
    tmp_path,
) -> None:
    # Value: protects=a remainder restored to a sellable quantity
    # is not archived; fails_when=upstream float truncation
    # misclassifies 0.3 units worth 6 as unsellable against a 5
    # minimum; why_new=restored-sellable case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=0.7, open_amount=0.7)
    open_trade = await model.OpenTrades.get(symbol="GUARD/USDC")
    open_trade.sold_amount = 0.4
    open_trade.sold_proceeds = 8.0
    await open_trade.save()
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.3,
                "cost": 6.0,
                "current_price": 10.0,
                "reference_price": 20.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 5.0,
            },
        )
        with pytest.raises(ValueError, match="sellable at the reference price"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, lot_step=0.1
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_partial_sell_tp_clear_validates_trade_and_id_before_booking(
    tmp_path,
) -> None:
    """TP clearing requires an open trade naming that exact order id."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-partial-clear-validation.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    executions = [
        {
            "symbol": "XPL/USDC",
            "side": "sell",
            "role": "partial_sell",
            "timestamp": "1742000000123",
            "price": 11.0,
            "amount": 0.4,
            "ordersize": 4.4,
            "fee": 0.0,
            "order_id": "tp-limit-1",
        }
    ]
    try:
        # No open trade: a TP clear is a repair-shaped write and must fail
        # instead of silently returning as the no-clear path does.
        with pytest.raises(
            ValueError, match="Cannot record a partial sell without an open trade"
        ):
            await persistence_module.persist_partial_sell_execution(
                "XPL/USDC",
                0.4,
                4.4,
                executions,
                tp_order_id_to_clear="tp-limit-1",
            )
        assert await model.TradeExecutions.all().count() == 0

        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-partial",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-limit-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        with pytest.raises(
            ValueError, match="Partial sell TP clearing requires an order id"
        ):
            await persistence_module.persist_partial_sell_execution(
                "XPL/USDC",
                0.4,
                4.4,
                executions,
                tp_order_id_to_clear="   ",
            )
        assert await model.TradeExecutions.all().count() == 0

        await persistence_module.persist_partial_sell_execution(
            "XPL/USDC",
            0.4,
            4.4,
            executions,
            tp_order_id_to_clear="tp-limit-1",
        )
        # Already cleared: a replay must not book the same fill again.
        with pytest.raises(ValueError, match="different or already-cleared"):
            await persistence_module.persist_partial_sell_execution(
                "XPL/USDC",
                0.4,
                4.4,
                executions,
                tp_order_id_to_clear="tp-limit-1",
            )
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.4)
        assert open_trade.tp_limit_order_id is None
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_tp_limit_arming_rolls_back_before_intent_mark_and_retries_once(
    tmp_path,
) -> None:
    """A pre-commit failure leaves no partial TP metadata; retry commits once."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-arm-atomic.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-tp-arm",
            amount=2.0,
            cost=20.0,
        )
        intent = await model.PlacementIntent.create(
            operation_id="arm-tp-limit",
            client_order_id="mw-arm-tp-limit",
            exchange_order_id="tp-limit-1",
            exchange_name="binance",
            symbol="XPL/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.REJECTED.value,
        )

        # Failure before commit: the intent is not markable, so the persisted
        # marking raises mid-transaction and the whole write must roll back —
        # no armed metadata without its durable placement marking.
        with pytest.raises(ValueError, match="Cannot mark placement"):
            await persistence_module.persist_tp_limit_arming(
                "XPL/USDC",
                order_id="tp-limit-1",
                price=11.0,
                amount=2.0,
                placement_operation_id="arm-tp-limit",
            )

        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.tp_limit_order_id is None
        assert open_trade.tp_limit_order_price is None
        assert open_trade.tp_limit_order_amount is None
        assert open_trade.tp_limit_order_armed_at is None
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.REJECTED.value

        # Restart-equivalent retry once the intent is markable: exactly one
        # committed write.
        intent.state = PlacementIntentState.ACCEPTED.value
        await intent.save(update_fields=["state"])
        persisted = await persistence_module.persist_tp_limit_arming(
            "XPL/USDC",
            order_id="tp-limit-1",
            price=11.0,
            amount=2.0,
            placement_operation_id="arm-tp-limit",
        )
        assert persisted is True
        await open_trade.refresh_from_db()
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert open_trade.tp_limit_order_price == pytest.approx(11.0)
        assert open_trade.tp_limit_order_amount == pytest.approx(2.0)
        assert open_trade.tp_limit_order_armed_at
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.PERSISTED.value

        # A repeated attempt cannot re-apply: the intent is already PERSISTED,
        # so marking raises and the rolled-back transaction leaves the
        # committed metadata untouched.
        with pytest.raises(ValueError, match="Cannot mark placement"):
            await persistence_module.persist_tp_limit_arming(
                "XPL/USDC",
                order_id="tp-limit-1",
                price=11.0,
                amount=2.0,
                placement_operation_id="arm-tp-limit",
            )
        await open_trade.refresh_from_db()
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert open_trade.tp_limit_order_price == pytest.approx(11.0)
    finally:
        await Tortoise.close_connections()


# Value: protects=persist_tp_limit_arming validates a startup
# recovery_target before writing: a mismatched deal raises ValueError and
# leaves the trade unarmed, while a matching target arms and marks the
# intent; fails_when=the arming write drops or ignores recovery_target (or
# writes before validation), letting recovery overwrite another deal;
# why_new=existing arming tests use placement_operation_id with resolution
# or no target, and handler tests use fakes, so the real recovery_target
# validation inside the transaction is unpinned;
# seam=none; no_claim=exchange evidence collection (stored intent row only).
@pytest.mark.asyncio
async def test_tp_limit_arming_validates_recovery_target_before_writing(
    tmp_path,
) -> None:
    """A recovery arming must match the durable intent before it writes."""
    from dataclasses import replace

    import model
    from service.orders.placement.intents import RecoveryTarget

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-arm-recovery-target.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="XPL/USDC",
            deal_id="deal-recovery",
            amount=2.0,
            cost=20.0,
        )
        request_json = json.dumps({"symbol": "XPL/USDC", "total_amount": 2.0})
        intent = await model.PlacementIntent.create(
            operation_id="recover-tp-limit",
            client_order_id="mw-recover-tp-limit",
            exchange_order_id="tp-limit-1",
            exchange_name="binance",
            symbol="XPL/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.ACCEPTED.value,
            deal_id="deal-recovery",
            request_json=request_json,
        )
        target = RecoveryTarget(
            operation_id="recover-tp-limit",
            request_json=request_json,
            symbol="XPL/USDC",
            action="limit_sell",
            deal_id="deal-recovery",
            exchange_order_id="tp-limit-1",
            client_order_id="mw-recover-tp-limit",
            base_buy=False,
        )

        with pytest.raises(ValueError, match="Startup recovery placement"):
            await persistence_module.persist_tp_limit_arming(
                "XPL/USDC",
                order_id="tp-limit-1",
                price=11.0,
                amount=2.0,
                placement_operation_id="recover-tp-limit",
                recovery_target=replace(target, deal_id="other-deal"),
            )
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.tp_limit_order_id is None
        assert open_trade.tp_limit_order_armed_at is None
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.ACCEPTED.value

        persisted = await persistence_module.persist_tp_limit_arming(
            "XPL/USDC",
            order_id="tp-limit-1",
            price=11.0,
            amount=2.0,
            placement_operation_id="recover-tp-limit",
            recovery_target=target,
        )
        assert persisted is True
        await open_trade.refresh_from_db()
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert open_trade.tp_limit_order_price == pytest.approx(11.0)
        assert open_trade.tp_limit_order_amount == pytest.approx(2.0)
        assert open_trade.tp_limit_order_armed_at
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.PERSISTED.value
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_buy_trade_schedules_ai_trust_after_open_trade_persistence(
    monkeypatch,
) -> None:
    _DummyTradesModel.created_payload = None
    _DummyOpenTradesCreateModel.created_symbol = None
    _DummyOpenTradesCreateModel.created_payload = None
    scheduled: list[dict[str, Any]] = []

    async def fake_run_sqlite(operation, _name) -> None:
        await operation()

    async def fake_schedule(symbol: str, payload: dict[str, Any]) -> None:
        scheduled.append(
            {
                "symbol": symbol,
                "deal_id": payload.get("deal_id"),
                "open_trade_created": _DummyOpenTradesCreateModel.created_payload
                is not None,
            }
        )

    monkeypatch.setattr(
        persistence_module, "run_sqlite_write_with_retry", fake_run_sqlite
    )
    monkeypatch.setattr(persistence_module, "in_transaction", lambda: _DummyTx())
    monkeypatch.setattr(persistence_module.model, "Trades", _DummyTradesModel)
    monkeypatch.setattr(
        persistence_module.model,
        "OpenTrades",
        _DummyOpenTradesCreateModel,
    )
    monkeypatch.setattr(
        persistence_module.model,
        "TradeExecutions",
        _DummyTradeExecutionsModel,
    )
    monkeypatch.setattr(
        persistence_module,
        "is_entry_observation_enabled",
        lambda: _async_value(True),
    )
    monkeypatch.setattr(
        persistence_module,
        "schedule_entry_observation",
        fake_schedule,
    )

    await persistence_module.persist_buy_trade(
        "BTC/USDC",
        _trade_record(),
        create_open_trade=True,
    )

    assert _DummyOpenTradesCreateModel.created_payload is not None
    assert scheduled == [
        {
            "symbol": "BTC/USDC",
            "deal_id": _DummyOpenTradesCreateModel.created_payload["deal_id"],
            "open_trade_created": True,
        }
    ]


@pytest.mark.asyncio
async def test_persisted_buy_survives_optional_ai_follow_up_failure(
    monkeypatch,
) -> None:
    _DummyTradesModel.created_payload = None
    _DummyOpenTradesCreateModel.created_payload = None

    async def fake_run_sqlite(operation, _name) -> None:
        await operation()

    async def fail_ai_persistence(*_args: Any) -> None:
        raise RuntimeError("AI ledger unavailable")

    monkeypatch.setattr(
        persistence_module, "run_sqlite_write_with_retry", fake_run_sqlite
    )
    monkeypatch.setattr(persistence_module, "in_transaction", lambda: _DummyTx())
    monkeypatch.setattr(persistence_module.model, "Trades", _DummyTradesModel)
    monkeypatch.setattr(
        persistence_module.model,
        "OpenTrades",
        _DummyOpenTradesCreateModel,
    )
    monkeypatch.setattr(
        persistence_module.model,
        "TradeExecutions",
        _DummyTradeExecutionsModel,
    )
    monkeypatch.setattr(
        persistence_module,
        "persist_entry_evaluation",
        fail_ai_persistence,
    )
    gate = persistence_module.AiTrustEntryGate(
        allowed=True,
        evaluated=True,
        provider_status="scored",
    )

    await persistence_module.persist_buy_trade(
        "BTC/USDC",
        _trade_record(),
        create_open_trade=True,
        entry_evaluation=gate,
    )

    assert _DummyTradesModel.created_payload is not None
    assert _DummyOpenTradesCreateModel.created_payload is not None


@pytest.mark.asyncio
async def test_persist_manual_buy_add_requires_matching_open_trade(
    monkeypatch,
) -> None:
    async def fake_run_sqlite(operation, _name) -> None:
        await operation()

    monkeypatch.setattr(
        persistence_module, "run_sqlite_write_with_retry", fake_run_sqlite
    )
    monkeypatch.setattr(persistence_module, "in_transaction", lambda: _DummyTx())
    monkeypatch.setattr(persistence_module.model, "Trades", _DummyTradesModel)
    monkeypatch.setattr(persistence_module.model, "OpenTrades", _DummyOpenTradesModel)
    monkeypatch.setattr(
        persistence_module.model,
        "TradeExecutions",
        _DummyTradeExecutionsModel,
    )

    _DummyOpenTradesModel.update_result = 0

    with pytest.raises(ValueError, match="No open trade found for BTC/USDC."):
        await persistence_module.persist_manual_buy_add(
            "BTC/USDC",
            _trade_record(),
            {"amount": 1.5},
        )


@pytest.mark.asyncio
async def test_closed_trade_seams_invalidate_analytics_cache(
    tmp_path, monkeypatch
) -> None:
    """Both ClosedTrades persistence seams drop the analytics TTL cache.

    A committed close must not lag the statistics page for the full 60s TTL
    (TODOS: invalidate the analytics overview cache when a trade closes).
    """
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'analytics-invalidate.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        spy = AsyncMock()
        monkeypatch.setattr(
            persistence_module, "invalidate_analytics_overview_cache", spy
        )
        monkeypatch.setattr(
            persistence_module,
            "archive_replay_candles_for_deal",
            AsyncMock(return_value=0),
        )
        monkeypatch.setattr(
            persistence_module,
            "has_prediction_for_deal",
            AsyncMock(return_value=False),
        )

        await model.Trades.create(
            timestamp="1778000000000",
            ordersize=10.0,
            fee=0.0,
            precision=8,
            amount=1.0,
            amount_fee=0.0,
            price=10.0,
            symbol="BTC/USDC",
            orderid="buy-close-seam",
            bot="invalidate_test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-close-seam",
        )
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal-close-seam",
            amount=1.0,
            cost=10.0,
            execution_history_complete=True,
        )
        closed_record = cast(
            ClosedTradePersistenceRecord,
            {
                "symbol": "BTC/USDC",
                "amount": 1.0,
                "cost": 10.0,
                "profit": 1.0,
                "profit_percent": 10.0,
                "open_date": "2026-12-09T00:00:00+00:00",
                "close_date": "2026-12-09T01:00:00+00:00",
                "so_count": 1,
                "sell_executions": [],
            },
        )
        await persistence_module.persist_closed_trade("BTC/USDC", closed_record)
        assert spy.await_count == 1

        # Second seam: the unsellable remainder also commits a closed trade.
        await model.Trades.create(
            timestamp="1778000000000",
            ordersize=10.0,
            fee=0.0,
            precision=8,
            amount=1.0,
            amount_fee=0.0,
            price=10.0,
            symbol="BTC/USDC",
            orderid="buy-close-seam-2",
            bot="invalidate_test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-close-seam-2",
        )
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal-close-seam-2",
            amount=1.0,
            cost=10.0,
            execution_history_complete=True,
        )
        await model.PlacementIntent.create(
            operation_id="int-close-seam-2",
            client_order_id="mw-close-seam-2",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state=PlacementIntentState.FILLED.value,
        )
        unsellable_record = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "BTC/USDC",
                "amount": 0.1,
                "cost": 1.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "BTC/USDC",
            unsellable_record,
            partial_amount=0.9,
            partial_proceeds=9.9,
            closed_trade_payload={
                "symbol": "BTC/USDC",
                "amount": 0.9,
                "cost": 9.0,
                "profit": 0.9,
            },
            placement_operation_id="int-close-seam-2",
        )
        assert spy.await_count == 2
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_committed_close_recomputes_analytics_overview_immediately(
    tmp_path,
) -> None:
    """A warm analytics cache is invalidated by a committed close.

    Without the seam invalidation the cached overview would keep serving the
    pre-close view for the full TTL; with it the next fetch recomputes and
    sees the just-closed trade.
    """
    from datetime import UTC, datetime

    import model
    from service.analytics import Analytics

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'analytics-recompute.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        analytics = Analytics()
        warm = await analytics.get_overview()
        assert warm["summary"]["total_trades"] == 0

        now = datetime.now(UTC)
        await model.Trades.create(
            timestamp="1778000000000",
            ordersize=10.0,
            fee=0.0,
            precision=8,
            amount=1.0,
            amount_fee=0.0,
            price=10.0,
            symbol="LINK/USDC",
            orderid="buy-analytics-recompute",
            bot="invalidate_test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-analytics-recompute",
        )
        await model.OpenTrades.create(
            symbol="LINK/USDC",
            deal_id="deal-analytics-recompute",
            amount=1.0,
            cost=10.0,
            execution_history_complete=True,
        )
        await model.PlacementIntent.create(
            operation_id="int-analytics-recompute",
            client_order_id="mw-analytics-recompute",
            exchange_name="binance",
            symbol="LINK/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state=PlacementIntentState.FILLED.value,
        )
        unsellable_record = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "LINK/USDC",
                "amount": 0.1,
                "cost": 1.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "LINK/USDC",
            unsellable_record,
            partial_amount=0.9,
            partial_proceeds=9.9,
            closed_trade_payload={
                "symbol": "LINK/USDC",
                "amount": 0.9,
                "cost": 9.0,
                "profit": 0.9,
                "open_date": (now - timedelta(hours=1)).isoformat(),
                "close_date": now.isoformat(),
            },
            placement_operation_id="int-analytics-recompute",
        )

        fresh = await analytics.get_overview()
        assert fresh["summary"]["total_trades"] == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_keeps_rejected_intent_audit_only(
    tmp_path,
) -> None:
    """A rejected TP fallback archives without marking its intent persisted.

    Executed-order ids still go through the state checks: passing the
    rejected id as an executed placement, or an audit id that is not a
    rejection, rolls the whole archive back.
    """
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-audit-only.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=10.0,
            fee=0.0,
            precision=8,
            amount=1.0,
            amount_fee=0.0,
            price=10.0,
            symbol="LINK/USDC",
            orderid="buy-unsellable-audit",
            bot="audit_test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-unsellable-audit",
        )
        await model.OpenTrades.create(
            symbol="LINK/USDC",
            deal_id="deal-unsellable-audit",
            amount=1.0,
            cost=10.0,
            execution_history_complete=True,
        )
        rejected = await model.PlacementIntent.create(
            operation_id="tp-min-notional-rejected",
            client_order_id="mw-tp-min-notional-rejected",
            exchange_name="binance",
            symbol="LINK/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.REJECTED.value,
            reason_code="minimum_notional",
            deal_id="deal-unsellable-audit",
        )
        await model.PlacementIntent.create(
            operation_id="tp-min-notional-accepted",
            client_order_id="mw-tp-min-notional-accepted",
            exchange_name="binance",
            symbol="LINK/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.ACCEPTED.value,
            deal_id="deal-unsellable-audit",
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "LINK/USDC",
                "amount": 1.0,
                "cost": 10.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )

        with pytest.raises(ValueError, match="Cannot mark placement"):
            await persistence_module.persist_unsellable_remainder(
                "LINK/USDC",
                payload,
                placement_operation_id="tp-min-notional-rejected",
            )
        with pytest.raises(ValueError, match="audit-only placement"):
            await persistence_module.persist_unsellable_remainder(
                "LINK/USDC",
                payload,
                audit_only_operation_ids=["tp-min-notional-accepted"],
            )
        with pytest.raises(ValueError, match="audit-only placement"):
            await persistence_module.persist_unsellable_remainder(
                "LINK/USDC",
                payload,
                audit_only_operation_ids=["missing-audit-id"],
            )
        with pytest.raises(ValueError, match="Audit-only placements cannot"):
            await persistence_module.persist_unsellable_remainder(
                "LINK/USDC",
                payload,
                placement_operation_id="tp-min-notional-rejected",
                audit_only_operation_ids=["tp-min-notional-rejected"],
            )
        assert await model.OpenTrades.filter(symbol="LINK/USDC").count() == 1
        assert await model.Trades.filter(symbol="LINK/USDC").count() == 1
        assert await model.UnsellableTrades.all().count() == 0

        await persistence_module.persist_unsellable_remainder(
            "LINK/USDC",
            payload,
            partial_amount=0.0,
            partial_proceeds=0.0,
            audit_only_operation_ids=["tp-min-notional-rejected"],
        )

        assert await model.Trades.all().count() == 0
        assert await model.OpenTrades.all().count() == 0
        assert await model.TradeExecutions.all().count() == 0
        archived = await model.UnsellableTrades.all().first()
        assert archived is not None
        assert archived.deal_id == "deal-unsellable-audit"
        assert archived.amount == pytest.approx(1.0)
        assert archived.unsellable_reason == "minimum_notional"
        await rejected.refresh_from_db()
        assert rejected.state == PlacementIntentState.REJECTED.value
        assert rejected.reason_code == "minimum_notional"

        # Exactly once: with the open trade gone, a repeat archive is
        # refused instead of inventing a new deal id.
        with pytest.raises(ValueError, match="without an open trade"):
            await persistence_module.persist_unsellable_remainder(
                "LINK/USDC",
                payload,
                audit_only_operation_ids=["tp-min-notional-rejected"],
            )
        assert await model.UnsellableTrades.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_minimum_notional_archive_retries_once_after_precommit_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed archive leaves the deal open; a fresh lifecycle retries once.

    The retry only re-checks the minimum-notional fallback (the stub
    never places an order), so no sell is resubmitted and no partial
    accounting is booked.
    """
    import model
    from service.dca.order_lifecycle import DcaOrderLifecycle
    from tortoise.exceptions import OperationalError

    db_path = tmp_path / "min-notional-retry.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    await model.Trades.create(
        timestamp="1773580000000",
        ordersize=3.185,
        fee=0.001,
        precision=3,
        amount=490.0,
        amount_fee=0.0,
        price=0.0065,
        symbol="RETRY/USDC",
        orderid="oid-min-notional-retry",
        bot="asap_RETRY/USDC",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
        deal_id="deal-min-notional-retry",
    )
    await model.OpenTrades.create(
        symbol="RETRY/USDC",
        deal_id="deal-min-notional-retry",
        so_count=0,
        amount=490.0,
        cost=3.185,
        current_price=0.0065,
        avg_price=0.0065,
        open_date="1773580000000",
    )

    state: dict[str, bool] = {"fail_archive": True}
    original_retry = persistence_module.run_sqlite_write_with_retry

    async def fail_archive_when_enabled(operation: Any, description: str) -> Any:
        if state["fail_archive"] and "unsellable remainder" in description:
            raise OperationalError("injected archive failure")
        return await original_retry(operation, description)

    monkeypatch.setattr(
        persistence_module, "run_sqlite_write_with_retry", fail_archive_when_enabled
    )

    submit_calls = 0

    async def minimum_notional_limit_sell(order: dict[str, Any], _config: dict) -> dict:
        nonlocal submit_calls
        submit_calls += 1
        return {
            "requires_market_fallback": True,
            "fallback_reason": "minimum_notional",
            "symbol": order["symbol"],
            "remaining_amount": order["total_amount"],
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "unsellable_min_notional": 5.0,
            "unsellable_estimated_notional": 3.185,
        }

    async def fake_close() -> None:
        return None

    async def fake_notify(_event_type: str, _payload: dict, _config: dict) -> None:
        return None

    def wire(lifecycle: DcaOrderLifecycle) -> None:
        monkeypatch.setattr(
            lifecycle.exchange, "place_spot_limit_sell", minimum_notional_limit_sell
        )
        monkeypatch.setattr(lifecycle.exchange, "close", fake_close)
        monkeypatch.setattr(lifecycle.monitoring, "notify_trade", fake_notify)

    order = {
        "symbol": "RETRY/USDC",
        "total_amount": 490.0,
        "limit_price": 0.0065,
        "sell_reason": "take_profit_prearm",
    }
    config = {"exchange": "binance", "dry_run": True}
    try:
        lifecycle = DcaOrderLifecycle()
        wire(lifecycle)
        assert await lifecycle.arm_tp_limit_order(dict(order), config) is False
        assert await model.OpenTrades.filter(symbol="RETRY/USDC").count() == 1
        assert await model.Trades.filter(symbol="RETRY/USDC").count() == 1
        assert await model.UnsellableTrades.all().count() == 0
        assert await model.TradeExecutions.all().count() == 0
        assert await model.ClosedTrades.all().count() == 0
    finally:
        await Tortoise.close_connections()

    # Restart: fresh lifecycle on the same database, archive now allowed.
    state["fail_archive"] = False
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    try:
        lifecycle = DcaOrderLifecycle()
        wire(lifecycle)
        assert await lifecycle.arm_tp_limit_order(dict(order), config) is False
        assert submit_calls == 2
        assert await model.Trades.all().count() == 0
        assert await model.OpenTrades.all().count() == 0
        assert await model.TradeExecutions.all().count() == 0
        archived = await model.UnsellableTrades.all()
        assert len(archived) == 1
        assert archived[0].deal_id == "deal-min-notional-retry"
        assert archived[0].amount == pytest.approx(490.0)
        assert archived[0].unsellable_reason == "minimum_notional"
        intents = await model.PlacementIntent.all()
        assert len(intents) == 2
        assert {intent.state for intent in intents} == {"rejected"}
        assert {intent.reason_code for intent in intents} == {"minimum_notional"}
    finally:
        await Tortoise.close_connections()


# Value: protects=an audit-only id must belong to the symbol being archived;
# fails_when=a REJECTED intent for another symbol is accepted as audit
# evidence; why_new=wrong-symbol case was not covered by the audit-only tests;
# seam=none; no_claim=temporary SQLite, same shape as the audit-only test
@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_audit_only_for_other_symbol(
    tmp_path,
) -> None:
    """A rejected intent for a different symbol is not audit-only evidence here."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-audit-wrong-symbol.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="LINK/USDC",
            deal_id="deal-wrong-symbol",
            amount=1.0,
            cost=10.0,
            execution_history_complete=True,
        )
        await model.PlacementIntent.create(
            operation_id="tp-rejected-other-symbol",
            client_order_id="mw-tp-rejected-other-symbol",
            exchange_name="binance",
            symbol="OTHER/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.REJECTED.value,
            reason_code="minimum_notional",
            deal_id="deal-other",
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "LINK/USDC",
                "amount": 1.0,
                "cost": 10.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )

        with pytest.raises(ValueError, match="different symbol"):
            await persistence_module.persist_unsellable_remainder(
                "LINK/USDC",
                payload,
                audit_only_operation_ids=["tp-rejected-other-symbol"],
            )
        assert await model.OpenTrades.filter(symbol="LINK/USDC").count() == 1
        assert await model.UnsellableTrades.all().count() == 0
    finally:
        await Tortoise.close_connections()


# Value: protects=repair resolutions and audit-only placements are mutually
# exclusive and the guard fires before any transaction work; fails_when=both
# are accepted together; why_new=combination guard was untested; seam=none;
# no_claim=no DB needed, the guard precedes all persistence work
@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_resolution_with_audit_only() -> (
    None
):
    from service.orders.placement.intents import QuarantineResolution

    resolution = QuarantineResolution(
        operation_id="op-repair",
        request_json="{}",
        symbol="LINK/USDC",
        action="limit_sell",
        exchange_name="binance",
        exchange_order_id=None,
        expected_exchange_order_id=None,
        client_order_id=None,
        deal_id="deal-repair",
        base_buy=False,
        execution_scope="scope",
        config_provider=lambda: {"exchange": "binance", "dry_run": True},
        reason_code="operator_repair",
        result={},
    )
    payload: UnsellableTradePersistenceRecord = cast(
        UnsellableTradePersistenceRecord,
        {
            "symbol": "LINK/USDC",
            "amount": 1.0,
            "cost": 10.0,
            "unsellable_reason": "minimum_notional",
            "unsellable_min_notional": 1e30,
            "reference_price": 1.0,
        },
    )

    # The guard fires before any transaction work, so no DB is needed.
    with pytest.raises(ValueError, match="Repair resolution cannot combine"):
        await persistence_module.persist_unsellable_remainder(
            "LINK/USDC",
            payload,
            audit_only_operation_ids=["tp-rejected"],
            resolution=resolution,
        )


# Value: protects=audit-only ids are normalized (strip/dedupe/drop blanks)
# and one-shot iterables are materialized once for overlap, validation and
# PERSISTED marking; fails_when=a generator is consumed early or un-stripped
# audit ids reach validation; why_new=generator/normalization path untested;
# seam=none; no_claim=temporary SQLite database
@pytest.mark.asyncio
async def test_persist_unsellable_remainder_materializes_and_normalizes_ids(
    tmp_path,
) -> None:
    """Generator inputs with duplicates/whitespace archive exactly once."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-audit-generators.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="LINK/USDC",
            deal_id="deal-audit-generators",
            amount=1.0,
            cost=10.0,
            execution_history_complete=True,
        )
        rejected = await model.PlacementIntent.create(
            operation_id="tp-rejected-dup",
            client_order_id="mw-tp-rejected-dup",
            exchange_name="binance",
            symbol="LINK/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.REJECTED.value,
            reason_code="minimum_notional",
            deal_id="deal-audit-generators",
        )
        accepted = await model.PlacementIntent.create(
            operation_id="tp-accepted-exec",
            client_order_id="mw-tp-accepted-exec",
            exchange_name="binance",
            symbol="LINK/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state=PlacementIntentState.ACCEPTED.value,
            deal_id="deal-audit-generators",
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "LINK/USDC",
                "amount": 1.0,
                "cost": 10.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )

        await persistence_module.persist_unsellable_remainder(
            "LINK/USDC",
            payload,
            placement_operation_ids=(
                operation_id for operation_id in ["tp-accepted-exec"]
            ),
            audit_only_operation_ids=(
                operation_id
                for operation_id in ["  tp-rejected-dup ", "tp-rejected-dup", "", "   "]
            ),
        )

        assert await model.OpenTrades.all().count() == 0
        assert await model.UnsellableTrades.all().count() == 1
        await rejected.refresh_from_db()
        assert rejected.state == PlacementIntentState.REJECTED.value
        await accepted.refresh_from_db()
        assert accepted.state == PlacementIntentState.PERSISTED.value
    finally:
        await Tortoise.close_connections()


async def _seed_buy_and_open_trade(tmp_path, *, bought: float, open_amount: float):
    """Seed one buy ledger row and an open trade (amount may be stale)."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-guard.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    await model.Trades.create(
        timestamp="1773580000000",
        ordersize=bought * 10.0,
        fee=0.0,
        precision=3,
        amount=bought,
        amount_fee=0.0,
        price=10.0,
        symbol="GUARD/USDC",
        orderid="buy-guard",
        bot="guard_test",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
        deal_id="deal-guard",
    )
    await model.OpenTrades.create(
        symbol="GUARD/USDC",
        deal_id="deal-guard",
        amount=open_amount,
        cost=open_amount * 10.0,
        execution_history_complete=True,
    )


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_over_reported_inventory(
    tmp_path,
) -> None:
    # Value: protects=the inventory guard is two-sided; fails_when=an
    # over-reported remainder (actual > expected) archives and deletes the
    # trade rows; why_new=only under-reporting was tested; seam=none;
    # no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1.0, open_amount=1.0)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 1.5,
                "cost": 15.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
        assert await model.UnsellableTrades.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_accepts_precision_rounded_inventory(
    tmp_path,
) -> None:
    # Value: protects=exchange precision rounding (1.2345 -> 1.234) does
    # not block a legitimate dust archive; fails_when=the tolerance is
    # tighter than one lot step; why_new=rounding case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1.2345, open_amount=1.2345)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 1.234,
                "cost": 12.34,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, lot_step=0.001
        )
        assert await model.OpenTrades.all().count() == 0
        assert await model.UnsellableTrades.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_stale_amount_beyond_lot_step(
    tmp_path,
) -> None:
    # Value: protects=a stale OpenTrades amount beyond two lot steps is
    # rejected against the ledger, not archived at the stale value;
    # fails_when=the guard trusts the snapshot; why_new=stale-amount
    # case untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1.0, open_amount=0.995)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.995,
                "cost": 9.95,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.UnsellableTrades.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rewrites_cost_from_ledger(
    tmp_path,
) -> None:
    # Value: protects=accepted archives carry ledger-proportional costs,
    # not a stale OpenTrades cost; fails_when=payload cost 12.0 is
    # archived for a 12.345 ledger cost; why_new=stale-cost rewrite
    # untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1.2345, open_amount=1.2345)
    open_trade = await model.OpenTrades.get(symbol="GUARD/USDC")
    open_trade.cost = 12.0
    await open_trade.save()
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 1.234,
                "cost": 12.34,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, lot_step=0.001
        )
        archived = await model.UnsellableTrades.all()
        assert len(archived) == 1
        assert archived[0].amount == pytest.approx(1.2345)
        assert archived[0].cost == pytest.approx(12.345)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_one_step_balance_cap(
    tmp_path,
) -> None:
    # Value: protects=a free-balance cap one lot step below the expected
    # remainder is not precision rounding; fails_when=a step tolerance
    # accepts 0.499 for 0.500; why_new=one-step cap untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=0.5, open_amount=0.5)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.499,
                "cost": 4.99,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_snaps_fee_drift_to_lot_boundary(
    tmp_path,
) -> None:
    # Value: protects=fee-subtraction drift in the operands (0.3 - 0.0003
    # stored as 0.29969999999999997) does not let a 6-lot balance cap
    # pass when the true remainder is 7 lots worth 5.25 at the reference
    # price (minimum notional 5); fails_when=the snap is bounded only by
    # ulp(units) and the floor candidate accepts the cap; seam=none;
    # no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(
        tmp_path, bought=0.29969999999999997, open_amount=0.29969999999999997
    )
    try:
        await model.OpenTrades.filter(symbol="GUARD/USDC").update(
            sold_amount=0.29963, sold_proceeds=2247.225
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.00006,
                "cost": 0.0006,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 5.0,
                "reference_price": 75000.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, lot_step=0.00001
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_counts_csv_rows_without_deal_id(
    tmp_path,
) -> None:
    # Value: protects=CSV-imported Trades rows (no deal_id) count toward
    # bought inventory once a safety buy sets a deal; fails_when=a
    # deal-scoped sum sees only the 2-unit safety buy and accepts a
    # 2-unit remainder for a 100-unit position; why_new=CSV case
    # untested; seam=none; no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-csv.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=980.0,
            fee=0.0,
            precision=3,
            amount=98.0,
            amount_fee=0.0,
            price=10.0,
            symbol="CSV/USDC",
            orderid="csv-signal-CSV-1773580000000-0",
            bot="csv_signal",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id=None,
        )
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=20.0,
            fee=0.0,
            precision=3,
            amount=2.0,
            amount_fee=0.0,
            price=10.0,
            symbol="CSV/USDC",
            orderid="so-1",
            bot="asap_CSV/USDC",
            ordertype="market",
            baseorder=False,
            safetyorder=True,
            order_count=1,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-csv",
        )
        await model.OpenTrades.create(
            symbol="CSV/USDC",
            deal_id="deal-csv",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "CSV/USDC",
                "amount": 2.0,
                "cost": 20.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("CSV/USDC", payload)
        assert await model.OpenTrades.filter(symbol="CSV/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_uses_finest_stored_precision(
    tmp_path,
) -> None:
    # Value: protects=the lot step comes from the finest stored
    # precision, so a precision-0 row does not impose a whole-unit
    # step on a fractional remainder; fails_when=min precision is
    # used and 2.5 matches neither floor nor round candidate at
    # step 1; why_new=mixed-precision CSV case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-precision.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=20.0,
            fee=0.0,
            precision=0,
            amount=2.0,
            amount_fee=0.0,
            price=10.0,
            symbol="PREC/USDC",
            orderid="csv-precision-0",
            bot="csv_signal",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id=None,
        )
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=5.0,
            fee=0.0,
            precision=1,
            amount=0.5,
            amount_fee=0.0,
            price=10.0,
            symbol="PREC/USDC",
            orderid="csv-precision-1",
            bot="csv_signal",
            ordertype="market",
            baseorder=False,
            safetyorder=True,
            order_count=1,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id=None,
        )
        await model.OpenTrades.create(
            symbol="PREC/USDC",
            deal_id=None,
            amount=2.5,
            cost=25.0,
            execution_history_complete=True,
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "PREC/USDC",
                "amount": 2.5,
                "cost": 25.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder("PREC/USDC", payload)
        assert await model.OpenTrades.all().count() == 0
        assert await model.UnsellableTrades.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_cap_within_two_percent(
    tmp_path,
) -> None:
    # Value: protects=precision tolerance is lot-step aware, so a
    # free-balance cap (99 of 100, precision 3) is rejected; fails_when
    # =a relative tolerance accepts the cap; why_new=cap-within-2% case
    # untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=100.0, open_amount=100.0)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 99.0,
                "cost": 990.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


async def _seed_buy_without_precision(tmp_path, *, bought: float) -> None:
    """Seed one buy ledger row with no usable stored precision."""
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-no-precision.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    await model.Trades.create(
        timestamp="1773580000000",
        ordersize=bought * 10.0,
        fee=0.0,
        precision=None,
        amount=bought,
        amount_fee=0.0,
        price=10.0,
        symbol="GUARD/USDC",
        orderid="buy-guard",
        bot="guard_test",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
        deal_id="deal-guard",
    )
    await model.OpenTrades.create(
        symbol="GUARD/USDC",
        deal_id="deal-guard",
        amount=bought,
        cost=bought * 10.0,
        execution_history_complete=True,
    )


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_cap_without_step_evidence(
    tmp_path,
) -> None:
    # Value: protects=with no threaded lot step and no usable stored
    # precision, only an exact remainder is distinguishable from a
    # free-balance cap (99 of 100); fails_when=a percentage tolerance
    # archives the whole position on the capped report; why_new=
    # no-step-evidence case untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_without_precision(tmp_path, bought=100.0)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 99.0,
                "cost": 990.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_accepts_exact_without_step_evidence(
    tmp_path,
) -> None:
    # Value: protects=an exact remainder still archives when no lot-step
    # evidence exists; fails_when=failing closed on every no-step
    # archive strands genuinely unsellable remainders; why_new=
    # no-step-evidence positive case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await _seed_buy_without_precision(tmp_path, bought=100.0)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 100.0,
                "cost": 1000.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 0
        assert await model.UnsellableTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_cap_below_subnanounit_lot(
    tmp_path,
) -> None:
    # Value: protects=the lot-step acceptance tolerance stays below one
    # lot, so a cap five 1e-10 lots below the expected remainder is
    # rejected even though it sits inside a fixed 1e-9 band; fails_when=
    # the absolute tolerance accepts the capped report; why_new=
    # sub-nanounit step case untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=100.0, open_amount=100.0)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 100.0 - 5e-10,
                "cost": 1000.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, lot_step=1e-10
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_cap_with_precision_zero_only(
    tmp_path,
) -> None:
    # Value: protects=a whole-unit recorded amount (precision 0, e.g. a
    # CSV "2") is not lot-step evidence, so a free-balance-capped
    # report (1.0 of an expected 1.8) is rejected instead of being
    # accepted as whole-unit rounding; fails_when=the precision-0
    # fallback infers a step of 1.0 and floors the cap through;
    # why_new=precision-zero-only case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-precision-zero.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=20.0,
            fee=0.0,
            precision=0,
            amount=2.0,
            amount_fee=0.0,
            price=10.0,
            symbol="GUARD/USDC",
            orderid="buy-guard",
            bot="csv_signal",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-guard",
        )
        await model.OpenTrades.create(
            symbol="GUARD/USDC",
            deal_id="deal-guard",
            amount=2.0,
            cost=20.0,
            sold_amount=0.2,
            sold_proceeds=2.0,
            execution_history_complete=True,
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 1.0,
                "cost": 10.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_market_recovery_with_armed_tp(
    tmp_path,
) -> None:
    # Value: protects=market-sell recovery supplies no TP id, so an
    # armed TP on the open trade blocks archival instead of deleting
    # its tracking; fails_when=the TP check only fires when a TP id
    # is supplied; why_new=market-recovery armed-TP case untested;
    # seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1.0, open_amount=1.0)
    try:
        open_trade = await model.OpenTrades.get(symbol="GUARD/USDC")
        open_trade.tp_limit_order_id = "tp-live"
        await open_trade.save()
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 1.0,
                "cost": 10.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="cannot clear a different TP"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, recovery_deal_id="deal-guard"
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
        assert await model.UnsellableTrades.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_cap_with_historical_precision_only(
    tmp_path,
) -> None:
    # Value: protects=historical purchase precision (CSV "1.2", precision
    # 1) is not exchange lot-step evidence, so a free-balance-capped
    # report (1.10 of an expected 1.15) is rejected without a threaded
    # lot_step; fails_when=stored precision infers a 0.1 step and floors
    # the cap through; why_new=precision-1 cap case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-historical-precision.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=12.0,
            fee=0.0,
            precision=1,
            amount=1.2,
            amount_fee=0.0,
            price=10.0,
            symbol="GUARD/USDC",
            orderid="buy-guard",
            bot="csv_signal",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-guard",
        )
        await model.OpenTrades.create(
            symbol="GUARD/USDC",
            deal_id="deal-guard",
            amount=1.2,
            cost=12.0,
            sold_amount=0.05,
            sold_proceeds=0.5,
            execution_history_complete=True,
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 1.10,
                "cost": 11.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_subnanounit_cap_without_step(
    tmp_path,
) -> None:
    # Value: protects=sub-nanounit inventory is not swallowed by an
    # absolute 1e-9 tolerance; fails_when=a fixed 1e-9 band accepts a
    # report covering only 40% of a 1.5e-9 position; why_new=sub-nanounit
    # cap case untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1.5e-9, open_amount=1.5e-9)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 6e-10,
                "cost": 6e-9,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_one_unit_cap_at_large_balance(
    tmp_path,
) -> None:
    # Value: protects=the no-lot-step exact tolerance stays at
    # floating-point error scale; fails_when=a 1e-9 relative band
    # allows a whole-unit cap on a 1e9 position (999,999,999 of
    # 1,000,000,000); why_new=large-balance cap case untested;
    # seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1e9, open_amount=1e9)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 999_999_999.0,
                "cost": 9_999_999_990.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_one_unit_cap_at_trillion_balance(
    tmp_path,
) -> None:
    # Value: protects=the no-lot-step exact tolerance is bounded by
    # float representation error; fails_when=a fixed relative band
    # (1e-12) allows a whole-unit cap on a 1e12 position
    # (999,999,999,999 of 1,000,000,000,000); why_new=trillion-scale
    # cap case untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1e12, open_amount=1e12)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 999_999_999_999.0,
                "cost": 9_999_999_999_990.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_preserves_fractional_lot_at_large_scale(
    tmp_path,
) -> None:
    # Value: protects=lot-boundary snapping stays at float error
    # scale; fails_when=a relative snap band (1e-12 of 1e12 lots)
    # reaches one whole lot and erases a genuine 0.4-lot fraction
    # from the restored remainder; why_new=large-scale fractional
    # lot case untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(
        tmp_path, bought=10000.000000004, open_amount=10000.000000004
    )
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 10000.0,
                "cost": 100000.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, lot_step=1e-8
        )
        archived = await model.UnsellableTrades.get(symbol="GUARD/USDC")
        assert archived.amount == pytest.approx(10000.000000004)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rederives_cost_without_ledger(
    tmp_path,
) -> None:
    # Value: protects=no-ledger remainder cost is re-derived from
    # the reconciled quantity and open-trade average; fails_when=
    # the caller's cost (derived from lagging booked sold_amount)
    # is kept and realized profit is overstated; why_new=lagging
    # bookkeeping no-ledger cost case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-no-ledger-cost.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="GUARD/USDC",
            deal_id="deal-noledger-cost",
            amount=100.0,
            cost=1000.0,
            sold_amount=90.0,
            sold_proceeds=900.0,
            execution_history_complete=True,
        )
        await model.TradeExecutions.create(
            deal_id="deal-noledger-cost",
            symbol="GUARD/USDC",
            side="sell",
            role="tp_sell",
            timestamp="1773580001000",
            price=10.0,
            amount=91.0,
            ordersize=910.0,
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 8.0,
                "cost": 90.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, partial_amount=1.0, partial_proceeds=10.0
        )
        archived = await model.UnsellableTrades.get(symbol="GUARD/USDC")
        assert archived.amount == pytest.approx(8.0)
        assert archived.cost == pytest.approx(80.0)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_does_not_snap_material_sold_drift(
    tmp_path,
) -> None:
    # Value: protects=execution-vs-booked sold reconciliation stays
    # at float error scale; fails_when=a 1e-9 relative snap discards
    # 0.5 units of booked sales at 1e9 scale and archives on the
    # execution total; why_new=large-scale sold-drift case untested;
    # seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(
        tmp_path, bought=1_000_000_001.6, open_amount=1_000_000_001.6
    )
    open_trade = await model.OpenTrades.get(symbol="GUARD/USDC")
    open_trade.sold_amount = 1_000_000_000.5
    open_trade.sold_proceeds = 10_000_000_005.0
    await open_trade.save()
    await model.TradeExecutions.create(
        deal_id="deal-guard",
        symbol="GUARD/USDC",
        side="sell",
        role="tp_sell",
        timestamp="1773580001000",
        price=10.0,
        amount=1_000_000_000.0,
        ordersize=10_000_000_000.0,
    )
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 1.6,
                "cost": 16.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_accepts_lot_step_above_one(
    tmp_path,
) -> None:
    # Value: protects=exchange-confirmed lot steps above one unit
    # (e.g. a ten-unit increment) authorize rounded archival;
    # fails_when=the guard caps steps at 1 and rejects a valid
    # whole-increment truncation; why_new=step-above-one case
    # untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=105.0, open_amount=105.0)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 100.0,
                "cost": 1000.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, lot_step=10.0
        )
        archived = await model.UnsellableTrades.get(symbol="GUARD/USDC")
        assert archived.amount == pytest.approx(105.0)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_values_executable_quantity(
    tmp_path,
) -> None:
    # Value: protects=genuine dust whose executable quantity is
    # below the minimum archives; fails_when=the recheck values
    # the full restored inventory (0.29 at 20 = 5.8) and refuses
    # archival forever; why_new=executable-quantity case untested;
    # seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=0.29, open_amount=0.29)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.2,
                "cost": 2.9,
                "current_price": 10.0,
                "reference_price": 20.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 5.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, lot_step=0.1
        )
        archived = await model.UnsellableTrades.get(symbol="GUARD/USDC")
        assert archived.amount == pytest.approx(0.29)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_exact_minimum_boundary(
    tmp_path,
) -> None:
    # Value: protects=the minimum-notional recheck compares in
    # decimal arithmetic; fails_when=float 0.3 * 100 lands below
    # 30 and archives a position exactly at the minimum; why_new=
    # exact-boundary case untested; seam=none; no_claim=temporary
    # SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=0.3, open_amount=0.3)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.3,
                "cost": 3.0,
                "current_price": 10.0,
                "reference_price": 100.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 30.0,
            },
        )
        with pytest.raises(ValueError, match="sellable at the reference price"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, lot_step=0.1
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_missing_minimum_notional(
    tmp_path,
) -> None:
    # Value: protects=non-precision unsellable archival without a
    # minimum notional (e.g. a filter-failure flag) fails closed;
    # fails_when=the recheck skips verification when
    # unsellable_min_notional is absent and deletes the open
    # position; why_new=missing-minimum case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=0.3, open_amount=0.3)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.3,
                "cost": 3.0,
                "current_price": 10.0,
                "reference_price": 100.0,
                "unsellable_reason": "minimum_notional",
            },
        )
        with pytest.raises(ValueError, match="without a minimum notional"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, lot_step=0.1
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_reconciles_closed_summary_without_ledger(
    tmp_path,
) -> None:
    # Value: protects=positions backed solely by OpenTrades still
    # reconcile realized sales into the closed summary before deletion;
    # fails_when=the reconciliation is gated on a buy ledger and the
    # summary keeps the stale booked sold amount (9 instead of 9.1);
    # why_new=no-ledger closed-summary case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-no-ledger-summary.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="GUARD/USDC",
            deal_id="deal-noledger",
            amount=10.0,
            cost=100.0,
            sold_amount=9.0,
            sold_proceeds=90.0,
            execution_history_complete=True,
        )
        await model.TradeExecutions.create(
            deal_id="deal-noledger",
            symbol="GUARD/USDC",
            side="sell",
            role="tp_sell",
            timestamp="1773580001000",
            price=10.0,
            amount=9.1,
            ordersize=91.1,
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.9,
                "cost": 9.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC",
            payload,
            closed_trade_payload=cast(
                dict,
                {
                    "symbol": "GUARD/USDC",
                    "amount": 9.0,
                    "cost": 90.0,
                    "profit": 0.0,
                },
            ),
        )
        closed = await model.ClosedTrades.get(symbol="GUARD/USDC")
        assert closed.amount == pytest.approx(9.1)
        assert closed.cost == pytest.approx(91.0)
        assert closed.profit == pytest.approx(0.1)
        assert await model.OpenTrades.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_accepts_floor_lot_below_subnanounit(
    tmp_path,
) -> None:
    # Value: protects=a remainder floored to the nearest lot step still
    # archives for sub-nanounit steps; fails_when=bounding the tolerance
    # below one lot rejects legitimate exchange rounding; why_new=
    # sub-nanounit floor case untested; seam=none; no_claim=temporary SQLite
    import model

    # Expected remainder sits half a lot above 100.0; the exchange
    # would floor it to 100.0, which the guard must accept.
    await _seed_buy_and_open_trade(
        tmp_path, bought=100.00000000005, open_amount=100.00000000005
    )
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 100.0,
                "cost": 1000.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, lot_step=1e-10
        )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 0
        assert await model.UnsellableTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_restores_amount_without_ledger(
    tmp_path,
) -> None:
    # Value: protects=an OpenTrades-only position (no buy ledger rows)
    # archives the full expected remainder when the exchange rounds
    # the report down to a lot step; fails_when=the rounded-down
    # reported amount is archived and the difference is lost from
    # inventory accounting; why_new=no-ledger rounding case untested;
    # seam=none; no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-no-ledger.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(
            symbol="GUARD/USDC",
            deal_id="deal-guard",
            amount=1.09,
            cost=10.9,
            execution_history_complete=True,
        )
        # The caller derives the full remainder cost from the open
        # trade (10.9 for 1.09 units) even when the exchange reports
        # the amount rounded down to 1.0; the archive must restore
        # the amount without rescaling the cost.
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 1.0,
                "cost": 10.9,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, lot_step=0.1
        )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 0
        archived = await model.UnsellableTrades.get(symbol="GUARD/USDC")
        assert archived.amount == pytest.approx(1.09)
        assert archived.cost == pytest.approx(10.9)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_uses_ledger_when_open_amount_stale(
    tmp_path,
) -> None:
    # Value: protects=the guard derives bought inventory from the Trades
    # ledger, not a stale OpenTrades.amount (safety buys lag statistics
    # refresh); fails_when=stale amount 2.0 lets a 2-unit remainder archive
    # a 100-unit ledger position; why_new=safety-buy-before-refresh case
    # untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=100.0, open_amount=2.0)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 2.0,
                "cost": 20.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder("GUARD/USDC", payload)
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
        assert await model.Trades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_aligns_closed_amount_with_proceeds(
    tmp_path,
) -> None:
    # Value: protects=when booked executions exceed booked sold_amount by
    # up to the 2% tolerance, the closed record's amount and tp_price use
    # the same authoritative totals as the recomputed cost/profit;
    # fails_when=amount stays at the booked 90 while proceeds use 91
    # executed units, leaving 99 of 100 units accounted for; why_new=
    # within-tolerance stale-bookkeeping case untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=100.0, open_amount=100.0)
    open_trade = await model.OpenTrades.get(symbol="GUARD/USDC")
    open_trade.sold_amount = 90.0
    open_trade.sold_proceeds = 900.0
    await open_trade.save()
    await model.TradeExecutions.create(
        deal_id="deal-guard",
        symbol="GUARD/USDC",
        side="sell",
        role="tp_sell",
        timestamp="1773580001000",
        price=10.0,
        amount=91.0,
        ordersize=910.0,
    )
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 8.0,
                "cost": 80.0,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC",
            payload,
            partial_amount=1.0,
            partial_proceeds=11.0,
            closed_trade_payload={
                "symbol": "GUARD/USDC",
                "amount": 90.0,
                "tp_price": 10.0,
                "cost": 900.0,
                "profit": 0.0,
            },
        )
        closed = await model.ClosedTrades.get(symbol="GUARD/USDC")
        assert closed.amount == pytest.approx(92.0)
        assert closed.tp_price == pytest.approx(921.0 / 92.0)
        assert closed.profit == pytest.approx(1.0)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_cap_at_exact_step_boundary(
    tmp_path,
) -> None:
    # Value: protects=the lot-step floor uses exact decimal
    # arithmetic, so a remainder one step below an exact multiple
    # of the step is a balance cap, not rounding; fails_when=binary
    # float division lands just below 1000.0 / 1e-5 and the floor
    # candidate becomes 999.99999, accepting the cap; why_new=float
    # boundary untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1000.0, open_amount=1000.0)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 999.99999,
                "cost": 9999.9999,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, lot_step=0.00001
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_rejects_cap_after_float_subtraction(
    tmp_path,
) -> None:
    # Value: protects=the expected remainder is derived in decimal
    # arithmetic, so 0.7 bought minus 0.2 sold expects exactly 0.50
    # and a 0.49 free-balance cap is rejected; fails_when=float
    # subtraction yields 0.49999999999999994 and the floor candidate
    # becomes 0.49, accepting the cap; why_new=prior-partial float
    # boundary untested; seam=none; no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=0.7, open_amount=0.7)
    open_trade = await model.OpenTrades.get(symbol="GUARD/USDC")
    open_trade.sold_amount = 0.2
    open_trade.sold_proceeds = 2.0
    await open_trade.save()
    await model.TradeExecutions.create(
        deal_id="deal-guard",
        symbol="GUARD/USDC",
        side="sell",
        role="tp_sell",
        timestamp="1773580001000",
        price=10.0,
        amount=0.2,
        ordersize=2.0,
    )
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.49,
                "cost": 4.9,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, lot_step=0.01
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_sums_executions_in_decimal(
    tmp_path,
) -> None:
    # Value: protects=prior sold is accumulated per execution row in
    # Decimal, so 0.1 + 0.2 expects exactly 0.70 and a 0.69 free-balance
    # cap is rejected; fails_when=a database float SUM yields
    # 0.30000000000000004 and the floor candidate becomes 0.69;
    # why_new=multi-fill float aggregation untested; seam=none;
    # no_claim=temporary SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=1.0, open_amount=1.0)
    open_trade = await model.OpenTrades.get(symbol="GUARD/USDC")
    # Booked totals accumulate in float in production, so the booked
    # total carries binary drift the execution ledger does not.
    open_trade.sold_amount = 0.30000000000000004
    open_trade.sold_proceeds = 3.0
    await open_trade.save()
    for index, amount in enumerate((0.1, 0.2)):
        await model.TradeExecutions.create(
            deal_id="deal-guard",
            symbol="GUARD/USDC",
            side="sell",
            role="tp_sell",
            timestamp=f"1773580001{index}00",
            price=10.0,
            amount=amount,
            ordersize=amount * 10.0,
        )
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.69,
                "cost": 6.9,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, lot_step=0.01
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_snaps_fee_drift_at_lot_boundary(
    tmp_path,
) -> None:
    # Value: protects=a stored amount carrying float drift from fee
    # subtraction (0.3 - 0.0003 is 0.29969999999999997) still expects
    # exactly 0.0007 after a 0.299 sale, so a 0.0006 balance cap is
    # rejected at a 0.0001 lot step; fails_when=the floor candidate
    # inherits the drift and accepts the cap; why_new=fee-drift
    # boundary untested; seam=none; no_claim=temporary SQLite
    import model

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'unsellable-fee-drift.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=2.9969999999999998,
            fee=0.0,
            precision=4,
            amount=0.29969999999999997,
            amount_fee=0.0,
            price=10.0,
            symbol="GUARD/USDC",
            orderid="buy-fee-drift",
            bot="guard_test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-guard",
        )
        await model.OpenTrades.create(
            symbol="GUARD/USDC",
            deal_id="deal-guard",
            amount=0.29969999999999997,
            cost=2.9969999999999998,
            sold_amount=0.299,
            sold_proceeds=2.99,
            execution_history_complete=True,
        )
        await model.TradeExecutions.create(
            deal_id="deal-guard",
            symbol="GUARD/USDC",
            side="sell",
            role="tp_sell",
            timestamp="1773580001000",
            price=10.0,
            amount=0.299,
            ordersize=2.99,
        )
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.0006,
                "cost": 0.006,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        with pytest.raises(ValueError, match="whole sellable inventory"):
            await persistence_module.persist_unsellable_remainder(
                "GUARD/USDC", payload, lot_step=0.0001
            )
        assert await model.OpenTrades.filter(symbol="GUARD/USDC").count() == 1

        payload["amount"] = 0.0007
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, lot_step=0.0001
        )
        archived = await model.UnsellableTrades.all()
        assert len(archived) == 1
        assert archived[0].amount == pytest.approx(0.0007)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_unsellable_remainder_accepts_non_power_of_ten_lot_step(
    tmp_path,
) -> None:
    # Value: protects=a 0.05 lot step rounds 0.19 to 0.15, not to
    # whole decimal places; fails_when=decimal-place conversion
    # floors to 0.10 and accepts a one-lot balance cap; why_new=
    # non-power-of-ten step untested; seam=none; no_claim=temporary
    # SQLite
    import model

    await _seed_buy_and_open_trade(tmp_path, bought=0.19, open_amount=0.19)
    try:
        payload: UnsellableTradePersistenceRecord = cast(
            UnsellableTradePersistenceRecord,
            {
                "symbol": "GUARD/USDC",
                "amount": 0.15,
                "cost": 1.5,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 1e30,
                "reference_price": 1.0,
            },
        )
        await persistence_module.persist_unsellable_remainder(
            "GUARD/USDC", payload, lot_step=0.05
        )
        archived = await model.UnsellableTrades.all()
        assert len(archived) == 1
        assert archived[0].amount == pytest.approx(0.19)
    finally:
        await Tortoise.close_connections()
