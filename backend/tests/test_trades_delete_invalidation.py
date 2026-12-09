"""HTTP contract regressions for analytics-cache invalidation on
ClosedTrades delete paths.

Review 2026-12-09 pass 1 established a freshness invariant: committed
ClosedTrades mutations must not leave the /analytics/overview cache
serving deleted rows for the full 60s TTL. The persist_closed_trade
call site is pinned in test_order_persistence.py; these tests pin the
delete and bulk-invalidation call sites added in the same fix cycle,
which had no coverage until now.
"""

from typing import Any

import pytest
from controller import trades as trades_controller
from litestar import Litestar
from litestar.testing import TestClient


class _StubTrades:
    """Records deletes and bulk-cache invalidations without a database."""

    def __init__(self, *, deleted: bool = True) -> None:
        self.deleted = deleted
        self.delete_calls: list[int] = []
        self.trade_cache_invalidations = 0

    async def delete_closed_trade(self, trade_id: int) -> bool:
        self.delete_calls.append(trade_id)
        return self.deleted

    async def invalidate_trade_caches(self) -> None:
        self.trade_cache_invalidations += 1


@pytest.fixture
def invalidation_spy(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Capture invalidate_analytics_overview_cache calls at the seam
    this controller module actually imports."""
    calls: list[Any] = []

    async def spy() -> None:
        calls.append(True)

    monkeypatch.setattr(trades_controller, "invalidate_analytics_overview_cache", spy)
    return calls


def test_closed_trade_delete_invalidates_analytics_overview(
    monkeypatch: pytest.MonkeyPatch, invalidation_spy: list[Any]
) -> None:
    """A successful delete must drop the overview cache; a miss must not."""
    stub = _StubTrades()
    monkeypatch.setattr(trades_controller, "trades", stub)

    app = Litestar(route_handlers=[trades_controller.closed_trade_delete])
    with TestClient(app=app) as client:
        response = client.post("/trades/closed/delete/7")

    assert response.status_code == 201  # Litestar's POST default
    assert response.json() == {"result": "deleted"}
    assert stub.delete_calls == [7]
    assert len(invalidation_spy) == 1

    stub_miss = _StubTrades(deleted=False)
    monkeypatch.setattr(trades_controller, "trades", stub_miss)
    invalidation_spy.clear()
    with TestClient(app=app) as client:
        response = client.post("/trades/closed/delete/404")
    assert response.status_code == 404
    assert invalidation_spy == []


@pytest.mark.asyncio
async def test_invalidate_trade_read_caches_drops_analytics_overview(
    monkeypatch: pytest.MonkeyPatch, invalidation_spy: list[Any]
) -> None:
    """The bulk seam (backup/restore) must clear the overview cache too,
    not only the service and controller trade caches."""
    stub = _StubTrades()
    monkeypatch.setattr(trades_controller, "trades", stub)

    await trades_controller.invalidate_trade_read_caches()

    assert stub.trade_cache_invalidations == 1
    assert len(invalidation_spy) == 1
