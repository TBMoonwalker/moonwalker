"""HTTP contract regressions for the closed-trades pagination endpoint.

QA 2026-12-09 found GET /trades/closed/not-a-number returning 500 because
the handler coerced the raw path segment with int() unguarded. A malformed
page must be rejected as a clean 4xx without touching the service layer.

The same QA run deferred ISSUE-002: unknown sort_key/sort_dir values were
silently ignored with default ordering. The owner ruled reject-with-400
(2026-12-09), consistent with the endpoint's strict-validation posture.
"""

from typing import Any

from controller import trades as trades_controller
from litestar import Litestar
from litestar.testing import TestClient
from service.trades import Trades


class _StubTrades:
    """Records pagination calls instead of hitting the database."""

    def __init__(self) -> None:
        self.calls: list[int] = []

    @staticmethod
    def closed_trade_sort_error(
        sort_key: str | None,
        sort_direction: str | None,
    ) -> str | None:
        # Delegate to the real service so the tests pin the controller's
        # wiring, not a reimplementation of the validation rule.
        return Trades.closed_trade_sort_error(sort_key, sort_direction)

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


def test_closed_trades_pagination_rejects_unknown_sort_key(monkeypatch) -> None:
    """ISSUE-002 ruling: an unknown sort_key is rejected at the boundary
    instead of silently falling back to default ordering."""
    stub = _StubTrades()
    monkeypatch.setattr(trades_controller, "trades", stub)

    app = Litestar(route_handlers=[trades_controller.closed_trades_pagination])
    with TestClient(app=app) as client:
        response = client.get("/trades/closed/1?sort_key=bogus_key")

    assert response.status_code == 400
    body = response.json()
    assert body.get("result") == ""
    assert "sort_key" in body.get("error", "")
    assert stub.calls == []


def test_closed_trades_pagination_rejects_unknown_sort_dir(monkeypatch) -> None:
    """ISSUE-002 ruling covers sort_dir too: only asc/desc are valid."""
    stub = _StubTrades()
    monkeypatch.setattr(trades_controller, "trades", stub)

    app = Litestar(route_handlers=[trades_controller.closed_trades_pagination])
    with TestClient(app=app) as client:
        response = client.get("/trades/closed/1?sort_dir=sideways")

    assert response.status_code == 400
    body = response.json()
    assert body.get("result") == ""
    assert "sort_dir" in body.get("error", "")
    assert stub.calls == []


def test_closed_trades_pagination_accepts_valid_sort_parameters(monkeypatch) -> None:
    """Valid keys (any supported field) and directions still pass through,
    case-insensitively, exactly as the service normalizes them."""
    stub = _StubTrades()
    monkeypatch.setattr(trades_controller, "trades", stub)

    app = Litestar(route_handlers=[trades_controller.closed_trades_pagination])
    with TestClient(app=app) as client:
        response = client.get("/trades/closed/1?sort_key=CLOSE_DATE&sort_dir=ASC")

    assert response.status_code == 200
    assert stub.calls == [1]


def test_closed_trades_pagination_treats_blank_sort_parameters_as_omitted(
    monkeypatch,
) -> None:
    """A blank sort value means 'no preference' (the service applies its
    defaults), not an invalid value: blank parameters stay accepted."""
    stub = _StubTrades()
    monkeypatch.setattr(trades_controller, "trades", stub)

    app = Litestar(route_handlers=[trades_controller.closed_trades_pagination])
    with TestClient(app=app) as client:
        response = client.get("/trades/closed/1?sort_key=&sort_dir=")

    assert response.status_code == 200
    assert stub.calls == [1]
