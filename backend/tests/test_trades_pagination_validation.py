"""HTTP contract regressions for the closed-trades pagination endpoint.

QA 2026-12-09 found GET /trades/closed/not-a-number returning 500 because
the handler coerced the raw path segment with int() unguarded. A malformed
page must be rejected as a clean 4xx without touching the service layer.
"""

from typing import Any

from controller import trades as trades_controller
from litestar import Litestar
from litestar.testing import TestClient


class _StubTrades:
    """Records pagination calls instead of hitting the database."""

    def __init__(self) -> None:
        self.calls: list[int] = []

    async def get_closed_trades(
        self,
        page: int,
        *,
        sort_key: str | None = None,
        sort_direction: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(page)
        return {"page": page, "sort_key": sort_key}


def test_closed_trades_pagination_rejects_non_integer_page() -> None:
    """A non-integer page is invalid input: expect 400, never an unhandled 500."""
    app = Litestar(route_handlers=[trades_controller.closed_trades_pagination])
    with TestClient(app=app) as client:
        response = client.get("/trades/closed/not-a-number")

    assert response.status_code == 400
    body = response.json()
    assert isinstance(body.get("error"), str) and body["error"]
    # Sibling error paths in this controller use the {"result": "", "error"}
    # envelope; this endpoint must not diverge from it.
    assert body.get("result") == ""


def test_closed_trades_pagination_rejects_negative_page() -> None:
    """A negative page must be rejected: SQLite silently answers offset(-1)
    with the first page, so passing it through would contradict the guard."""
    app = Litestar(route_handlers=[trades_controller.closed_trades_pagination])
    with TestClient(app=app) as client:
        response = client.get("/trades/closed/-1")

    assert response.status_code == 400
    body = response.json()
    assert isinstance(body.get("error"), str) and body["error"]
    assert body.get("result") == ""


def test_closed_trades_pagination_accepts_integer_page(monkeypatch) -> None:
    """The happy path still forwards the parsed page to the service layer."""
    stub = _StubTrades()
    monkeypatch.setattr(trades_controller, "trades", stub)

    app = Litestar(route_handlers=[trades_controller.closed_trades_pagination])
    with TestClient(app=app) as client:
        response = client.get("/trades/closed/2")

    assert response.status_code == 200
    assert response.json() == {"result": {"page": 2, "sort_key": None}}
    assert stub.calls == [2]
