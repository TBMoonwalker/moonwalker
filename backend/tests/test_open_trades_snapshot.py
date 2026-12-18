"""HTTP contract tests for the authoritative open-trades snapshot route.

Value: protects=the post-recovery confirmation proof the manual-buy dialog
    consumes: GET /trades/open/snapshot serves the authoritative no-cache
    open-trades read (the same read the recovery fresh-producer uses), so a
    flagged fresh-id mint can prove the deal's current position instead of
    trusting a wall-clock feed-frame receipt time.
fails_when=the route serves a TTL-cached read (a pre-repair row could
    authorize a new order), skips the delisting enrichment, drops
    raise_on_error (a failing authoritative read would silently serve
    partial state), or the route is not registered on the controller.
why_new=the fresh-producer contract is exercised inside the fan-out tests,
    but this REST route is new and its read path is what the dialog gate
    depends on for causality (the request is issued after the repair
    response, so the read reflects committed state).
seam=none (the trades service and the enrichment are the controller's
    dependencies and are faked; the handler under test is the real one).
no_claim=green does not prove the websocket fan-out's recovery ordering nor
    the frontend gate's consumption of the snapshot.
"""

from typing import Any

import pytest
from controller import trades as trades_controller
from httpx import ASGITransport, AsyncClient
from litestar import Litestar


class _FakeTradesService:
    """Stateful stub: every call reflects the CURRENT state (no caching)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.state: list[dict[str, Any]] = []

    async def get_open_trades(
        self,
        *,
        exposure_state: str = "long_exposed",
        raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        self.calls.append({"raise_on_error": raise_on_error})
        # Return a copy of the current state so a cached read would serve
        # the stale snapshot and the assertion would catch it.
        return [dict(row) for row in self.state]


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    service: _FakeTradesService,
) -> tuple[Litestar, list[dict[str, Any]]]:
    enriched: list[dict[str, Any]] = []

    class _FakeDelisting:
        @staticmethod
        def enrich_open_trades(rows: list[dict[str, Any]]):
            enriched.append(rows)
            return rows

    monkeypatch.setattr(trades_controller, "trades", service)
    monkeypatch.setattr(trades_controller, "delisting_protection", _FakeDelisting())
    app = Litestar(
        route_handlers=[trades_controller.open_trades_snapshot],
        openapi_config=None,
    )
    return app, enriched


@pytest.mark.asyncio
async def test_snapshot_route_serves_the_authoritative_uncached_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two consecutive reads reflect two consecutive states (no TTL cache)."""
    service = _FakeTradesService()
    service.state = [{"id": 1, "symbol": "BTC/USDC", "amount": 1}]
    app, _ = _install_fakes(monkeypatch, service)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        first = await http.get("/trades/open/snapshot")
        assert first.status_code == 200
        assert first.json() == [{"id": 1, "symbol": "BTC/USDC", "amount": 1}]

        # The state changes between the two reads (the repair commits).
        service.state = [{"id": 1, "symbol": "BTC/USDC", "amount": 2}]
        second = await http.get("/trades/open/snapshot")

    assert second.status_code == 200
    assert second.json() == [{"id": 1, "symbol": "BTC/USDC", "amount": 2}], (
        "a cached read would serve the pre-repair row across the TTL window"
    )
    assert len(service.calls) == 2, "every request must read the service directly"
    assert all(call["raise_on_error"] for call in service.calls), (
        "the authoritative read must fail loudly instead of serving partial state"
    )


@pytest.mark.asyncio
async def test_snapshot_route_applies_the_delisting_enrichment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The served rows carry the same enrichment the stream producers use."""
    service = _FakeTradesService()
    service.state = [{"id": 7, "symbol": "ETH/USDC"}]
    app, enriched = _install_fakes(monkeypatch, service)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        response = await http.get("/trades/open/snapshot")

    assert response.status_code == 200
    assert response.json() == [{"id": 7, "symbol": "ETH/USDC"}]
    assert enriched == [service.state], "the enrichment must wrap the service read"


def test_snapshot_route_is_registered_on_the_controller() -> None:
    """The route reaches the real app through the controller's handler list."""
    assert trades_controller.open_trades_snapshot in trades_controller.route_handlers
