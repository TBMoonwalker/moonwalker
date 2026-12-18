"""Routing-level regression for the manual-order notice feed (task t7c).

Value: protects=the notice-feed URL contract the wired dashboard consumes
    (frontend/src/composables/useManualOrderNotices.ts fetches
    ``/orders/manual-order-notices/${encodeURIComponent(symbol)}``): a
    slash-bearing symbol - raw ``BTC/USDC`` or percent-encoded
    ``BTC%2FUSDC``, the journal stores ``BTC/USDC`` - must match the
    registered route AND the notice lookup must run against the intact
    symbol.
fails_when=the route converter cannot carry a slash-bearing symbol (the
    request 404s before the handler runs), the route matches but the lookup
    receives anything other than the intact symbol, the plain (slash-free)
    symbol route regresses, or the routed handler stops being the registered
    controller handler.
why_new=the t7b frozen suite drove the handler via ``.fn(symbol)`` and never
    exercised URL routing, so the ``{symbol:str}`` converter defect slipped
    through: uvicorn percent-decodes the path before Litestar routing and
    the ``str`` converter cannot match slashes, so the encoded-symbol URL
    the frontend sends 404s.
seam=the notice lookup (``placement_intents.list_manual_order_notices``) is
    stubbed at the controller's dependency reference; the handler object and
    the Litestar router are the real ones. Requests run through httpx's
    ASGITransport (no server boot, no database): the transport presents the
    percent-decoded path to the router exactly as uvicorn does (the ASGI
    contract), so both the encoded and the raw URL forms are exercised at
    the real routing boundary.
no_claim=green does not prove the journal stores or scopes notices for the
    symbol (the t7b frozen suite owns the feed content and the ``.fn``
    boundary), nor that recovery middleware or runtime wiring allow the
    route.
"""

from __future__ import annotations

from typing import Any

import pytest
from controller import orders as orders_controller
from controller import route_handlers as app_route_handlers
from httpx import ASGITransport, AsyncClient
from litestar import Litestar

# The journal stores symbols with a slash; this is the value the notice
# lookup must receive intact.
SYMBOL = "BTC/USDC"

# The URL forms carrying a slash-bearing symbol: the percent-encoded form is
# what the frontend's encodeURIComponent(symbol) actually puts on the wire;
# the raw form is the same decoded path at the routing boundary (the ASGI
# transport presents the percent-decoded path, exactly as uvicorn does).
SLASH_BEARING_URLS = [
    pytest.param("/orders/manual-order-notices/BTC%2FUSDC", id="percent-encoded"),
    pytest.param("/orders/manual-order-notices/BTC/USDC", id="raw-slash"),
]

# The plain-symbol guard: the route must keep matching slash-free symbols
# and they must arrive intact.
PLAIN_SYMBOL = "BTCUSDT"

# The canned notice record the stubbed lookup answers with; the routing
# contract only cares that it passes through the handler's envelope.
CANNED_NOTICES = [{"id": "cancel-1", "kind": "engine_cancel"}]


class _StubNoticeIntents:
    """Recording stub for the controller's notice-lookup dependency."""

    def __init__(self) -> None:
        self.symbols: list[str] = []

    async def list_manual_order_notices(self, symbol: str) -> list[dict[str, Any]]:
        self.symbols.append(symbol)
        return [dict(record) for record in CANNED_NOTICES]


@pytest.fixture
def notice_stub(monkeypatch: pytest.MonkeyPatch) -> _StubNoticeIntents:
    """Stub the controller's notice-lookup dependency (no database)."""
    stub = _StubNoticeIntents()
    monkeypatch.setattr(orders_controller, "placement_intents", stub)
    return stub


@pytest.fixture
def notice_app(notice_stub: _StubNoticeIntents) -> Litestar:
    """A bare Litestar app from the real registered handler.

    No lifespan, no middleware, no database: the real handler runs through
    Litestar's real router, the boundary this regression pins.
    """
    return Litestar(
        route_handlers=[orders_controller.list_manual_order_notices],
        openapi_config=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("url", SLASH_BEARING_URLS)
async def test_notice_feed_route_matches_slash_bearing_symbol_urls(
    notice_stub: _StubNoticeIntents,
    notice_app: Litestar,
    url: str,
) -> None:
    """Criterion 1: a slash-bearing symbol URL matches; the lookup sees the intact symbol.

    Note for the converter repair: Litestar 2.25's path-type parameter
    arrives at the handler WITH a leading slash ('/BTC/USDC' - the routing
    trie normalizes the remainder), so a bare converter swap does not satisfy
    this criterion: the notice lookup must run on the intact 'BTC/USDC', not
    the leading-slash form.
    """
    async with AsyncClient(
        transport=ASGITransport(app=notice_app), base_url="http://test"
    ) as http:
        response = await http.get(url)

    assert response.status_code == 200, (
        "the notice-feed route must match a slash-bearing symbol URL "
        f"({url!r}): the journal stores {SYMBOL!r} and the frontend fetches "
        "encodeURIComponent(symbol); with the {symbol:str} converter the "
        "percent-decoded path 404s before the handler runs, got status "
        f"{response.status_code}"
    )
    assert notice_stub.symbols == [SYMBOL], (
        "the routed handler must run the notice lookup on the intact symbol "
        f"{SYMBOL!r}; got {notice_stub.symbols!r}"
    )
    assert response.json() == {"notices": CANNED_NOTICES}, (
        "the matched route must answer with the handler's notice envelope "
        f"verbatim; got {response.text!r}"
    )


@pytest.mark.asyncio
async def test_notice_feed_route_still_matches_plain_symbols(
    notice_stub: _StubNoticeIntents,
    notice_app: Litestar,
) -> None:
    """Guard: slash-free symbols keep matching and arrive intact.

    The converter repair must not break the route for plain symbols, nor
    widen it so broadly that the exact symbol stops being carried.
    """
    async with AsyncClient(
        transport=ASGITransport(app=notice_app), base_url="http://test"
    ) as http:
        response = await http.get(f"/orders/manual-order-notices/{PLAIN_SYMBOL}")

    assert response.status_code == 200, (
        "the notice-feed route must keep matching plain symbols, got status "
        f"{response.status_code}"
    )
    assert notice_stub.symbols == [PLAIN_SYMBOL], (
        "the plain symbol must arrive at the notice lookup intact, got "
        f"{notice_stub.symbols!r}"
    )


def test_notice_feed_route_handler_is_the_registered_controller_handler() -> None:
    """Criterion 2 (contract side): the routing repair must not swap the handler.

    The t7b frozen suite owns the ``.fn(symbol)`` semantics; this guard only
    pins that the handler the routing tests exercise - and that app.py mounts
    through the controller aggregate - is the very controller function t7b
    drives, so a converter repair cannot silently replace it.
    """
    handler = orders_controller.list_manual_order_notices
    assert handler in orders_controller.route_handlers, (
        "the notice-feed handler must stay registered in the orders "
        "controller's route_handlers list"
    )
    assert handler in app_route_handlers, (
        "the notice-feed handler must stay registered in the controller "
        "aggregate that app.py mounts"
    )
    assert callable(handler.fn), (
        "the routed handler must keep the .fn boundary the frozen t7b suite drives"
    )
