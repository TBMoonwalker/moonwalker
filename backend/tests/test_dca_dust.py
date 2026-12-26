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


class _StrictOpenTrade:
    """Strict read returns one ISO-dated open trade with prior sold."""

    async def get_open_trades_by_symbol(self, _symbol):
        return []

    async def get_open_trades_by_symbol_strict(self, _symbol):
        return [
            {
                "amount": 10.0,
                "cost": 100.0,
                "current_price": 10.0,
                "open_date": "2026-03-14 12:00:00+00:00",
                "sold_amount": 9.0,
                "sold_proceeds": 90.0,
                "so_count": 2,
                "unsellable_notice_sent": False,
            }
        ]

    async def invalidate_trade_caches(self):
        return None


@pytest.mark.asyncio
async def test_handle_unsellable_remainder_parses_iso_open_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ISO open_date on the strict row is parsed, not fabricated via resolver."""
    persisted: list[object] = []
    resolver_calls: list[str] = []

    async def record_persist(*args, **kwargs):
        persisted.append((args, kwargs))

    async def tracking_resolver(symbol: str) -> float:
        resolver_calls.append(symbol)
        return 0.0

    monkeypatch.setattr(dust, "persist_unsellable_remainder", record_persist)
    dependencies = dust.DcaDustContext(
        trades=_StrictOpenTrade(),  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[arg-type]
        monitoring=_Monitoring(),  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[arg-type]
        logger=logging.getLogger("test"),
        resolve_so_count=lambda _symbol: _zero(),
        resolve_open_timestamp=tracking_resolver,
    )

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

    assert resolver_calls == []
    assert len(persisted) == 1
    closed_payload = persisted[0][1].get("closed_trade_payload")
    assert closed_payload is not None
    assert closed_payload["open_date"].startswith("2026-03-14")


# Value: protects=dust archival recovers the open timestamp from the
# strict base-order lookup when the open-trade row has no usable
# open_date, instead of fabricating now(); fails_when=recovery is
# skipped and the closed summary gets a fabricated timestamp;
# why_new=base-order recovery branch untested; seam=none (fakes)
class _OpenTradeWithoutOpenDate:
    def __init__(self, base_orders: list[dict]) -> None:
        self._base_orders = base_orders

    async def get_open_trades_by_symbol(self, _symbol):
        return []

    async def get_open_trades_by_symbol_strict(self, _symbol):
        return [
            {
                "amount": 10.0,
                "cost": 100.0,
                "current_price": 10.0,
                "sold_amount": 9.0,
                "sold_proceeds": 90.0,
                "so_count": 1,
                "unsellable_notice_sent": False,
            }
        ]

    async def get_trade_by_ordertype_strict(self, _symbol, baseorder=False):
        return self._base_orders

    async def invalidate_trade_caches(self):
        return None


@pytest.mark.asyncio
async def test_handle_unsellable_remainder_recovers_timestamp_from_base_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[tuple[tuple, dict]] = []

    async def record_persist(*args, **kwargs):
        persisted.append((args, kwargs))

    monkeypatch.setattr(dust, "persist_unsellable_remainder", record_persist)
    dependencies = dust.DcaDustContext(
        trades=_OpenTradeWithoutOpenDate(
            [{"timestamp": "1773580000000"}]
        ),  # diff-guard-ok: test fake trade lookup; suppression intentional  # type: ignore[arg-type]
        monitoring=_Monitoring(),  # diff-guard-ok: test fake monitoring; suppression intentional  # type: ignore[arg-type]
        logger=logging.getLogger("test"),
        resolve_so_count=lambda _symbol: _zero(),
        resolve_open_timestamp=lambda _symbol: _zero(),
    )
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
    assert len(persisted) == 1
    closed_payload = persisted[0][1].get("closed_trade_payload")
    assert closed_payload is not None
    assert closed_payload["open_date"].startswith("2026-03-15 13:06:40")


@pytest.mark.asyncio
async def test_handle_unsellable_remainder_fails_without_recoverable_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[object] = []

    async def record_persist(*args, **kwargs):
        persisted.append(args)

    monkeypatch.setattr(dust, "persist_unsellable_remainder", record_persist)
    dependencies = dust.DcaDustContext(
        trades=_OpenTradeWithoutOpenDate(
            []
        ),  # diff-guard-ok: test fake trade lookup; suppression intentional  # type: ignore[arg-type]
        monitoring=_Monitoring(),  # diff-guard-ok: test fake monitoring; suppression intentional  # type: ignore[arg-type]
        logger=logging.getLogger("test"),
        resolve_so_count=lambda _symbol: _zero(),
        resolve_open_timestamp=lambda _symbol: _zero(),
    )
    with pytest.raises(ValueError, match="reliable open timestamp"):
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


# Value: protects=handle_unsellable_remainder forwards the lot step,
# audit-only ids and recovery identities to persistence, and reports
# the committed (restored) remainder in the monitoring payload;
# fails_when=the committed amount is ignored (snapshot value is
# reported) or the new plumbing is dropped before persistence;
# why_new=forwarding/committed-amount propagation untested;
# seam=none (fakes); no_claim=pure unit test, no DB
class _RecordingTrades:
    async def get_open_trades_by_symbol_strict(self, _symbol):
        return [
            {
                "amount": 10.0,
                "cost": 100.0,
                "current_price": 10.0,
                "open_date": "2026-03-14 12:00:00+00:00",
                "sold_amount": 0.0,
                "sold_proceeds": 0.0,
                "so_count": 1,
                "unsellable_notice_sent": False,
            }
        ]

    async def invalidate_trade_caches(self):
        return None


class _RecordingMonitoring:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []

    async def notify_trade(self, *args, **kwargs):
        self.calls.append((args, kwargs))


@pytest.mark.asyncio
async def test_handle_unsellable_remainder_forwards_plumbing_and_committed_amount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[tuple[tuple, dict]] = []
    monitoring = _RecordingMonitoring()

    async def record_persist(*args, **kwargs):
        persisted.append((args, kwargs))
        return 0.9

    monkeypatch.setattr(dust, "persist_unsellable_remainder", record_persist)
    dependencies = dust.DcaDustContext(
        trades=_RecordingTrades(),  # diff-guard-ok: test fake trade lookup; suppression intentional  # type: ignore[arg-type]
        monitoring=monitoring,  # diff-guard-ok: test fake monitoring; suppression intentional  # type: ignore[arg-type]
        logger=logging.getLogger("test"),
        resolve_so_count=lambda _symbol: _zero(),
        resolve_open_timestamp=lambda _symbol: _zero(),
    )

    await dust.handle_unsellable_remainder(
        {
            "symbol": "XPL/USDC",
            "partial_filled_amount": 0.0,
            "partial_proceeds": 0.0,
            "remaining_amount": 1.0,
            "unsellable": True,
            "unsellable_reason": "minimum_notional",
            "lot_step": 0.1,
            "recovery_deal_id": "deal-1",
            "recovery_tp_order_id": "tp-1",
        },
        {},
        dependencies=dependencies,
        audit_only_operation_ids=["audit-1"],
    )

    assert len(persisted) == 1
    _, kwargs = persisted[0]
    assert kwargs["lot_step"] == pytest.approx(0.1)
    assert kwargs["audit_only_operation_ids"] == ["audit-1"]
    assert kwargs["recovery_deal_id"] == "deal-1"
    assert kwargs["recovery_tp_order_id"] == "tp-1"
    assert len(monitoring.calls) == 1
    assert monitoring.calls[0][0][1]["remaining_amount"] == pytest.approx(0.9)
