import logging

import pytest
from service.dca import dust
from tortoise.exceptions import OperationalError


class _LenientThenStrictTrades:
    """Lenient read swallows the failure (returns []); strict read raises."""

    async def get_open_trades_by_symbol(self, _symbol):
        return []

    async def get_open_trades_by_symbol_strict(self, _symbol):
        raise OperationalError("injected transient read failure")

    async def invalidate_trade_caches(self):
        return None


class _Monitoring:
    async def notify_trade(self, *args, **kwargs):
        return None


@pytest.mark.asyncio
async def test_handle_unsellable_remainder_fails_closed_on_open_trade_read_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed open-trade read must not archive a zero-cost payload."""
    persisted: list[object] = []

    async def record_persist(*args, **kwargs):
        persisted.append(args)

    monkeypatch.setattr(dust, "persist_unsellable_remainder", record_persist)

    dependencies = dust.DcaDustContext(
        trades=_LenientThenStrictTrades(),  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[arg-type]
        monitoring=_Monitoring(),  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[arg-type]
        logger=logging.getLogger("test"),
        resolve_so_count=lambda _symbol: _zero(),
        resolve_open_timestamp=lambda _symbol: _zero(),
    )

    with pytest.raises(OperationalError):
        await dust.handle_unsellable_remainder(
            {
                "symbol": "XPL/USDC",
                "partial_filled_amount": 0.0,
                "partial_proceeds": 0.0,
                "remaining_amount": 1.0,
                "unsellable": True,
                "unsellable_reason": "minimum_notional",
            },
            {},
            dependencies=dependencies,
        )
    assert persisted == []


async def _zero():
    return 0
