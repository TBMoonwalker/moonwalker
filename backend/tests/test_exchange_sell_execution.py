import pytest
from service.dca.exchange import DcaExchange as Exchange
from service.orders.exchange.capabilities import ExchangePostSubmissionFailure


class _FakeMarketExchange:
    def __init__(self) -> None:
        self.market_sell_calls = 0

    def amount_to_precision(self, _symbol: str, amount: float) -> str:
        return f"{float(amount):.3f}"

    def market(self, _symbol: str) -> dict:
        return {
            "limits": {"cost": {"min": 5.0}},
            "info": {
                "filters": [
                    {
                        "filterType": "MIN_NOTIONAL",
                        "minNotional": "5",
                        "applyToMarket": True,
                    }
                ]
            },
        }

    async def create_market_sell_order(
        self,
        _symbol: str,
        _amount: float,
        _params: dict[str, object],
    ) -> dict:
        self.market_sell_calls += 1
        return {}


class _FakeDustExchange:
    def amount_to_precision(self, _symbol: str, amount: float) -> str:
        return str(int(float(amount)))

    def market(self, _symbol: str) -> dict:
        return {
            "limits": {"cost": {"min": 5.0}},
            "info": {
                "filters": [
                    {
                        "filterType": "MIN_NOTIONAL",
                        "minNotional": "5",
                        "applyToMarket": True,
                    }
                ]
            },
        }


@pytest.mark.asyncio
async def test_post_submission_failure_is_not_retried(monkeypatch) -> None:
    exchange = Exchange()
    submissions = 0

    async def accepted_then_failed(*_args, **_kwargs) -> None:
        nonlocal submissions
        submissions += 1
        raise ExchangePostSubmissionFailure(
            action="market_sell",
            symbol="BTC/USDC",
            operation_id="sell-accepted",
            order={"id": "exchange-sell-1", "symbol": "BTC/USDC"},
            cause=RuntimeError("status normalization failed"),
        )

    monkeypatch.setattr(
        exchange._sell_manager,
        "create_spot_market_sell",
        accepted_then_failed,
    )

    with pytest.raises(ExchangePostSubmissionFailure):
        await exchange.create_spot_market_sell(
            {"symbol": "BTC/USDC"},
            {},
        )

    assert submissions == 1


@pytest.mark.asyncio
async def test_create_spot_sell_uses_limit_when_enabled(monkeypatch) -> None:
    exchange = Exchange()
    calls = {"limit": 0, "market": 0}

    async def fake_limit_sell(_order, _config) -> None:
        calls["limit"] += 1
        return {"path": "limit"}

    async def fake_market_sell(_order, _config) -> None:
        calls["market"] += 1
        return {"path": "market"}

    monkeypatch.setattr(exchange, "create_spot_limit_sell", fake_limit_sell)
    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market_sell)

    result = await exchange.create_spot_sell(
        {"symbol": "BTC/USDT"},
        {"sell_order_type": "limit", "limit_sell_fallback_to_market": True},
    )

    assert result == {"path": "limit"}
    assert calls["limit"] == 1
    assert calls["market"] == 0


@pytest.mark.asyncio
async def test_create_spot_sell_falls_back_to_market(monkeypatch) -> None:
    exchange = Exchange()
    calls = {"limit": 0, "market": 0}

    async def fake_limit_sell(_order, _config) -> None:
        calls["limit"] += 1
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "fallback_reason": "limit_order_timeout",
            "symbol": "BTC/USDT",
            "remaining_amount": 1.0,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
        }

    async def fake_market_sell(_order, _config) -> None:
        calls["market"] += 1
        return {"path": "market"}

    monkeypatch.setattr(exchange, "create_spot_limit_sell", fake_limit_sell)
    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market_sell)

    result = await exchange.create_spot_sell(
        {"symbol": "BTC/USDT"},
        {"sell_order_type": "limit", "limit_sell_fallback_to_market": True},
    )

    assert result == {"path": "market"}
    assert calls["limit"] == 1
    assert calls["market"] == 1


@pytest.mark.asyncio
async def test_create_spot_sell_skips_fallback_when_disabled(monkeypatch) -> None:
    exchange = Exchange()
    calls = {"limit": 0, "market": 0}

    async def fake_limit_sell(_order, _config) -> None:
        calls["limit"] += 1
        return None

    async def fake_market_sell(_order, _config) -> None:
        calls["market"] += 1
        return {"path": "market"}

    monkeypatch.setattr(exchange, "create_spot_limit_sell", fake_limit_sell)
    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market_sell)

    result = await exchange.create_spot_sell(
        {"symbol": "BTC/USDT"},
        {"sell_order_type": "limit", "limit_sell_fallback_to_market": False},
    )

    assert result is None
    assert calls["limit"] == 1
    assert calls["market"] == 0


@pytest.mark.asyncio
async def test_create_spot_sell_defaults_to_market(monkeypatch) -> None:
    exchange = Exchange()
    calls = {"market": 0}

    async def fake_market_sell(_order, _config) -> None:
        calls["market"] += 1
        return {"path": "market"}

    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market_sell)

    result = await exchange.create_spot_sell({"symbol": "BTC/USDT"}, {})

    assert result == {"path": "market"}
    assert calls["market"] == 1


@pytest.mark.asyncio
async def test_create_spot_sell_returns_partial_when_fallback_disabled(
    monkeypatch,
) -> None:
    exchange = Exchange()
    calls = {"limit": 0, "market": 0}

    async def fake_limit_sell(_order, _config) -> None:
        calls["limit"] += 1
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "symbol": "ERA/USDC",
            "remaining_amount": 100.0,
            "partial_filled_amount": 40.0,
            "partial_avg_price": 0.1515,
        }

    async def fake_market_sell(_order, _config) -> None:
        calls["market"] += 1
        return {"path": "market"}

    monkeypatch.setattr(exchange, "create_spot_limit_sell", fake_limit_sell)
    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market_sell)

    result = await exchange.create_spot_sell(
        {"symbol": "ERA/USDC"},
        {"sell_order_type": "limit", "limit_sell_fallback_to_market": False},
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["partial_filled_amount"] == 40.0
    assert result["partial_proceeds"] == pytest.approx(6.06)
    assert calls["limit"] == 1
    assert calls["market"] == 0


@pytest.mark.asyncio
async def test_create_spot_sell_returns_partial_when_tp_guard_blocks_fallback(
    monkeypatch,
) -> None:
    exchange = Exchange()
    calls = {"limit": 0, "market": 0, "guard": 0}

    async def fake_limit_sell(_order, _config) -> None:
        calls["limit"] += 1
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "symbol": "ERA/USDC",
            "remaining_amount": 133.9,
            "partial_filled_amount": 69.5,
            "partial_avg_price": 0.1515,
        }

    async def fake_market_sell(_order, _config) -> None:
        calls["market"] += 1
        return {"path": "market"}

    async def fake_guard(_order, _config) -> None:
        calls["guard"] += 1
        return False

    monkeypatch.setattr(exchange, "create_spot_limit_sell", fake_limit_sell)
    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market_sell)
    monkeypatch.setattr(exchange, "_can_fallback_to_market_sell", fake_guard)

    result = await exchange.create_spot_sell(
        {"symbol": "ERA/USDC"},
        {"sell_order_type": "limit", "limit_sell_fallback_to_market": True},
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["partial_filled_amount"] == 69.5
    assert result["remaining_amount"] == 133.9
    assert calls["limit"] == 1
    assert calls["guard"] == 1
    assert calls["market"] == 0


@pytest.mark.asyncio
async def test_create_spot_sell_keeps_partial_fill_when_market_fallback_skips(
    monkeypatch,
) -> None:
    exchange = Exchange()
    calls = {"limit": 0, "market": 0}

    async def fake_limit_sell(_order, _config) -> None:
        calls["limit"] += 1
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "symbol": "GMX/USDC",
            "remaining_amount": 0.679,
            "partial_filled_amount": 1.024,
            "partial_avg_price": 7.12,
        }

    async def fake_market_sell(_order, _config) -> None:
        calls["market"] += 1
        return {
            "type": "partial_sell",
            "symbol": "GMX/USDC",
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "partial_proceeds": 0.0,
            "remaining_amount": 0.679,
        }

    monkeypatch.setattr(exchange, "create_spot_limit_sell", fake_limit_sell)
    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market_sell)

    result = await exchange.create_spot_sell(
        {
            "symbol": "GMX/USDC",
            "total_cost": 7.29,
            "total_amount": 1.70338025,
        },
        {"sell_order_type": "limit", "limit_sell_fallback_to_market": True},
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["partial_filled_amount"] == pytest.approx(1.024)
    assert result["partial_avg_price"] == pytest.approx(7.12)


@pytest.mark.asyncio
async def test_limit_sell_tp_guard_uses_live_price_for_market_fallback(
    monkeypatch,
) -> None:
    exchange = Exchange()

    async def fake_get_price_for_symbol(
        _symbol: str, *, prefer_bid: bool = False
    ) -> float:
        assert prefer_bid
        return 2.274

    monkeypatch.setattr(
        exchange,
        "_get_price_for_symbol",
        fake_get_price_for_symbol,
    )

    allowed = await exchange._can_fallback_to_market_sell(
        {
            "symbol": "LPT/USDC",
            "current_price": 2.836,
            "fallback_min_price": 2.8,
        },
        {"limit_sell_fallback_tp_guard": True},
    )

    assert allowed is False


@pytest.mark.asyncio
async def test_create_spot_market_sell_skips_below_notional(monkeypatch) -> None:
    exchange = Exchange()
    fake_exchange = _FakeMarketExchange()
    exchange.exchange = fake_exchange

    async def fake_ensure_exchange(_config) -> None:
        return None

    async def fake_ensure_markets_loaded() -> None:
        return None

    async def fake_resolve_sell_amount(_symbol, _requested_amount) -> tuple[str, float]:
        return "GMX/USDC", 0.679

    async def fake_get_price_for_symbol(_symbol) -> str:
        return "7.13"

    monkeypatch.setattr(exchange, "_ensure_exchange", fake_ensure_exchange)
    monkeypatch.setattr(exchange, "_ensure_markets_loaded", fake_ensure_markets_loaded)
    monkeypatch.setattr(exchange, "_resolve_symbol", lambda symbol: symbol)
    monkeypatch.setattr(exchange, "_resolve_sell_amount", fake_resolve_sell_amount)
    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_get_price_for_symbol)

    result = await exchange.create_spot_market_sell(
        {
            "symbol": "GMX/USDC",
            "total_amount": 1.70338025,
            "total_cost": 7.29,
            "actual_pnl": 0.0,
        },
        {},
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["symbol"] == "GMX/USDC"
    assert result["partial_filled_amount"] == 0.0
    assert result["remaining_amount"] == pytest.approx(0.679)
    assert fake_exchange.market_sell_calls == 0


@pytest.mark.asyncio
async def test_market_fallback_guard_uses_live_price_lookup(monkeypatch) -> None:
    exchange = Exchange()

    async def fake_get_price_for_symbol(
        _symbol: str, *, prefer_bid: bool = False
    ) -> str:
        assert prefer_bid
        return "0.02582"

    monkeypatch.setattr(
        exchange,
        "_get_price_for_symbol",
        fake_get_price_for_symbol,
    )

    allowed = await exchange._can_fallback_to_market_sell(
        {
            "symbol": "SAHARA/USDC",
            "current_price": 0.02582,
            "fallback_min_price": 0.022749116460637608,
        },
        {"limit_sell_fallback_tp_guard": True},
    )

    assert allowed is True


@pytest.mark.asyncio
async def test_exit_timeout_guard_allows_fallback_when_fresh_price_holds(
    monkeypatch,
) -> None:
    exchange = Exchange()
    price_calls: list[tuple[str, bool]] = []

    async def fake_get_price_for_symbol(
        symbol: str, *, prefer_bid: bool = False
    ) -> str:
        price_calls.append((symbol, prefer_bid))
        return "94.0"

    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_get_price_for_symbol)

    allowed = await exchange._can_fallback_after_exit_timeout(
        {
            "symbol": "YB/USDC",
            "sell_reason": "stop_loss",
            "exit_guard_max_price": 95.0,
        },
        {},
        "limit_order_timeout",
    )

    assert allowed is True
    assert price_calls == [("YB/USDC", True)]


@pytest.mark.asyncio
async def test_exit_timeout_guard_blocks_fallback_above_stop_loss_bound(
    monkeypatch,
) -> None:
    exchange = Exchange()

    async def fake_get_price_for_symbol(
        _symbol: str, *, prefer_bid: bool = False
    ) -> str:
        return "96.0"

    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_get_price_for_symbol)

    allowed = await exchange._can_fallback_after_exit_timeout(
        {
            "symbol": "YB/USDC",
            "sell_reason": "stop_loss",
            "exit_guard_max_price": 95.0,
        },
        {},
        "limit_order_partial_timeout",
    )

    assert allowed is False


@pytest.mark.asyncio
async def test_exit_timeout_guard_uses_min_bound_for_trailing_exits(
    monkeypatch,
) -> None:
    exchange = Exchange()
    price = {"value": "109.5"}

    async def fake_get_price_for_symbol(
        _symbol: str, *, prefer_bid: bool = False
    ) -> str:
        return price["value"]

    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_get_price_for_symbol)

    order = {
        "symbol": "XPL/USDC",
        "sell_reason": "trailing_take_profit",
        "exit_guard_min_price": 109.0,
    }

    allowed = await exchange._can_fallback_after_exit_timeout(
        order,
        {},
        "limit_order_placement_failed",
    )
    assert allowed is True

    price["value"] = "108.0"
    allowed = await exchange._can_fallback_after_exit_timeout(
        order,
        {},
        "limit_order_timeout",
    )
    assert allowed is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sell_reason",
    ["take_profit", "manual_sell", ""],
)
async def test_exit_timeout_guard_passes_through_non_guarded_reasons(
    monkeypatch,
    sell_reason: str,
) -> None:
    exchange = Exchange()

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        raise AssertionError("unguarded reasons must not fetch a price")

    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_get_price_for_symbol)

    allowed = await exchange._can_fallback_after_exit_timeout(
        {
            "symbol": "YB/USDC",
            "sell_reason": sell_reason,
            "exit_guard_min_price": 110.0,
        },
        {},
        "limit_order_timeout",
    )

    assert allowed is True


@pytest.mark.asyncio
async def test_exit_timeout_guard_passes_through_non_timeout_fallbacks(
    monkeypatch,
) -> None:
    exchange = Exchange()

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        raise AssertionError("non-timeout fallbacks must not fetch a price")

    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_get_price_for_symbol)

    allowed = await exchange._can_fallback_after_exit_timeout(
        {
            "symbol": "YB/USDC",
            "sell_reason": "stop_loss",
            "exit_guard_max_price": 95.0,
        },
        {},
        "minimum_notional",
    )

    assert allowed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [True, False])
async def test_exit_timeout_guard_fails_closed_on_unusable_price(
    monkeypatch,
    failure: bool,
) -> None:
    exchange = Exchange()

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        if failure:
            raise RuntimeError("exchange ticker unavailable")
        return ""

    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_get_price_for_symbol)

    allowed = await exchange._can_fallback_after_exit_timeout(
        {
            "symbol": "YB/USDC",
            "sell_reason": "stop_loss",
            "exit_guard_max_price": 95.0,
        },
        {},
        "limit_order_timeout",
    )

    assert allowed is False


@pytest.mark.asyncio
async def test_exit_timeout_guard_missing_bounds_fails_closed(monkeypatch) -> None:
    exchange = Exchange()

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        return "94.0"

    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_get_price_for_symbol)

    allowed = await exchange._can_fallback_after_exit_timeout(
        {
            "symbol": "YB/USDC",
            "sell_reason": "stop_loss",
        },
        {},
        "limit_order_timeout",
    )

    assert allowed is False


@pytest.mark.asyncio
async def test_create_spot_sell_skips_market_fallback_when_exit_guard_blocks(
    monkeypatch,
) -> None:
    exchange = Exchange()
    calls = {"limit": 0, "market": 0}

    async def fake_limit_sell(_order, _config) -> None:
        calls["limit"] += 1
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "fallback_reason": "limit_order_timeout",
            "symbol": "YB/USDC",
            "remaining_amount": 1.0,
            "partial_filled_amount": 0.4,
            "partial_avg_price": 0.095,
        }

    async def fake_market_sell(_order, _config) -> None:
        calls["market"] += 1
        return {"path": "market"}

    async def fake_exit_timeout_guard(_order, _config, _fallback_reason) -> bool:
        return False

    monkeypatch.setattr(exchange, "create_spot_limit_sell", fake_limit_sell)
    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market_sell)
    monkeypatch.setattr(
        exchange, "_can_fallback_after_exit_timeout", fake_exit_timeout_guard
    )

    result = await exchange.create_spot_sell(
        {
            "symbol": "YB/USDC",
            "sell_reason": "stop_loss",
            "exit_guard_max_price": 95.0,
        },
        {"sell_order_type": "limit", "limit_sell_fallback_to_market": True},
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["partial_filled_amount"] == 0.4
    assert result["remaining_amount"] == 1.0
    assert calls["limit"] == 1
    assert calls["market"] == 0


@pytest.mark.asyncio
async def test_create_spot_sell_runs_market_fallback_when_exit_guard_passes(
    monkeypatch,
) -> None:
    exchange = Exchange()
    calls = {"limit": 0, "market": 0, "guard": 0}

    async def fake_limit_sell(_order, _config) -> None:
        calls["limit"] += 1
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "fallback_reason": "limit_order_timeout",
            "symbol": "YB/USDC",
            "remaining_amount": 1.0,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
        }

    async def fake_market_sell(_order, _config) -> None:
        calls["market"] += 1
        return {"path": "market"}

    async def fake_exit_timeout_guard(_order, _config, _fallback_reason) -> bool:
        calls["guard"] += 1
        return True

    monkeypatch.setattr(exchange, "create_spot_limit_sell", fake_limit_sell)
    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market_sell)
    monkeypatch.setattr(
        exchange, "_can_fallback_after_exit_timeout", fake_exit_timeout_guard
    )

    result = await exchange.create_spot_sell(
        {
            "symbol": "YB/USDC",
            "sell_reason": "stop_loss",
            "exit_guard_max_price": 95.0,
        },
        {"sell_order_type": "limit", "limit_sell_fallback_to_market": True},
    )

    assert result == {"path": "market"}
    assert calls["limit"] == 1
    assert calls["guard"] == 1
    assert calls["market"] == 1


@pytest.mark.asyncio
async def test_build_spot_sell_order_status_returns_unsellable_partial_for_precision_dust(
    monkeypatch,
) -> None:
    exchange = Exchange()
    exchange.exchange = _FakeDustExchange()

    async def fake_parse_order_status(_order, *, order_check_range_seconds: int):
        assert order_check_range_seconds == 300
        return {
            "timestamp": 1_778_054_614_151,
            "total_amount": 25.0,
            "amount": 25.0,
            "price": 0.4414,
            "orderid": "17850679",
            "symbol": "TWT/USDC",
            "side": "sell",
            "base_fee": 0.011035,
            "ordersize": 11.035,
        }

    monkeypatch.setattr(exchange, "_parse_order_status", fake_parse_order_status)

    status = await exchange.build_spot_sell_order_status(
        {
            "symbol": "TWT/USDC",
            "ordertype": "limit",
            "total_amount": 25.0,
            "requested_total_amount": 25.9753,
            "total_cost": 11.3412,
            "actual_pnl": 0.0,
            "current_price": 0.4414,
        },
        {},
    )

    assert status is not None
    assert status["type"] == "partial_sell"
    assert status["partial_filled_amount"] == pytest.approx(25.0)
    assert status["remaining_amount"] == pytest.approx(0.9753)
    assert status["unsellable"] is True
    assert status["unsellable_reason"] == "amount_precision"
    assert status["partial_proceeds"] == pytest.approx(11.035)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["nan", "inf", "-inf"])
async def test_exit_timeout_guard_rejects_nonfinite_bid(monkeypatch, bad):
    exchange = Exchange()

    async def fake_get_price(*args, **kwargs):
        return bad

    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_get_price)
    allowed = await exchange._can_fallback_after_exit_timeout(
        {"symbol": "YB/USDC", "sell_reason": "stop_loss", "exit_guard_max_price": 95.0},
        {},
        "limit_order_timeout",
    )
    assert allowed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "0", "-1", "invalid"])
@pytest.mark.parametrize("bad_field", ["bid", "floor"])
async def test_tp_fallback_rejects_invalid_bid_or_floor_without_market_order(
    monkeypatch, bad, bad_field
):
    """Malformed live TP floor evidence never authorizes fallback."""
    exchange = Exchange()
    market_calls = []

    async def fake_limit(*args, **kwargs):
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "fallback_reason": "limit_order_timeout",
            "symbol": "YB/USDC",
            "remaining_amount": 1.0,
            "partial_filled_amount": 0.4,
            "partial_avg_price": 10,
        }

    async def fake_market(*args, **kwargs):
        market_calls.append(True)
        return {"path": "market"}

    async def fake_price(*args, **kwargs):
        return bad if bad_field == "bid" else "11"

    monkeypatch.setattr(exchange, "create_spot_limit_sell", fake_limit)
    monkeypatch.setattr(exchange, "create_spot_market_sell", fake_market)
    monkeypatch.setattr(exchange, "_get_price_for_symbol", fake_price)
    result = await exchange.create_spot_sell(
        {
            "symbol": "YB/USDC",
            "sell_reason": "take_profit",
            "fallback_min_price": bad if bad_field == "floor" else 10,
        },
        {
            "sell_order_type": "limit",
            "limit_sell_fallback_to_market": True,
            "tp_floor_live_price_fallback": True,
        },
    )
    assert result["type"] == "partial_sell"
    assert market_calls == []
