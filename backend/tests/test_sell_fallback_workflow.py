"""Tests for the durable market-fallback placement workflow."""

from dataclasses import dataclass
from typing import Any

import pytest
from service.dca.sell_fallback import DurableSellFallback
from service.orders.exchange.capabilities import ExchangePostSubmissionFailure
from service.orders.placement.intents import PlacementIntentState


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
    def __init__(self, intents: _FakeIntents, *, claimed: bool = True) -> None:
        self.intents = intents
        self._claimed = claimed

    async def begin(self, order, config, *, action, side, order_type, requested_amount):
        return _BeginResult(
            claimed=self._claimed, operation_id="child-op", state="submitting"
        )

    async def submit(self, operation_id, *, symbol, side, submit):
        return await submit()


class _FakeExchange:
    def __init__(
        self,
        status: dict[str, Any],
        *,
        exc: Exception | None = None,
    ) -> None:
        self._status = status
        self._exc = exc
        self.calls = 0

    async def create_spot_market_sell(self, order, config):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return dict(self._status)


class _FakeLogger:
    def __init__(self) -> None:
        self.warnings: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def warning(self, *args: Any, **kwargs: Any) -> None:
        self.warnings.append((args, kwargs))
        return None


def _fallback(
    exchange: _FakeExchange,
    intents: _FakeIntents,
    *,
    claimed: bool = True,
    logger: _FakeLogger | None = None,
    persist_calls: list[tuple[Any, ...]] | None = None,
) -> DurableSellFallback:
    calls = persist_calls if persist_calls is not None else []

    async def _persist(*args: Any, **kwargs: Any) -> None:
        calls.append(args)
        return None

    return DurableSellFallback(
        exchange=exchange,
        workflow=_FakeWorkflow(intents, claimed=claimed),
        persist_limit_fallback=_persist,
        logger=logger if logger is not None else _FakeLogger(),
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


@pytest.mark.asyncio
async def test_duplicate_claim_skips_market_fallback() -> None:
    # Value: protects=an unclaimed market child is skipped without a
    # submission, preserving the first placement; fails_when=an unclaimed
    # child is submitted anyway or returns a status, duplicating the sell;
    # why_new=unclaimed begin path untested; all existing tests claim;
    # seam=none (fakes); no_claim=does not prove real workflow dedup
    # or exchange idempotency.
    intents = _FakeIntents()
    logger = _FakeLogger()
    exchange = _FakeExchange(
        {
            "id": "mkt-1",
            "partial_filled_amount": 0.1,
            "partial_avg_price": 100.0,
        }
    )
    result = await _fallback(exchange, intents, claimed=False, logger=logger).execute(
        dict(_REMAINING_ORDER), {}, dict(_LIMIT_STATUS)
    )
    assert result is None
    assert exchange.calls == 0
    assert all(op != "child-op" for op, _, _ in intents.transitions)
    assert logger.warnings
    assert "duplicate" in str(logger.warnings[0][0][0]).lower()


@pytest.mark.asyncio
async def test_post_submission_failure_marks_child_accepted_and_reraises() -> None:
    # Value: protects=post-submission failure keeps accepted exchange
    # evidence as ACCEPTED and re-raises for reconciliation;
    # fails_when=failure is marked REJECTED/INDETERMINATE or swallowed,
    # losing the accepted order id; why_new=ExchangePostSubmissionFailure
    # branch untested; only preflight and filled paths covered;
    # seam=none (fakes); no_claim=does not prove finalization retry
    # or exchange lookup recovery.
    intents = _FakeIntents()
    exchange = _FakeExchange(
        {},
        exc=ExchangePostSubmissionFailure(
            action="sell",
            symbol="BTC/USDT",
            order={"id": "mkt-accepted"},
            cause=RuntimeError("local finalization failed"),
        ),
    )
    with pytest.raises(ExchangePostSubmissionFailure) as excinfo:
        await _fallback(exchange, intents).execute(
            dict(_REMAINING_ORDER), {}, dict(_LIMIT_STATUS)
        )
    assert excinfo.value.operation_id == "child-op"
    accepted = [
        kwargs
        for op, state, kwargs in intents.transitions
        if op == "child-op" and state == PlacementIntentState.ACCEPTED
    ]
    assert accepted
    assert accepted[0]["exchange_order_id"] == "mkt-accepted"
    assert accepted[0]["reason_code"] == "local_finalization_pending"
    child_states = [state for op, state, _ in intents.transitions if op == "child-op"]
    assert PlacementIntentState.REJECTED not in child_states
    assert PlacementIntentState.INDETERMINATE not in child_states


@pytest.mark.asyncio
async def test_empty_market_status_rejects_child_and_completes_parent() -> None:
    # Value: protects=an empty market response rejects the child,
    # persists the partial limit leg, and completes the parent;
    # fails_when=an empty status is returned as success or the parent
    # stays FILLED, stranding the fallback; why_new=empty market_status
    # branch untested; existing cases use populated unsellable status;
    # seam=none (fakes); no_claim=does not prove persistence durability
    # across a process restart.
    intents = _FakeIntents()
    persist_calls: list[tuple[Any, ...]] = []
    exchange = _FakeExchange({})
    result = await _fallback(exchange, intents, persist_calls=persist_calls).execute(
        dict(_REMAINING_ORDER), {}, dict(_LIMIT_STATUS)
    )
    assert result is None
    rejected = [
        kwargs
        for op, state, kwargs in intents.transitions
        if op == "child-op" and state == PlacementIntentState.REJECTED
    ]
    assert rejected
    assert rejected[0]["reason_code"] == "market_fallback_rejected_or_unfilled"
    parent_states = [state for op, state, _ in intents.transitions if op == "parent-op"]
    assert PlacementIntentState.COMPLETED in parent_states
    assert len(persist_calls) == 1
    assert persist_calls[0][2] == "parent-op"


@pytest.mark.asyncio
async def test_zero_partial_limit_omits_source_operation_id() -> None:
    # Value: protects=a zero-fill limit leg returns a market result
    # without a source operation id; fails_when=_placement_source_
    # operation_id is set, implying a partial fill that did not occur;
    # why_new=partial==0 return branch untested; existing tests use
    # partial 0.9 limit status; seam=none (fakes); no_claim=does not
    # prove caller handling of a missing source id downstream.
    intents = _FakeIntents()
    exchange = _FakeExchange(
        {
            "id": "mkt-1",
            "type": "partial_sell",
            "symbol": "BTC/USDT",
            "partial_filled_amount": 0.1,
            "partial_avg_price": 100.0,
            "remaining_amount": 0.0,
        }
    )
    result = await _fallback(exchange, intents).execute(
        dict(_REMAINING_ORDER),
        {},
        {
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "remaining_amount": 0.1,
        },
    )
    assert result is not None
    assert result["_placement_operation_id"] == "child-op"
    assert "_placement_source_operation_id" not in result
    parent_states = [state for op, state, _ in intents.transitions if op == "parent-op"]
    assert PlacementIntentState.REJECTED in parent_states
