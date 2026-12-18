"""Controller-contract regressions for the manual-order order endpoints.

Value: protects=the HTTP contract of POST /orders/buy/manual and
    POST /orders/buy/{symbol}/{ordersize}: the record-buy handler must hand
    the lifecycle a dict snapshot (the lifecycle types ``config`` as
    ``dict[str, Any]`` and does ``"capital_max_fund" in config``), and the
    buy handler must translate an invalid-input ``ValueError`` (e.g. a
    non-numeric order size reaching ``float(ordersize)``) into the documented
    400 rather than an unhandled 500.
fails_when=the record-buy handler passes the Config service object (a
    non-container) into the lifecycle, or the buy handler lets a
    ``ValueError`` from order-size coercion escape as a bare 500.
why_new=the existing lifecycle tests call ``receive_manual_buy_add`` /
    ``receive_buy_signal_result`` directly with a dict config, so they never
    exercise the controller's argument type or its ValueError boundary; a
    green lifecycle suite did not catch either defect.
seam=none (the controller handler under test is the real one; only the
    lifecycle collaborator and the Config instance are faked).
no_claim=green does not prove the exchange placement, capital-budget
    reservation, or the frontend dialog consume these contracts correctly.
"""

from typing import Any

import pytest
from controller import orders as orders_controller
from httpx import ASGITransport, AsyncClient
from litestar import Litestar

_RECORD_PAYLOAD = {
    "symbol": "LINK/USDC",
    "date": "2026-12-18T08:45:00Z",
    "price": 20,
    "amount": 0.5,
}


class _FakeConfig:
    """Mimics the real Config service object: NOT a mapping container."""

    def snapshot(self) -> dict[str, Any]:
        return {"tp": 1, "bo": 12}


class _ConfigStub:
    @staticmethod
    async def instance() -> _FakeConfig:
        return _FakeConfig()


class _RecordingLifecycle:
    """Captures the config argument the controller hands to the lifecycle."""

    def __init__(self) -> None:
        self.config_arg: Any = None

    async def receive_manual_buy_add(
        self,
        *,
        symbol: str,
        date_input: Any,
        price_raw: Any,
        amount_raw: Any,
        config: Any,
    ) -> dict[str, Any]:
        self.config_arg = config
        return {"symbol": symbol}


class _RaisingLifecycle:
    """Reproduces the real ValueError from float(ordersize) on bad input."""

    async def receive_buy_signal_result(
        self, symbol: str, ordersize: Any, config: Any, *, operation_id: Any = None
    ) -> Any:
        raise ValueError("could not convert string to float: 'abc'")

    async def receive_manual_limit_buy_result(
        self,
        symbol: str,
        ordersize: Any,
        config: Any,
        *,
        price_raw: Any = None,
        operation_id: Any = None,
    ) -> Any:
        raise ValueError("could not convert string to float: 'abc'")


def _app(handler: Any) -> Litestar:
    return Litestar(route_handlers=[handler], openapi_config=None)


@pytest.mark.asyncio
async def test_add_manual_buy_passes_dict_snapshot_to_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: ISSUE-001 — record-buy must pass a dict, not the Config object.

    The real lifecycle does ``"capital_max_fund" in config``; a Config service
    object is not a container, so passing it raises TypeError -> bare 500.
    """
    # Regression: ISSUE-001 — Record buy 500s on every valid request
    # Found by /qa on 2026-12-18
    # Report: .gstack/qa-reports/qa-report-feat-manual-orders-2026-12-18.md
    lifecycle = _RecordingLifecycle()
    monkeypatch.setattr(orders_controller, "order_lifecycle", lifecycle)
    monkeypatch.setattr(orders_controller, "Config", _ConfigStub)

    async with AsyncClient(
        transport=ASGITransport(app=_app(orders_controller.add_manual_buy)),
        base_url="http://test",
    ) as http:
        response = await http.post("/orders/buy/manual", json=_RECORD_PAYLOAD)

    assert response.status_code == 201, response.text
    assert isinstance(lifecycle.config_arg, dict), (
        "add_manual_buy must hand the lifecycle a dict snapshot; the Config "
        "service object is not a container and breaks 'in config' downstream"
    )


@pytest.mark.asyncio
async def test_buy_order_returns_400_for_invalid_order_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: ISSUE-002 — a non-numeric order size must be a 400, not 500.

    The documented contract is "numeric float coercion with 400s"; the raw
    path string reaches ``float(ordersize)`` and raises ValueError, which the
    controller must translate instead of letting it escape as a bare 500.
    """
    # Regression: ISSUE-002 — market buy with non-numeric ordersize 500s
    # Found by /qa on 2026-12-18
    # Report: .gstack/qa-reports/qa-report-feat-manual-orders-2026-12-18.md
    monkeypatch.setattr(orders_controller, "order_lifecycle", _RaisingLifecycle())
    monkeypatch.setattr(orders_controller, "Config", _ConfigStub)

    async with AsyncClient(
        transport=ASGITransport(app=_app(orders_controller.buy_order)),
        base_url="http://test",
    ) as http:
        response = await http.post("/orders/buy/LINK-USDC/abc")

    assert response.status_code == 400, (
        f"expected a documented 400 for a non-numeric order size, got "
        f"{response.status_code}: {response.text}"
    )
