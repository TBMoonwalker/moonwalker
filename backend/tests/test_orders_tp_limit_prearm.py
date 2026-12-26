"""Tests for proactive TP limit order lifecycle handling."""

from pathlib import Path
from typing import Any

import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle


class _FakeExchange:
    def __init__(self) -> None:
        self.placed_orders: list[dict[str, Any]] = []
        self.cancel_calls: list[tuple[str, str]] = []
        self.closed = False
        self.fetch_status: dict[str, Any] = {
            "status": "open",
            "filled": 0.0,
            "amount": 1.0,
        }
        self.cancel_status: dict[str, Any] = {
            "status": "canceled",
            "filled": 0.0,
            "amount": 1.0,
        }

    async def place_spot_limit_sell(
        self,
        order: dict[str, Any],
        _config: dict[str, Any],
    ) -> dict[str, Any]:
        self.placed_orders.append(order)
        return {
            "id": "tp-limit-1",
            "symbol": order["symbol"],
            "price": order["limit_price"],
            "total_amount": order["total_amount"],
        }

    async def fetch_spot_order(
        self,
        _symbol: str,
        _order_id: str,
        _config: dict[str, Any],
    ) -> dict[str, Any]:
        return dict(self.fetch_status)

    async def cancel_spot_order(
        self,
        symbol: str,
        order_id: str,
        _config: dict[str, Any],
    ) -> dict[str, Any]:
        self.cancel_calls.append((symbol, order_id))
        return dict(self.cancel_status)

    async def close(self) -> None:
        self.closed = True


class _FakeTrades:
    async def get_open_trades_by_symbol(self, symbol: str) -> list[dict[str, Any]]:
        return [{"symbol": symbol, "tp_limit_order_id": "tp-limit-1"}]

    async def get_trades_for_orders(self, symbol: str) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "tp_limit_order_id": "tp-limit-1",
            "total_cost": 100.0,
            "total_amount": 1.0,
            "tp_limit_order_price": 110.0,
            "tp_limit_order_amount": 1.0,
            "current_price": 109.0,
        }

    async def invalidate_trade_caches(self) -> None:
        return None


def _record_tp_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Capture the orders-owned TP-limit writes the lifecycle issues.

    The lifecycle calls the orders persistence functions directly (Phase 4
    #7 ownership); the ledger collaborator is passed only for post-commit
    cache invalidation, so the recorders drop it before assertions.
    """
    arming_calls: list[dict[str, Any]] = []
    cancellation_calls: list[dict[str, Any]] = []

    async def record_arming(symbol: str, **kwargs: Any) -> bool:
        arming_calls.append({"symbol": symbol, **kwargs})
        return True

    async def record_cancellation(
        symbol: str, exchange_status: Any = None, **kwargs: Any
    ) -> bool:
        cancellation_calls.append(
            {"symbol": symbol, "exchange_status": exchange_status, **kwargs}
        )
        return True

    monkeypatch.setattr(
        "service.dca.order_lifecycle.persist_tp_limit_arming", record_arming
    )
    monkeypatch.setattr(
        "service.dca.order_lifecycle.persist_tp_limit_cancellation",
        record_cancellation,
    )
    return arming_calls, cancellation_calls


def _without_trades(collaborator: dict[str, Any]) -> dict[str, Any]:
    """Drop the ledger invalidation collaborator from a recorded call."""
    return {key: value for key, value in collaborator.items() if key != "trades"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_arm_tp_limit_order_places_and_persists_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_trades = _FakeTrades()
    lifecycle.exchange = fake_exchange  # type: ignore[assignment]
    lifecycle.trades = fake_trades  # type: ignore[assignment]
    arming_calls, _ = _record_tp_writes(monkeypatch)

    armed = await lifecycle.arm_tp_limit_order(
        {
            "symbol": "XPL/USDC",
            "total_amount": 1.0,
            "limit_price": 110.0,
        },
        {},
    )

    assert armed is True
    assert fake_exchange.placed_orders[0]["limit_price"] == 110.0
    assert len(arming_calls) == 1
    assert _without_trades(arming_calls[0]) == {
        "symbol": "XPL/USDC",
        "order_id": "tp-limit-1",
        "price": 110.0,
        "amount": 1.0,
    }
    assert fake_exchange.closed is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_arm_tp_limit_order_marks_minimum_notional_remainder_unsellable(
    monkeypatch,
) -> None:
    """Stop retrying a proactive TP order that cannot meet the exchange minimum."""
    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_trades = _FakeTrades()
    lifecycle.exchange = fake_exchange  # type: ignore[assignment]
    lifecycle.trades = fake_trades  # type: ignore[assignment]

    async def minimum_notional_limit_sell(
        order: dict[str, Any],
        _config: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "requires_market_fallback": True,
            "fallback_reason": "minimum_notional",
            "symbol": order["symbol"],
            "remaining_amount": order["total_amount"],
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
        }

    handled: list[dict[str, Any]] = []

    async def record_partial_status(
        order_status: dict[str, Any],
        _config: dict[str, Any],
        **_kwargs: Any,
    ) -> None:
        handled.append(order_status)

    fake_exchange.place_spot_limit_sell = minimum_notional_limit_sell  # type: ignore[method-assign]
    monkeypatch.setattr(
        "service.dca.order_lifecycle.handle_partial_sell_status",
        record_partial_status,
    )

    armed = await lifecycle.arm_tp_limit_order(
        {
            "symbol": "SIGN/USDC",
            "total_amount": 490.0,
            "limit_price": 0.0065,
        },
        {},
    )

    assert armed is False
    assert handled == [
        {
            "type": "partial_sell",
            "symbol": "SIGN/USDC",
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "partial_proceeds": 0.0,
            "remaining_amount": 490.0,
            "unsellable": True,
            "unsellable_reason": "minimum_notional",
            "unsellable_min_notional": None,
            "unsellable_estimated_notional": None,
        }
    ]


@pytest.mark.asyncio
async def test_arm_tp_limit_order_archives_minimum_notional_with_real_finalization(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero-fill minimum-notional rejection archives the remainder once.

    Unlike the recorder test above, finalization, dust handling, and
    persistence run for real against temporary SQLite: the rejected
    intent must stay REJECTED and the archive must commit instead of
    rolling back on a PERSISTED marking attempt.
    """
    import model
    from tortoise import Tortoise

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-min-notional.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.Trades.create(
            timestamp="1773580000000",
            ordersize=3.185,
            fee=0.001,
            precision=3,
            amount=490.0,
            amount_fee=0.0,
            price=0.0065,
            symbol="SIGN/USDC",
            orderid="oid-min-notional",
            bot="asap_SIGN/USDC",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-tp-min-notional",
        )
        await model.OpenTrades.create(
            symbol="SIGN/USDC",
            deal_id="deal-tp-min-notional",
            so_count=0,
            amount=490.0,
            cost=3.185,
            current_price=0.0065,
            avg_price=0.0065,
            open_date="1773580000000",
        )

        lifecycle = DcaOrderLifecycle()
        submit_calls = 0

        async def minimum_notional_limit_sell(
            order: dict[str, Any],
            _config: dict[str, Any],
        ) -> dict[str, Any]:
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

        notified: list[str] = []

        async def fake_notify(event_type: str, _payload: dict, _config: dict) -> None:
            notified.append(event_type)

        monkeypatch.setattr(
            lifecycle.exchange, "place_spot_limit_sell", minimum_notional_limit_sell
        )
        monkeypatch.setattr(lifecycle.exchange, "close", fake_close)
        monkeypatch.setattr(lifecycle.monitoring, "notify_trade", fake_notify)

        armed = await lifecycle.arm_tp_limit_order(
            {
                "symbol": "SIGN/USDC",
                "total_amount": 490.0,
                "limit_price": 0.0065,
                "sell_reason": "take_profit_prearm",
            },
            {"exchange": "binance", "dry_run": True},
        )

        assert armed is False
        assert submit_calls == 1
        intents = await model.PlacementIntent.all()
        assert len(intents) == 1
        assert intents[0].state == "rejected"
        assert intents[0].reason_code == "minimum_notional"
        assert await model.Trades.all().count() == 0
        assert await model.OpenTrades.all().count() == 0
        assert await model.TradeExecutions.all().count() == 0
        assert await model.ClosedTrades.all().count() == 0
        archived = await model.UnsellableTrades.all()
        assert len(archived) == 1
        assert archived[0].deal_id == "deal-tp-min-notional"
        assert archived[0].symbol == "SIGN/USDC"
        assert archived[0].amount == pytest.approx(490.0)
        assert archived[0].cost == pytest.approx(3.185)
        assert archived[0].unsellable_reason == "minimum_notional"
        assert notified == ["trade.unsellable_notional"]
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_cancel_tp_limit_order_clears_persisted_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_trades = _FakeTrades()
    lifecycle.exchange = fake_exchange  # type: ignore[assignment]
    lifecycle.trades = fake_trades  # type: ignore[assignment]
    _, cancellation_calls = _record_tp_writes(monkeypatch)

    canceled = await lifecycle.cancel_tp_limit_order("XPL/USDC", {})

    assert canceled is True
    assert fake_exchange.cancel_calls == [("XPL/USDC", "tp-limit-1")]
    assert [call["symbol"] for call in cancellation_calls] == ["XPL/USDC"]


@pytest.mark.asyncio
async def test_cancel_tp_limit_order_persists_partial_fill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_exchange.cancel_status = {
        "id": "tp-limit-1",
        "symbol": "XPL/USDC",
        "status": "canceled",
        "filled": 0.4,
        "amount": 1.0,
        "average": 111.0,
        "cost": 44.4,
        "timestamp": 1_742_000_000_123,
    }
    fake_trades = _FakeTrades()
    lifecycle.exchange = fake_exchange  # type: ignore[assignment]
    lifecycle.trades = fake_trades  # type: ignore[assignment]
    _, cancellation_calls = _record_tp_writes(monkeypatch)

    canceled = await lifecycle.cancel_tp_limit_order("XPL/USDC", {})

    assert canceled is True
    assert len(cancellation_calls) == 1
    assert _without_trades(cancellation_calls[0]) == {
        "symbol": "XPL/USDC",
        "placement_operation_id": None,
        "exchange_status": fake_exchange.cancel_status,
    }


@pytest.mark.asyncio
async def test_reconcile_tp_limit_order_handles_unsellable_partial_fill(
    monkeypatch,
) -> None:
    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_exchange.fetch_status = {
        "id": "tp-limit-1",
        "symbol": "TWT/USDC",
        "status": "filled",
        "filled": 25.0,
        "amount": 25.0,
    }
    fake_trades = _FakeTrades()
    _, cancellation_calls = _record_tp_writes(monkeypatch)

    async def fake_get_trades_for_orders(symbol: str) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "tp_limit_order_id": "tp-limit-1",
            "total_cost": 11.3412,
            "fee": 0.001,
            "total_amount": 25.9753,
            "sellable_amount": 25.9753,
            "tp_limit_order_price": 0.4414,
            "tp_limit_order_amount": 25.0,
            "current_price": 0.4414,
        }

    fake_trades.get_trades_for_orders = fake_get_trades_for_orders  # type: ignore[assignment]
    lifecycle.exchange = fake_exchange  # type: ignore[assignment]
    lifecycle.trades = fake_trades  # type: ignore[assignment]

    async def fake_build_spot_sell_order_status(
        _payload: dict[str, Any],
        _config: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "type": "partial_sell",
            "symbol": "TWT/USDC",
            "partial_filled_amount": 25.0,
            "partial_avg_price": 0.4414,
            "partial_proceeds": 11.035,
            "remaining_amount": 0.9753,
            "unsellable": True,
            "unsellable_reason": "amount_precision",
        }

    handled: list[dict[str, Any]] = []
    handled_kwargs: list[dict[str, Any]] = []

    async def fake_handle_partial(
        order_status: dict[str, Any],
        _config: dict[str, Any],
        **kwargs: Any,
    ) -> None:
        handled.append(order_status)
        handled_kwargs.append(kwargs)

    fake_exchange.build_spot_sell_order_status = fake_build_spot_sell_order_status  # type: ignore[attr-defined]
    monkeypatch.setattr(
        "service.dca.order_lifecycle.handle_partial_sell_status", fake_handle_partial
    )

    reconciled = await lifecycle.reconcile_tp_limit_order(
        {
            "symbol": "TWT/USDC",
            "tp_limit_order_id": "tp-limit-1",
            "total_cost": 11.3412,
            "fee": 0.001,
            "total_amount": 25.9753,
            "sellable_amount": 25.9753,
            "tp_limit_order_price": 0.4414,
            "tp_limit_order_amount": 25.0,
            "current_price": 0.4414,
        },
        {},
    )

    assert reconciled is True
    assert handled == [
        {
            "type": "partial_sell",
            "symbol": "TWT/USDC",
            "partial_filled_amount": 25.0,
            "partial_avg_price": 0.4414,
            "partial_proceeds": 11.035,
            "remaining_amount": 0.9753,
            "unsellable": True,
            "unsellable_reason": "amount_precision",
        }
    ]
    # The fill consumes the armed TP order, so the atomic partial booking
    # must clear it; a separate cancellation write would be a second
    # transaction over the same fill (and a no-op after the unsellable
    # archive deletes the open trade).
    assert handled_kwargs[0]["tp_order_id_to_clear"] == "tp-limit-1"
    assert cancellation_calls == []


# Value: protects=reconcile drops stale TP metadata when the exchange reports
# the armed order inactive (canceled/expired);
# fails_when=the inactive branch stops issuing the orders-side TP cancellation;
# why_new=the only reconcile test stages a filled order and the cancel tests
# stage an open one, so this branch is never exercised;
# seam=none; no_claim=database atomicity (recorder boundary; persistence is
# covered by test_order_persistence/test_placement_repair).
@pytest.mark.asyncio
async def test_reconcile_tp_limit_order_clears_metadata_for_inactive_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A canceled/expired proactive TP order must drop its stale armed metadata.

    The watcher reconciles an armed TP limit order and the exchange reports it
    inactive; reconcile must hand the cancellation to the orders-side
    persistence (Phase 4 #7 ownership) instead of leaving an armed slot on a
    trade whose TP order no longer exists.
    """
    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_exchange.fetch_status = {
        "id": "tp-limit-1",
        "symbol": "XPL/USDC",
        "status": "canceled",
        "filled": 0.0,
        "amount": 1.0,
    }
    fake_trades = _FakeTrades()
    lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
    lifecycle.trades = fake_trades  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

    async def no_pending() -> list[Any]:
        return []

    lifecycle.placement_intents.list_nonterminal = (  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
        no_pending
    )
    lifecycle.placement_intents.list_action_required = (  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
        no_pending
    )
    _, cancellation_calls = _record_tp_writes(monkeypatch)

    reconciled = await lifecycle.reconcile_tp_limit_order(
        {
            "symbol": "XPL/USDC",
            "tp_limit_order_id": "tp-limit-1",
        },
        {},
    )

    # Nothing filled, so the trade is not closed; reconcile only clears the
    # stale TP metadata and reports False.
    assert reconciled is False
    assert len(cancellation_calls) == 1
    assert cancellation_calls[0]["symbol"] == "XPL/USDC"
    assert cancellation_calls[0]["exchange_status"] == fake_exchange.fetch_status


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["set", "clear"])
@pytest.mark.parametrize("outcome", ["success", "missing", "db_error"])
async def test_tp_metadata_writes_refresh_cached_reads_only_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, outcome: str
) -> None:
    """Public cached reads must reflect committed TP metadata, not failed writes."""
    import model
    import service.orders.contracts.order_persistence as persistence_module
    from service.trades import Trades
    from tortoise import Tortoise
    from tortoise.exceptions import OperationalError

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp_cache.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    trades = Trades()
    reads = 0
    symbol = "CACHE/USDT"
    if outcome != "missing":
        await model.OpenTrades.create(symbol=symbol, tp_limit_order_id="old-limit")

    async def read_metadata(requested_symbol: str) -> dict[str, Any] | None:
        nonlocal reads
        reads += 1
        rows = await model.OpenTrades.filter(symbol=requested_symbol).values(
            "symbol", "tp_limit_order_id"
        )
        return rows[0] if rows else None

    monkeypatch.setattr(trades, "get_trades_for_orders_fresh", read_metadata)
    if outcome == "db_error":

        async def fail_write(operation: Any, description: str) -> None:
            del operation, description
            raise OperationalError("injected write failure")

        monkeypatch.setattr(
            persistence_module, "run_sqlite_write_with_retry", fail_write
        )
    try:
        before = await trades.get_trades_for_orders(symbol)
        assert await trades.get_trades_for_orders(symbol) == before
        assert reads == 1
        if action == "set":
            applied = await persistence_module.persist_tp_limit_arming(
                symbol,
                order_id="new-limit",
                price=110.0,
                amount=1.0,
                trades=trades,
            )
        else:
            applied = await persistence_module.persist_tp_limit_cancellation(
                symbol, None, trades=trades
            )
        after = await trades.get_trades_for_orders(symbol)
        assert applied is (outcome == "success")
        if outcome == "success":
            assert reads == 2
            assert after is not None
            assert after["tp_limit_order_id"] == (
                "new-limit" if action == "set" else None
            )
        else:
            assert reads == 1
            assert after == before
    finally:
        await trades.invalidate_trade_caches()
        await Tortoise.close_connections()


# Value: protects=the DCA recovery handler's TP callbacks forward every
# caller-supplied keyword (recovery_target, recovery fields, keyword
# exchange_status) to the orders persistence functions and pass the ledger
# collaborator for post-commit cache invalidation;
# fails_when=a build_recovery_handler lambda drops trades= or misroutes a
# keyword, silently losing cache invalidation or recovery binding on the
# startup-recovery path; why_new=handler tests construct their own handler
# with recording fakes and prearm tests patch the lifecycle functions, so
# the lifecycle-owned wiring itself is never exercised;
# seam=none (recorder boundary; durable writes are covered by
# test_order_persistence); no_claim=database atomicity of the writes.
@pytest.mark.asyncio
async def test_recovery_handler_callbacks_forward_kwargs_and_trades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery TP callbacks must reach orders persistence intact."""
    arming_calls: list[tuple[str, dict[str, Any]]] = []
    cancellation_calls: list[tuple[str, dict[str, Any]]] = []

    async def record_arming(symbol: str, **kwargs: Any) -> bool:
        arming_calls.append((symbol, kwargs))
        return True

    async def record_cancellation(symbol: str, **kwargs: Any) -> bool:
        cancellation_calls.append((symbol, kwargs))
        return True

    monkeypatch.setattr(
        "service.dca.order_lifecycle.persist_tp_limit_arming", record_arming
    )
    monkeypatch.setattr(
        "service.dca.order_lifecycle.persist_tp_limit_cancellation",
        record_cancellation,
    )

    lifecycle = DcaOrderLifecycle()
    fake_trades = _FakeTrades()
    lifecycle.trades = fake_trades  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
    handler = lifecycle.build_recovery_handler()

    recovery_target = object()
    assert (
        await handler.persist_tp_arming(
            "XPL/USDC",
            order_id="tp-limit-1",
            price=110.0,
            amount=1.0,
            placement_operation_id="recover-arm",
            recovery_target=recovery_target,
        )
        is True
    )
    assert len(arming_calls) == 1
    assert arming_calls[0][0] == "XPL/USDC"
    assert arming_calls[0][1]["order_id"] == "tp-limit-1"
    assert arming_calls[0][1]["price"] == 110.0
    assert arming_calls[0][1]["amount"] == 1.0
    assert arming_calls[0][1]["placement_operation_id"] == "recover-arm"
    assert arming_calls[0][1]["recovery_target"] is recovery_target
    assert arming_calls[0][1]["trades"] is fake_trades

    evidence = {"id": "tp-limit-1", "status": "canceled", "filled": 0.0}
    assert (
        await handler.persist_tp_cancellation(
            "XPL/USDC",
            placement_operation_id="recover-cancel",
            exchange_status=evidence,
            recovery=True,
            recovery_deal_id="deal-1",
            recovery_tp_order_id="tp-limit-1",
        )
        is True
    )
    assert len(cancellation_calls) == 1
    assert cancellation_calls[0][0] == "XPL/USDC"
    assert cancellation_calls[0][1]["exchange_status"] == evidence
    assert cancellation_calls[0][1]["placement_operation_id"] == "recover-cancel"
    assert cancellation_calls[0][1]["recovery"] is True
    assert cancellation_calls[0][1]["recovery_deal_id"] == "deal-1"
    assert cancellation_calls[0][1]["recovery_tp_order_id"] == "tp-limit-1"
    assert cancellation_calls[0][1]["trades"] is fake_trades


async def _init_tp_database(tmp_path, *, armed: bool = True) -> None:
    import model
    from tortoise import Tortoise

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'tp-failure-accounting.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    fields: dict[str, Any] = {
        "symbol": "XPL/USDC",
        "deal_id": "deal-tp-cancel",
        "amount": 2.0,
        "cost": 20.0,
        "execution_history_complete": True,
    }
    if armed:
        fields.update(
            {
                "tp_limit_order_id": "tp-limit-1",
                "tp_limit_order_price": 11.0,
                "tp_limit_order_amount": 2.0,
            }
        )
    await model.OpenTrades.create(**fields)


def _inject_persistence_failure(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, bool]
) -> None:
    """Fail orders-persistence writes while ``state["enabled"]`` is set."""
    import service.orders.contracts.order_persistence as persistence_module
    from tortoise.exceptions import OperationalError

    original = persistence_module.run_sqlite_write_with_retry

    async def fail_when_enabled(operation: Any, description: str) -> Any:
        if state["enabled"]:
            raise OperationalError("injected write failure")
        return await original(operation, description)

    monkeypatch.setattr(
        persistence_module, "run_sqlite_write_with_retry", fail_when_enabled
    )


def _partial_cancel_status() -> dict[str, Any]:
    return {
        "id": "tp-limit-1",
        "symbol": "XPL/USDC",
        "status": "canceled",
        "filled": 0.4,
        "amount": 2.0,
        "average": 11.0,
        "cost": 4.4,
        "timestamp": 1_742_000_000_123,
    }


@pytest.mark.asyncio
async def test_cancel_tp_limit_order_quarantines_on_persistence_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed cancellation write must not complete the intent."""
    import model
    from tortoise import Tortoise

    await _init_tp_database(tmp_path)
    try:
        lifecycle = DcaOrderLifecycle()
        fake_exchange = _FakeExchange()
        fake_exchange.fetch_status = {"status": "open", "filled": 0.0, "amount": 2.0}
        fake_exchange.cancel_status = _partial_cancel_status()
        lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
        _inject_persistence_failure(monkeypatch, {"enabled": True})

        canceled = await lifecycle.cancel_tp_limit_order(
            "XPL/USDC", {"exchange": "binance", "dry_run": True}
        )

        assert canceled is False
        intent = await model.PlacementIntent.get(action="cancel")
        assert intent.state == "quarantined"
        assert intent.reason_code == "tp_cancellation_persistence_failed"
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_cancel_tp_limit_order_books_partial_fill_and_invalidates_caches(
    tmp_path,
) -> None:
    """A successful confirmed cancel books once through the real Trades."""
    import model
    from tortoise import Tortoise

    await _init_tp_database(tmp_path)
    try:
        lifecycle = DcaOrderLifecycle()
        fake_exchange = _FakeExchange()
        fake_exchange.fetch_status = {"status": "open", "filled": 0.0, "amount": 2.0}
        fake_exchange.cancel_status = _partial_cancel_status()
        lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
        invalidations = 0
        original_invalidate = lifecycle.trades.invalidate_trade_caches

        async def counting_invalidate() -> None:
            nonlocal invalidations
            invalidations += 1
            await original_invalidate()

        lifecycle.trades.invalidate_trade_caches = counting_invalidate  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]

        canceled = await lifecycle.cancel_tp_limit_order(
            "XPL/USDC", {"exchange": "binance", "dry_run": True}
        )

        assert canceled is True
        assert invalidations == 1
        intent = await model.PlacementIntent.get(action="cancel")
        assert intent.state == "completed"
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.4)
        assert open_trade.sold_proceeds == pytest.approx(4.4)
        assert open_trade.tp_limit_order_id is None
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_prearm_cancel_quarantines_on_persistence_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-arm cancellation keeps the TP slot and refuses the arming."""
    import model
    from tortoise import Tortoise

    await _init_tp_database(tmp_path)
    try:
        lifecycle = DcaOrderLifecycle()
        fake_exchange = _FakeExchange()
        fake_exchange.cancel_status = _partial_cancel_status()
        lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
        _inject_persistence_failure(monkeypatch, {"enabled": True})

        canceled = await lifecycle._cancel_tp_limit_for_manual_arm_locked(
            "XPL/USDC",
            {"exchange": "binance", "dry_run": True},
            {
                "deal_id": "deal-tp-cancel",
                "tp_limit_order_id": "tp-limit-1",
                "tp_limit_order_amount": 2.0,
            },
        )

        assert canceled is False
        intent = await model.PlacementIntent.get(action="cancel")
        assert intent.state == "quarantined"
        assert intent.reason_code == "tp_cancellation_persistence_failed"
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_reconcile_tp_limit_order_keeps_metadata_on_invalid_evidence(
    tmp_path,
) -> None:
    """Inactive evidence without a fill amount must not clear the TP slot."""
    import model
    from tortoise import Tortoise

    await _init_tp_database(tmp_path)
    try:
        lifecycle = DcaOrderLifecycle()
        fake_exchange = _FakeExchange()
        fake_exchange.fetch_status = {
            "id": "tp-limit-1",
            "symbol": "XPL/USDC",
            "status": "canceled",
            "amount": 2.0,
        }
        lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        reconciled = await lifecycle.reconcile_tp_limit_order(
            {"symbol": "XPL/USDC", "tp_limit_order_id": "tp-limit-1"},
            {},
        )

        assert reconciled is False
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_arming_failure_compensation_books_partial_fill(
    tmp_path, monkeypatch
) -> None:
    """Compensating a failed arm records the exchange-reported partial fill."""
    import model
    from tortoise import Tortoise

    await _init_tp_database(tmp_path, armed=False)
    try:
        lifecycle = DcaOrderLifecycle()
        fake_exchange = _FakeExchange()
        fake_exchange.cancel_status = _partial_cancel_status()
        lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        async def fail_attachment(*_args: Any, **_kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(
            "service.dca.order_lifecycle.persist_tp_limit_arming", fail_attachment
        )

        armed = await lifecycle.arm_tp_limit_order(
            {
                "operation_id": "comp-tp-arm",
                "symbol": "XPL/USDC",
                "total_amount": 2.0,
                "limit_price": 11.0,
            },
            {"exchange": "binance", "dry_run": True},
        )

        assert armed is False
        parent = await model.PlacementIntent.get(operation_id="comp-tp-arm")
        assert parent.state == "quarantined"
        assert parent.reason_code == "limit_metadata_persistence_failed_compensated"
        child = await model.PlacementIntent.get(action="cancel")
        assert child.state == "completed"
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.4)
        assert open_trade.sold_proceeds == pytest.approx(4.4)
        assert open_trade.tp_limit_order_id is None
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


# Value: protects=a compensation cancel that returns a filled order books
#     the confirmed fill instead of terminally rejecting the child and
#     stranding the sale;
# fails_when=the not-inactive filled branch REJECTs without a persistence
#     call, leaving sold_amount/sold_proceeds unbooked;
# why_new=existing compensation tests stage only canceled statuses;
# seam=none (durable persistence); no_claim=exchange behavior.
@pytest.mark.asyncio
async def test_arming_failure_compensation_books_filled_order(
    tmp_path, monkeypatch
) -> None:
    """A filled-before-cancel compensation books the fill exactly once."""
    import model
    from tortoise import Tortoise

    await _init_tp_database(tmp_path, armed=False)
    try:
        lifecycle = DcaOrderLifecycle()
        fake_exchange = _FakeExchange()
        fake_exchange.cancel_status = {
            "id": "tp-limit-1",
            "symbol": "XPL/USDC",
            "status": "closed",
            "filled": 2.0,
            "amount": 2.0,
            "average": 11.0,
            "cost": 22.0,
        }
        lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        async def fail_attachment(*_args: Any, **_kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(
            "service.dca.order_lifecycle.persist_tp_limit_arming", fail_attachment
        )

        armed = await lifecycle.arm_tp_limit_order(
            {
                "operation_id": "comp-tp-arm-filled",
                "symbol": "XPL/USDC",
                "total_amount": 2.0,
                "limit_price": 11.0,
            },
            {"exchange": "binance", "dry_run": True},
        )

        assert armed is False
        child = await model.PlacementIntent.get(action="cancel")
        assert child.state == "completed"
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(2.0)
        assert open_trade.sold_proceeds == pytest.approx(22.0)
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_arming_failure_compensation_quarantines_on_persistence_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed compensation write leaves the cancel intent for repair."""
    import model
    from tortoise import Tortoise

    await _init_tp_database(tmp_path, armed=False)
    try:
        lifecycle = DcaOrderLifecycle()
        fake_exchange = _FakeExchange()
        fake_exchange.cancel_status = _partial_cancel_status()
        lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        async def fail_attachment(*_args: Any, **_kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(
            "service.dca.order_lifecycle.persist_tp_limit_arming", fail_attachment
        )
        _inject_persistence_failure(monkeypatch, {"enabled": True})

        armed = await lifecycle.arm_tp_limit_order(
            {
                "operation_id": "comp-tp-arm-failed",
                "symbol": "XPL/USDC",
                "total_amount": 2.0,
                "limit_price": 11.0,
            },
            {"exchange": "binance", "dry_run": True},
        )

        assert armed is False
        parent = await model.PlacementIntent.get(operation_id="comp-tp-arm-failed")
        assert parent.state == "quarantined"
        assert parent.reason_code == "limit_persistence_failed_cancellation_unpersisted"
        child = await model.PlacementIntent.get(action="cancel")
        assert child.state == "quarantined"
        assert child.reason_code == "tp_cancellation_persistence_failed"
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_filled_before_cancel_partial_clears_tp_atomically(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filled-before-cancel partial must clear TP in the same booking."""
    from tortoise import Tortoise

    await _init_tp_database(tmp_path)
    try:
        lifecycle = DcaOrderLifecycle()
        fake_trades = _FakeTrades()

        async def get_trades_for_orders(symbol: str) -> dict[str, Any]:
            return {
                "symbol": symbol,
                "tp_limit_order_id": "tp-limit-1",
                "total_cost": 20.0,
                "fee": 0.001,
                "total_amount": 2.0,
                "tp_limit_order_price": 11.0,
                "tp_limit_order_amount": 2.0,
                "current_price": 11.0,
            }

        fake_trades.get_trades_for_orders = get_trades_for_orders  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
        lifecycle.trades = fake_trades  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
        fake_exchange = _FakeExchange()
        fake_exchange.fetch_status = {"status": "open", "filled": 0.0, "amount": 2.0}
        fake_exchange.cancel_status = {
            "id": "tp-limit-1",
            "status": "closed",
            "filled": 0.4,
            "amount": 2.0,
            "average": 11.0,
            "cost": 4.4,
        }
        lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        async def build_partial(
            _payload: dict[str, Any], _config: dict[str, Any]
        ) -> dict[str, Any]:
            return {
                "type": "partial_sell",
                "symbol": "XPL/USDC",
                "partial_filled_amount": 0.4,
                "partial_proceeds": 4.4,
                "remaining_amount": 1.6,
                "executions": [],
            }

        fake_exchange.build_spot_sell_order_status = build_partial  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]
        captured: list[dict[str, Any]] = []

        async def capture_partial(
            order_status: dict[str, Any], _config: dict[str, Any], **kwargs: Any
        ) -> None:
            captured.append(kwargs)

        monkeypatch.setattr(
            "service.dca.order_lifecycle.handle_partial_sell_status", capture_partial
        )

        await lifecycle.cancel_tp_limit_order(
            "XPL/USDC", {"exchange": "binance", "dry_run": True}
        )

        assert captured
        assert captured[0]["tp_order_id_to_clear"] == "tp-limit-1"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_reconcile_leaves_quarantined_cancel_to_repair(tmp_path) -> None:
    """Ordinary reconcile must not settle an order with a quarantined cancel."""
    import model
    from tortoise import Tortoise

    await _init_tp_database(tmp_path)
    try:
        await model.PlacementIntent.create(
            operation_id="cancel-tp-1",
            client_order_id="mw-cancel-tp-1",
            exchange_order_id="tp-limit-1",
            exchange_name="binance",
            symbol="XPL/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state="quarantined",
            reason_code="tp_cancellation_persistence_failed",
            deal_id="deal-tp-cancel",
            requested_amount=2.0,
        )
        lifecycle = DcaOrderLifecycle()
        fake_exchange = _FakeExchange()
        fake_exchange.fetch_status = {
            "id": "tp-limit-1",
            "status": "canceled",
            "filled": 0.4,
            "amount": 2.0,
            "average": 11.0,
            "cost": 4.4,
        }
        lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        reconciled = await lifecycle.reconcile_tp_limit_order(
            {"symbol": "XPL/USDC", "tp_limit_order_id": "tp-limit-1"},
            {},
        )

        assert reconciled is False
        open_trade = await model.OpenTrades.get(symbol="XPL/USDC")
        assert open_trade.tp_limit_order_id == "tp-limit-1"
        assert open_trade.sold_amount == pytest.approx(0.0)
        assert await model.TradeExecutions.all().count() == 0
        intent = await model.PlacementIntent.get(operation_id="cancel-tp-1")
        assert intent.state == "quarantined"
    finally:
        await Tortoise.close_connections()


# Value: protects=reconcile still clears an inactive TP order when the
#     action-required lookup fails or holds only rows for other
#     actions, symbols, or order ids;
# fails_when=the lookup exception propagates, or the ownership scan
#     drops one of the action/symbol/order-id checks and strands the
#     order on an unrelated quarantined row;
# why_new=existing inactive tests stub an empty list or stage one
#     exact match, never a non-matching row;
# seam=recorder boundary for the persistence write; no_claim=database
#     atomicity (covered by test_order_persistence).
@pytest.mark.asyncio
async def test_reconcile_inactive_order_proceeds_without_matching_action_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_exchange.fetch_status = {
        "id": "tp-limit-1",
        "symbol": "XPL/USDC",
        "status": "canceled",
        "filled": 0.0,
        "amount": 1.0,
    }
    lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
    lifecycle.trades = _FakeTrades()  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

    async def non_matching_lookup() -> list[Any]:
        return [
            SimpleNamespace(
                action="buy",
                symbol="XPL/USDC",
                exchange_order_id="tp-limit-1",
                operation_id="other-action",
            ),
            SimpleNamespace(
                action="cancel",
                symbol="OTHER/USDC",
                exchange_order_id="tp-limit-1",
                operation_id="other-symbol",
            ),
            SimpleNamespace(
                action="cancel",
                symbol="XPL/USDC",
                exchange_order_id="other-tp",
                operation_id="other-order",
            ),
            SimpleNamespace(
                action="cancel",
                symbol="XPL/USDC",
                exchange_order_id=None,
                operation_id="missing-order",
            ),
        ]

    lifecycle.placement_intents.list_nonterminal = (  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
        non_matching_lookup
    )
    lifecycle.placement_intents.list_action_required = (  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
        non_matching_lookup
    )
    _, cancellation_calls = _record_tp_writes(monkeypatch)

    reconciled = await lifecycle.reconcile_tp_limit_order(
        {"symbol": "XPL/USDC", "tp_limit_order_id": "tp-limit-1"},
        {},
    )

    assert reconciled is False
    assert len(cancellation_calls) == 1
    assert cancellation_calls[0]["symbol"] == "XPL/USDC"


# Value: protects=reconcile keeps an inactive TP order's metadata when the
#     action-required ownership lookup itself fails, so a quarantined
#     cancel can never be stranded by a transient read error;
# fails_when=the lookup exception falls back to an empty list and the
#     cancellation write consumes a quarantined cancel's order;
# why_new=the ownership guard's fail-closed path had no test; the
#     proceeds path above covers only a successful lookup;
# seam=recorder boundary for the persistence write; no_claim=database
#     atomicity (covered by test_order_persistence).
@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["orm_error", "config_error"])
async def test_reconcile_inactive_order_fails_closed_when_lookup_errors(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    from tortoise.exceptions import BaseORMException, ConfigurationError

    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_exchange.fetch_status = {
        "id": "tp-limit-1",
        "symbol": "XPL/USDC",
        "status": "canceled",
        "filled": 0.0,
        "amount": 1.0,
    }
    lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
    lifecycle.trades = _FakeTrades()  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

    if scenario == "orm_error":

        async def failing_lookup() -> list[Any]:
            raise BaseORMException("injected lookup failure")

        lifecycle.placement_intents.list_nonterminal = (  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
            failing_lookup
        )
    else:

        async def failing_config_lookup() -> list[Any]:
            raise ConfigurationError("injected configuration failure")

        lifecycle.placement_intents.list_nonterminal = (  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
            failing_config_lookup
        )
    _, cancellation_calls = _record_tp_writes(monkeypatch)

    reconciled = await lifecycle.reconcile_tp_limit_order(
        {"symbol": "XPL/USDC", "tp_limit_order_id": "tp-limit-1"},
        {},
    )

    assert reconciled is False
    assert cancellation_calls == []


# Value: protects=reconcile defers an inactive TP order to any nonterminal
#     cancel for it, not only quarantined ones, so an INDETERMINATE or
#     ACCEPTED cancel is never consumed by a metadata-only booking;
# fails_when=the ownership check consults only action-required rows and
#     books over a pending cancel, stranding its recovery;
# why_new=the quarantined-cancel test stages only a QUARANTINED row;
# seam=recorder boundary for the persistence write; no_claim=database
#     atomicity (covered by test_order_persistence).
@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["indeterminate", "accepted"])
async def test_reconcile_inactive_order_defers_to_pending_cancel(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    from types import SimpleNamespace

    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_exchange.fetch_status = {
        "id": "tp-limit-1",
        "symbol": "XPL/USDC",
        "status": "canceled",
        "filled": 0.0,
        "amount": 1.0,
    }
    lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
    lifecycle.trades = _FakeTrades()  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

    async def pending_lookup() -> list[Any]:
        return [
            SimpleNamespace(
                action="cancel",
                symbol="XPL/USDC",
                exchange_order_id="tp-limit-1",
                operation_id=f"pending-{state}",
            )
        ]

    lifecycle.placement_intents.list_nonterminal = (  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
        pending_lookup
    )
    lifecycle.placement_intents.list_action_required = (  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
        pending_lookup
    )
    _, cancellation_calls = _record_tp_writes(monkeypatch)

    reconciled = await lifecycle.reconcile_tp_limit_order(
        {"symbol": "XPL/USDC", "tp_limit_order_id": "tp-limit-1"},
        {},
    )

    assert reconciled is False
    assert cancellation_calls == []


# Value: protects=a filled proactive TP limit whose partial booking
#     fails is kept for retry instead of clearing TP metadata or
#     issuing a separate cancellation write;
# fails_when=the try/except around the atomic partial booking is
#     dropped and the error propagates out of reconcile;
# why_new=existing filled tests stage a successful booking only;
# seam=recorder boundary for the persistence write; no_claim=database
#     atomicity (covered by test_order_persistence).
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["value_error", "orm_error"],
)
async def test_reconcile_filled_partial_failure_keeps_metadata_for_retry(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from tortoise.exceptions import BaseORMException

    lifecycle = DcaOrderLifecycle()
    fake_exchange = _FakeExchange()
    fake_exchange.fetch_status = {
        "id": "tp-limit-1",
        "symbol": "TWT/USDC",
        "status": "filled",
        "filled": 1.0,
        "amount": 1.0,
    }
    fake_trades = _FakeTrades()

    async def fake_get_trades_for_orders(symbol: str) -> dict[str, Any]:
        return {
            "symbol": symbol,
            "tp_limit_order_id": "tp-limit-1",
            "total_cost": 11.0,
            "fee": 0.001,
            "total_amount": 2.0,
            "tp_limit_order_price": 11.0,
            "tp_limit_order_amount": 1.0,
            "current_price": 11.0,
        }

    fake_trades.get_trades_for_orders = fake_get_trades_for_orders  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
    lifecycle.exchange = fake_exchange  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
    lifecycle.trades = fake_trades  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
    _, cancellation_calls = _record_tp_writes(monkeypatch)

    async def fake_build_spot_sell_order_status(
        _payload: dict[str, Any], _config: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "type": "partial_sell",
            "symbol": "TWT/USDC",
            "partial_filled_amount": 1.0,
            "partial_avg_price": 11.0,
            "partial_proceeds": 11.0,
            "remaining_amount": 1.0,
            "executions": [],
        }

    fake_exchange.build_spot_sell_order_status = fake_build_spot_sell_order_status  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]

    async def failing_handle_partial(
        _order_status: dict[str, Any], _config: dict[str, Any], **_kwargs: Any
    ) -> None:
        if failure == "orm_error":
            raise BaseORMException("injected booking failure")
        raise ValueError("injected booking failure")

    monkeypatch.setattr(
        "service.dca.order_lifecycle.handle_partial_sell_status", failing_handle_partial
    )

    reconciled = await lifecycle.reconcile_tp_limit_order(
        {
            "symbol": "TWT/USDC",
            "tp_limit_order_id": "tp-limit-1",
            "total_cost": 11.0,
            "fee": 0.001,
            "total_amount": 2.0,
            "tp_limit_order_price": 11.0,
            "tp_limit_order_amount": 1.0,
            "current_price": 11.0,
        },
        {},
    )

    assert reconciled is False
    assert cancellation_calls == []
