import os

import model
import pytest
from service.trades import Trades, TradeStateUnavailableError
from tortoise import Tortoise
from tortoise.exceptions import OperationalError


@pytest.mark.asyncio
async def test_get_token_amount_from_trades_uses_net_amount(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.Trades.create(
        timestamp="1",
        ordersize=10.0,
        fee=0.001,
        precision=3,
        amount=99.0,
        amount_fee=1.0,
        price=0.1,
        symbol="ABC/USDT",
        orderid="oid1",
        bot="bot",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
    )

    trades = Trades()
    total_amount = await trades.get_token_amount_from_trades("ABC/USDT")

    assert total_amount == 99.0
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_get_trades_for_orders_uses_net_amount(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.Trades.create(
        timestamp="1",
        ordersize=10.0,
        fee=0.001,
        precision=3,
        amount=99.0,
        amount_fee=1.0,
        price=0.1,
        symbol="ABC/USDT",
        orderid="oid1",
        bot="bot",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
    )

    trades = Trades()
    aggregated = await trades.get_trades_for_orders("ABC/USDT")

    assert aggregated is not None
    assert aggregated["total_amount"] == 99.0
    assert aggregated["sellable_amount"] == 99.0
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_authoritative_trade_read_preserves_database_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trades = Trades()

    async def fail_trade_read(_symbol: str):
        raise OperationalError("database unavailable")

    monkeypatch.setattr(trades, "get_trades_by_symbol", fail_trade_read)

    assert await trades.get_trades_for_orders_fresh("BTC/USDC") is None
    with pytest.raises(TradeStateUnavailableError, match="BTC/USDC"):
        await trades.get_trades_for_orders_authoritative("BTC/USDC")


@pytest.mark.asyncio
async def test_authoritative_open_trade_read_does_not_hide_database_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_read(*_args, **_kwargs):
        raise OperationalError("database unavailable")

    monkeypatch.setattr(model.OpenTrades, "filter", fail_read)
    trades = Trades()
    assert await trades.get_open_trades() == []
    with pytest.raises(TradeStateUnavailableError):
        await trades.get_open_trades(raise_on_error=True)


@pytest.mark.asyncio
async def test_get_partial_sell_execution_reads_open_trade_totals(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.OpenTrades.create(
        symbol="ABC/USDT",
        sold_amount=1.25,
        sold_proceeds=126.5,
    )

    trades = Trades()
    sold_amount, sold_proceeds = await trades.get_partial_sell_execution("ABC/USDT")

    assert sold_amount == 1.25
    assert sold_proceeds == 126.5
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_get_token_amount_from_trades_subtracts_partial_sell_totals(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.Trades.create(
        timestamp="1",
        ordersize=12.1075,
        fee=0.001,
        precision=3,
        amount=725.0,
        amount_fee=0.0,
        price=0.0167,
        symbol="SENT/USDC",
        orderid="oid1",
        bot="bot",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
    )
    await model.OpenTrades.create(
        symbol="SENT/USDC",
        sold_amount=608.0,
        sold_proceeds=10.1536,
    )

    trades = Trades()
    total_amount = await trades.get_token_amount_from_trades("SENT/USDC")

    assert total_amount == pytest.approx(117.0)
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_get_trades_for_orders_exposes_remaining_sellable_amount_after_partial_sell(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.Trades.create(
        timestamp="1",
        ordersize=12.1075,
        fee=0.001,
        precision=3,
        amount=88.3,
        amount_fee=0.0,
        price=0.1372,
        symbol="ERA/USDC",
        orderid="oid1",
        bot="bot",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
    )
    await model.OpenTrades.create(
        symbol="ERA/USDC",
        sold_amount=76.6,
        sold_proceeds=10.50952,
    )

    trades = Trades()
    aggregated = await trades.get_trades_for_orders("ERA/USDC")

    assert aggregated is not None
    assert aggregated["total_amount"] == pytest.approx(88.3)
    assert aggregated["sellable_amount"] == pytest.approx(11.7)
    assert aggregated["total_cost"] == pytest.approx(12.1075)
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_get_trades_for_orders_uses_unsellable_open_trade_amounts(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.Trades.create(
        timestamp="1",
        ordersize=100.0,
        fee=0.001,
        precision=3,
        amount=1.0,
        amount_fee=0.0,
        price=100.0,
        symbol="ABC/USDT",
        orderid="oid1",
        bot="bot",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
    )
    await model.OpenTrades.create(
        symbol="ABC/USDT",
        amount=0.4,
        cost=42.0,
        current_price=120.0,
        unsellable_amount=0.4,
        unsellable_reason="minimum_notional",
        unsellable_min_notional=5.0,
        unsellable_estimated_notional=4.8,
    )

    trades = Trades()
    aggregated = await trades.get_trades_for_orders("ABC/USDT")

    assert aggregated is not None
    assert aggregated["is_unsellable"] is True
    assert aggregated["total_amount"] == 0.4
    assert aggregated["total_cost"] == 42.0
    assert aggregated["unsellable_reason"] == "minimum_notional"
    assert aggregated["unsellable_min_notional"] == 5.0
    assert aggregated["unsellable_estimated_notional"] == 4.8
    await Tortoise.close_connections()


def test_calculate_sellable_amount_handles_large_balance() -> None:
    # Value: protects=large token balances do not raise decimal
    # InvalidOperation when quantizing the sellable remainder;
    # fails_when=the default 28-digit Decimal context overflows at
    # 1e16 with twelve decimal places; why_new=large-balance case
    # untested; seam=none; no_claim=none
    assert (
        Trades._calculate_sellable_amount(
            total_amount=1e16, open_trade={"sold_amount": 0.0}
        )
        == 1e16
    )
    assert Trades._calculate_sellable_amount(
        total_amount=1e16, open_trade={"sold_amount": 0.30000000000000004}
    ) == pytest.approx(1e16 - 0.3)
    # A positive sub-1e-12 residual must not quantize to zero:
    # callers treat zero as missing and resubmit the full amount.
    residual = Trades._calculate_sellable_amount(
        total_amount=1.0000000000004, open_trade={"sold_amount": 1.0}
    )
    assert 0.0 < residual < 1e-12
    # Quantization must not round a remainder up across a lot
    # boundary: 0.9999999999996 stays below one whole unit.
    assert Trades._calculate_sellable_amount(
        total_amount=1.9999999999996, open_trade={"sold_amount": 1.0}
    ) == pytest.approx(0.9999999999996)
    # A 2e-16 positive residual (one ULP of 1.0) is real, not
    # drift: it must stay positive, never snap to zero.
    assert (
        Trades._calculate_sellable_amount(
            total_amount=1.0000000000000002, open_trade={"sold_amount": 1.0}
        )
        > 0.0
    )
    # Float-sum drift in the purchase total (ULPs of 20000.7)
    # still snaps to the exact quantum.
    assert Trades._calculate_sellable_amount(
        total_amount=20000.699999999997, open_trade={"sold_amount": 20000.6}
    ) == pytest.approx(0.1)


def test_calculate_sellable_amount_snaps_float_subtraction_boundaries() -> None:
    # Value: protects=decimal subtraction lands exactly on lot
    # boundaries (0.7 - 0.2 in float is 0.49999999999999994 and
    # would lose a lot); fails_when=float subtraction is used;
    # why_new=small-boundary case untested; seam=none
    assert (
        Trades._calculate_sellable_amount(
            total_amount=0.7, open_trade={"sold_amount": 0.2}
        )
        == 0.5
    )
    assert Trades._calculate_sellable_amount(
        total_amount=1.0, open_trade={"sold_amount": 0.3}
    ) == pytest.approx(0.7)
    assert (
        Trades._calculate_sellable_amount(
            total_amount=0.5, open_trade={"sold_amount": 0.75}
        )
        == 0.0
    )
