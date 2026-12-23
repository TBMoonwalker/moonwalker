import json
import os
from decimal import Decimal
from typing import Any

import model
import pytest
import service.orders.admission.capital_budget_logic as capital_budget_logic
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.admission.capital_budget import (
    CapitalBudgetService,
    load_pending_capital,
)
from service.trading import AccumulationStateError
from tortoise import Tortoise


def test_capital_budget_blocks_when_global_max_fund_is_exceeded() -> None:
    check = capital_budget_logic.evaluate_capital_budget(
        {
            "capital_max_fund": 100,
            "capital_reserve_safety_orders": False,
        },
        {"symbol": "BTC/USDT", "ordersize": 25.0},
        funds_locked=80.0,
        open_trade_reserve=0.0,
        pending_quote=0.0,
        closed_profit=0.0,
    )

    assert check.ok is False
    assert check.reason == "capital_budget_exceeded"
    assert check.principal_limit == 100.0


def test_capital_budget_stretches_only_realized_positive_profit() -> None:
    config = {
        "capital_max_fund": 100,
        "capital_reserve_safety_orders": False,
        "autopilot": True,
        "autopilot_profit_stretch_enabled": True,
        "autopilot_profit_stretch_ratio": 0.5,
        "autopilot_profit_stretch_max": 20,
    }

    stretched = capital_budget_logic.evaluate_capital_budget(
        config,
        {"symbol": "BTC/USDT", "ordersize": 15.0},
        funds_locked=100.0,
        open_trade_reserve=0.0,
        pending_quote=0.0,
        closed_profit=50.0,
    )
    loss_case = capital_budget_logic.evaluate_capital_budget(
        config,
        {"symbol": "BTC/USDT", "ordersize": 1.0},
        funds_locked=100.0,
        open_trade_reserve=0.0,
        pending_quote=0.0,
        closed_profit=-50.0,
    )

    assert stretched.ok is True
    assert stretched.effective_limit == 120.0
    assert stretched.stretch_quote == 20.0
    assert loss_case.ok is False
    assert loss_case.effective_limit == 100.0


def test_base_order_reserves_baseline_ladder() -> None:
    config = {
        "capital_max_fund": 10_000,
        "capital_reserve_safety_orders": True,
        "dynamic_dca": True,
        "mstc": 5,
        "autopilot": True,
        "autopilot_profit_stretch_enabled": True,
        "autopilot_profit_stretch_ratio": 1.0,
        "autopilot_profit_stretch_max": 1_000,
    }

    check = capital_budget_logic.evaluate_capital_budget(
        config,
        {
            "symbol": "NIL/USDC",
            "ordersize": 12.0,
            "baseorder": True,
        },
        funds_locked=0.0,
        open_trade_reserve=0.0,
        pending_quote=0.0,
        closed_profit=1_000.0,
    )

    assert check.ok is True
    assert check.required_quote == 72.0


def test_missing_safety_reserve_config_defaults_to_order_only_requirement() -> None:
    check = capital_budget_logic.evaluate_capital_budget(
        {
            "capital_max_fund": 100.0,
            "dynamic_dca": True,
            "mstc": 5,
        },
        {
            "symbol": "PARTI/USDC",
            "ordersize": 12.0,
            "baseorder": True,
        },
        funds_locked=0.0,
        open_trade_reserve=0.0,
        pending_quote=0.0,
        closed_profit=0.0,
    )

    assert check.ok is True
    assert check.reserve_safety_orders is False
    assert check.required_quote == 12.0


def test_stretched_safety_order_consumes_only_extra_budget_above_reserve() -> None:
    config = {
        "capital_reserve_safety_orders": True,
        "dynamic_dca": True,
        "bo": 12.0,
        "mstc": 5,
        "autopilot": True,
        "autopilot_profit_stretch_enabled": True,
    }

    order_quote, required_quote = (
        capital_budget_logic.calculate_order_budget_requirement(
            config,
            {
                "symbol": "NIL/USDC",
                "ordersize": 30.0,
                "baseorder": False,
                "safetyorder": True,
                "order_count": 1,
            },
        )
    )

    assert order_quote == 30.0
    assert required_quote == 18.0


def test_capital_budget_buffer_accepts_ui_percent_and_api_ratio() -> None:
    assert capital_budget_logic.normalize_buffer_pct(50) == 0.5
    assert capital_budget_logic.normalize_buffer_pct("0.5") == 0.5
    assert capital_budget_logic.normalize_buffer_pct("2") == 0.02

    percent_input = capital_budget_logic.evaluate_capital_budget(
        {
            "capital_max_fund": 10_000,
            "capital_reserve_safety_orders": True,
            "capital_budget_buffer_pct": 50,
            "dynamic_dca": True,
            "mstc": 5,
        },
        {
            "symbol": "CGPT/USDC",
            "ordersize": 12.0,
            "baseorder": True,
        },
        funds_locked=0.0,
        open_trade_reserve=0.0,
        pending_quote=0.0,
        closed_profit=0.0,
    )

    ratio_input = capital_budget_logic.evaluate_capital_budget(
        {
            "capital_max_fund": 10_000,
            "capital_reserve_safety_orders": True,
            "capital_budget_buffer_pct": 0.5,
            "dynamic_dca": True,
            "mstc": 5,
        },
        {
            "symbol": "CGPT/USDC",
            "ordersize": 12.0,
            "baseorder": True,
        },
        funds_locked=0.0,
        open_trade_reserve=0.0,
        pending_quote=0.0,
        closed_profit=0.0,
    )

    assert percent_input.required_quote == 108.0
    assert ratio_input.required_quote == 108.0


def test_open_trade_reserve_is_zero_when_safety_reserve_is_disabled() -> None:
    reserve = capital_budget_logic.estimate_open_trade_reserve(
        {
            "capital_reserve_safety_orders": False,
            "dynamic_dca": False,
            "so": 1200.0,
            "mstc": 5,
            "os": 2.0,
        },
        [
            {
                "symbol": "PARTI/USDC",
                "so_count": 0,
                "cost": 12.0,
            }
        ],
    )

    assert reserve == 0.0


@pytest.mark.asyncio
async def test_runtime_state_does_not_subtract_reserve_when_disabled(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    try:
        await model.OpenTrades.create(symbol="PARTI/USDC", cost=12.0, so_count=0)
        service = CapitalBudgetService()

        state = await service.get_runtime_state(
            {
                "capital_max_fund": 2000.0,
                "capital_reserve_safety_orders": False,
                "dynamic_dca": False,
                "so": 1200.0,
                "mstc": 5,
                "os": 2.0,
            }
        )

        assert state["capital_budget_available"] is True
        assert state["capital_funds_locked"] == 12.0
        assert state["capital_open_trade_reserve"] == 0.0
        assert state["capital_available_quote"] == 1988.0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_runtime_state_reserves_baseline_dca_ladder_when_enabled(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    try:
        await model.OpenTrades.create(symbol="PARTI/USDC", cost=12.0, so_count=0)
        service = CapitalBudgetService()

        state = await service.get_runtime_state(
            {
                "capital_max_fund": 2000.0,
                "capital_reserve_safety_orders": True,
                "dynamic_dca": True,
                "bo": 12.0,
                "mstc": 5,
            }
        )

        assert state["capital_budget_available"] is True
        assert state["capital_funds_locked"] == 12.0
        assert state["capital_open_trade_reserve"] == 60.0
        assert state["capital_available_quote"] == 1928.0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_capital_budget_lease_blocks_overlapping_buy_admission(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    service = CapitalBudgetService()
    CapitalBudgetService._leases.clear()

    try:
        first_lease, first_check = await service.acquire_order_lease(
            {"symbol": "BTC/USDT", "ordersize": 60.0},
            {
                "capital_max_fund": 100.0,
                "capital_reserve_safety_orders": False,
            },
        )
        second_lease, second_check = await service.acquire_order_lease(
            {"symbol": "ETH/USDT", "ordersize": 50.0},
            {
                "capital_max_fund": 100.0,
                "capital_reserve_safety_orders": False,
            },
        )
        await second_lease.release()

        assert first_check.ok is True
        assert second_check.ok is False
        assert second_check.reason == "capital_budget_exceeded"
        assert second_check.pending_quote == 60.0

        await first_lease.release()
        third_lease, third_check = await service.acquire_order_lease(
            {"symbol": "SOL/USDT", "ordersize": 50.0},
            {
                "capital_max_fund": 100.0,
                "capital_reserve_safety_orders": False,
            },
        )
        await third_lease.release()

        assert third_check.ok is True
        assert CapitalBudgetService._pending_reserved_quote() == 0.0
    finally:
        CapitalBudgetService._leases.clear()
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_receive_buy_order_blocks_live_buy_over_global_cap(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    try:
        await model.OpenTrades.create(symbol="ETH/USDT", cost=90.0, so_count=0)
        lifecycle = DcaOrderLifecycle()
        exchange_calls = {"count": 0}

        async def fake_create_spot_market_buy(_order, _config) -> None:
            exchange_calls["count"] += 1
            return None

        async def fake_close() -> None:
            return None

        monkeypatch.setattr(
            lifecycle.exchange,
            "create_spot_market_buy",
            fake_create_spot_market_buy,
        )
        monkeypatch.setattr(lifecycle.exchange, "close", fake_close)

        result = await lifecycle.receive_buy_order(
            {
                "ordersize": 20.0,
                "symbol": "BTC/USDT",
                "direction": "long",
                "botname": "asap_BTC/USDT",
                "baseorder": True,
                "safetyorder": False,
                "order_count": 0,
                "ordertype": "market",
                "so_percentage": None,
                "side": "buy",
            },
            {
                "capital_max_fund": 100.0,
                "capital_reserve_safety_orders": False,
            },
        )

        assert result is False
        assert exchange_calls["count"] == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_ledger_buy_add_warns_but_persists_when_over_budget(
    monkeypatch,
) -> None:
    lifecycle = DcaOrderLifecycle()
    persisted: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def fake_get_open_trades_by_symbol(_symbol: str) -> list[dict[str, Any]]:
        return [
            {
                "symbol": "BTC/USDC",
                "so_count": 1,
                "amount": 1.0,
                "cost": 100.0,
            }
        ]

    async def fake_get_trades_by_symbol(_symbol: str) -> list[dict[str, Any]]:
        return [
            {"timestamp": "1000", "price": 100.0, "baseorder": True},
            {"timestamp": "2000", "price": 90.0, "safetyorder": True},
        ]

    async def fake_get_trades_for_orders(_symbol: str) -> dict[str, Any]:
        return {
            "safetyorders_count": 1,
            "bot": "asap_BTC/USDC",
            "ordertype": "market",
            "direction": "long",
        }

    async def fake_persist_manual_buy_add(
        symbol: str,
        trade_payload: dict[str, Any],
        open_trade_payload: dict[str, Any],
    ) -> None:
        persisted.append((symbol, trade_payload, open_trade_payload))

    monkeypatch.setattr(
        lifecycle.trades,
        "get_open_trades_by_symbol",
        fake_get_open_trades_by_symbol,
    )
    monkeypatch.setattr(
        lifecycle.trades,
        "get_trades_by_symbol",
        fake_get_trades_by_symbol,
    )
    monkeypatch.setattr(
        lifecycle.trades,
        "get_trades_for_orders",
        fake_get_trades_for_orders,
    )
    monkeypatch.setattr(
        "service.dca.order_lifecycle.persist_manual_buy_add",
        fake_persist_manual_buy_add,
    )

    async def fake_budget_warning(*_args, **_kwargs) -> dict[str, Any]:
        return {"reason": "capital_budget_exceeded"}

    monkeypatch.setattr(
        lifecycle,
        "_build_manual_buy_budget_warning",
        fake_budget_warning,
    )

    result = await lifecycle.receive_manual_buy_add(
        symbol="BTC/USDC",
        date_input="3000",
        price_raw=80.0,
        amount_raw=0.5,
        config={"capital_max_fund": 100.0},
    )

    assert result["capital_budget_warning"]["reason"] == "capital_budget_exceeded"
    assert persisted


@pytest.mark.asyncio
async def test_public_reservation_guard_and_snapshot_keep_atomic_binding(monkeypatch):
    import asyncio
    from dataclasses import FrozenInstanceError
    from decimal import Decimal
    from unittest.mock import AsyncMock

    from service.orders.admission.capital_budget import CapitalBudgetUsage

    service = CapitalBudgetService()
    monkeypatch.setattr(CapitalBudgetService, "_leases", {})
    monkeypatch.setattr(
        service, "_load_usage", AsyncMock(return_value=CapitalBudgetUsage(0, 0, 0, 0))
    )
    lease, check = await service.acquire_order_lease(
        {"symbol": "BTC/USDC", "ordersize": 10},
        {"capital_max_fund": 100, "capital_reserve_safety_orders": False},
    )
    assert check.ok
    async with service.reservation_guard():
        snapshot = service.reservation_snapshot()
        binding = asyncio.create_task(lease.bind_operation("durable-1"))
        await asyncio.sleep(0)
        assert not binding.done()
        assert snapshot[0].quote >= Decimal(10)
        with pytest.raises(FrozenInstanceError):
            snapshot[0].operation_id = "changed"
    await binding
    assert snapshot[0].operation_id is None
    assert service.reservation_snapshot()[0].operation_id == "durable-1"
    await lease.release()
    assert service.reservation_snapshot() == ()


async def _init_capital_db(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'test.sqlite'}", modules={"models": ["model"]}
    )
    await Tortoise.generate_schemas()


async def _seed_buy_placement(
    operation_id: str = "op-1",
    *,
    reserved_quote: float = 200.0,
    checkpoint: dict[str, Any] | None = None,
):
    placement = await model.PlacementIntent.create(
        operation_id=operation_id,
        exchange_name="test",
        symbol="BTC/USDC",
        action="buy",
        side="buy",
        order_type="market",
        state="accepted",
        reserved_quote=reserved_quote,
    )
    if checkpoint is not None:
        activation = await model.AccumulationActivation.create(
            symbol="BTC/USDC", account_scope="test-account"
        )
        await model.AccumulationFillCheckpoint.create(
            placement=placement,
            activation=activation,
            quote_cost=checkpoint.get("quote_cost", "0"),
            fees_json=checkpoint.get("fees_json", "{}"),
            evidence_json="{}",
        )
    return placement


@pytest.mark.asyncio
async def test_load_pending_capital_without_checkpoint_returns_reserved(
    tmp_path, monkeypatch
):
    await _init_capital_db(tmp_path, monkeypatch)
    try:
        await _seed_buy_placement(reserved_quote=100.0)
        assert await load_pending_capital() == {"op-1": Decimal("100.0")}
    finally:
        await Tortoise.close_connections()


@pytest.mark.parametrize(
    ("fees_json", "expected"),
    [
        # Only the quote-currency fee is spent against the quote reserve.
        (json.dumps({"USDC": "0.5", "BTC": "0.001"}), Decimal("139.5")),
        # No quote-currency fee recorded: the "0" default applies.
        ("{}", Decimal("140")),
        ('{"BTC": "0.001"}', Decimal("140")),
    ],
)
@pytest.mark.asyncio
async def test_load_pending_capital_valid_checkpoint_subtracts_quote_and_fee(
    tmp_path, monkeypatch, fees_json, expected
):
    # Value: protects=Phase 4 #5's shared validator on the reservation
    # path; fails_when=quote cost or the quote-currency fee is dropped or
    # double-counted, or a missing quote fee is treated as an error;
    # why_new=checkpoint arithmetic now runs through the trading leaf via
    # the capital-budget wrapper; seam=DB rows; no_claim=gate decisions.
    await _init_capital_db(tmp_path, monkeypatch)
    try:
        await _seed_buy_placement(
            reserved_quote=200.0,
            checkpoint={"quote_cost": "60", "fees_json": fees_json},
        )
        assert await load_pending_capital() == {"op-1": expected}
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_load_pending_capital_checkpoint_never_goes_negative(
    tmp_path, monkeypatch
):
    await _init_capital_db(tmp_path, monkeypatch)
    try:
        await _seed_buy_placement(
            reserved_quote=50.0,
            checkpoint={"quote_cost": "60", "fees_json": '{"USDC": "1"}'},
        )
        assert await load_pending_capital() == {"op-1": Decimal("0")}
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "checkpoint",
    [
        {"quote_cost": "bad", "fees_json": "{}"},
        {"quote_cost": "-1", "fees_json": "{}"},
        {"quote_cost": "NaN", "fees_json": "{}"},
        {"quote_cost": "Infinity", "fees_json": "{}"},
        {"quote_cost": "1e129", "fees_json": "{}"},
        {"quote_cost": "1e-128", "fees_json": "{}"},
        {"quote_cost": "60", "fees_json": '{"USDC": "bad"}'},
        {"quote_cost": "60", "fees_json": '{"USDC": "-1"}'},
        {"quote_cost": "60", "fees_json": '{"USDC": "1e129"}'},
        # Fee expansion beyond the output bound (the quote-cost cases
        # above isolate the same bound for the other field).
        {"quote_cost": "60", "fees_json": '{"USDC": "1e-128"}'},
        # Non-string JSON fee values: fees.get() feeds them to the
        # wrapper unconverted, so a number, null or bool must raise
        # through the bounded-decimal guard instead of Decimal().
        {"quote_cost": "60", "fees_json": '{"USDC": 0.5}'},
        {"quote_cost": "60", "fees_json": '{"USDC": null}'},
        {"quote_cost": "60", "fees_json": '{"USDC": true}'},
        # Input-length bound on the quote cost itself, isolated with a
        # zero-padded value whose canonical form stays short.
        {"quote_cost": "0" * 129, "fees_json": "{}"},
        # Duplicate currency keys: json.loads silently keeps the last
        # occurrence, which would let a large trailing fee release the
        # whole pending commitment instead of blocking admission.
        {"quote_cost": "60", "fees_json": '{"USDC": "0.5", "USDC": "140"}'},
        {"quote_cost": "60", "fees_json": '{"BTC": "0.001", "BTC": "0.002"}'},
        # Case-variant spellings of one currency are duplicates too:
        # the writer uppercases and aggregates, so both orders must
        # fail closed instead of letting fees.get pick one spelling.
        {"quote_cost": "60", "fees_json": '{"usdc": "0.5", "USDC": "140"}'},
        {"quote_cost": "60", "fees_json": '{"USDC": "0.5", "usdc": "140"}'},
        # Duplicate keys in a nested object: object_pairs_hook recurses,
        # so a nested duplicate must fail closed like a top-level one.
        {
            "quote_cost": "60",
            "fees_json": '{"nested": {"USDC": "0.001", "USDC": "0.002"}}',
        },
        # Malformed JSON syntax (JSONDecodeError branch in _load_fee_totals).
        {"quote_cost": "60", "fees_json": ""},
        {"quote_cost": "60", "fees_json": "{"},
        {"quote_cost": "60", "fees_json": '{"USDC": "0.5",}'},
        {"quote_cost": "60", "fees_json": "not-json"},
        {"quote_cost": "60", "fees_json": "[]"},
        {"quote_cost": "60", "fees_json": '"not-a-dict"'},
        # Scalar JSON values are non-dicts too, like the list/string cases.
        {"quote_cost": "60", "fees_json": "123"},
        {"quote_cost": "60", "fees_json": "true"},
        {"quote_cost": "60", "fees_json": "null"},
    ],
)
async def test_load_pending_capital_malformed_checkpoint_raises_state_error(
    tmp_path, monkeypatch, checkpoint
):
    # Value: protects=malformed checkpoints blocking admission through
    # the shared validator; fails_when=a bad quote cost or fee total is
    # coerced to zero instead of raising; why_new=Phase 4 #5 moved the
    # validator; seam=DB rows; no_claim=gate decisions (see preview
    # parity). The rows pin non-string JSON fee values, the fee output
    # bound, the quote-cost input-length bound, duplicate (incl.
    # nested) fee keys, malformed JSON syntax, and non-dict fee totals
    # through the DB checkpoint path, not only through the leaf.
    await _init_capital_db(tmp_path, monkeypatch)
    try:
        await _seed_buy_placement(reserved_quote=200.0, checkpoint=checkpoint)
        with pytest.raises(AccumulationStateError) as excinfo:
            await load_pending_capital()
        if str(excinfo.value) != "Invalid checkpoint fee totals.":
            assert isinstance(excinfo.value.__cause__, ValueError)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_load_pending_capital_negative_reserved_raises_state_error(
    tmp_path, monkeypatch
):
    await _init_capital_db(tmp_path, monkeypatch)
    try:
        await _seed_buy_placement(reserved_quote=-5.0)
        with pytest.raises(AccumulationStateError):
            await load_pending_capital()
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_load_usage_marks_malformed_checkpoint_unavailable(tmp_path, monkeypatch):
    # Value: protects=invalid reservation checkpoints blocking admission
    # end-to-end; fails_when=_load_usage swallows a bad checkpoint and
    # reports available budget; why_new=Phase 4 #5 re-sourced the
    # validator; seam=CapitalBudgetService._load_usage.
    await _init_capital_db(tmp_path, monkeypatch)
    try:
        await _seed_buy_placement(
            reserved_quote=200.0,
            checkpoint={"quote_cost": "bad", "fees_json": "{}"},
        )
        usage = await CapitalBudgetService()._load_usage(
            {"capital_max_fund": 1000.0, "capital_reserve_safety_orders": False}
        )
        assert usage.unavailable_reason == "capital_budget_unavailable"
        assert usage.durable_pending_quote == 0.0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("remaining_cost", "expected_funds_locked", "expected_unavailable"),
    [
        ("123.456", 123.456, None),
        ("bad", 0.0, "capital_budget_unavailable"),
        ("-1", 0.0, "capital_budget_unavailable"),
        ("1e129", 0.0, "capital_budget_unavailable"),
        (None, 0.0, "capital_budget_unavailable"),
    ],
)
async def test_load_usage_accumulation_remaining_cost_uses_bounded_decimal(
    tmp_path, monkeypatch, remaining_cost, expected_funds_locked, expected_unavailable
):
    # Value: protects=_load_usage's accumulation remaining-cost path, the
    # second DB call site of the capital-budget canonical_decimal wrapper
    # introduced by Phase 4 #5; fails_when=a malformed, negative,
    # out-of-bounds or missing remaining cost is coerced (or crashes)
    # instead of failing the usage snapshot closed, or a valid exact
    # string stops contributing to funds_locked; why_new=no test
    # exercised this call site before the wrapper move; seam=DB OpenTrades
    # row with lifecycle_mode="accumulation".
    await _init_capital_db(tmp_path, monkeypatch)
    try:
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            lifecycle_mode="accumulation",
            accumulation_remaining_cost=remaining_cost,
            cost=999.0,
        )
        usage = await CapitalBudgetService()._load_usage(
            {
                "capital_max_fund": 1000.0,
                "capital_reserve_safety_orders": False,
                "currency": "USDC",
            }
        )
        assert usage.unavailable_reason == expected_unavailable
        assert usage.funds_locked == expected_funds_locked
        if expected_unavailable is None:
            assert usage.funds_locked_exact == "123.456"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fees_json",
    [
        '{"USDC": "0.5", "USDC": "140"}',
        '{"BTC": "0.001", "BTC": "0.002"}',
        '{"nested": {"USDC": "0.001", "USDC": "0.002"}}',
        '{"usdc": "0.5", "USDC": "140"}',
    ],
)
async def test_duplicate_fee_checkpoint_fails_gate_closed(
    tmp_path, monkeypatch, fees_json
):
    # Value: protects=duplicate fee keys blocking the admission gate, not
    # only load_pending_capital; fails_when=json.loads last-wins silently
    # releases pending capital and check_order admits the order;
    # why_new=_load_fee_totals fail-closed behaviour is new in Phase 4 #5;
    # seam=DB checkpoint row through CapitalBudgetService.check_order;
    # no_claim=load_pending_capital raising (see malformed-checkpoint table).
    await _init_capital_db(tmp_path, monkeypatch)
    try:
        await _seed_buy_placement(
            reserved_quote=200.0,
            checkpoint={"quote_cost": "60", "fees_json": fees_json},
        )
        check = await CapitalBudgetService().check_order(
            {"symbol": "BTC/USDC", "ordersize": 50.0},
            {"capital_max_fund": 200.0, "capital_reserve_safety_orders": False},
        )
        assert check.ok is False
        assert check.reason == "capital_budget_unavailable"
    finally:
        await Tortoise.close_connections()
