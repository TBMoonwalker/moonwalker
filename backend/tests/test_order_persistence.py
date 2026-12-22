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
            {"symbol": "BTC/USDC", "amount": 0.1, "cost": 1.0},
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
            {"symbol": "LINK/USDC", "amount": 0.1, "cost": 1.0},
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
