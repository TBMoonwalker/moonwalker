"""Tests for exchange limit sell manager."""

from typing import cast

import ccxt.async_support as ccxt
import pytest
from service.dca.limit_fills import DcaLimitSellManager as ExchangeLimitSellManager
from service.orders.exchange.capabilities import ExchangeSubmissionIndeterminate
from service.orders.exchange.contexts import LimitSellFillContext
from service.orders.exchange.orders import (
    ExchangeLimitSellManager as BaseLimitSellManager,
)


class _DummyLogger:
    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass

    def error(self, *_args, **_kwargs) -> None:
        pass


class _DummyExchange:
    def __init__(self, statuses: list[dict[str, object]] | None = None) -> None:
        self._statuses = list(statuses or [])
        self.cancel_calls = 0

    async def fetch_order(self, _order_id: str, _symbol: str) -> dict[str, object]:
        if self._statuses:
            return self._statuses.pop(0)
        return {"status": "open", "filled": 0.0, "amount": 1.0}

    async def cancel_order(self, _order_id: str, _symbol: str) -> None:
        self.cancel_calls += 1


@pytest.mark.asyncio
async def test_wait_for_limit_sell_fill_returns_closed_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exchange = _DummyExchange(
        statuses=[
            {"status": "closed", "filled": 1.0, "amount": 1.0},
        ]
    )
    manager = ExchangeLimitSellManager(_DummyLogger(), get_exchange=lambda: exchange)

    async def fake_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("service.orders.exchange.orders.asyncio.sleep", fake_sleep)

    status = await manager.wait_for_limit_sell_fill("BTC/USDT", "123", 1)

    assert status == {"status": "closed", "filled": 1.0, "amount": 1.0}


@pytest.mark.asyncio
async def test_cancel_order_and_confirm_returns_final_state_when_canceled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exchange = _DummyExchange(
        statuses=[
            {
                "status": "canceled",
                "filled": 0.0,
                "remaining": 1.0,
                "amount": 1.0,
            },
        ]
    )
    manager = ExchangeLimitSellManager(_DummyLogger(), get_exchange=lambda: exchange)

    async def fake_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("service.orders.exchange.orders.asyncio.sleep", fake_sleep)

    final_state = await manager.cancel_order_and_confirm("BTC/USDT", "123")

    assert final_state == {
        "status": "canceled",
        "filled": 0.0,
        "remaining": 1.0,
        "amount": 1.0,
    }
    assert exchange.cancel_calls == 1


@pytest.mark.asyncio
async def test_handle_limit_sell_fill_returns_partial_fallback_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exchange = _DummyExchange(
        statuses=[
            {
                "status": "open",
                "filled": 1.5,
                "remaining": 0.5,
                "average": 102.0,
                "price": 102.0,
            }
        ]
    )
    manager = ExchangeLimitSellManager(_DummyLogger(), get_exchange=lambda: exchange)

    async def fake_wait_for_limit_sell_fill(
        _symbol: str,
        _order_id: str,
        _timeout_seconds: int,
    ) -> dict[str, object] | None:
        return None

    async def fake_cancel_order_and_confirm(
        _symbol: str,
        _order_id: str,
    ) -> dict[str, object]:
        return {
            "status": "canceled",
            "filled": 1.75,
            "remaining": 0.25,
            "amount": 2.0,
            "average": 102.0,
            "price": 102.0,
        }

    async def fake_parse_order_status(
        _order: dict[str, object],
    ) -> dict[str, object]:
        return {"total_amount": 1.25, "price": 101.0}

    async def fake_build_sell_order_status(
        _order: dict[str, object],
    ) -> dict[str, object] | None:
        raise AssertionError("filled-order path should not be used")

    monkeypatch.setattr(
        manager,
        "wait_for_limit_sell_fill",
        fake_wait_for_limit_sell_fill,
    )
    monkeypatch.setattr(
        manager,
        "cancel_order_and_confirm",
        fake_cancel_order_and_confirm,
    )

    status = await manager.handle_limit_sell_fill(
        sell_order={"id": "123", "total_amount": 2.0},
        resolved_symbol="BTC/USDT",
        config={"limit_sell_timeout_sec": 10},
        original_order={},
        context=LimitSellFillContext(
            parse_order_status=fake_parse_order_status,
            build_sell_order_status=fake_build_sell_order_status,
        ),
    )

    assert status == {
        "requires_market_fallback": True,
        "limit_cancel_confirmed": True,
        "fallback_reason": "limit_order_partial_timeout",
        "symbol": "BTC/USDT",
        "exchange_order_id": "123",
        "remaining_amount": 0.25,
        "partial_filled_amount": 1.75,
        "partial_avg_price": 101.0,
        "executions": [
            {
                "symbol": "BTC/USDT",
                "side": "sell",
                "role": "partial_sell",
                "timestamp": "",
                "price": 101.0,
                "amount": 1.75,
                "ordersize": 176.75,
                "fee": 0.0,
                "order_id": "123",
                "order_type": "limit",
            }
        ],
    }


@pytest.mark.asyncio
async def test_handle_limit_sell_fill_marks_unconfirmed_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exchange = _DummyExchange(
        statuses=[
            {"status": "open", "filled": 0.0, "remaining": 1.0},
        ]
    )
    manager = ExchangeLimitSellManager(_DummyLogger(), get_exchange=lambda: exchange)
    original_order: dict[str, object] = {}

    async def fake_wait_for_limit_sell_fill(
        _symbol: str,
        _order_id: str,
        _timeout_seconds: int,
    ) -> dict[str, object] | None:
        return None

    async def fake_cancel_order_and_confirm(
        _symbol: str,
        _order_id: str,
    ) -> dict[str, object] | None:
        return None

    async def fake_parse_order_status(
        _order: dict[str, object],
    ) -> dict[str, object]:
        return {}

    async def fake_build_sell_order_status(
        _order: dict[str, object],
    ) -> dict[str, object] | None:
        return {}

    monkeypatch.setattr(
        manager,
        "wait_for_limit_sell_fill",
        fake_wait_for_limit_sell_fill,
    )
    monkeypatch.setattr(
        manager,
        "cancel_order_and_confirm",
        fake_cancel_order_and_confirm,
    )

    with pytest.raises(ExchangeSubmissionIndeterminate) as raised:
        await manager.handle_limit_sell_fill(
            sell_order={"id": "123"},
            resolved_symbol="BTC/USDT",
            config={"limit_sell_timeout_sec": 10},
            original_order=original_order,
            context=LimitSellFillContext(
                parse_order_status=fake_parse_order_status,
                build_sell_order_status=fake_build_sell_order_status,
            ),
        )

    assert raised.value.action == "cancel"
    assert "_limit_cancel_confirmed" not in original_order


@pytest.mark.asyncio
async def test_limit_fill_during_cancel_is_finalized_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exchange = _DummyExchange(
        statuses=[
            {"status": "open", "filled": 0.0, "remaining": 1.0, "amount": 1.0},
        ]
    )
    manager = ExchangeLimitSellManager(_DummyLogger(), get_exchange=lambda: exchange)
    original_order: dict[str, object] = {}

    async def fake_wait_for_limit_sell_fill(
        _symbol: str,
        _order_id: str,
        _timeout_seconds: int,
    ) -> dict[str, object] | None:
        return None

    async def fake_cancel_order_and_confirm(
        _symbol: str,
        _order_id: str,
    ) -> dict[str, object]:
        return {
            "status": "closed",
            "filled": 1.0,
            "remaining": 0.0,
            "amount": 1.0,
            "average": 102.0,
        }

    async def fake_parse_order_status(
        _order: dict[str, object],
    ) -> dict[str, object]:
        raise AssertionError("partial fallback path should not be used")

    async def fake_build_sell_order_status(
        order: dict[str, object],
    ) -> dict[str, object]:
        return {
            "type": "sold_check",
            "filled": order["filled"],
            "remaining": order["remaining"],
            "status": order["status"],
        }

    monkeypatch.setattr(
        manager,
        "wait_for_limit_sell_fill",
        fake_wait_for_limit_sell_fill,
    )
    monkeypatch.setattr(
        manager,
        "cancel_order_and_confirm",
        fake_cancel_order_and_confirm,
    )

    status = await manager.handle_limit_sell_fill(
        sell_order={"id": "123"},
        resolved_symbol="BTC/USDT",
        config={"limit_sell_timeout_sec": 10},
        original_order=original_order,
        context=LimitSellFillContext(
            parse_order_status=fake_parse_order_status,
            build_sell_order_status=fake_build_sell_order_status,
        ),
    )

    assert status == {
        "type": "sold_check",
        "filled": 1.0,
        "remaining": 0.0,
        "status": "closed",
    }
    assert "_limit_cancel_confirmed" not in original_order


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cancel_status",
    [
        {
            "status": "canceled",
            "filled": -1.0,
            "remaining": 2.0,
            "amount": 1.0,
        },
        {
            "status": "canceled",
            "filled": 0.25,
            "remaining": 1.0,
            "amount": 1.0,
        },
        {
            "status": "canceled",
            "filled": 0.0,
            "remaining": 2.0,
            "amount": 2.0,
        },
    ],
)
async def test_inconsistent_cancel_quantities_never_authorize_fallback(
    monkeypatch: pytest.MonkeyPatch,
    cancel_status: dict[str, object],
) -> None:
    exchange = _DummyExchange(
        statuses=[
            {"status": "open", "filled": 0.0, "remaining": 1.0, "amount": 1.0},
        ]
    )
    manager = ExchangeLimitSellManager(_DummyLogger(), get_exchange=lambda: exchange)
    original_order: dict[str, object] = {}

    async def fake_wait_for_limit_sell_fill(
        _symbol: str,
        _order_id: str,
        _timeout_seconds: int,
    ) -> dict[str, object] | None:
        return None

    async def fake_cancel_order_and_confirm(
        _symbol: str,
        _order_id: str,
    ) -> dict[str, object]:
        return cancel_status

    async def unexpected_parse(
        _order: dict[str, object],
    ) -> dict[str, object]:
        raise AssertionError("invalid evidence must not enter fallback parsing")

    async def unexpected_finalize(
        _order: dict[str, object],
    ) -> dict[str, object]:
        raise AssertionError("invalid evidence must not finalize the limit sell")

    monkeypatch.setattr(
        manager,
        "wait_for_limit_sell_fill",
        fake_wait_for_limit_sell_fill,
    )
    monkeypatch.setattr(
        manager,
        "cancel_order_and_confirm",
        fake_cancel_order_and_confirm,
    )

    with pytest.raises(ExchangeSubmissionIndeterminate) as raised:
        await manager.handle_limit_sell_fill(
            sell_order={"id": "123", "total_amount": 1.0, "precision": 8},
            resolved_symbol="BTC/USDT",
            config={"limit_sell_timeout_sec": 10},
            original_order=original_order,
            context=LimitSellFillContext(
                parse_order_status=unexpected_parse,
                build_sell_order_status=unexpected_finalize,
            ),
        )

    assert raised.value.action == "cancel"
    assert "_limit_cancel_confirmed" not in original_order


class _PollExchange:
    def __init__(self) -> None:
        self.fetch_queue: list[object] = []
        self.cancel_error: Exception | None = None
        self.cancel_calls = 0
        self.fetch_calls = 0

    async def fetch_order(self, _order_id: str, _symbol: str) -> dict[str, object]:
        self.fetch_calls += 1
        if not self.fetch_queue:
            return {"status": "open", "filled": 0.0, "amount": 1.0}
        item = self.fetch_queue.pop(0)
        if isinstance(item, Exception):
            raise item
        # Queue entries are dict payloads or exceptions; the runtime
        # value is untyped.
        return cast("dict[str, object]", item)

    async def cancel_order(self, _order_id: str, _symbol: str) -> None:
        self.cancel_calls += 1
        if self.cancel_error is not None:
            raise self.cancel_error


@pytest.mark.asyncio
async def test_base_cancel_and_poll_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Value: protects=direct base ``ExchangeLimitSellManager`` cancel and
    polling in the consolidated ``orders`` module (cancel error mapping,
    wait terminal/poll-error/timeout, confirm fetch-error/timeout, and
    unavailable-client no-ops); fails_when=a move drops a None guard,
    swallows a network cancel instead of marking it indeterminate, or
    returns a terminal status after a poll error; why_new=only the happy
    closed/canceled paths were tested directly, the rest via fakes in
    ``DcaLimitSellManager``; seam=fake exchange, fake ``asyncio.sleep``
    patched on ``service.orders.exchange.orders``; no_claim=network.
    """

    async def fake_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("service.orders.exchange.orders.asyncio.sleep", fake_sleep)

    # cancel_order_safe: unavailable, network -> indeterminate, other -> log.
    unavailable = BaseLimitSellManager(_DummyLogger(), get_exchange=lambda: None)
    await unavailable.cancel_order_safe("BTC/USDT", "123")
    assert await unavailable.wait_for_limit_sell_fill("BTC/USDT", "123", 1) is None
    assert await unavailable.cancel_order_and_confirm("BTC/USDT", "123") is None

    exchange = _PollExchange()
    manager = BaseLimitSellManager(_DummyLogger(), get_exchange=lambda: exchange)
    exchange.cancel_error = ccxt.NetworkError("cancel network down")
    with pytest.raises(ExchangeSubmissionIndeterminate) as raised:
        await manager.cancel_order_safe("BTC/USDT", "123")
    assert raised.value.action == "cancel"
    exchange.cancel_error = ccxt.BaseError("already closed")
    await manager.cancel_order_safe("BTC/USDT", "123")  # logged, not raised

    # wait: canceled terminal returns None; poll error then closed returns status.
    exchange.fetch_queue = [{"status": "canceled", "filled": 0.0, "amount": 1.0}]
    assert await manager.wait_for_limit_sell_fill("BTC/USDT", "123", 5) is None
    exchange.fetch_queue = [
        ccxt.NetworkError("poll network down"),
        ccxt.ExchangeError("poll exchange down"),
        ccxt.BaseError("poll generic down"),
        ValueError("poll malformed"),
        {"status": "closed", "filled": 1.0, "amount": 1.0},
    ]
    assert await manager.wait_for_limit_sell_fill("BTC/USDT", "123", 5) == {
        "status": "closed",
        "filled": 1.0,
        "amount": 1.0,
    }
    # wait: zero timeout returns None without polling.
    exchange.fetch_calls = 0
    assert await manager.wait_for_limit_sell_fill("BTC/USDT", "123", 0) is None
    assert exchange.fetch_calls == 0

    # confirm: fetch error then terminal returns latest; open always -> None.
    exchange.cancel_error = None
    exchange.fetch_queue = [
        ccxt.BaseError("verify failed"),
        {"status": "canceled", "filled": 0.0, "amount": 1.0},
    ]
    assert await manager.cancel_order_and_confirm("BTC/USDT", "123") == {
        "status": "canceled",
        "filled": 0.0,
        "amount": 1.0,
    }
    exchange.fetch_queue = [{"status": "open", "filled": 0.0, "amount": 1.0}] * 5
    assert await manager.cancel_order_and_confirm("BTC/USDT", "123") is None


def test_base_limit_sell_helpers() -> None:
    """Value: protects=the base ``ExchangeLimitSellManager`` reconciliation
    helpers in the consolidated ``orders`` module (explicit-number
    presence/finiteness, filled detection via remaining, quantity
    consistency gates, and None-skipping field merge); fails_when=a move
    lets a missing/non-finite quantity pass, authorizes a fallback on
    inconsistent reported amounts, or overwrites a payload with None
    exchange fields; why_new=helpers were only reached indirectly with
    a narrow set of ``handle_limit_sell_fill`` inputs; seam=none (pure
    statics); no_claim=exchange payload shapes beyond the merged keys.
    """
    merge = BaseLimitSellManager._merge_exchange_order_fields
    explicit = BaseLimitSellManager._explicit_number
    is_filled = BaseLimitSellManager._cancel_is_filled
    consistent = BaseLimitSellManager._cancel_quantities_are_consistent

    assert explicit({}, "filled") is None
    assert explicit({"filled": None}, "filled") is None
    assert explicit({"filled": ""}, "filled") is None
    assert explicit({"filled": "2.5"}, "filled") == 2.5
    with pytest.raises(ValueError, match="not finite"):
        explicit({"filled": float("inf")}, "filled")

    assert is_filled(status="closed", filled=0.0, amount=1.0, remaining=1.0)
    assert is_filled(status="open", filled=1.0, amount=2.0, remaining=0.0)
    assert is_filled(status="open", filled=2.0, amount=2.0, remaining=0.5)
    assert not is_filled(status="open", filled=0.0, amount=1.0, remaining=1.0)

    assert not consistent(
        filled=0.5,
        remaining=0.5,
        submitted_amount=0.0,
        reported_amount=None,
        precision=8,
    )
    assert not consistent(
        filled=-0.1,
        remaining=1.1,
        submitted_amount=1.0,
        reported_amount=None,
        precision=8,
    )
    assert not consistent(
        filled=0.5,
        remaining=0.5,
        submitted_amount=1.0,
        reported_amount=0.9,
        precision=8,
    )
    assert consistent(
        filled=0.5,
        remaining=0.5,
        submitted_amount=1.0,
        reported_amount=1.0,
        precision=8,
    )

    order: dict[str, object] = {}
    merge(
        order,
        {
            "id": 123,
            "symbol": "BTC/USDT",
            "amount": None,
            "price": None,
            "cost": None,
            "filled": None,
            "remaining": None,
            "average": None,
            "status": None,
            "timestamp": None,
            "fee": {"cost": 0.01},
            "side": None,
        },
    )
    assert order == {"id": "123", "symbol": "BTC/USDT", "fee": {"cost": 0.01}}
    merge(
        order,
        {
            "cost": "10.5",
            "filled": "1",
            "remaining": "0",
            "average": 100.0,
            "status": "closed",
            "timestamp": 1700000000,
            "side": "sell",
        },
    )
    assert order["cost"] == 10.5
    assert order["filled"] == 1.0
    assert order["remaining"] == 0.0
    assert order["average"] == 100.0
    assert order["status"] == "closed"
    assert order["timestamp"] == 1700000000
    assert order["side"] == "sell"
