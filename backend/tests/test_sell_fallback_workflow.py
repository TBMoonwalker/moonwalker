"""Tests for the durable market-fallback placement workflow."""

from dataclasses import dataclass
from typing import Any

import pytest
from service.orders.placement.intents import PlacementIntentState
from service.sell_fallback_workflow import DurableSellFallback


@dataclass
class _BeginResult:
    claimed: bool
    operation_id: str
    state: str


class _FakeIntents:
    def __init__(self) -> None:
        self.transitions: list[tuple[str, PlacementIntentState, dict[str, Any]]] = []

    async def transition(
        self, operation_id: str, state: PlacementIntentState, **kwargs: Any
    ) -> None:
        self.transitions.append((operation_id, state, kwargs))


class _FakeWorkflow:
    def __init__(self, intents: _FakeIntents) -> None:
        self.intents = intents

    async def begin(self, order, config, *, action, side, order_type, requested_amount):
        return _BeginResult(claimed=True, operation_id="child-op", state="submitting")

    async def submit(self, operation_id, *, symbol, side, submit):
        return await submit()


class _FakeExchange:
    def __init__(self, status: dict[str, Any]) -> None:
        self._status = status

    async def create_spot_market_sell(self, order, config):
        return dict(self._status)


class _FakeLogger:
    def warning(self, *args: Any, **kwargs: Any) -> None:
        return None


def _fallback(exchange: _FakeExchange, intents: _FakeIntents) -> DurableSellFallback:
    async def _persist(*_args: Any, **_kwargs: Any) -> None:
        return None

    return DurableSellFallback(
        exchange=exchange,
        workflow=_FakeWorkflow(intents),
        persist_limit_fallback=_persist,
        logger=_FakeLogger(),
    )


_REMAINING_ORDER = {
    "operation_id": "parent-op",
    "symbol": "BTC/USDT",
    "total_amount": 0.1,
}
_LIMIT_STATUS = {
    "partial_filled_amount": 0.9,
    "partial_avg_price": 100.0,
    "remaining_amount": 0.1,
    "exchange_order_id": "limit-1",
}


@pytest.mark.asyncio
async def test_zero_fill_market_preflight_rejects_child() -> None:
    # Value: protects=a minimum-notional preflight refusal (no exchange
    # submission) rejects the market child instead of stranding it in
    # SUBMITTING; fails_when=the populated partial status skips the
    # empty-status rejection and the child blocks later placements;
    # why_new=zero-fill durable fallback untested; seam=none (fakes)
    intents = _FakeIntents()
    exchange = _FakeExchange(
        {
            "type": "partial_sell",
            "symbol": "BTC/USDT",
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "remaining_amount": 0.1,
            "unsellable": True,
            "unsellable_reason": "minimum_notional",
        }
    )
    result = await _fallback(exchange, intents).execute(
        dict(_REMAINING_ORDER), {}, dict(_LIMIT_STATUS)
    )
    assert result is not None
    child_states = [state for op, state, _ in intents.transitions if op == "child-op"]
    assert PlacementIntentState.REJECTED in child_states
    assert result["_placement_operation_id"] == "child-op"


@pytest.mark.asyncio
async def test_filled_market_leg_does_not_reject_child() -> None:
    # Value: protects=a market leg that filled is left for the caller
    # to persist and complete; fails_when=the zero-fill rejection
    # misfires on a filled status; why_new=filled durable fallback
    # untested; seam=none (fakes)
    intents = _FakeIntents()
    exchange = _FakeExchange(
        {
            "id": "mkt-1",
            "type": "partial_sell",
            "symbol": "BTC/USDT",
            "partial_filled_amount": 0.05,
            "partial_avg_price": 100.0,
            "remaining_amount": 0.05,
        }
    )
    result = await _fallback(exchange, intents).execute(
        dict(_REMAINING_ORDER), {}, dict(_LIMIT_STATUS)
    )
    assert result is not None
    child_states = [state for op, state, _ in intents.transitions if op == "child-op"]
    assert PlacementIntentState.REJECTED not in child_states
