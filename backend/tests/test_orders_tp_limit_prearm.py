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

    async def fake_handle_partial(
        order_status: dict[str, Any],
        _config: dict[str, Any],
        **_kwargs: Any,
    ) -> None:
        handled.append(order_status)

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
    assert [call["symbol"] for call in cancellation_calls] == ["TWT/USDC"]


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
