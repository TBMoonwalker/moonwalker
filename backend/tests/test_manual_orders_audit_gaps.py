"""Coverage-audit regressions for untested manual-order diff behaviors.

Three changed behaviors of the manual-orders feature shipped without a
regression test that would catch a real regression:

1. The manual-buy admission fail-closed guarantee
   (``service/orders/manual_orders.manual_buy_admission_blocked``): when the config
   state cannot be read — the ``snapshot_with_revision`` venue read or the
   fresh denylist read raises — the manual buy must be refused with a typed
   rejection and zero exchange effects. It must never proceed on an
   unverifiable venue/denylist state, and never crash the request with an
   unhandled exception.
2. The buy endpoint's unsupported manual order type
   (``controller/orders.buy_order`` + ``resolve_manual_order_type``): a type
   outside market/limit — whether it arrives as a query parameter or in the
   JSON body — is a 400 before any lifecycle call. A typo'd type must never
   silently become a market buy.
3. The receipt executed-cost evidence-only arithmetic
   (``service/orders/manual_orders._evidence_executed_cost``): when the fill
   evidence carries no usable ``cost`` (absent or non-numeric), the receipt's
   executed cost is ``filled_quantity x average_price`` from the evidence
   alone — never the requested amount, never a crash. Every existing
   receipt assertion supplies an explicit ``cost``, so the precedence branch
   is covered but the fallback branch is not.

Value: protects=the fail-closed admission safety property, the 400 contract
    for unsupported order types, and the evidence-only executed-cost
    arithmetic of the receipt carrier.
fails_when=the broad fail-closed catches are narrowed/removed (a manual buy
    would proceed on unreadable config state or the endpoint would 500), the
    unsupported-type 400 branch is dropped or ``resolve_manual_order_type``
    becomes permissive (a typo'd type would place an unintended market
    buy), or the executed-cost fallback is removed/changed to consult the
    requested amount (receipts from exchanges that omit ``cost`` would lose
    the figure or leak a request-derived value).
why_new=these are new behaviors of this diff; the existing manual-order
    suites cover the deny-gate happy path, the venue flip, the typed
    mismatch, and the evidence ``cost`` precedence branch, but reference
    ``config_state_unavailable`` nowhere, never submit an unsupported type,
    and assert ``executed_cost`` only with an explicit ``cost`` present.
seam=the real lifecycle admission and the real controller handler under
    test; only the exchange transport, the config-state failure injection,
    and the lifecycle collaborator of the endpoint test are faked. The
    receipt fallback is a pure-function unit test on the real assembler.
no_claim=green does not prove the frontend dialog, the notice feed, or a
    live exchange consume these contracts correctly.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import model
import pytest
import pytest_asyncio
import service.config.settings as config_module
from controller import orders as orders_controller
from httpx import ASGITransport, AsyncClient
from litestar import Litestar
from service.config import Config
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.admission.capital_budget import CapitalBudgetService
from service.orders.contracts.order_mutation_result import OrderMutationStatus
from service.orders.manual_orders import assemble_manual_buy_receipt
from tortoise import Tortoise

SYMBOL = "BTC/USDC"


class _StubRedis:
    async def publish(self, _channel, _message) -> int:
        return 1


async def _pinned_config_instance(cls) -> Config:
    """Return the fixture config singleton without the class-level lock."""
    if cls._instance is None:
        cls._instance = Config()
    return cls._instance


@dataclass
class _AuditEnv:
    """One isolated manual-order scenario: DB, config, lifecycle, stub."""

    lifecycle: DcaOrderLifecycle
    config_service: Config
    submissions: list[dict[str, Any]]
    deal_id: str


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    """Real SQLite DB, pinned Config singleton, and a recording exchange stub.

    Mirrors the fixture in test_manual_orders.py so the admission tests run
    against the same real lifecycle flow (the deny-gate happy path proves
    this flow reaches ``manual_buy_admission_blocked``).
    """
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "manual-orders-audit-gaps.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", _StubRedis())
    config_service = Config()
    await config_service.load_all()
    await config_service.set("dry_run", {"value": True, "type": "bool"})
    await config_service.set("exchange", {"value": "binance", "type": "str"})
    await config_service.set("capital_max_fund", {"value": 1000.0, "type": "float"})
    Config._instance = config_service
    monkeypatch.setattr(Config, "instance", classmethod(_pinned_config_instance))
    CapitalBudgetService._leases.clear()

    lifecycle = DcaOrderLifecycle()
    deal_id = "deal-audit-gaps"
    submissions: list[dict[str, Any]] = []

    async def create_spot_market_buy(
        order: dict[str, Any], _config: dict[str, Any]
    ) -> dict[str, Any]:
        submissions.append(dict(order))
        return {
            **order,
            "amount": 0.001,
            "price": 25000.0,
            "fees": 0.001,
            "orderid": "exchange-audit-1",
            "id": "exchange-audit-1",
        }

    async def noop_close() -> None:
        return None

    monkeypatch.setattr(
        lifecycle.exchange, "create_spot_market_buy", create_spot_market_buy
    )
    monkeypatch.setattr(lifecycle.exchange, "close", noop_close)

    await model.OpenTrades.create(symbol=SYMBOL, deal_id=deal_id, current_price=95.0)
    await model.Trades.create(
        timestamp="1778000000000",
        ordersize=100.0,
        fee=0.0,
        precision=8,
        amount=1.0,
        amount_fee=0.0,
        price=100.0,
        symbol=SYMBOL,
        deal_id=deal_id,
        orderid="seed-base-1",
        bot="test",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        direction="long",
        side="buy",
    )

    scenario = _AuditEnv(
        lifecycle=lifecycle,
        config_service=config_service,
        submissions=submissions,
        deal_id=deal_id,
    )
    try:
        yield scenario
    finally:
        CapitalBudgetService._leases.clear()
        Config._instance = None
        await Tortoise.close_connections()


# ---------------------------------------------------------------------------
# 1. Fail-closed manual-buy admission on unreadable config state.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_buy_fails_closed_when_the_config_snapshot_state_is_unreadable(
    env: _AuditEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manual buy is refused when the venue-read config state raises.

    ``manual_buy_admission_blocked`` reads the venue binding from
    ``Config.snapshot_with_revision``; when that read fails the admission
    must fail closed (typed rejection, zero exchange effects) instead of
    proceeding on an unverifiable venue state or escaping as a 500.
    """
    config = env.config_service.snapshot()

    async def _unreadable_snapshot() -> tuple[dict[str, Any], int]:
        raise RuntimeError("config state unreadable")

    monkeypatch.setattr(
        env.config_service, "snapshot_with_revision", _unreadable_snapshot
    )

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-audit-snapshot-unreadable"
    )

    assert result.status is OrderMutationStatus.REJECTED, (
        "an unreadable config state must fail closed as a typed rejection, "
        f"got {result!r}"
    )
    assert result.applied is False
    assert env.submissions == [], (
        "a manual buy under an unreadable config state must reach no exchange effect"
    )


@pytest.mark.asyncio
async def test_manual_buy_fails_closed_when_the_denylist_state_is_unreadable(
    env: _AuditEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manual buy is refused when the fresh denylist read raises.

    The under-lock deny-gate reads the denylist from the live config store;
    when that read fails the admission must fail closed (typed rejection,
    zero exchange effects) instead of treating an unreadable denylist as an
    empty one.
    """
    config = env.config_service.snapshot()
    original_get = env.config_service.get

    def _poisoned_get(key: str, default: Any | None = None) -> Any | None:
        if key == "pair_denylist":
            raise RuntimeError("denylist state unreadable")
        return original_get(key, default)

    monkeypatch.setattr(env.config_service, "get", _poisoned_get)

    result = await env.lifecycle.receive_buy_signal_result(
        SYMBOL, 25.0, config, operation_id="op-audit-denylist-unreadable"
    )

    assert result.status is OrderMutationStatus.REJECTED, (
        f"an unreadable denylist must fail closed as a typed rejection, got {result!r}"
    )
    assert result.applied is False
    assert env.submissions == [], (
        "a manual buy under an unreadable denylist must reach no exchange effect"
    )


# ---------------------------------------------------------------------------
# 2. The buy endpoint rejects an unsupported manual order type before any call.
# ---------------------------------------------------------------------------


class _RecordingBuyLifecycle:
    """Lifecycle double that records any call and fails the test on one."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def receive_buy_signal_result(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append("market")
        raise AssertionError(
            "an unsupported manual order type must be rejected before any "
            "lifecycle call"
        )

    async def receive_manual_limit_buy_result(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append("limit")
        raise AssertionError(
            "an unsupported manual order type must be rejected before any "
            "lifecycle call"
        )


class _FakeConfig:
    def snapshot(self) -> dict[str, Any]:
        return {"tp": 1, "bo": 12}


class _ConfigStub:
    @staticmethod
    async def instance() -> _FakeConfig:
        return _FakeConfig()


def _app(handler: Any) -> Litestar:
    return Litestar(route_handlers=[handler], openapi_config=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["query", "body"])
async def test_buy_endpoint_rejects_an_unsupported_manual_order_type_with_400(
    monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    """A type outside market/limit is a 400, never a silent market buy.

    ``resolve_manual_order_type`` returns None for anything but an absent
    type, ``market``, or ``limit``; the controller must translate that into
    the documented 400 before any lifecycle call, whether the type arrives
    as a query parameter or in the JSON body. A permissive resolution would
    turn an operator typo (for example ``limtt``) into an unintended market
    buy.
    """
    lifecycle = _RecordingBuyLifecycle()
    monkeypatch.setattr(orders_controller, "order_lifecycle", lifecycle)
    monkeypatch.setattr(orders_controller, "Config", _ConfigStub)

    async with AsyncClient(
        transport=ASGITransport(app=_app(orders_controller.buy_order)),
        base_url="http://test",
    ) as http:
        if channel == "query":
            response = await http.post(
                "/orders/buy/BTC-USDC/25.0", params={"type": "limtt"}
            )
        else:
            response = await http.post(
                "/orders/buy/BTC-USDC/25.0", json={"type": "limtt"}
            )

    assert response.status_code == 400, (
        f"an unsupported manual order type must be a documented 400, got "
        f"{response.status_code}: {response.text}"
    )
    assert lifecycle.calls == [], (
        "an unsupported manual order type must reach no lifecycle call, "
        f"got {lifecycle.calls!r}"
    )


# ---------------------------------------------------------------------------
# 3. The receipt executed-cost falls back to evidence-only arithmetic.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("evidence_cost", ["__absent__", "not-a-number"])
def test_receipt_executed_cost_falls_back_to_evidence_only_arithmetic(
    evidence_cost: str,
) -> None:
    """Without a usable evidence ``cost``, executed cost is qty x price.

    The exchange evidence's ``cost`` wins when present and numeric;
    otherwise the executed cost is the evidence-only arithmetic
    ``filled_quantity x average_price`` (0.002 x 25000 = 50.0 here). The
    requested amount is never consulted, so a request-derived figure can
    never leak in, and unusable evidence must not crash the assembly.
    """
    evidence: dict[str, Any] = {
        "ordersize": 25.0,
        "amount": 0.002,
        "price": 25000.0,
        "fees": 0.0005,
        "orderid": "exchange-audit-cost-1",
    }
    if evidence_cost != "__absent__":
        evidence["cost"] = evidence_cost
    intent = SimpleNamespace(result_json=json.dumps(evidence))

    receipt = assemble_manual_buy_receipt(intent)

    assert receipt is not None, (
        "evidence with amount and price must always assemble a receipt"
    )
    assert receipt["executed_cost"] == pytest.approx(50.0), (
        "without a usable evidence cost, the executed cost must be the "
        f"evidence-only arithmetic 0.002 x 25000 = 50.0; got "
        f"{receipt['executed_cost']!r}"
    )
    assert receipt["executed_cost"] != pytest.approx(25.0), (
        "the executed cost must never restate the requested amount"
    )
    assert receipt["intended_spend"] == pytest.approx(25.0)
    assert receipt["filled_quantity"] == pytest.approx(0.002)
    assert receipt["average_price"] == pytest.approx(25000.0)
    assert receipt["exchange_order_id"] == "exchange-audit-cost-1"
