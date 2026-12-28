"""Authenticated preflight and single-submission accumulation lifecycle tests."""

import asyncio
import copy
import json
from dataclasses import asdict, replace
from decimal import ROUND_DOWN, Decimal
from unittest.mock import AsyncMock, patch

import ccxt.async_support as ccxt
import model
import pytest
import pytest_asyncio
from service.accumulation.accounting import persist_accumulation_order
from service.accumulation.contracts import AccumulationStateError
from service.accumulation.evaluation import evaluate_accumulation
from service.accumulation.exchange import (
    AccumulationExchangeAdapter,
    accumulation_account_scope,
    preflight_accumulation_precision,
)
from service.accumulation.execution import AccumulationBuyExecutor
from service.accumulation.lifecycle import (
    AccumulationLifecycleService,
    AccumulationValidationRequest,
)
from service.accumulation.portfolio import AccumulationOffer, prepare_accumulation_buy
from service.accumulation.recovery import AccumulationPlacementRecovery
from service.accumulation.runtime import AccumulationRuntime, build_accumulation_runtime
from service.accumulation.sales import AccumulationCommandExecutor
from service.accumulation.state import load_accumulation_context
from service.accumulation.strategy import (
    AccumulationObservations,
    AccumulationParameters,
    build_accumulation_strategy_document,
    calculate_accumulation_market,
)
from service.orders.admission.capital_budget import (
    CapitalBudgetService,
    load_pending_capital,
)
from service.orders.contracts.lifecycle_mutation import LifecycleMutationCoordinator
from service.orders.contracts.lifecycle_routing import (
    LifecycleRoute,
    load_lifecycle_route,
)
from service.orders.exchange.capabilities import (
    ExchangeOrderLookupResult,
    ExchangeOrderLookupStatus,
)
from service.orders.exchange.transport import Exchange
from service.orders.maintenance import TradingMaintenanceBarrier
from service.orders.placement.intents import PlacementIntentService
from tortoise import Tortoise
from tortoise.exceptions import OperationalError

HOUR = 3600000
NOW = 600 * HOUR + 1000
CONFIG = {
    "trade_mode": "accumulation",
    "exchange": "binance",
    "market": "spot",
    "dry_run": False,
    "key": "test-key-only-api",
    "secret": "test-secret-only",
    "currency": "USDC",
    "capital_max_fund": 1000,
}


class Client:
    id = "binance"
    precisionMode = ccxt.TICK_SIZE

    def __init__(self, clock):
        self.clock = clock
        self.markets = {
            "BTC/USDC": {
                "symbol": "BTC/USDC",
                "spot": True,
                "active": True,
                "precision": {"price": 0.01, "amount": 0.001},
                "limits": {"cost": {"min": 5}, "amount": {"min": 0.001, "max": 100}},
            }
        }
        self.balance = {"free": {"USDC": "1000", "BTC": "0"}, "used": {"USDC": "0"}}
        self.unified_balance = None
        self.unified_fetch_error = None
        self.balance_calls = []
        self.open_orders = []
        self.response = None
        self.failure = None
        self.calls = []
        self.ask = "60"
        self.book_timestamp = None
        self.on_submit = None

    def price_to_precision(self, symbol, value):
        return ccxt.decimal_to_precision(
            value,
            ccxt.ROUND,
            self.markets[symbol]["precision"]["price"],
            self.precisionMode,
        )

    def amount_to_precision(self, symbol, value):
        return ccxt.decimal_to_precision(
            value,
            ccxt.TRUNCATE,
            self.markets[symbol]["precision"]["amount"],
            self.precisionMode,
        )

    async def fetch_balance(self, params=None):
        type_name = (params or {}).get("type")
        if type_name == "unified":
            self.balance_calls.append(("unified", params))
            if self.unified_fetch_error is not None:
                raise self.unified_fetch_error
            if self.unified_balance is not None:
                return copy.deepcopy(self.unified_balance)
            return None
        self.balance_calls.append(("default", params))
        return copy.deepcopy(self.balance)

    async def fetch_open_orders(self, symbol):
        return [
            copy.deepcopy(value)
            for value in self.open_orders
            if value.get("symbol") == symbol
        ]

    async def fetch_order_book(self, symbol, limit):
        return {
            "asks": [[self.ask, "100"]],
            "bids": [[self.ask, "100"]],
            "timestamp": self.book_timestamp,
        }

    async def create_market_sell_order(self, symbol, amount, params):
        return await self.create_order(
            symbol, "market", "sell", amount, self.ask, params
        )

    async def create_order(self, symbol, order_type, side, amount, price, params):
        self.calls.append((symbol, order_type, side, amount, price, params))
        assert not CapitalBudgetService._lock.locked()
        if self.on_submit:
            await self.on_submit()
        if self.failure:
            raise self.failure
        if self.response is not None:
            return copy.deepcopy(self.response)
        return {
            "id": "exchange-1",
            "clientOrderId": params["clientOrderId"],
            "symbol": symbol,
            "side": side,
            "status": "closed",
            "filled": amount,
            "cost": str(Decimal(amount) * Decimal(price)),
            "timestamp": self.clock[0],
            "fees": [{"currency": "USDC", "cost": "0"}],
        }

    async def close(self):
        pass


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    url = f"sqlite://{tmp_path / 'execution.sqlite'}"
    await Tortoise.init(db_url=url, modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    barrier = TradingMaintenanceBarrier()
    coordinator = LifecycleMutationCoordinator(barrier)
    for name in (
        "accumulation.evaluation",
        "accumulation.portfolio",
        "accumulation.accounting",
        "accumulation.execution",
        "accumulation.lifecycle",
        "accumulation.sales",
        "accumulation.runtime",
        "accumulation.account_rebind",
        "accumulation.repair",
        "accumulation.dust",
    ):
        monkeypatch.setattr(
            f"service.{name}.lifecycle_mutation_coordinator", coordinator
        )
    monkeypatch.setattr(
        "service.accumulation.execution.trading_maintenance_barrier", barrier
    )
    monkeypatch.setattr(
        "service.accumulation.sales.trading_maintenance_barrier", barrier
    )
    monkeypatch.setattr(
        "service.accumulation.runtime.trading_maintenance_barrier", barrier
    )
    monkeypatch.setattr(CapitalBudgetService, "_lock", asyncio.Lock())
    monkeypatch.setattr(CapitalBudgetService, "_leases", {})
    monkeypatch.setattr(PlacementIntentService, "_lock", asyncio.Lock())
    clock = [NOW]
    config = dict(CONFIG)
    client = Client(clock)
    exchange = Exchange()
    exchange.exchange = client
    monkeypatch.setattr(exchange, "_ensure_exchange", AsyncMock())
    monkeypatch.setattr(exchange, "_ensure_markets_loaded", AsyncMock())
    monkeypatch.setattr(
        exchange,
        "fetch_market_metadata",
        AsyncMock(return_value=list(client.markets.values())),
    )

    async def history(*args, **kwargs):
        count = kwargs["max_candles"]
        close = (clock[0] // HOUR) * HOUR
        rows = [
            [close - (count - i) * HOUR, "98", "100", "98", "98", "1"]
            for i in range(count)
        ]
        rows[-1] = [close - HOUR, "98", "98", "59", "60", "1"]
        return rows

    monkeypatch.setattr(
        exchange, "get_history_for_symbol_batched", AsyncMock(side_effect=history)
    )
    adapter = AccumulationExchangeAdapter(
        lambda: config, exchange=exchange, clock_ms=lambda: clock[0]
    )
    yield adapter, client, clock, config, url, barrier
    await exchange.close()
    await Tortoise.close_connections()


async def setup_activation(env):
    adapter, client, clock, config, *_ = env
    version = await model.StrategyVersion.create(
        strategy_slug="accumulation_dip_v1",
        version=1,
        ir_json=json.dumps(build_accumulation_strategy_document()),
        validation_json="{}",
        explanation="experimental",
    )
    activation = await model.AccumulationActivation.create(
        symbol="BTC/USDC",
        account_scope=accumulation_account_scope(config),
        strategy_version=version,
        state="enabled",
        explicitly_paused=False,
        baseline_close_ms=599 * HOUR,
        observations_initialized=True,
    )
    await model.AccumulationStrategyState.create(
        activation=activation,
        strategy_version=version,
        observation_epoch=0,
        value_json=json.dumps(asdict(AccumulationObservations(599 * HOUR, 0))),
        last_processed_close_ms=599 * HOUR,
    )
    return activation, version


async def prepared(env):
    adapter, client, clock, config, *_ = env
    activation, version = await setup_activation(env)
    context = await load_accumulation_context(
        str(activation.id), activation.account_scope
    )
    rows = await adapter.candles(activation.symbol, AccumulationParameters())
    decision = await evaluate_accumulation(
        context.identity,
        rows,
        priority_candles=rows,
        now_ms=clock[0],
        usable_quote="1000",
        ask_price="60",
        quote_timestamp_ms=clock[0],
        minimum_quote="5",
    )
    offer = AccumulationOffer(decision, rows)
    clock[0] += 5000
    admission = await prepare_accumulation_buy(
        offer,
        await adapter.admission_inputs(offer),
        config,
        cutoff_ms=clock[0],
        clock_ms=adapter.clock_ms,
    )
    assert admission.reason == "PREPARED"
    return admission.operation_id


def test_credential_scope_is_stable_opaque_and_changes_with_venue_or_key():
    value = accumulation_account_scope(CONFIG)
    assert CONFIG["key"] not in value and CONFIG["secret"] not in value
    assert accumulation_account_scope({**CONFIG, "secret": "replacement"}) == value
    for field, change in (
        ("key", "other"),
        ("dry_run", True),
        ("sandbox", True),
        ("exchange_hostname", "other.example"),
    ):
        assert accumulation_account_scope({**CONFIG, field: change}) != value
    for field, change in (("market", "swap"), ("key", "")):
        with pytest.raises(AccumulationStateError):
            accumulation_account_scope({**CONFIG, field: change})


@pytest.mark.asyncio
async def test_precision_records_rounding_without_upsizing_or_minimum_topup(env):
    adapter, client, *_ = env
    plan = preflight_accumulation_precision(client, "BTC/USDC", "200", "60.009")
    assert Decimal(plan.limit_price) == 60 and Decimal(plan.amount) == Decimal("3.333")
    assert Decimal(plan.executable_quote) == Decimal("199.98")
    with pytest.raises(AccumulationStateError, match="minimum"):
        preflight_accumulation_precision(client, "BTC/USDC", "5", "60")
    client.markets["BTC/USDC"]["limits"]["amount"]["max"] = 1
    with pytest.raises(AccumulationStateError, match="limits"):
        preflight_accumulation_precision(client, "BTC/USDC", "200", "60")


@pytest.mark.asyncio
async def test_readiness_warms_completed_candles_and_never_buys(env):
    adapter, client, clock, config, *_ = env
    activation, version = await setup_activation(env)
    ready = await adapter.readiness(
        AccumulationValidationRequest(
            str(activation.id),
            activation.symbol,
            activation.account_scope,
            version.id,
            activation.revision,
            0,
            activation.baseline_close_ms,
        )
    )
    assert ready.baseline_close_ms == 600 * HOUR
    assert ready.observations["last_close_ms"] == 600 * HOUR
    assert client.calls == [] and await model.PlacementIntent.all().count() == 0
    kwargs = adapter.exchange.get_history_for_symbol_batched.call_args.kwargs
    assert kwargs["max_candles"] == 505 and kwargs["until"] == 600 * HOUR - 1


@pytest.mark.asyncio
async def test_new_activation_does_not_need_unowned_base_asset_in_balance(env):
    adapter, client, *_ = env
    del client.balance["free"]["BTC"]
    operation = await prepared(env)
    assert operation and not client.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem", ["ask", "balance", "external", "inactive", "quote", "future"]
)
async def test_unavailable_or_unowned_market_evidence_blocks_preflight(env, problem):
    adapter, client, clock, config, *_ = env
    await setup_activation(env)
    if problem == "ask":
        client.ask = None
    elif problem == "balance":
        client.balance["timestamp"] = clock[0] - 10001
    elif problem == "external":
        client.open_orders = [{"id": "external", "symbol": "BTC/USDC", "side": "sell"}]
    elif problem == "inactive":
        client.markets["BTC/USDC"]["active"] = False
    elif problem == "quote":
        del client.balance["free"]["USDC"]
    else:
        client.book_timestamp = clock[0] + 1
    with pytest.raises(AccumulationStateError):
        await adapter.read_inputs("BTC/USDC", config)
    assert not client.calls


@pytest.mark.asyncio
async def test_owned_base_shortfall_blocks_and_surplus_is_not_adopted(env):
    adapter, client, _, config, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="2",
        accumulation_remaining_cost="100",
    )
    activation.holding_id = holding.id
    await activation.save()
    client.balance["free"]["BTC"] = "1"
    with pytest.raises(AccumulationStateError, match="missing or encumbered"):
        await adapter.read_inputs(activation.symbol, config)
    client.balance["free"]["BTC"] = "3"
    assert (
        await adapter.read_inputs(activation.symbol, config)
    ).funding.free_quote == "1000"
    await holding.refresh_from_db()
    assert holding.accumulation_net_quantity == "2"


@pytest.mark.asyncio
async def test_bybit_unified_wallet_adopts_base_the_default_read_misses(env):
    """Bybit spot funds can sit in a Unified Trading Account the auto-detected
    default read returns empty for. Admission must reconcile to that wallet so
    the owned-base guard sees the base the account trades with, releasing a
    WAIT_REBASE park caused by the wrong wallet being read."""
    adapter, client, _, config, *_ = env
    client.id = "bybiteu"
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="2",
        accumulation_remaining_cost="100",
    )
    activation.holding_id = holding.id
    await activation.save()
    # The default (spot) read sees neither BTC nor a usable quote; UTA holds both.
    client.balance = {"free": {"USDC": "0"}, "used": {"USDC": "0"}}
    client.unified_balance = {
        "free": {"USDC": "1000", "BTC": "2"},
        "used": {"USDC": "0"},
    }
    inputs = await adapter.read_inputs(activation.symbol, config)
    assert inputs.funding.free_quote == "1000"
    assert any(kind == "unified" for kind, _ in client.balance_calls)


@pytest.mark.asyncio
async def test_bybit_unified_wallet_error_falls_back_to_default_read(env):
    """A unified read that fails (a classic account with no UTA, or a transient
    network blip) must not block admission: reconciliation falls back to the
    default read, leaving non-UTA accounts and every other exchange unchanged."""
    adapter, client, _, config, *_ = env
    client.id = "bybit"
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="2",
        accumulation_remaining_cost="100",
    )
    activation.holding_id = holding.id
    await activation.save()
    client.balance = {"free": {"USDC": "1000", "BTC": "2"}, "used": {"USDC": "0"}}
    client.unified_fetch_error = ccxt.NetworkError("no unified trading account")
    inputs = await adapter.read_inputs(activation.symbol, config)
    assert inputs.funding.free_quote == "1000"
    assert any(kind == "unified" for kind, _ in client.balance_calls)
    await holding.refresh_from_db()
    assert holding.accumulation_net_quantity == "2"


@pytest.mark.asyncio
async def test_unified_reconciliation_skipped_for_non_bybit_venue(env):
    """Only venues with a unified trading wallet are reconciled; any other
    exchange uses the default read and never requests a unified wallet."""
    adapter, client, _, config, *_ = env
    # client.id stays "binance"; if a unified read were ever requested it would
    # raise, so the assertion proves the reconciliation path was skipped.
    client.unified_fetch_error = ccxt.NetworkError("unified wallets are bybit-only")
    client.unified_balance = {"free": {"USDC": "1000", "BTC": "2"}}
    await adapter.read_inputs("BTC/USDC", config)
    assert not any(kind == "unified" for kind, _ in client.balance_calls)


@pytest.mark.asyncio
async def test_owned_base_shortfall_names_magnitudes(env):
    """The guard's failure names the non-secret magnitude (free, owned,
    deficit) so a parked symbol reads as a self-diagnosing symptom: a tiny
    deficit points at fee dust, a large one at an encumbrance or external
    move, instead of an opaque invariant name."""
    adapter, client, _, config, *_ = env
    client.id = "bybit"
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="2",
        accumulation_remaining_cost="100",
    )
    activation.holding_id = holding.id
    await activation.save()
    client.balance = {"free": {"USDC": "1000", "BTC": "1"}, "used": {"USDC": "0"}}
    with pytest.raises(AccumulationStateError, match="missing or encumbered") as caught:
        await adapter.read_inputs(activation.symbol, config)
    message = str(caught.value)
    assert "free=1" in message
    assert "owned=2" in message
    assert "deficit=1" in message


@pytest.mark.asyncio
async def test_owned_base_tolerance_for_exchange_report_precision(env):
    """A sub-satoshi deficit between the DB-stored owned quantity and the
    exchange-reported free balance must not park an accumulation step.

    Bybit (and similar venues) report spot balances at a fixed decimal
    precision (BTC: 8 dp) while the DB stores the exact accumulated net
    quantity to higher precision (9 dp from fill reports). The guard must
    compare at a common, precision-aware threshold so a 5e-9 BTC rounding
    artifact does not trip WAIT_REBASE."""
    adapter, client, _, config, *_ = env
    client.id = "bybiteu"
    # Bybit spot reports BTC at 6 dp; the DB stores the exact 9-dp
    # accumulated total from fill reports.
    client.markets["BTC/USDC"]["precision"]["amount"] = 0.000001
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="0.017112955",
        accumulation_remaining_cost="100",
    )
    activation.holding_id = holding.id
    await activation.save()
    client.balance = {
        "free": {"USDC": "1000", "BTC": "0.01711295"},
        "used": {"USDC": "0"},
    }
    # Owned 0.017112955 > free 0.01711295 by 5e-9 BTC — a display/precision
    # artifact well within one bybit trading quantum (1e-6 BTC), not a real
    # encumbrance.
    inputs = await adapter.read_inputs(activation.symbol, config)
    assert inputs.funding.free_quote == "1000"


@pytest.mark.asyncio
async def test_owned_base_encumbrance_still_blocks_when_above_one_lot(env):
    """A deficit larger than one trading quantum must still trip the guard.

    The sub-lot tolerance must not mask a real encumbrance: a 2-lot deficit
    is a genuine shortfall, not a precision artifact."""
    adapter, client, _, config, *_ = env
    client.id = "bybiteu"
    client.markets["BTC/USDC"]["precision"]["amount"] = 0.000001
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="2",
        accumulation_remaining_cost="100",
    )
    activation.holding_id = holding.id
    await activation.save()
    # Owned 2 BTC but only 1 BTC free — a 1 BTC deficit is far more than one
    # quantum (1e-6), so the guard must still fire.
    client.balance = {"free": {"USDC": "1000", "BTC": "1"}, "used": {"USDC": "0"}}
    with pytest.raises(AccumulationStateError, match="missing or encumbered"):
        await adapter.read_inputs(activation.symbol, config)


@pytest.mark.asyncio
async def test_single_submission_accounts_exact_fill_and_duplicate_call_does_not_buy(
    env,
):
    adapter, client, _, _, url, *_ = env
    operation = await prepared(env)
    executor = AccumulationBuyExecutor(adapter)
    result = await executor.execute(operation)
    assert result.state == "completed"
    assert len(client.calls) == 1 and client.calls[0][5]["timeInForce"] == "IOC"
    holding = await model.OpenTrades.get(symbol="BTC/USDC")
    assert holding.accumulation_net_quantity == "3.333"
    assert Decimal(holding.accumulation_remaining_cost) == Decimal("199.98")
    row = await model.PlacementIntent.get(operation_id=operation)
    request = json.loads(row.request_json)
    metadata = json.loads(request["metadata_json"])["accumulation"]
    assert Decimal(request["ordersize"]) == 200 and Decimal(
        metadata["executable_quote"]
    ) == Decimal("199.98")
    assert await load_pending_capital() == {}
    await Tortoise.close_connections()
    await Tortoise.init(db_url=url, modules={"models": ["model"]})
    assert (await executor.execute(operation)).reason == "ALREADY_CLAIMED"
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_concurrent_execution_has_one_wire_effect(env):
    adapter, client, *_ = env
    operation = await prepared(env)
    results = await asyncio.gather(
        *(AccumulationBuyExecutor(adapter).execute(operation) for _ in range(2))
    )
    assert len(client.calls) == 1
    assert any(result.state == "completed" for result in results)
    assert await model.TradeExecutions.all().count() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["pause", "expired", "quote", "funds", "precision"])
async def test_pre_submission_changes_reject_without_releasing_unknown_effects(
    env, problem
):
    adapter, client, clock, config, *_ = env
    operation = await prepared(env)
    if problem == "pause":
        await model.AccumulationActivation.all().update(
            state="paused", explicitly_paused=True, revision=100
        )
    elif problem == "expired":
        clock[0] = 601 * HOUR
    elif problem == "quote":
        client.ask = "61"
    elif problem == "funds":
        client.balance["free"]["USDC"] = "100"
    else:
        client.markets["BTC/USDC"]["limits"]["cost"]["min"] = 201
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.state == "rejected" and not client.calls
    assert await load_pending_capital() == {}
    row = await model.AccumulationOpportunity.all().first()
    assert row.unresolved_slot is None and row.consumed_at is None


@pytest.mark.asyncio
async def test_account_rotation_blocks_before_exchange_submission(env):
    adapter, client, _, config, *_ = env
    operation = await prepared(env)
    config["key"] = "replacement-key"
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.state == "prepared" and result.reason == "WAIT_ACCOUNT"
    assert sum((await load_pending_capital()).values()) == 200
    assert not client.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("demo", [False, True])
async def test_unknown_response_is_retained_and_late_fill_reconciles_once(
    env, monkeypatch, demo
):
    env[3]["dry_run"] = demo
    adapter, client, clock, config, *_ = env
    operation = await prepared(env)
    client.failure = ccxt.RequestTimeout("lost response")
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.state == "indeterminate" and len(client.calls) == 1
    assert sum((await load_pending_capital()).values()) == 200
    assert (
        await AccumulationBuyExecutor(adapter).execute(operation)
    ).reason == "ALREADY_CLAIMED"
    row = await model.PlacementIntent.get(operation_id=operation)
    evidence = {
        "id": "late",
        "clientOrderId": row.client_order_id,
        "symbol": row.symbol,
        "side": "buy",
        "status": "canceled",
        "filled": "1",
        "cost": "60",
        "timestamp": clock[0],
        "fees": [{"currency": "USDC", "cost": "0"}],
    }
    monkeypatch.setattr(
        adapter.exchange,
        "lookup_spot_order",
        AsyncMock(
            return_value=ExchangeOrderLookupResult(
                ExchangeOrderLookupStatus.FOUND, evidence
            )
        ),
    )
    recovery = AccumulationPlacementRecovery(adapter.exchange, adapter.account_scope)
    assert await recovery.reconcile(row, config) == "completed"
    assert await model.TradeExecutions.all().count() == 1
    assert len(client.calls) == 1
    assert await load_pending_capital() == {}


@pytest.mark.asyncio
async def test_cancellation_after_claim_keeps_identity_and_reservation(env):
    adapter, client, *_ = env
    operation = await prepared(env)
    started = asyncio.Event()

    async def wait_forever():
        started.set()
        await asyncio.Event().wait()

    client.on_submit = wait_forever
    task = asyncio.create_task(AccumulationBuyExecutor(adapter).execute(operation))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (
        await model.PlacementIntent.get(operation_id=operation)
    ).state == "submitting"
    assert sum((await load_pending_capital()).values()) == 200
    await AccumulationBuyExecutor(adapter).execute(operation)
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_bad_acknowledgement_keeps_journal_without_invented_fill(env):
    adapter, client, *_ = env
    operation = await prepared(env)
    client.response = {"id": "ack-only"}
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.state == "accepted" and result.reason == "WAIT_RECONCILIATION"
    assert await model.OpenTrades.all().count() == 0
    assert sum((await load_pending_capital()).values()) == 200


@pytest.mark.asyncio
async def test_fee_incomplete_partial_fill_retains_commitment(env):
    adapter, client, clock, config, *_ = env
    operation = await prepared(env)
    client.response = {
        "id": "partial",
        "symbol": "BTC/USDC",
        "side": "buy",
        "status": "canceled",
        "filled": "1",
        "cost": "60",
        "timestamp": clock[0],
    }
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.state == "accepted"
    assert sum((await load_pending_capital()).values()) == 140
    assert (await model.AccumulationOpportunity.all().first()).consumed_at is not None
    await persist_accumulation_order(
        operation,
        {**client.response, "fees": [{"currency": "USDC", "cost": "0.1"}]},
        account_scope=accumulation_account_scope(config),
        exchange_name="binance",
        config=config,
    )
    assert Decimal(
        (await model.OpenTrades.all().first()).accumulation_remaining_cost
    ) == Decimal("60.1")
    assert await load_pending_capital() == {}


@pytest.mark.asyncio
async def test_accounting_failure_keeps_raw_ack_for_recovery(env, monkeypatch):
    adapter, client, *_ = env
    operation = await prepared(env)
    monkeypatch.setattr(
        model.AccumulationFillCheckpoint,
        "update_or_create",
        AsyncMock(side_effect=OperationalError("disk failure")),
    )
    with pytest.raises(OperationalError):
        await AccumulationBuyExecutor(adapter).execute(operation)
    row = await model.PlacementIntent.get(operation_id=operation)
    assert row.state == "accepted" and json.loads(row.result_json)["id"] == "exchange-1"
    assert await model.OpenTrades.all().count() == 0
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_pending_exchange_holds_are_verified_and_unaccounted_fills_block(env):
    adapter, client, clock, config, *_ = env
    operation = await prepared(env)
    row = await model.PlacementIntent.get(operation_id=operation)
    row.state, row.exchange_order_id = "accepted", "pending"
    await row.save()
    order = {
        "id": "pending",
        "clientOrderId": row.client_order_id,
        "symbol": row.symbol,
        "side": "buy",
        "status": "open",
        "filled": "0",
        "cost": "0",
        "remaining": "3.333",
        "price": "60",
        "timestamp": clock[0],
        "fees": [],
    }
    client.open_orders = [order]
    client.balance["free"]["USDC"] = "800.02"
    client.balance["used"]["USDC"] = "199.98"
    snapshot = await adapter.read_inputs(row.symbol, config)
    assert snapshot.funding.reflected_holds == ((operation, "199.980"),)
    order.update(filled="1", cost="60", remaining="2.333")
    with pytest.raises(AccumulationStateError, match="Unaccounted fill"):
        await adapter.read_inputs(row.symbol, config)
    # An absent acknowledged order is uncertainty, not proof that its funds are free.
    client.open_orders = []
    with pytest.raises(AccumulationStateError, match="reconciliation"):
        await adapter.read_inputs(row.symbol, config)


@pytest.mark.asyncio
async def test_open_order_hold_must_agree_with_balance_used(env):
    adapter, client, clock, config, *_ = env
    operation = await prepared(env)
    row = await model.PlacementIntent.get(operation_id=operation)
    row.state, row.exchange_order_id = "accepted", "pending"
    await row.save()
    client.open_orders = [
        {
            "id": "pending",
            "symbol": row.symbol,
            "side": "buy",
            "status": "open",
            "filled": "0",
            "cost": "0",
            "remaining": "3.333",
            "price": "60",
            "timestamp": clock[0],
        }
    ]
    with pytest.raises(AccumulationStateError, match="disagree"):
        await adapter.read_inputs(row.symbol, config)


@pytest.mark.asyncio
async def test_completed_candle_gap_or_forming_only_history_blocks(env, monkeypatch):
    adapter, _, clock, *_ = env
    original = adapter.exchange.get_history_for_symbol_batched.side_effect

    async def broken(*args, **kwargs):
        rows = await original(*args, **kwargs)
        rows[-2][0] -= HOUR
        return rows

    monkeypatch.setattr(
        adapter.exchange,
        "get_history_for_symbol_batched",
        AsyncMock(side_effect=broken),
    )
    with pytest.raises(AccumulationStateError):
        await adapter.candles("BTC/USDC", AccumulationParameters())
    assert adapter.exchange.exchange.calls == []


@pytest.mark.asyncio
async def test_readiness_rejects_pause_while_fetching_history(env, monkeypatch):
    adapter, client, clock, config, *_ = env
    activation, version = await setup_activation(env)
    original = adapter.exchange.get_history_for_symbol_batched.side_effect

    async def changed(*args, **kwargs):
        await model.AccumulationActivation.filter(id=activation.id).update(
            revision=100, state="paused"
        )
        return await original(*args, **kwargs)

    monkeypatch.setattr(
        adapter.exchange,
        "get_history_for_symbol_batched",
        AsyncMock(side_effect=changed),
    )
    with pytest.raises(AccumulationStateError, match="changed during readiness"):
        await adapter.readiness(
            AccumulationValidationRequest(
                str(activation.id),
                activation.symbol,
                activation.account_scope,
                version.id,
                activation.revision,
                0,
                activation.baseline_close_ms,
            )
        )
    assert client.calls == []


@pytest.mark.asyncio
async def test_zero_fill_settlement_releases_without_consumption(env):
    adapter, client, clock, *_ = env
    operation = await prepared(env)
    client.response = {
        "id": "zero",
        "symbol": "BTC/USDC",
        "side": "buy",
        "status": "canceled",
        "filled": "0",
        "cost": "0",
        "timestamp": clock[0],
    }
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.state == "completed" and await load_pending_capital() == {}
    assert await model.OpenTrades.all().count() == 0
    row = await model.AccumulationOpportunity.all().first()
    assert row.consumed_at is None and row.unresolved_slot is None
    await AccumulationBuyExecutor(adapter).execute(operation)
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_claim_write_failure_cannot_reach_the_exchange(env, monkeypatch):
    adapter, client, *_ = env
    operation = await prepared(env)
    original = model.PlacementIntent.save

    async def fail_claim(self, *args, **kwargs):
        if self.state == "submitting":
            raise OperationalError("disk failure")
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(model.PlacementIntent, "save", fail_claim)
    with pytest.raises(OperationalError):
        await AccumulationBuyExecutor(adapter).execute(operation)
    row = await model.PlacementIntent.get(operation_id=operation)
    assert row.state == "prepared" and row.submitted_at is None
    assert client.calls == []


@pytest.mark.asyncio
async def test_maintenance_blocks_new_execution_and_drains_inflight_submission(env):
    adapter, client, _, _, _, barrier = env
    operation = await prepared(env)
    executor = AccumulationBuyExecutor(adapter)
    async with barrier.maintenance():
        assert (await executor.execute(operation)).reason == "WAIT_MAINTENANCE"
    assert not client.calls
    started, release, maintained = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def wait_submission():
        started.set()
        await release.wait()

    async def maintenance():
        async with barrier.maintenance():
            maintained.set()

    client.on_submit = wait_submission
    task = asyncio.create_task(executor.execute(operation))
    await asyncio.wait_for(started.wait(), timeout=2)
    maintenance_task = asyncio.create_task(maintenance())
    await asyncio.sleep(0)
    assert not maintained.is_set()
    release.set()
    assert (await task).state == "completed"
    await maintenance_task
    assert maintained.is_set()


@pytest.mark.asyncio
async def test_provider_network_failure_is_wait_not_a_wire_retry(env, monkeypatch):
    adapter, client, *_ = env
    operation = await prepared(env)
    monkeypatch.setattr(
        client, "fetch_balance", AsyncMock(side_effect=ccxt.RequestTimeout("offline"))
    )
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.state == "prepared" and result.reason == "WAIT_DATA"
    assert client.calls == [] and sum((await load_pending_capital()).values()) == 200


@pytest.mark.asyncio
async def test_lifecycle_uses_adapter_readiness_and_persists_baseline_without_buying(
    env,
):
    adapter, client, _, config, *_ = env
    version = await model.StrategyVersion.create(
        strategy_slug="accumulation_dip_v1",
        version=1,
        ir_json=json.dumps(build_accumulation_strategy_document()),
        validation_json="{}",
        explanation="test",
    )
    service = AccumulationLifecycleService(adapter.readiness)
    scope = accumulation_account_scope(config)
    staged = await service.stage_activation(
        symbol="BTC/USDC",
        account_scope=scope,
        strategy_version_id=version.id,
        source="asap",
        operation_id="activate-adapter",
    )
    assert staged.state == "validating"
    result = await service.complete_rebase("activate-adapter", account_scope=scope)
    assert result.state == "enabled" and result.status == "applied"
    activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
    assert (
        activation.baseline_close_ms == 600 * HOUR
        and not activation.observations_initialized
    )
    assert not client.calls and await model.OpenTrades.all().count() == 0


@pytest.mark.asyncio
async def test_budget_config_change_during_preflight_cannot_claim_old_limit(
    env, monkeypatch
):
    adapter, client, _, config, *_ = env
    operation = await prepared(env)
    original = adapter.read_inputs

    async def read_and_change(*args):
        snapshot = await original(*args)
        config["capital_max_fund"] = 10
        return snapshot

    monkeypatch.setattr(adapter, "read_inputs", read_and_change)
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.state == "rejected" and result.reason == "WAIT_STATE"
    assert not client.calls


@pytest.mark.asyncio
async def test_unknown_order_symbol_is_not_treated_as_an_empty_order_list(
    env, monkeypatch
):
    adapter, client, _, config, *_ = env
    monkeypatch.setattr(
        client, "fetch_open_orders", AsyncMock(return_value=[{"id": "unknown"}])
    )
    with pytest.raises(AccumulationStateError, match="Open-order evidence is invalid"):
        await adapter.read_inputs("BTC/USDC", config)


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", [["0", "100"], ["60", "0"], ["60"]])
async def test_zero_or_missing_executable_depth_cannot_admit_a_buy(
    env, monkeypatch, ask
):
    adapter, client, _, config, *_ = env
    monkeypatch.setattr(
        client, "fetch_order_book", AsyncMock(return_value={"asks": [ask]})
    )
    with pytest.raises(AccumulationStateError):
        await adapter.read_inputs("BTC/USDC", config)


async def manual_sale(env, action="close", *, paused=False):
    adapter, client, *_ = env
    buy_id = await prepared(env)
    assert (await AccumulationBuyExecutor(adapter).execute(buy_id)).state == "completed"
    activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
    holding = await model.OpenTrades.get(id=activation.holding_id)
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    if paused:
        activation.state, activation.explicitly_paused = "paused", True
        await activation.save()
    request = dict(
        symbol=activation.symbol,
        action=action,
        operation_id="operator-sale",
        expected_revision=activation.revision,
    )
    if action == "sell_partial":
        request["quantity"] = "1"
    await AccumulationLifecycleService().submit(
        request, account_scope=activation.account_scope
    )
    return activation, holding


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,paused", [("close", False), ("sell_partial", False), ("sell_partial", True)]
)
@pytest.mark.parametrize("demo", [False, True])
async def test_manual_sale_uses_owned_quantity_and_restores_intended_state(
    env, action, paused, demo
):
    env[3]["dry_run"] = demo
    adapter, client, *_ = env
    activation, holding = await manual_sale(env, action, paused=paused)
    quantity = Decimal(holding.accumulation_net_quantity)
    result = await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert result.reason == "SETTLED"
    assert len(client.calls) == 2 and client.calls[-1][1:3] == ("market", "sell")
    await activation.refresh_from_db()
    if action == "close":
        assert activation.state == "stopped" and activation.holding_id is None
        assert not await model.OpenTrades.exists()
    else:
        await holding.refresh_from_db()
        assert Decimal(holding.accumulation_net_quantity) == quantity - 1
        assert activation.state == ("paused" if paused else "enabled")
        assert activation.explicitly_paused is paused
    retry = await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert retry.reason == "ALREADY_APPLIED" and len(client.calls) == 2


@pytest.mark.asyncio
async def test_concurrent_manual_sale_workers_submit_once(env):
    adapter, client, *_ = env
    await manual_sale(env)
    outcomes = await asyncio.gather(
        *(
            AccumulationCommandExecutor(adapter).execute("operator-sale")
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    assert any(getattr(result, "reason", None) == "SETTLED" for result in outcomes)
    assert len(client.calls) == 2
    assert await model.PlacementIntent.filter(side="sell").count() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "scope",
        "wallet",
        "external_order",
        "stale",
        "minimum",
        "increase",
        "state_change",
        "maintenance",
    ],
)
async def test_manual_sale_preflight_blocks_without_a_wire_effect(
    env, fault, monkeypatch
):
    adapter, client, clock, config, _, barrier = env
    activation, _ = await manual_sale(env)
    if fault == "scope":
        config["key"] = "other-account"
    elif fault == "wallet":
        client.balance["free"]["BTC"] = "0"
    elif fault == "external_order":
        client.open_orders = [{"symbol": activation.symbol, "id": "unmanaged"}]
    elif fault == "stale":
        client.book_timestamp = clock[0] - 10001
    elif fault == "minimum":
        client.markets[activation.symbol]["limits"]["cost"]["min"] = 10000
    elif fault == "increase":
        monkeypatch.setattr(client, "amount_to_precision", lambda *_: "100")
    elif fault == "state_change":
        original = adapter.sale_inputs

        async def changed(*args):
            value = await original(*args)
            activation.revision += 1
            await activation.save()
            return value

        monkeypatch.setattr(adapter, "sale_inputs", changed)
    if fault == "maintenance":
        async with barrier.maintenance():
            assert (
                await AccumulationCommandExecutor(adapter).execute("operator-sale")
            ).reason == "WAIT_MAINTENANCE"
    elif fault == "minimum":
        assert (
            await AccumulationCommandExecutor(adapter).execute("operator-sale")
        ).reason == "DUST_ARCHIVED"
        assert await model.UnsellableTrades.exists()
    else:
        with pytest.raises(AccumulationStateError):
            await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert len(client.calls) == 1
    assert not await model.PlacementIntent.filter(side="sell").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,filled", [("close", "1"), ("close", "0"), ("sell_partial", "0.5")]
)
async def test_terminal_partial_manual_sale_never_resubmits_remainder(
    env, action, filled
):
    adapter, client, clock, *_ = env
    activation, holding = await manual_sale(env, action)
    client.response = {
        "id": "sale-partial",
        "symbol": activation.symbol,
        "side": "sell",
        "status": "canceled",
        "filled": filled,
        "cost": str(Decimal(filled) * 60),
        "fees": [{"currency": "USDC", "cost": "0"}],
        "timestamp": clock[0],
    }
    result = await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert result.reason == ("WAIT_REMAINDER" if action == "close" else "SETTLED")
    await activation.refresh_from_db()
    assert activation.state == ("closing" if action == "close" else "enabled")
    await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert len(client.calls) == 2
    assert await model.OpenTrades.filter(id=holding.id).exists()


@pytest.mark.asyncio
async def test_precision_dust_automatically_archives_after_close(env):
    adapter, client, *_ = env
    activation, holding = await manual_sale(env)
    holding.accumulation_net_quantity = str(
        Decimal(holding.accumulation_net_quantity) + Decimal("0.0005")
    )
    await holding.save()
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    result = await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert result.reason == "DUST_ARCHIVED"
    await activation.refresh_from_db()
    assert activation.state == "stopped" and activation.holding_id is None
    archived = await model.UnsellableTrades.get(deal_id=holding.deal_id)
    assert Decimal(
        json.loads(archived.accumulation_inventory_json)["inventory"]["quantity"]
    ) == Decimal("0.0005")
    assert len(client.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["timeout", "cancelled", "missing_ack", "missing_fees", "accounting"]
)
async def test_manual_sale_uncertainty_recovers_without_resubmission(
    env, failure, monkeypatch
):
    adapter, client, clock, config, *_ = env
    activation, holding = await manual_sale(env)
    quantity = holding.accumulation_net_quantity
    if failure == "timeout":
        client.failure = TimeoutError()
    elif failure == "cancelled":

        async def cancel():
            raise asyncio.CancelledError()

        client.on_submit = cancel
    elif failure == "missing_ack":
        client.response = {}
    elif failure == "missing_fees":
        client.response = {
            "id": "sale-recovery",
            "symbol": activation.symbol,
            "side": "sell",
            "status": "closed",
            "filled": quantity,
            "cost": str(Decimal(quantity) * 60),
            "timestamp": clock[0],
        }
    else:
        monkeypatch.setattr(
            "service.accumulation.sales.persist_accumulation_order",
            AsyncMock(side_effect=OperationalError("rollback")),
        )
    if failure == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await AccumulationCommandExecutor(adapter).execute("operator-sale")
    elif failure == "accounting":
        with pytest.raises(OperationalError):
            await AccumulationCommandExecutor(adapter).execute("operator-sale")
    else:
        assert (
            await AccumulationCommandExecutor(adapter).execute("operator-sale")
        ).reason == "WAIT_RECONCILIATION"
    row = await model.PlacementIntent.get(side="sell")
    assert row.state in {"accepted", "submitting", "indeterminate"}
    report = {
        "id": row.exchange_order_id or "sale-recovery",
        "clientOrderId": row.client_order_id,
        "symbol": activation.symbol,
        "side": "sell",
        "status": "closed",
        "filled": quantity,
        "cost": str(Decimal(quantity) * 60),
        "fees": [{"currency": "USDC", "cost": "0"}],
        "timestamp": clock[0],
    }
    monkeypatch.setattr(
        adapter.exchange,
        "lookup_spot_order",
        AsyncMock(
            return_value=ExchangeOrderLookupResult(
                ExchangeOrderLookupStatus.FOUND, report
            )
        ),
    )
    result = await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert result.reason == "SETTLED" and len(client.calls) == 2
    await activation.refresh_from_db()
    assert activation.state == "stopped"


@pytest.mark.asyncio
async def test_pause_rejects_prepared_buy_without_cancelling_or_submitting(
    env, monkeypatch
):
    adapter, client, *_ = env
    buy_id = await prepared(env)
    activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
    await AccumulationLifecycleService().submit(
        dict(
            symbol=activation.symbol,
            action="pause",
            operation_id="pause-buy",
            expected_revision=activation.revision,
        ),
        account_scope=activation.account_scope,
    )
    cancel = AsyncMock()
    monkeypatch.setattr(adapter.exchange, "cancel_spot_order", cancel)
    result = await AccumulationCommandExecutor(adapter).execute("pause-buy")
    assert result.reason == "SETTLED"
    assert (await model.PlacementIntent.get(operation_id=buy_id)).state == "rejected"
    assert not client.calls and not cancel.called


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_terminal", [True, False])
async def test_pause_cancellation_waits_for_terminal_lookup_and_accounts_racing_fill(
    env, monkeypatch, cancel_terminal
):
    adapter, client, clock, *_ = env
    buy_id = await prepared(env)
    row = await model.PlacementIntent.get(operation_id=buy_id)
    report = {
        "id": "pending-buy",
        "clientOrderId": row.client_order_id,
        "symbol": row.symbol,
        "side": "buy",
        "status": "open",
        "filled": "0",
        "cost": "0",
        "timestamp": clock[0],
    }
    client.response = report
    await AccumulationBuyExecutor(adapter).execute(buy_id)
    activation = await model.AccumulationActivation.get(symbol=row.symbol)
    await AccumulationLifecycleService().submit(
        dict(
            symbol=row.symbol,
            action="pause",
            operation_id="pause-buy",
            expected_revision=activation.revision,
        ),
        account_scope=activation.account_scope,
    )

    async def lookup(*args, **kwargs):
        return ExchangeOrderLookupResult(
            ExchangeOrderLookupStatus.FOUND, copy.deepcopy(report)
        )

    async def cancel(*args):
        assert (
            await model.PlacementIntent.get(operation_id=buy_id)
        ).reason_code == "accumulation_cancel_requested"
        if cancel_terminal:
            report.update(
                status="canceled",
                filled="1",
                cost="60",
                fees=[{"currency": "USDC", "cost": "0"}],
            )
        return {"status": "canceled"}  # Never sufficient settlement evidence itself.

    monkeypatch.setattr(adapter.exchange, "lookup_spot_order", lookup)
    monkeypatch.setattr(adapter.exchange, "cancel_spot_order", cancel)
    if cancel_terminal:
        assert (
            await AccumulationCommandExecutor(adapter).execute("pause-buy")
        ).reason == "SETTLED"
        holding = await model.OpenTrades.get(symbol=row.symbol)
        assert holding.accumulation_net_quantity == "1"
    else:
        with pytest.raises(AccumulationStateError, match="reconciliation"):
            await AccumulationCommandExecutor(adapter).execute("pause-buy")
        assert (
            await model.PlacementIntent.get(operation_id=buy_id)
        ).state == "accepted"
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_unknown_buy_identity_blocks_pause_without_cancellation(env, monkeypatch):
    adapter, client, *_ = env
    buy_id = await prepared(env)
    client.failure = TimeoutError()
    await AccumulationBuyExecutor(adapter).execute(buy_id)
    activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
    await AccumulationLifecycleService().submit(
        dict(
            symbol=activation.symbol,
            action="pause",
            operation_id="pause-unknown",
            expected_revision=activation.revision,
        ),
        account_scope=activation.account_scope,
    )
    monkeypatch.setattr(
        adapter.exchange,
        "lookup_spot_order",
        AsyncMock(
            return_value=ExchangeOrderLookupResult(ExchangeOrderLookupStatus.NOT_FOUND)
        ),
    )
    cancel = AsyncMock()
    monkeypatch.setattr(adapter.exchange, "cancel_spot_order", cancel)
    with pytest.raises(AccumulationStateError, match="reconciliation"):
        await AccumulationCommandExecutor(adapter).execute("pause-unknown")
    assert not cancel.called
    assert (
        await model.PlacementIntent.get(operation_id=buy_id)
    ).state == "indeterminate"


@pytest.mark.asyncio
async def test_manual_sale_claim_rolls_back_before_exchange_effect(env, monkeypatch):
    adapter, client, *_ = env
    await manual_sale(env)
    monkeypatch.setattr(
        model.AccumulationLifecycleOperation,
        "save",
        AsyncMock(side_effect=OperationalError("transaction rollback")),
    )
    with pytest.raises(OperationalError):
        await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert len(client.calls) == 1
    assert not await model.PlacementIntent.filter(side="sell").exists()
    assert (
        await model.AccumulationLifecycleOperation.get(operation_id="operator-sale")
    ).placement_id is None


@pytest.mark.asyncio
async def test_full_close_includes_late_buy_fill_before_selecting_sale_quantity(
    env, monkeypatch
):
    adapter, client, clock, *_ = env
    buy_id = await prepared(env)
    row = await model.PlacementIntent.get(operation_id=buy_id)
    report = {
        "id": "pending-buy",
        "clientOrderId": row.client_order_id,
        "symbol": row.symbol,
        "side": "buy",
        "status": "open",
        "filled": "1",
        "cost": "60",
        "fees": [{"currency": "USDC", "cost": "0"}],
        "timestamp": clock[0],
    }
    client.response = report
    await AccumulationBuyExecutor(adapter).execute(buy_id)
    activation = await model.AccumulationActivation.get(symbol=row.symbol)
    await AccumulationLifecycleService().submit(
        dict(
            symbol=row.symbol,
            action="close",
            operation_id="close-late-buy",
            expected_revision=activation.revision,
        ),
        account_scope=activation.account_scope,
    )

    async def lookup(*args, **kwargs):
        return ExchangeOrderLookupResult(
            ExchangeOrderLookupStatus.FOUND, copy.deepcopy(report)
        )

    async def cancel(*args):
        report.update(status="canceled", filled="2", cost="120")
        client.balance["free"]["BTC"] = "2"

    monkeypatch.setattr(adapter.exchange, "lookup_spot_order", lookup)
    monkeypatch.setattr(adapter.exchange, "cancel_spot_order", cancel)
    client.response = None
    result = await AccumulationCommandExecutor(adapter).execute("close-late-buy")
    assert result.reason == "SETTLED"
    assert Decimal(client.calls[-1][3]) == 2
    await activation.refresh_from_db()
    assert activation.state == "stopped"


async def close_with_remainder(env, remainder="1"):
    adapter, client, clock, *_ = env
    activation, holding = await manual_sale(env)
    filled = Decimal(holding.accumulation_net_quantity) - Decimal(remainder)
    client.response = {
        "id": "sale-first",
        "symbol": activation.symbol,
        "side": "sell",
        "status": "canceled",
        "filled": str(filled),
        "cost": str(filled * 60),
        "fees": [{"currency": "USDC", "cost": "0"}],
        "timestamp": clock[0],
    }
    # Model a pre-upgrade close, or a worker interrupted before fresh dust checks.
    with patch.object(
        AccumulationCommandExecutor, "_archive_remainder", AsyncMock(return_value=None)
    ):
        result = await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert result.reason == "WAIT_REMAINDER"
    await activation.refresh_from_db()
    await holding.refresh_from_db()
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    client.response = None
    return activation, holding


async def retry_remainder(
    activation, *, operation_id="retry-sale", previous="operator-sale"
):
    await activation.refresh_from_db()
    return await AccumulationLifecycleService().submit(
        dict(
            symbol=activation.symbol,
            action="retry_close",
            operation_id=operation_id,
            previous_operation_id=previous,
            expected_revision=activation.revision,
        ),
        account_scope=activation.account_scope,
    )


@pytest.mark.asyncio
async def test_explicit_close_retry_sells_only_remainder_and_preserves_history_after_restart(
    env,
):
    adapter, client, _, _, url, *_ = env
    activation, holding = await close_with_remainder(env)
    first = await model.AccumulationLifecycleOperation.get(operation_id="operator-sale")
    first_placement = await model.PlacementIntent.get(id=first.placement_id)
    first_checkpoint = await model.AccumulationFillCheckpoint.get(
        placement=first_placement
    )
    original_evidence = first_checkpoint.evidence_json
    await retry_remainder(activation)
    await Tortoise.close_connections()
    await Tortoise.init(db_url=url, modules={"models": ["model"]})
    assert (
        await AccumulationCommandExecutor(adapter).execute("operator-sale")
    ).reason == "INACTIVE"
    assert len(client.calls) == 2
    assert (
        await AccumulationCommandExecutor(adapter).execute("retry-sale")
    ).reason == "SETTLED"
    assert Decimal(client.calls[-1][3]) == 1
    await activation.refresh_from_db()
    assert activation.state == "stopped" and activation.holding_id is None
    await first.refresh_from_db()
    await first_checkpoint.refresh_from_db()
    assert first.status == "continued" and first.placement_id == first_placement.id
    assert first_checkpoint.evidence_json == original_evidence
    assert (
        await model.AccumulationFillCheckpoint.filter(activation=activation).count()
        == 3
    )
    assert await model.PlacementIntent.filter(side="sell").count() == 2
    assert (
        await model.PlacementIntent.get(
            side="sell", source_operation_id=first_placement.operation_id
        )
    ).state == "completed"
    await AccumulationCommandExecutor(adapter).execute("retry-sale")
    assert len(client.calls) == 3


@pytest.mark.asyncio
async def test_legacy_dust_close_can_sell_when_retry_becomes_sellable(env):
    adapter, client, *_ = env
    activation, holding = await close_with_remainder(env, "0.05")
    await retry_remainder(activation)
    client.ask = "100"
    assert (
        await AccumulationCommandExecutor(adapter).execute("retry-sale")
    ).reason == "SETTLED"
    assert Decimal(client.calls[-1][3]) == Decimal("0.05")
    await activation.refresh_from_db()
    assert activation.state == "stopped"


@pytest.mark.asyncio
async def test_legacy_subprecision_retry_automatically_archives_without_order(env):
    adapter, client, *_ = env
    activation, holding = await close_with_remainder(env, "0.0000048")
    before = holding.accumulation_remaining_cost
    await retry_remainder(activation)
    assert (
        await AccumulationCommandExecutor(adapter).execute("retry-sale")
    ).reason == "DUST_ARCHIVED"
    await activation.refresh_from_db()
    assert activation.state == "stopped" and len(client.calls) == 2
    archived = await model.UnsellableTrades.get(deal_id=holding.deal_id)
    inventory = json.loads(archived.accumulation_inventory_json)["inventory"]
    assert inventory["quantity"] == "0.0000048"
    assert inventory["remaining_cost"] == before
    assert (
        await AccumulationCommandExecutor(adapter).execute("retry-sale")
    ).reason == "ALREADY_APPLIED"
    assert await model.UnsellableTrades.all().count() == 1


@pytest.mark.asyncio
async def test_partial_fill_of_explicit_retry_requires_another_explicit_command(env):
    adapter, client, clock, *_ = env
    activation, _ = await close_with_remainder(env)
    await retry_remainder(activation)
    client.response = {
        "id": "sale-second",
        "symbol": activation.symbol,
        "side": "sell",
        "status": "canceled",
        "filled": "0.5",
        "cost": "30",
        "fees": [{"currency": "USDC", "cost": "0"}],
        "timestamp": clock[0],
    }
    assert (
        await AccumulationCommandExecutor(adapter).execute("retry-sale")
    ).reason == "WAIT_REMAINDER"
    await AccumulationCommandExecutor(adapter).execute("retry-sale")
    assert len(client.calls) == 3
    await retry_remainder(activation, operation_id="retry-again", previous="retry-sale")
    client.response = None
    client.balance["free"]["BTC"] = "0.5"
    assert (
        await AccumulationCommandExecutor(adapter).execute("retry-again")
    ).reason == "SETTLED"
    assert (
        await model.AccumulationLifecycleOperation.filter(status="continued").count()
        == 2
    )
    assert len(client.calls) == 4


def test_production_runtime_gate_does_not_read_config_or_open_exchange(monkeypatch):
    monkeypatch.setattr(
        "service.accumulation.runtime.ACCUMULATION_RUNTIME_AVAILABLE", False
    )

    def prohibited():
        raise AssertionError("disabled feature must not read credentials")

    assert build_accumulation_runtime(prohibited) is None


@pytest.mark.asyncio
async def test_runtime_rebases_startup_then_buys_only_after_new_candle_and_round(env):
    adapter, client, clock, *_ = env
    activation, _ = await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await activation.refresh_from_db()
    assert (
        activation.baseline_close_ms == 600 * HOUR and activation.observation_epoch == 1
    )
    await runtime.tick()
    assert not client.calls and not await model.AccumulationOpportunity.exists()
    clock[0] += HOUR
    await runtime.tick()
    assert runtime.status[activation.symbol] == "BUY_OPPORTUNITY"
    assert not client.calls
    clock[0] += 5000
    await runtime.tick()
    assert len(client.calls) == 1
    assert runtime.status[activation.symbol] == "SETTLED"
    holding = await model.OpenTrades.get(symbol=activation.symbol)
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    for _ in range(3):
        clock[0] += 5000
        await runtime.tick()
    assert len(client.calls) == 1
    await runtime.shutdown()


@pytest.mark.asyncio
async def test_runtime_wait_needs_new_inputs_instead_of_self_requeue(env, monkeypatch):
    adapter, client, clock, *_ = env
    activation, _ = await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    client.ask = "65"
    reads = AsyncMock(wraps=adapter.read_inputs)
    monkeypatch.setattr(adapter, "read_inputs", reads)
    clock[0] += HOUR
    await runtime.tick()
    assert runtime.status[activation.symbol] == "WAIT_PRICE"
    count = reads.call_count
    for _ in range(3):
        clock[0] += 5000
        await runtime.tick()
    assert reads.call_count == count and not client.calls
    client.ask = "60"
    for _ in range(300):
        runtime.notify(activation.symbol)
    await runtime.tick()
    assert runtime.status[activation.symbol] == "BUY_OPPORTUNITY"
    clock[0] += 5000
    await runtime.tick()
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_runtime_config_change_discards_old_round(env):
    adapter, client, clock, config, *_ = env
    await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    clock[0] += HOUR
    await runtime.tick()
    config["dry_run"] = True
    clock[0] += 5000
    await runtime.tick()
    assert not client.calls and runtime.status["BTC/USDC"] == "WAIT_ACCOUNT"
    assert not await model.PlacementIntent.exists()


@pytest.mark.asyncio
async def test_runtime_startup_rejects_never_submitted_buy_without_replaying_it(env):
    adapter, client, *_ = env
    buy_id = await prepared(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    assert (await model.PlacementIntent.get(operation_id=buy_id)).state == "rejected"
    assert not client.calls


@pytest.mark.asyncio
async def test_wallet_rebinding_evidence_uses_new_credentials_without_adopting_inventory(
    env,
):
    adapter, client, clock, *_ = env
    client.balance["free"]["BTC"] = "10.000000000000000001"
    evidence = await adapter.account_inventory("BTC/USDC", adapter.config())
    assert evidence.account_scope == accumulation_account_scope(adapter.config())
    assert evidence.free_base == "10.000000000000000001"
    assert evidence.observed_at_ms == clock[0]
    assert not client.calls and not await model.OpenTrades.exists()
    client.balance["timestamp"] = clock[0] - 10001
    with pytest.raises(AccumulationStateError, match="stale"):
        await adapter.account_inventory("BTC/USDC", adapter.config())
    client.balance.pop("timestamp")
    client.open_orders = [{"symbol": "BTC/USDC", "id": "external"}]
    with pytest.raises(AccumulationStateError, match="Open orders"):
        await adapter.account_inventory("BTC/USDC", adapter.config())


@pytest.mark.asyncio
async def test_settled_holding_can_rebind_after_restart_with_a_rotated_key(
    env, monkeypatch
):
    from service.accumulation.status import get_accumulation_status

    adapter, client, clock, config, *_ = env
    operation_id = await prepared(env)
    await AccumulationBuyExecutor(adapter).execute(operation_id)
    placement = await model.PlacementIntent.get(operation_id=operation_id)
    assert placement.state == "completed"
    original_order = json.loads(placement.result_json)
    holding = await model.OpenTrades.get(symbol="BTC/USDC")
    original_scope = (
        await model.AccumulationActivation.get(symbol=holding.symbol)
    ).account_scope
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    config["key"] = "rotated-test-only-key"
    monkeypatch.setattr(
        adapter.exchange,
        "lookup_spot_order",
        AsyncMock(
            return_value=ExchangeOrderLookupResult(
                ExchangeOrderLookupStatus.FOUND, original_order
            )
        ),
    )
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup() and runtime.ready
    status = await get_accumulation_status(
        holding.symbol,
        wait_reasons={},
        configured_account_scope=runtime.current_account_scope,
    )
    assert status["account_matches"] is False
    result = await runtime.repairs.submit(
        {
            "symbol": holding.symbol,
            "action": "rebind_account",
            "operation_id": "after-key-rotation",
            "expected_revision": status["revision"],
        }
    )
    assert result.status == "applied" and result.state == "paused"
    activation = await model.AccumulationActivation.get(symbol=holding.symbol)
    assert activation.account_scope != original_scope
    assert activation.account_scope == runtime.current_account_scope
    assert activation.explicitly_paused
    await runtime.tick()
    assert len(client.calls) == 1  # Only the original simulated buy, no repair order.
    assert (
        await model.OpenTrades.get(id=holding.id)
    ).accumulation_net_quantity == holding.accumulation_net_quantity


@pytest.mark.asyncio
async def test_rebind_resets_the_custody_row_to_the_new_credentials(env, monkeypatch):
    """The old-scope ledger cannot govern the new account: the rebind commit
    re-anchors the row atomically, so the latch and the ownership allowance
    see a clean new-scope row before any detector poll (a capability
    refusal would otherwise leave the old row in charge indefinitely)."""
    from service.accumulation.status import get_accumulation_status

    adapter, client, clock, config, *_ = env
    operation_id = await prepared(env)
    await AccumulationBuyExecutor(adapter).execute(operation_id)
    placement = await model.PlacementIntent.get(operation_id=operation_id)
    original_order = json.loads(placement.result_json)
    holding = await model.OpenTrades.get(symbol="BTC/USDC")
    activation = await model.AccumulationActivation.get(symbol=holding.symbol)
    original_scope = activation.account_scope
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=original_scope,
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        dust_tolerance_source="operator",
        state="active",
        latched_since_ms=clock[0] - 1000,
        ledger_json=json.dumps(
            [
                {
                    "amount": "1.5",
                    "counted": True,
                    "counted_ms": 0,
                    "direction": "out",
                    "fee": "0.0003",
                    "final_since_ms": 0,
                    "first_seen_ms": 0,
                    "internal": False,
                    "movement_id": "m1",
                    "observed_ms": 0,
                    "status": "final",
                    "txid": "chain-tx-1",
                }
            ],
            sort_keys=True,
        ),
        recognized_fees_json=json.dumps(
            [{"date": "2026-11-20", "quote": "5"}], sort_keys=True
        ),
        key_scope_attested=True,
        attested_at_ms=42,
        cross_check_force=False,
    )
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    config["key"] = "rotated-test-only-key"
    monkeypatch.setattr(
        adapter.exchange,
        "lookup_spot_order",
        AsyncMock(
            return_value=ExchangeOrderLookupResult(
                ExchangeOrderLookupStatus.FOUND, original_order
            )
        ),
    )
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup() and runtime.ready
    status = await get_accumulation_status(
        holding.symbol,
        wait_reasons={},
        configured_account_scope=runtime.current_account_scope,
    )
    result = await runtime.repairs.submit(
        {
            "symbol": holding.symbol,
            "action": "rebind_account",
            "operation_id": "rebind-custody-reset",
            "expected_revision": status["revision"],
        }
    )
    assert result.status == "applied"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.scope == runtime.current_account_scope
    # The reset is a custody mutation: the review counter moves, so a
    # command reviewed on the old row is a conflict, not an overwrite.
    assert row.revision == 1
    assert row.off_exchange_base == "0"
    assert row.custody_fee_base == "0"
    # The fake venue publishes no fee config: the derived default is the
    # fixed epsilon, re-resolved by the detector on the next poll.
    assert row.dust_tolerance == "0.00000001"
    assert row.dust_tolerance_source == "derived"
    assert row.state == "none"
    assert row.latched_since_ms is None
    assert json.loads(row.ledger_json) == []
    assert row.key_scope_attested is False
    assert row.attested_at_ms is None
    assert row.cross_check_force is True
    # The durable fee record is cycle P&L, not account evidence: it survives.
    assert json.loads(row.recognized_fees_json) == [
        {"date": "2026-11-20", "quote": "5"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("quarantined", [False, True])
async def test_runtime_unknown_startup_order_blocks_readiness(
    env, monkeypatch, quarantined
):
    adapter, client, *_ = env
    buy_id = await prepared(env)
    client.failure = TimeoutError()
    await AccumulationBuyExecutor(adapter).execute(buy_id)
    if quarantined:
        await model.PlacementIntent.filter(operation_id=buy_id).update(
            state="restored_quarantined"
        )
    lookup = AsyncMock(
        return_value=ExchangeOrderLookupResult(ExchangeOrderLookupStatus.NOT_FOUND)
    )
    monkeypatch.setattr(adapter.exchange, "lookup_spot_order", lookup)
    runtime = AccumulationRuntime(adapter)
    assert not await runtime.startup()
    with pytest.raises(RuntimeError, match="not ready"):
        await runtime.run()
    assert len(client.calls) == 1
    assert bool(lookup.called) is not quarantined


@pytest.mark.asyncio
async def test_restored_quarantine_has_lookup_only_http_repair_access(env, monkeypatch):
    from types import SimpleNamespace

    import app as app_module
    from controller import accumulation as controller
    from httpx import ASGITransport, AsyncClient
    from litestar import Litestar, get, post, put

    adapter, client, *_ = env
    buy_id = await prepared(env)
    client.failure = TimeoutError()
    await AccumulationBuyExecutor(adapter).execute(buy_id)
    placement = await model.PlacementIntent.get(operation_id=buy_id)
    placement.state = "restored_quarantined"
    await placement.save()
    activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
    activation.state, activation.explicitly_paused = "paused", True
    await activation.save()
    lookup = AsyncMock(
        return_value=ExchangeOrderLookupResult(
            ExchangeOrderLookupStatus.FOUND,
            {
                "id": "recovered-zero-fill",
                "clientOrderId": placement.client_order_id,
                "symbol": "BTC/USDC",
                "side": "buy",
                "status": "canceled",
                "filled": "0",
                "cost": "0",
                "timestamp": NOW,
                "fees": [],
            },
        )
    )
    monkeypatch.setattr(adapter.exchange, "lookup_spot_order", lookup)
    runtime = AccumulationRuntime(adapter)
    monkeypatch.setattr(
        controller.accumulation_runtime, "ACCUMULATION_RUNTIME_AVAILABLE", True
    )
    monkeypatch.setattr(controller, "get_active_accumulation_runtime", lambda: runtime)

    async def context(func, *args, **kwargs):
        return await func(*args, **kwargs)

    config = SimpleNamespace(snapshot=lambda: env[3])
    db = SimpleNamespace(init=AsyncMock(), run_with_context=context)
    recovery_entry = SimpleNamespace(
        reconcile_placement_intents=AsyncMock(
            return_value=SimpleNamespace(ready=False, action_required=(buy_id,))
        )
    )
    services = SimpleNamespace(accumulation=runtime)
    monkeypatch.setattr(app_module, "runtime_state", app_module.RuntimeState())
    monkeypatch.setattr(app_module, "Database", lambda: db)
    monkeypatch.setattr(
        app_module, "Config", SimpleNamespace(instance=AsyncMock(return_value=config))
    )
    monkeypatch.setattr(
        app_module, "PlacementRecoveryEntry", lambda lifecycle: recovery_entry
    )
    monkeypatch.setattr(
        app_module, "build_accumulation_runtime", lambda provider: runtime
    )
    monkeypatch.setattr(app_module, "build_runtime_services", lambda **kwargs: services)
    monkeypatch.setattr(app_module, "activate_runtime_services", lambda graph: None)
    monkeypatch.setattr(app_module, "start_redis", lambda: None)
    monkeypatch.setattr(
        app_module, "coin_market_cap_rank_service", SimpleNamespace(start=AsyncMock())
    )
    cleanup = AsyncMock()
    monkeypatch.setattr(app_module, "shutdown", cleanup)
    start_ai = AsyncMock()
    monkeypatch.setattr(
        app_module, "ai_provider_client", SimpleNamespace(start=start_ai)
    )
    blocked_calls = []

    @post(path=["/orders/sell", "/config/live/activate", "/accumulation/activations"])
    async def forbidden_sale() -> dict[str, bool]:
        blocked_calls.append("sell")
        return {"sold": True}

    @put(path="/config/all")
    async def forbidden_config() -> dict[str, bool]:
        blocked_calls.append("config")
        return {"saved": True}

    @get(path="/trades/open")
    async def forbidden_history() -> dict[str, bool]:
        blocked_calls.append("history")
        return {"read": True}

    app = Litestar(
        route_handlers=[
            *controller.route_handlers,
            forbidden_sale,
            forbidden_config,
            forbidden_history,
        ],
        middleware=[app_module.RecoveryOnlyMiddleware()],
        openapi_config=None,
    )
    async with (
        app_module.runtime_lifespan(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost"
        ) as http,
    ):
        assert runtime.repair_ready and not runtime.ready
        assert app_module.runtime_state.watcher is None
        assert app_module.runtime_state.signal_plugin is None
        assert app_module.runtime_state.background_tasks == []
        start_ai.assert_not_awaited()
        current = await http.get("/accumulation/activation?symbol=BTC/USDC")
        assert current.status_code == 200
        payload = dict(
            symbol="BTC/USDC",
            action="repair_order",
            operation_id="http-restored-repair",
            expected_revision=current.json()["revision"],
            placement_operation_id=buy_id,
        )
        result = await http.post("/accumulation/repair", json=payload)
        assert (
            result.status_code == 200
            and result.json()["operation"]["status"] == "applied"
        )
        assert (
            await http.post("/accumulation/repair", json=payload)
        ).json() == result.json()
        assert (
            await http.post(
                "/accumulation/commands", json={**payload, "action": "resume"}
            )
        ).status_code == 409
        for method, path in (
            ("POST", "/orders/sell"),
            ("PUT", "/config/all"),
            ("POST", "/config/live/activate"),
            ("POST", "/accumulation/activations"),
            ("GET", "/trades/open"),
        ):
            rejected = await http.request(method, path, json={})
            assert rejected.status_code == (503 if method == "GET" else 409)
            assert rejected.json()["code"] == "recovery_only"
        assert blocked_calls == []
        downstream = AsyncMock()
        sent = AsyncMock()
        await app_module.RecoveryOnlyMiddleware()(downstream)(
            {"type": "websocket", "path": "/trades/ws"}, AsyncMock(), sent
        )
        sent.assert_awaited_once_with({"type": "websocket.close", "code": 1013})
        downstream.assert_not_awaited()
        assert (
            await http.post(
                "/accumulation/repair", json={**payload, "action": "adjust_inventory"}
            )
        ).status_code == 409
    cleanup.assert_awaited_once()
    await runtime.tick()
    assert not runtime.ready and len(client.calls) == 1
    lookup.assert_awaited_once()
    with pytest.raises(RuntimeError, match="not ready"):
        await runtime.run()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["not_paused", "unknown_acceptance", "mixed_dca"])
async def test_recovery_access_does_not_bypass_other_startup_gates(env, case):
    adapter, client, *_ = env
    buy_id = await prepared(env)
    client.failure = TimeoutError()
    await AccumulationBuyExecutor(adapter).execute(buy_id)
    await model.PlacementIntent.filter(operation_id=buy_id).update(
        state="restored_quarantined"
    )
    await model.AccumulationActivation.filter(symbol="BTC/USDC").update(
        state="paused", explicitly_paused=case != "not_paused"
    )
    if case == "unknown_acceptance":
        await model.PlacementIntent.filter(operation_id=buy_id).update(state="accepted")
        adapter.exchange.lookup_spot_order = AsyncMock(
            return_value=ExchangeOrderLookupResult(ExchangeOrderLookupStatus.NOT_FOUND)
        )
    if case == "mixed_dca":
        await model.PlacementIntent.create(
            operation_id="classic-unknown",
            symbol="ETH/USDC",
            exchange_name="binance",
            side="buy",
            action="buy",
            order_type="market",
            state="quarantined",
            request_json="{}",
        )
    runtime = AccumulationRuntime(adapter)
    assert not await runtime.startup()
    assert not runtime.ready and not runtime.repair_ready
    await runtime.tick()
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_runtime_expiry_cancels_owned_buy_but_waits_for_terminal_accounting(
    env, monkeypatch
):
    adapter, client, clock, *_ = env
    activation, _ = await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    clock[0] += HOUR
    await runtime.tick()
    report = {
        "id": "runtime-open",
        "symbol": activation.symbol,
        "side": "buy",
        "status": "open",
        "filled": "0",
        "cost": "0",
        "timestamp": clock[0],
    }
    client.response = report
    clock[0] += 5000
    await runtime.tick()
    placement = await model.PlacementIntent.get(side="buy")

    async def lookup(*args, **kwargs):
        return ExchangeOrderLookupResult(
            ExchangeOrderLookupStatus.FOUND, copy.deepcopy(report)
        )

    cancel = AsyncMock(return_value={"status": "canceled"})
    monkeypatch.setattr(adapter.exchange, "lookup_spot_order", lookup)
    monkeypatch.setattr(adapter.exchange, "cancel_spot_order", cancel)
    clock[0] += HOUR
    await runtime.tick()
    assert cancel.call_count == 1
    await placement.refresh_from_db()
    assert placement.state == "accepted"
    opportunity = await model.AccumulationOpportunity.get(unresolved_slot=activation.id)
    assert opportunity.consumed_at is None
    report.update(
        status="canceled",
        filled="1",
        cost="60",
        fees=[{"currency": "USDC", "cost": "0"}],
    )
    client.balance["free"]["BTC"] = "1"
    clock[0] += 5000
    await runtime.tick()
    await placement.refresh_from_db()
    await opportunity.refresh_from_db()
    assert placement.state == "completed" and opportunity.unresolved_slot is None
    assert opportunity.consumed_at is not None
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_runtime_executes_persisted_close_command_but_never_replaces_sale(env):
    adapter, client, *_ = env
    activation, _ = await manual_sale(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    await activation.refresh_from_db()
    assert activation.state == "stopped" and len(client.calls) == 2
    runtime.notify(activation.symbol)
    await runtime.tick()
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_runtime_rebase_cannot_override_pause_or_clear_consumption(
    env, monkeypatch
):
    adapter, client, *_ = env
    buy_id = await prepared(env)
    await AccumulationBuyExecutor(adapter).execute(buy_id)
    activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
    holding = await model.OpenTrades.get(id=activation.holding_id)
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    guard = activation.execution_guard_json
    original = adapter.readiness

    async def paused(request):
        ready = await original(request)
        await AccumulationLifecycleService().submit(
            dict(
                symbol=activation.symbol,
                action="pause",
                operation_id="pause-rebase",
                expected_revision=activation.revision,
            ),
            account_scope=activation.account_scope,
        )
        return ready

    service = AccumulationLifecycleService(paused)
    with pytest.raises(AccumulationStateError, match="changed"):
        await service.rebase_enabled(
            str(activation.id), account_scope=activation.account_scope
        )
    await activation.refresh_from_db()
    assert activation.state == "paused" and activation.execution_guard_json == guard
    assert activation.consumption_revision == 1


@pytest.mark.asyncio
async def test_runtime_gap_rebases_without_historical_purchase(env):
    adapter, client, clock, *_ = env
    activation, _ = await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    clock[0] += 5 * HOUR
    await runtime.tick()
    await activation.refresh_from_db()
    assert activation.baseline_close_ms == 605 * HOUR
    assert activation.observation_epoch == 2
    assert not client.calls and not await model.AccumulationOpportunity.exists()


@pytest.mark.asyncio
async def test_runtime_maintenance_defers_work_without_losing_notifications(env):
    adapter, client, clock, _, _, barrier = env
    activation, _ = await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    clock[0] += HOUR
    runtime.notify(activation.symbol)
    async with barrier.maintenance():
        await runtime.tick()
        assert not await model.AccumulationOpportunity.exists()
    await runtime.tick()
    assert await model.AccumulationOpportunity.exists()
    assert not client.calls


@pytest.mark.asyncio
async def test_runtime_shutdown_during_submission_preserves_lookup_identity(env):
    adapter, client, clock, *_ = env
    await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    clock[0] += HOUR
    await runtime.tick()
    clock[0] += 5000
    entered = asyncio.Event()

    async def stalled():
        entered.set()
        await asyncio.Event().wait()

    client.on_submit = stalled
    task = asyncio.create_task(runtime.run())
    await asyncio.wait_for(entered.wait(), timeout=2)
    runtime.request_stop()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await runtime.shutdown()
    row = await model.PlacementIntent.get(side="buy")
    assert row.state == "submitting" and row.client_order_id
    assert await model.AccumulationOpportunity.filter(
        unresolved_slot__isnull=False
    ).exists()
    await runtime.tick()
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_runtime_unexpected_database_failure_reaches_task_supervision(
    env, monkeypatch
):
    adapter, *_ = env
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    monkeypatch.setattr(
        model.AccumulationActivation,
        "all",
        lambda: (_ for _ in ()).throw(OperationalError("database unavailable")),
    )
    with pytest.raises(OperationalError):
        await runtime.run()


@pytest.mark.asyncio
async def test_runtime_restart_rebase_preserves_filled_opportunity_guard(env):
    adapter, client, *_ = env
    buy_id = await prepared(env)
    await AccumulationBuyExecutor(adapter).execute(buy_id)
    activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
    holding = await model.OpenTrades.get(id=activation.holding_id)
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    guard, consumption = (
        activation.execution_guard_json,
        activation.consumption_revision,
    )
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    await activation.refresh_from_db()
    assert activation.execution_guard_json == guard
    assert activation.consumption_revision == consumption
    assert len(client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["completed", "rejected"])
async def test_runtime_retry_timer_only_requeues_terminal_exchange_zero_fill(
    env, terminal
):
    from datetime import datetime, timezone

    adapter, _, clock, *_ = env
    buy_id = await prepared(env)
    placement = await model.PlacementIntent.get(operation_id=buy_id)
    attempt = await model.AccumulationAttempt.get(placement=placement)
    opportunity = await model.AccumulationOpportunity.get(id=attempt.opportunity_id)
    placement.state = terminal
    await placement.save()
    opportunity.status = "retryable"
    opportunity.next_retry_at = datetime.fromtimestamp(
        (clock[0] + 1000) / 1000, timezone.utc
    )
    await opportunity.save()
    runtime = AccumulationRuntime(adapter)
    assert not await runtime._retry_due(clock[0])
    clock[0] += 1000
    assert await runtime._retry_due(clock[0]) == (
        {"BTC/USDC"} if terminal == "completed" else set()
    )
    assert not await runtime._retry_due(clock[0])


async def _entry_service(env, monkeypatch, *, signal="csv_signal"):
    import service.signals.admission as signal_runtime
    from service.accumulation.entry import AccumulationEntryService

    adapter, _, _, config, *_ = env
    version = await model.StrategyVersion.create(
        strategy_slug="accumulation_dip_v1",
        version=1,
        ir_json=json.dumps(build_accumulation_strategy_document()),
        validation_json="{}",
        explanation="experimental",
    )
    config.update(
        trade_mode="accumulation",
        signal=signal,
        bo=25,
        max_bots=3,
        accumulation_strategy_version_id=version.id,
        symbol_list="BTC/USDC",
    )
    monkeypatch.setattr(signal_runtime, "_PENDING_ADMISSION_LOCK", asyncio.Lock())
    monkeypatch.setattr(signal_runtime, "_PENDING_ADMISSION_SYMBOLS", set())
    notified = []
    return AccumulationEntryService(adapter, notified.append), notified


# Fee-aware format since the four-column legacy format was removed (MSV
# 6.3.0.0); the empty fee cells keep the unknown-fee declaration semantics.
ENTRY_CSV = (
    "date;symbol;price;amount;fee;fee_currency;amount_type\n"
    "1970-01-02;BTC/USDC;60.000000000000000001;0.100000000000000001;;;net"
)


async def _staged_payload(
    previous, action="retry_entry", operation_id="entry-retry", **extra
):
    activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
    return dict(
        symbol=activation.symbol,
        action=action,
        operation_id=operation_id,
        expected_revision=activation.revision,
        previous_operation_id=previous.operation_id,
        **extra,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["USDC", "usdc"])
async def test_csv_entry_adopts_exact_owned_inventory_without_fabricating_fills(
    env, monkeypatch, currency
):
    env[3]["currency"] = currency
    service, notified = await _entry_service(env, monkeypatch)
    _, client, *_ = env
    client.balance["free"]["BTC"] = "2"
    result = (await service.csv(ENTRY_CSV))[0]
    assert result.reason == "ENABLED"
    holding = await model.OpenTrades.get()
    assert holding.accumulation_net_quantity == "0.100000000000000001"
    assert (
        holding.accumulation_remaining_cost == "6.000000000000000060100000000000000001"
    )
    assert holding.accumulation_contributed_quote == holding.accumulation_remaining_cost
    assert holding.accumulation_basis_provenance == "csv_declared_fees_unknown"
    assert json.loads(holding.accumulation_fees_json) == {
        "totals": {},
        "pending_reports": 1,
    }
    assert not holding.execution_history_complete
    assert await model.Trades.all().count() == 0
    assert await model.TradeExecutions.all().count() == 0
    assert await model.PlacementIntent.all().count() == 0
    assert not client.calls
    assert notified == ["BTC/USDC"]
    again = (await service.csv(ENTRY_CSV))[0]
    assert again.reason == "ALREADY_REGISTERED"
    assert await model.OpenTrades.all().count() == 1
    assert (await model.AccumulationActivation.get()).holding_id == holding.id


@pytest.mark.asyncio
async def test_csv_entry_shares_signal_admission_capacity(env, monkeypatch):
    """A signal lease on the last slot blocks accumulation entry until release.

    The signal batch runs the real admission resolver; only the memory
    service is stubbed (as in test_signal_runtime.py) so the lease is
    deterministic and no singleton state leaks between tests. Entry
    performs no exchange I/O while the admission boundary is held.
    """
    from types import SimpleNamespace

    import service.signals.admission as admission_module
    from service.signals.admission import resolve_signal_admission_batch

    service, _ = await _entry_service(env, monkeypatch)
    _, client, _, config, *_ = env
    config["max_bots"] = 1

    class _StubMemoryService:
        @staticmethod
        def build_admission_profiles(symbols, *, enabled):
            return {
                symbol: admission_module.SymbolAdmissionProfile(
                    symbol=symbol,
                    memory_status="disabled",
                    trust_direction="neutral",
                    trust_score=None,
                    reason_code="autopilot_disabled",
                    uses_trust_ranking=False,
                )
                for symbol in symbols
            }

    async def _fake_memory_instance():
        return _StubMemoryService()

    monkeypatch.setattr(
        admission_module.AutopilotMemoryService,
        "instance",
        staticmethod(_fake_memory_instance),
    )

    async def _profit():
        return {}

    async def _runtime_state(*_args, **_kwargs):
        return {}

    batch = await resolve_signal_admission_batch(
        config,
        SimpleNamespace(get_profit=_profit),
        SimpleNamespace(resolve_runtime_state=_runtime_state),
        ["BTC/USDC"],
    )
    try:
        assert batch.admitted_symbols == ["BTC/USDC"]
        assert batch.lease is not None
        # Duplicate of the leased symbol is rejected, not staged.
        with pytest.raises(AccumulationStateError, match="already managed or reserved"):
            await service.csv(ENTRY_CSV)
        # A different symbol sees the single slot as taken and waits.
        eth_result = (await service.csv(ENTRY_CSV.replace("BTC", "ETH")))[0]
        assert eth_result.reason == "WAIT_CAPACITY"
        assert not await model.AccumulationActivation.all().exists()
        assert not client.calls
    finally:
        await batch.release()
    assert admission_module._PENDING_ADMISSION_SYMBOLS == set()
    # Capacity returns once the lease is released: staging now proceeds.
    staged = (await service.csv(ENTRY_CSV.replace("BTC", "ETH")))[0]
    assert staged.reason in {"ENABLED", "WAIT_VALIDATION"}
    assert await model.AccumulationActivation.filter(symbol="ETH/USDC").exists()


@pytest.mark.asyncio
async def test_csv_shortfall_stays_staged_until_explicit_retry(env, monkeypatch):
    service, notified = await _entry_service(env, monkeypatch)
    adapter, client, *_ = env
    adapter.read_inputs = AsyncMock(wraps=adapter.read_inputs)
    result = (await service.csv(ENTRY_CSV))[0]
    assert result.reason == "WAIT_VALIDATION"
    activation = await model.AccumulationActivation.get()
    assert activation.explicitly_paused and activation.state == "validating"
    assert await model.OpenTrades.all().count() == 0
    client.balance["free"]["BTC"] = "2"
    await service.csv(ENTRY_CSV)
    assert adapter.read_inputs.await_count == 1
    assert not notified
    retried = await service.submit_staged(await _staged_payload(result))
    assert retried.status == "applied" and retried.state == "enabled"
    assert await model.OpenTrades.all().count() == 1
    assert not client.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["ledger", "config", "time"])
async def test_csv_ownership_evidence_rechecked_at_commit(env, monkeypatch, change):
    service, _ = await _entry_service(env, monkeypatch)
    adapter, client, clock, config, *_ = env
    client.balance["free"]["BTC"] = "2"
    original = adapter.read_inputs

    async def read(*args, **kwargs):
        inputs = await original(*args, **kwargs)
        if change == "ledger":
            await model.OpenTrades.create(symbol="BTC/USDT", amount=2)
        elif change == "config":
            config["trading_paused"] = True
        else:
            clock[0] += 10001
        return inputs

    monkeypatch.setattr(adapter, "read_inputs", read)
    assert (await service.csv(ENTRY_CSV))[0].reason == "WAIT_VALIDATION"
    assert not await model.OpenTrades.filter(symbol="BTC/USDC").exists()
    assert (await model.AccumulationActivation.get()).explicitly_paused


@pytest.mark.asyncio
async def test_csv_owned_base_includes_other_managed_quote_pairs(env, monkeypatch):
    service, _ = await _entry_service(env, monkeypatch)
    _, client, *_ = env
    client.balance["free"]["BTC"] = "1.05"
    await model.OpenTrades.create(symbol="BTC/USDT", amount=1)
    assert (await service.csv(ENTRY_CSV))[0].reason == "WAIT_VALIDATION"
    assert not await model.OpenTrades.filter(symbol="BTC/USDC").exists()


@pytest.mark.asyncio
async def test_csv_rejects_changed_declaration_and_existing_classic_holding(
    env, monkeypatch
):
    service, _ = await _entry_service(env, monkeypatch)
    await service.csv(ENTRY_CSV)
    with pytest.raises(AccumulationStateError, match="correction"):
        await service.csv(ENTRY_CSV.replace("0.100000000000000001", "0.2"))
    # A different symbol already managed by DCA cannot be adopted by this mode.
    await model.OpenTrades.create(symbol="ETH/USDC", amount=1)
    with pytest.raises(AccumulationStateError, match="managed"):
        await service.csv(ENTRY_CSV.replace("BTC", "ETH"))


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", ["USDC", "usdc"])
async def test_asap_registers_without_buy_and_counts_zero_inventory_slot(
    env, monkeypatch, currency
):
    env[3]["currency"] = currency
    from service.signals.admission import get_active_open_symbols

    service, notified = await _entry_service(env, monkeypatch, signal="asap")
    _, client, _, config, *_ = env
    config.update(max_bots=1, symbol_list="BTC/USDC,ETH/USDC")
    results = await service.asap()
    assert [item.reason for item in results] == ["ENABLED", "WAIT_CAPACITY"]
    assert await get_active_open_symbols() == ["BTC/USDC"]
    assert not await model.OpenTrades.all().exists()
    assert not client.calls
    assert notified == ["BTC/USDC"]
    activation = await model.AccumulationActivation.get()
    activation.state = "stopped"
    activation.explicitly_paused = True
    await activation.save()
    config["symbol_list"] = "BTC/USDC"
    assert (await service.asap())[0].reason == "STOPPED"
    assert (
        await model.AccumulationActivation.get()
    ).generation == activation.generation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("symbol_list", "https://example.test/pairs"),
        ("symbol_list", "BTC/USDT"),
        ("signal", "sym_signals"),
        ("trading_paused", True),
        ("accumulation_strategy_version_id", None),
    ],
)
async def test_asap_entry_rejects_unsupported_setup_before_staging(
    env, monkeypatch, field, value
):
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    env[3][field] = value
    with pytest.raises(AccumulationStateError):
        await service.asap()
    assert not await model.AccumulationActivation.all().exists()


@pytest.mark.parametrize(
    "row",
    [
        "1970-01-02;BTC/USDC;NaN;1",
        "1970-01-02;BTC/USDC;1;Infinity",
        "1970-01-02;BTC/USDC;0;1",
        "1970-01-02;BTC/USDC;1;-1",
        "2099-01-02;BTC/USDC;1;1",
        "1970-01-02;BTC/USDT;1;1",
        "1970-01-02;BTC/USDC;1;1\n1970-01-02;BTC/USDC;1;1",
    ],
)
def test_accumulation_csv_rejects_invalid_declarations(row):
    from service.accumulation.imports import parse_accumulation_csv

    with pytest.raises(ValueError):
        parse_accumulation_csv(row, "USDC", now_ms=NOW)


@pytest.mark.asyncio
async def test_concurrent_csv_entry_has_one_inventory_and_declaration(env, monkeypatch):
    service, _ = await _entry_service(env, monkeypatch)
    env[1].balance["free"]["BTC"] = "2"
    results = await asyncio.gather(service.csv(ENTRY_CSV), service.csv(ENTRY_CSV))
    assert sorted(batch[0].reason for batch in results) == [
        "ALREADY_REGISTERED",
        "ENABLED",
    ]
    assert await model.OpenTrades.all().count() == 1
    assert await model.AccumulationLifecycleOperation.all().count() == 1


@pytest.mark.asyncio
async def test_csv_external_order_does_not_adopt_or_cancel(env, monkeypatch):
    service, _ = await _entry_service(env, monkeypatch)
    client = env[1]
    client.balance["free"]["BTC"] = "2"
    client.open_orders = [
        {"id": "external", "symbol": "BTC/USDC", "side": "sell", "remaining": "1"}
    ]
    assert (await service.csv(ENTRY_CSV))[0].reason == "WAIT_VALIDATION"
    assert not await model.OpenTrades.all().exists()
    assert not client.calls


@pytest.mark.asyncio
async def test_csv_restart_does_not_reimport_or_enable_staged_inventory(
    env, monkeypatch
):
    from service.accumulation.entry import AccumulationEntryService

    service, _ = await _entry_service(env, monkeypatch)
    adapter, client, _, _, url, *_ = env
    first = (await service.csv(ENTRY_CSV))[0]
    await Tortoise.close_connections()
    await Tortoise.init(db_url=url, modules={"models": ["model"]})
    client.balance["free"]["BTC"] = "2"
    restarted = AccumulationEntryService(adapter, lambda _: None)
    second = (await restarted.csv(ENTRY_CSV))[0]
    assert second.operation_id == first.operation_id
    assert second.reason == "ALREADY_REGISTERED"
    assert not await model.OpenTrades.all().exists()
    assert (await model.AccumulationActivation.get()).explicitly_paused


@pytest.mark.asyncio
async def test_csv_import_cannot_adopt_a_stopped_accumulation_symbol(env):
    from service.signals.csv_import import CSVSignalImportService

    activation, _ = await setup_activation(env)
    activation.state = "stopped"
    activation.explicitly_paused = True
    await activation.save()
    with pytest.raises(ValueError, match="reserved"):
        await CSVSignalImportService().import_from_csv(ENTRY_CSV, "USDC", 1.0)
    assert not await model.OpenTrades.all().exists()
    assert not await model.Trades.all().exists()


@pytest.mark.asyncio
async def test_entry_config_change_after_staging_cannot_enable_symbol(env, monkeypatch):
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    original = service.lifecycle.stage_activation

    async def stage(**kwargs):
        result = await original(**kwargs)
        env[3]["trading_paused"] = True
        return result

    monkeypatch.setattr(service.lifecycle, "stage_activation", stage)
    assert (await service.asap())[0].reason == "WAIT_VALIDATION"
    assert (await model.AccumulationActivation.get()).state == "validating"
    assert not env[1].calls


@pytest.mark.asyncio
async def test_csv_activation_missing_persisted_declaration_cannot_enable(
    env, monkeypatch
):
    service, _ = await _entry_service(env, monkeypatch)
    result = (await service.csv(ENTRY_CSV))[0]
    operation = await model.AccumulationLifecycleOperation.get(
        operation_id=result.operation_id
    )
    payload = json.loads(operation.request_json)
    del payload["imported_inventory"]
    operation.request_json = json.dumps(payload)
    await operation.save()
    with pytest.raises(AccumulationStateError, match="missing its inventory"):
        await service.submit_staged(await _staged_payload(result))
    assert (await model.AccumulationActivation.get()).explicitly_paused
    assert not await model.OpenTrades.all().exists()


@pytest.mark.asyncio
async def test_staged_correction_preserves_history_and_requires_explicit_retry(
    env, monkeypatch
):
    service, notified = await _entry_service(env, monkeypatch)
    adapter, client, *_ = env
    initial = (await service.csv(ENTRY_CSV))[0]
    original = await model.AccumulationLifecycleOperation.get(
        operation_id=initial.operation_id
    )
    client.balance["free"]["BTC"] = "2"
    adapter.readiness = AsyncMock(wraps=adapter.readiness)
    corrected_csv = ENTRY_CSV.replace("0.100000000000000001", "0.2")
    payload = await _staged_payload(
        initial, "correct_import", "entry-correction", csv_content=corrected_csv
    )
    corrected = await service.submit_staged(payload)
    assert corrected.status == "pending" and corrected.state == "validating"
    assert await service.submit_staged(payload) == corrected
    adapter.readiness.assert_not_awaited()
    assert not await model.OpenTrades.all().exists()
    await original.refresh_from_db()
    assert original.status == "continued"
    assert (
        json.loads(original.request_json)["imported_inventory"]["quantity"]
        == "0.100000000000000001"
    )
    assert (await service.csv(ENTRY_CSV))[0].reason == "ALREADY_REGISTERED"
    with pytest.raises(AccumulationStateError, match="explicit staged correction"):
        await service.csv(corrected_csv)
    retry_payload = await _staged_payload(corrected)
    result = await service.submit_staged(retry_payload)
    assert result.state == "enabled" and result.status == "applied"
    assert await service.submit_staged(retry_payload) == result
    assert adapter.readiness.await_count == 1
    assert (await model.OpenTrades.get()).accumulation_net_quantity == "0.2"
    assert (
        await model.AccumulationActivation.get()
    ).strategy_version_id == original.target_version_id
    assert not client.calls and notified and set(notified) == {"BTC/USDC"}
    assert not await model.TradeExecutions.all().exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["retry_entry", "correct_import", "abandon_entry"])
async def test_staged_commands_reject_stale_revision_and_changed_idempotent_payload(
    env, monkeypatch, action
):
    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    extra = {"csv_content": ENTRY_CSV} if action == "correct_import" else {}
    payload = await _staged_payload(initial, action, "entry-command", **extra)
    result = await service.submit_staged(payload)
    assert await service.submit_staged(payload) == result
    with pytest.raises(AccumulationStateError, match="different request"):
        await service.submit_staged(
            {**payload, "expected_revision": payload["expected_revision"] + 1}
        )
    with pytest.raises(AccumulationStateError, match="Stale lifecycle"):
        await service.submit_staged({**payload, "operation_id": "stale-client"})


# Value: protects=stale entry actions cannot reclaim a settled DCA handoff;
# fails_when=retry or correction journals ownership before checking saved mode;
# why_new=reactivate coverage does not exercise staged-entry persistence; seam=none;
# no_claim=exchange acceptance (real services and isolated SQLite ownership only).
@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["retry_entry", "correct_import"])
@pytest.mark.parametrize("cached_mode", ["dynamic_dca", "accumulation"])
async def test_staged_entry_actions_preserve_persisted_dca_handoff(
    env, monkeypatch, action, cached_mode
):
    service, _ = await _entry_service(env, monkeypatch)
    adapter, client, _, config, *_ = env
    initial = (await service.csv(ENTRY_CSV))[0]
    abandon_payload = await _staged_payload(initial, "abandon_entry")
    abandoned = await service.submit_staged(abandon_payload)
    await model.AppConfig.create(
        key="trade_mode", value="dynamic_dca", value_type="str"
    )
    config["trade_mode"] = cached_mode
    assert (await load_lifecycle_route("BTC/USDC")).route == LifecycleRoute.CLASSIC_DCA
    before = await model.AccumulationActivation.all().values()
    history = await model.AccumulationLifecycleOperation.all().values()
    # A repeated historical receipt remains readable without changing ownership.
    assert await service.submit_staged(abandon_payload) == abandoned
    extra = {"csv_content": ENTRY_CSV} if action == "correct_import" else {}
    payload = await _staged_payload(abandoned, action, "stale-entry", **extra)
    adapter.readiness = AsyncMock(side_effect=AssertionError("No readiness reads"))
    with pytest.raises(AccumulationStateError, match="Select Accumulation mode"):
        await service.submit_staged(payload)
    assert await model.AccumulationActivation.all().values() == before
    assert await model.AccumulationLifecycleOperation.all().values() == history
    assert (await load_lifecycle_route("BTC/USDC")).route == LifecycleRoute.CLASSIC_DCA
    adapter.readiness.assert_not_awaited()
    assert not await model.OpenTrades.all().exists()
    assert not await model.PlacementIntent.all().exists()
    assert not client.calls


@pytest.mark.asyncio
async def test_abandon_staged_entry_retains_registry_and_never_sells(env, monkeypatch):
    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    result = await service.submit_staged(
        await _staged_payload(initial, "abandon_entry")
    )
    assert result.state == "stopped" and result.status == "applied"
    assert (await service.csv(ENTRY_CSV))[0].reason == "STOPPED"
    assert not await model.OpenTrades.all().exists()
    assert not await model.PlacementIntent.all().exists()
    assert not env[1].calls
    with pytest.raises(AccumulationStateError, match="current staged declaration"):
        await service.submit_staged(
            await _staged_payload(initial, operation_id="late-retry")
        )
    with pytest.raises(AccumulationStateError, match="staged-entry controls"):
        await service.lifecycle.submit(
            dict(
                symbol="BTC/USDC",
                action="reactivate",
                operation_id="wrong-reactivate",
                expected_revision=result.revision,
            ),
            account_scope=accumulation_account_scope(env[3]),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["resume", "switch_strategy"])
async def test_paused_unadopted_csv_cannot_bypass_import_but_can_retry(
    env, monkeypatch, action
):
    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    activation = await model.AccumulationActivation.get()
    scope = accumulation_account_scope(env[3])
    paused = await service.lifecycle.submit(
        dict(
            symbol=activation.symbol,
            action="pause",
            operation_id="pause-entry",
            expected_revision=activation.revision,
        ),
        account_scope=scope,
    )
    extra = (
        {"target_version_id": activation.strategy_version_id}
        if action == "switch_strategy"
        else {}
    )
    with pytest.raises(AccumulationStateError, match="staged-entry controls"):
        await service.lifecycle.submit(
            dict(
                symbol=activation.symbol,
                action=action,
                operation_id="bypass",
                expected_revision=paused.revision,
                **extra,
            ),
            account_scope=scope,
        )
    env[1].balance["free"]["BTC"] = "2"
    result = await service.submit_staged(await _staged_payload(initial))
    assert result.state == "enabled"
    assert (
        await model.OpenTrades.get()
    ).accumulation_net_quantity == "0.100000000000000001"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["activate", "retry_entry", "correct_import"])
async def test_runtime_cannot_automatically_validate_staged_entries(
    env, monkeypatch, action
):
    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    if action != "activate":
        extra = {"csv_content": ENTRY_CSV} if action == "correct_import" else {}
        initial = await service.submit_staged(
            await _staged_payload(initial, action, **extra)
        )
    env[1].balance["free"]["BTC"] = "2"
    env[0].readiness = AsyncMock(wraps=env[0].readiness)
    runtime = AccumulationRuntime(env[0])
    assert await runtime.startup()
    await runtime.tick()
    runtime.notify("BTC/USDC")
    await runtime.tick()
    assert runtime.status["BTC/USDC"] == "WAIT_ENTRY_VALIDATION"
    env[0].readiness.assert_not_awaited()
    assert not await model.OpenTrades.all().exists()
    assert not env[1].calls


@pytest.mark.asyncio
async def test_staged_correction_wins_race_with_validation_before_adoption(
    env, monkeypatch
):
    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    env[1].balance["free"]["BTC"] = "2"
    entered, release = asyncio.Event(), asyncio.Event()
    readiness = env[0].readiness

    async def delayed(request):
        result = await readiness(request)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(env[0], "readiness", delayed)
    retry = asyncio.create_task(service.submit_staged(await _staged_payload(initial)))
    await asyncio.wait_for(entered.wait(), 5)
    try:
        pending = await model.AccumulationLifecycleOperation.get(
            operation_id="entry-retry"
        )
        correction = await service.submit_staged(
            await _staged_payload(
                pending,
                "correct_import",
                "race-correction",
                csv_content=ENTRY_CSV.replace("0.100000000000000001", "0.2"),
            )
        )
    finally:
        release.set()
    result = await retry
    assert result.status == "continued"
    assert (await model.AccumulationActivation.get()).revision == correction.revision
    assert not await model.OpenTrades.all().exists()


@pytest.mark.asyncio
async def test_staged_command_journal_failure_rolls_back_predecessor_and_activation(
    env, monkeypatch
):
    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    payload = await _staged_payload(initial, "abandon_entry")
    monkeypatch.setattr(
        model.AccumulationLifecycleOperation,
        "create",
        AsyncMock(side_effect=RuntimeError("disk failure")),
    )
    with pytest.raises(RuntimeError, match="disk failure"):
        await service.submit_staged(payload)
    activation = await model.AccumulationActivation.get()
    assert (
        activation.revision == payload["expected_revision"]
        and activation.state == "validating"
    )
    assert (await model.AccumulationLifecycleOperation.get()).status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["correct_import", "abandon_entry", "retry_entry"])
async def test_staged_commands_cannot_modify_adopted_inventory(
    env, monkeypatch, action
):
    service, _ = await _entry_service(env, monkeypatch)
    env[1].balance["free"]["BTC"] = "2"
    initial = (await service.csv(ENTRY_CSV))[0]
    extra = {"csv_content": ENTRY_CSV} if action == "correct_import" else {}
    with pytest.raises(AccumulationStateError, match="unadopted"):
        await service.submit_staged(await _staged_payload(initial, action, **extra))
    assert (
        await model.OpenTrades.get()
    ).accumulation_net_quantity == "0.100000000000000001"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"expected_revision": True},
        {"expected_revision": -1},
        {"action": []},
        {"symbol": None},
        {"operation_id": "has spaces"},
        {"account_scope": "client-supplied"},
        {"csv_content": "unexpected"},
    ],
)
async def test_invalid_staged_requests_have_no_database_or_exchange_effects(
    env, monkeypatch, change
):
    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    payload = await _staged_payload(initial)
    env[0].readiness = AsyncMock(wraps=env[0].readiness)
    with pytest.raises((AccumulationStateError, ValueError)):
        await service.submit_staged({**payload, **change})
    env[0].readiness.assert_not_awaited()
    assert await model.AccumulationLifecycleOperation.all().count() == 1
    assert (await model.AccumulationActivation.get()).revision == payload[
        "expected_revision"
    ]


@pytest.mark.asyncio
async def test_competing_staged_dashboard_commands_only_accept_one_revision(
    env, monkeypatch
):
    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    first = await _staged_payload(
        initial, "correct_import", "dashboard-one", csv_content=ENTRY_CSV
    )
    second = await _staged_payload(initial, "abandon_entry", "dashboard-two")
    results = await asyncio.gather(
        service.submit_staged(first),
        service.submit_staged(second),
        return_exceptions=True,
    )
    assert sum(isinstance(result, AccumulationStateError) for result in results) == 1
    assert await model.AccumulationLifecycleOperation.all().count() == 2
    assert (await model.AccumulationActivation.get()).revision == first[
        "expected_revision"
    ] + 1


@pytest.mark.asyncio
async def test_staged_retry_is_bound_to_predecessor_account_and_execution_uncertainty(
    env, monkeypatch
):
    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    payload = await _staged_payload(initial)
    with pytest.raises(AccumulationStateError, match="current staged"):
        await service.submit_staged({**payload, "previous_operation_id": "wrong-entry"})
    env[3]["key"] = "another-test-account"
    with pytest.raises(AccumulationStateError, match="account scope changed"):
        await service.submit_staged(payload)
    env[3]["key"] = CONFIG["key"]
    await model.PlacementIntent.create(
        operation_id="unresolved",
        exchange_name="binance",
        action="accumulation_buy",
        symbol="BTC/USDC",
        side="buy",
        order_type="limit",
        requested_amount=1,
        state="restored_quarantined",
        client_order_id="unknown-owned-order",
    )
    with pytest.raises(AccumulationStateError, match="reconciliation"):
        await service.submit_staged(payload)
    assert await model.AccumulationLifecycleOperation.all().count() == 1


@pytest.mark.asyncio
async def test_http_close_journals_once_and_only_runtime_submits_sale(env, monkeypatch):
    from controller import accumulation as controller
    from httpx import ASGITransport, AsyncClient
    from litestar import Litestar

    service, _ = await _entry_service(env, monkeypatch)
    adapter, client, *_ = env
    client.balance["free"]["BTC"] = "2"
    await service.csv(ENTRY_CSV)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    monkeypatch.setattr(
        controller.accumulation_runtime, "ACCUMULATION_RUNTIME_AVAILABLE", True
    )
    monkeypatch.setattr(controller, "get_active_accumulation_runtime", lambda: runtime)
    app = Litestar(route_handlers=controller.route_handlers, openapi_config=None)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as http:
        current = (await http.get("/accumulation/activation?symbol=BTC/USDC")).json()
        assert current["holding"]["fees"] == {"totals": {}, "pending_reports": 1}
        request = dict(
            symbol="BTC/USDC",
            action="close",
            expected_revision=current["revision"],
            operation_id="http-close",
        )
        first = await http.post("/accumulation/commands", json=request)
        assert first.status_code == 202
        assert (
            await http.post("/accumulation/commands", json=request)
        ).json() == first.json()
        assert not client.calls
        conflict = await http.post(
            "/accumulation/commands",
            json={**request, "operation_id": "stale-http-close"},
        )
        assert conflict.status_code == 409
        assert runtime._wake.is_set()
        await runtime.tick()
        assert len(client.calls) == 1 and client.calls[0][1:3] == ("market", "sell")
        final = (await http.get("/accumulation/activation?symbol=BTC/USDC")).json()
        assert final["state"] == "closing"  # Precision remainder remains managed.
        assert final["holding"]["net_quantity"] == "0.000000000000000001"
        assert (
            await http.post("/accumulation/commands", json=request)
        ).status_code == 202
        await runtime.tick()
        assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_http_staged_commands_use_snapshot_revision_and_explicit_validation(
    env, monkeypatch
):
    from controller import accumulation as controller
    from httpx import ASGITransport, AsyncClient
    from litestar import Litestar

    service, _ = await _entry_service(env, monkeypatch)
    initial = (await service.csv(ENTRY_CSV))[0]
    runtime = AccumulationRuntime(env[0])
    assert await runtime.startup()
    monkeypatch.setattr(
        controller.accumulation_runtime, "ACCUMULATION_RUNTIME_AVAILABLE", True
    )
    monkeypatch.setattr(controller, "get_active_accumulation_runtime", lambda: runtime)
    app = Litestar(route_handlers=controller.route_handlers, openapi_config=None)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as http:
        snapshot = (await http.get("/accumulation/activation?symbol=BTC/USDC")).json()
        corrected = await http.post(
            "/accumulation/entry/commands",
            json=dict(
                symbol=snapshot["symbol"],
                action="correct_import",
                operation_id="http-correct",
                previous_operation_id=snapshot["entry"]["operation_id"],
                expected_revision=snapshot["revision"],
                csv_content=ENTRY_CSV.replace("0.100000000000000001", "0.2"),
            ),
        )
        assert corrected.status_code == 202
        env[1].balance["free"]["BTC"] = "2"
        await runtime.tick()
        assert not await model.OpenTrades.all().exists()
        snapshot = (await http.get("/accumulation/activation?symbol=BTC/USDC")).json()
        assert snapshot["entry"]["declaration"]["net_quantity"] == "0.2"
        retry = await http.post(
            "/accumulation/entry/commands",
            json=dict(
                symbol=snapshot["symbol"],
                action="retry_entry",
                operation_id="http-retry",
                previous_operation_id=snapshot["entry"]["operation_id"],
                expected_revision=snapshot["revision"],
            ),
        )
        assert (
            retry.status_code == 200 and retry.json()["operation"]["state"] == "enabled"
        )
        stale = await http.post(
            "/accumulation/entry/commands",
            json=await _staged_payload(initial, "abandon_entry"),
        )
        assert stale.status_code == 409
        assert (await model.OpenTrades.get()).accumulation_net_quantity == "0.2"
        assert not env[1].calls


@pytest.mark.asyncio
async def test_runtime_strategy_switch_retains_purchase_guard_and_pause(env):
    buy_id = await prepared(env)
    await AccumulationBuyExecutor(env[0]).execute(buy_id)
    activation = await model.AccumulationActivation.get()
    env[1].balance["free"]["BTC"] = (
        await model.OpenTrades.get(id=activation.holding_id)
    ).accumulation_net_quantity
    activation.state, activation.explicitly_paused = "paused", True
    await activation.save()
    guard, consumed, old_pin = (
        activation.execution_guard_json,
        activation.consumption_revision,
        activation.strategy_version_id,
    )
    # The raw legacy-shape document is exactly what pre-floor databases
    # pin; the runtime must keep loading it after the editor view removal.
    document = build_accumulation_strategy_document(
        AccumulationParameters(spacing_atr="2")
    )
    version = await model.StrategyVersion.create(
        strategy_slug="custom_patient",
        version=1,
        ir_json=json.dumps(document),
        validation_json=json.dumps({"status": "valid"}),
        explanation="shared fixture",
    )
    target = {"id": version.id}
    runtime = AccumulationRuntime(env[0])
    assert await runtime.startup()
    result = await runtime.submit_command(
        dict(
            symbol=activation.symbol,
            action="switch_strategy",
            operation_id="operator-switch",
            expected_revision=activation.revision,
            target_version_id=target["id"],
        )
    )
    await activation.refresh_from_db()
    assert result.status == "pending" and activation.strategy_version_id == old_pin
    before = len(env[1].calls)
    await runtime.tick()
    await activation.refresh_from_db()
    assert activation.strategy_version_id == target["id"]
    assert activation.state == "paused" and activation.explicitly_paused
    assert (
        activation.execution_guard_json == guard
        and activation.consumption_revision == consumed
    )
    assert len(env[1].calls) == before


@pytest.mark.asyncio
async def test_runtime_rejects_dynamic_dca_version_before_journaling_switch(env):
    activation, _ = await setup_activation(env)
    ordinary = await model.StrategyVersion.create(
        strategy_slug="ordinary",
        version=1,
        ir_json='{"root":"decision","nodes":[]}',
        validation_json="{}",
        explanation="test",
    )
    runtime = AccumulationRuntime(env[0])
    assert await runtime.startup()
    await activation.refresh_from_db()
    revision = activation.revision
    with pytest.raises(AccumulationStateError, match="accumulation contract"):
        await runtime.submit_command(
            dict(
                symbol=activation.symbol,
                action="switch_strategy",
                operation_id="invalid-switch",
                expected_revision=revision,
                target_version_id=ordinary.id,
            )
        )
    await activation.refresh_from_db()
    assert activation.revision == revision and activation.state == "enabled"
    assert not await model.AccumulationLifecycleOperation.all().exists()


@pytest.mark.asyncio
async def test_incomplete_demo_draft_stays_available_without_exchange_actions(env):
    adapter, client, _, config, *_ = env
    config.update(dry_run=True, key="", secret="")
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup() and runtime.ready
    await runtime.tick()
    assert runtime.status["*"] == "WAIT_ACCOUNT" and not client.calls


@pytest.mark.asyncio
async def test_dynamic_dca_without_native_registry_never_validates_accumulation_credentials(
    env, monkeypatch
):
    adapter, client, _, config, *_ = env
    config.update(trade_mode="dynamic_dca", market="swap")
    monkeypatch.setattr(
        adapter,
        "config",
        lambda: (_ for _ in ()).throw(
            AssertionError("unused accumulation must stay dormant")
        ),
    )
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup() and runtime.ready
    await runtime.tick()
    assert runtime.status["*"] == "WAIT_ACCUMULATION_MODE"
    assert not client.calls


@pytest.mark.asyncio
async def test_dynamic_dca_mode_blocks_accumulation_candidates_and_pending_rounds(env):
    adapter, client, clock, config, *_ = env
    activation, _ = await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    clock[0] += HOUR
    await runtime.tick()
    assert await model.AccumulationOpportunity.exists()
    config["trade_mode"] = "dynamic_dca"
    clock[0] += 5000
    await runtime.tick()
    assert not client.calls and not runtime._rebased
    config["trade_mode"] = "accumulation"
    await runtime.tick()
    assert not client.calls  # Rebase, never backfill the old signal.


@pytest.mark.asyncio
async def test_review_global_pause_blocks_prepared_submission(env):
    adapter, client, _, config, *_ = env
    operation_id = await prepared(env)
    config["trading_paused"] = True
    result = await AccumulationBuyExecutor(adapter).execute(operation_id)
    assert not client.calls
    assert result.reason == "WAIT_GLOBAL_PAUSE"
    assert (
        await model.PlacementIntent.get(operation_id=operation_id)
    ).state == "rejected"


@pytest.mark.asyncio
async def test_review_global_pause_blocks_runtime_candidates(env):
    adapter, client, clock, config, *_ = env
    await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    config["trading_paused"] = True
    clock[0] += HOUR
    await runtime.tick()
    clock[0] += 5000
    await runtime.tick()
    assert not client.calls
    assert not await model.PlacementIntent.exists()


@pytest.mark.asyncio
async def test_review_empty_adopted_registration_can_pause_resume_and_stop(env):
    from service.accumulation.status import get_accumulation_status

    adapter, client, _, _, *_ = env
    activation, _ = await setup_activation(env)
    lifecycle = AccumulationLifecycleService(adapter.readiness)
    paused = await lifecycle.submit(
        {
            "symbol": activation.symbol,
            "action": "pause",
            "operation_id": "pause-empty",
            "expected_revision": activation.revision,
        },
        account_scope=activation.account_scope,
    )
    detail = await get_accumulation_status(activation.symbol, wait_reasons={})
    assert detail["inventory_restore_required"] is False
    stopped = await lifecycle.submit(
        {
            "symbol": activation.symbol,
            "action": "close",
            "operation_id": "stop-empty",
            "expected_revision": paused.revision,
        },
        account_scope=activation.account_scope,
    )
    assert stopped.state == "stopped" and stopped.status == "applied"
    assert not client.calls and not await model.PlacementIntent.exists()


@pytest.mark.asyncio
async def test_review_retired_unplaced_close_retry_executes_only_new_sale(env):
    from service.accumulation.repair import AccumulationOrderRepair

    adapter, client, _, _, *_ = env
    buy_id = await prepared(env)
    await AccumulationBuyExecutor(adapter).execute(buy_id)
    activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
    holding = await model.OpenTrades.get(id=activation.holding_id)
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    lifecycle = AccumulationLifecycleService(adapter.readiness)
    first = await lifecycle.submit(
        {
            "symbol": activation.symbol,
            "action": "close",
            "operation_id": "close-unsent",
            "expected_revision": activation.revision,
        },
        account_scope=activation.account_scope,
    )
    await model.AccumulationLifecycleOperation.filter(
        operation_id=first.operation_id
    ).update(status="quarantined")
    activation.explicitly_paused = True
    await activation.refresh_from_db()
    activation.explicitly_paused = True
    await activation.save()
    retired = await AccumulationOrderRepair(adapter).submit(
        {
            "symbol": activation.symbol,
            "action": "retire_command",
            "operation_id": "retire-unsent",
            "expected_revision": activation.revision,
            "previous_operation_id": first.operation_id,
        }
    )
    retry = await lifecycle.submit(
        {
            "symbol": activation.symbol,
            "action": "retry_close",
            "operation_id": "new-explicit-sale",
            "expected_revision": retired.revision,
            "previous_operation_id": first.operation_id,
        },
        account_scope=activation.account_scope,
    )
    result = await AccumulationCommandExecutor(adapter).execute(retry.operation_id)
    assert result.reason == "SETTLED"
    assert len(client.calls) == 2
    assert await model.PlacementIntent.filter(side="sell").count() == 1


@pytest.mark.asyncio
async def test_review_lost_binance_ack_recovers_commissions_from_only_its_order_executions(
    env, monkeypatch
):
    adapter, client, clock, config, *_ = env
    operation_id = await prepared(env)
    client.failure = TimeoutError()
    await AccumulationBuyExecutor(adapter).execute(operation_id)
    placement = await model.PlacementIntent.get(operation_id=operation_id)
    _, _, side, amount, price, params = client.calls[0]
    normalized = {
        "id": "exchange-1",
        "clientOrderId": params["clientOrderId"],
        "symbol": placement.symbol,
        "side": side,
        "status": "closed",
        "filled": amount,
        "cost": str(Decimal(amount) * Decimal(price)),
        "timestamp": clock[0],
        "fees": [],
        "fee": None,
    }
    client.has = {"fetchOrderTrades": True}
    client.fetch_order = AsyncMock(return_value=normalized)
    client.fetch_order_trades = AsyncMock(
        return_value=[
            {
                "id": "trade-1",
                "order": "exchange-1",
                "symbol": placement.symbol,
                "side": side,
                "amount": amount,
                "fee": {"currency": "USDC", "cost": "0.1"},
            }
        ]
    )
    monkeypatch.setattr(
        adapter.exchange,
        "_resolve_symbol_with_refresh",
        AsyncMock(return_value=placement.symbol),
    )
    recovery = AccumulationPlacementRecovery(adapter.exchange, adapter.account_scope)
    assert await recovery.reconcile(placement, config) == "completed"
    checkpoint = await model.AccumulationFillCheckpoint.get(placement=placement)
    assert checkpoint.fees_complete and json.loads(checkpoint.fees_json) == {
        "USDC": "0.1"
    }
    holding = await model.OpenTrades.get(symbol=placement.symbol)
    assert Decimal(holding.accumulation_remaining_cost) == Decimal(
        normalized["cost"]
    ) + Decimal("0.1")
    client.fetch_order_trades.assert_awaited_once_with(
        "exchange-1", placement.symbol, None, 1000
    )
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_accumulation_bybit_eu_reuses_fresh_venue_ceiling_before_quantity_and_submission(
    env,
):
    import time

    adapter, client, _, config, *_ = env
    config["exchange"] = "bybiteu"
    client.id = "bybiteu"
    client.markets["BTC/USDC"]["id"] = "BTCUSDC"
    client.market = lambda symbol: client.markets[symbol]
    client.public_get_v5_market_price_limit = AsyncMock(
        return_value={
            "retCode": 0,
            "result": {
                "symbol": "BTCUSDC",
                "buyLmt": "59.90",
                "ts": str(int(time.time() * 1000)),
            },
        }
    )
    operation_id = await prepared(env)
    client.ask = "59.80"

    async def reject_outside_band(symbol, kind, side, amount, price, params):
        client.calls.append((symbol, kind, side, amount, price, params))
        if Decimal(price) > Decimal("59.90"):
            raise ccxt.InvalidOrder("Bybit EU rejects a price above buyLmt")
        return {
            "id": "band-order",
            "clientOrderId": params["clientOrderId"],
            "symbol": symbol,
            "side": side,
            "status": "closed",
            "filled": amount,
            "cost": str(Decimal(amount) * Decimal(price)),
            "timestamp": adapter.clock_ms(),
            "fees": [{"currency": "USDC", "cost": "0"}],
        }

    client.create_order = reject_outside_band
    result = await AccumulationBuyExecutor(adapter).execute(operation_id)
    assert result.state == "completed"
    assert len(client.calls) == 1 and Decimal(client.calls[0][4]) <= Decimal("59.90")
    client.public_get_v5_market_price_limit.assert_awaited_once()


@pytest.mark.asyncio
async def test_enabled_build_bootstraps_fresh_dry_run_without_credentials(env):
    from service.accumulation.config import accumulation_available

    assert accumulation_available()
    runtime = build_accumulation_runtime(
        lambda: {"dry_run": True, "trade_mode": "dynamic_dca"}
    )
    assert runtime is not None
    assert await runtime.startup() and runtime.ready
    assert runtime.status["*"] == "WAIT_ACCUMULATION_MODE"
    await runtime.shutdown()
    assert not await model.PlacementIntent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduled", [True, False])
async def test_accumulation_obeys_shared_delisting_protection(
    env, monkeypatch, scheduled
):
    import time

    from service.orders.admission.delisting_protection import (
        DelistingEvent,
        DelistingProtectionService,
    )

    adapter, client, _, config, *_ = env
    operation_id = await prepared(env)
    config["delisting_protection_enabled"] = True
    protection = DelistingProtectionService()
    protection._fingerprint = protection._build_fingerprint(config)
    protection._markets = {"BTC/USDC": {"id": "BTCUSDC", "active": True}}
    protection._market_verified = True
    protection._market_checked_at = time.monotonic()
    protection._schedule_checked_at = time.monotonic()
    protection._schedule_verified = scheduled
    if scheduled:
        protection._events_by_market_id["BTCUSDC"] = DelistingEvent(
            "binance", "BTCUSDC", "BTC/USDC", 1900000000000, "binance_spot_schedule"
        )
    protection.ensure_fresh = AsyncMock()
    monkeypatch.setattr(DelistingProtectionService, "_instance", protection)

    result = await AccumulationBuyExecutor(adapter).execute(operation_id)

    assert not client.calls
    assert result.reason == (
        "blocked_scheduled_delisting"
        if scheduled
        else "blocked_delisting_check_unavailable"
    )
    assert (
        await model.PlacementIntent.get(operation_id=operation_id)
    ).state == "rejected"
    protection.ensure_fresh.assert_awaited_once_with(config)


@pytest.mark.asyncio
async def test_accumulation_rechecks_delisting_snapshot_at_durable_claim(
    env, monkeypatch
):
    import time

    from service.orders.admission.delisting_protection import DelistingProtectionService

    adapter, client, _, config, *_ = env
    operation_id = await prepared(env)
    config["delisting_protection_enabled"] = True
    protection = DelistingProtectionService()
    protection._fingerprint = protection._build_fingerprint(config)
    protection._markets = {"BTC/USDC": {"id": "BTCUSDC", "active": True}}
    protection._market_verified = protection._schedule_verified = True
    protection._market_checked_at = protection._schedule_checked_at = time.monotonic()
    protection.ensure_fresh = AsyncMock()
    monkeypatch.setattr(DelistingProtectionService, "_instance", protection)
    executor = AccumulationBuyExecutor(adapter)
    from service.accumulation import execution as accumulation_execution

    usable = accumulation_execution.usable_accumulation_quote

    async def lose_verification_during_budget_read(*args, **kwargs):
        result = await usable(*args, **kwargs)
        protection._schedule_verified = False
        return result

    monkeypatch.setattr(
        accumulation_execution,
        "usable_accumulation_quote",
        lose_verification_during_budget_read,
    )
    result = await executor.execute(operation_id)
    assert not client.calls
    assert result.reason == "blocked_delisting_check_unavailable"
    assert (
        await model.PlacementIntent.get(operation_id=operation_id)
    ).state == "rejected"


@pytest.mark.asyncio
async def test_lowercase_configured_quote_can_execute_and_account_managed_inventory(
    env,
):
    adapter, client, _, config, *_ = env
    config["currency"] = "usdc"
    # Runtime admission receives the adapter's canonical configuration snapshot.
    normalized_env = (*env[:3], adapter.config(), *env[4:])
    operation_id = await prepared(normalized_env)
    result = await AccumulationBuyExecutor(adapter).execute(operation_id)
    assert result.state == "completed" and len(client.calls) == 1
    usage = await CapitalBudgetService()._load_usage(config)
    assert usage.unavailable_reason is None


@pytest.mark.asyncio
async def test_demo_accumulation_runtime_buys_through_exchange_and_accounts(env):
    adapter, client, clock, config, *_ = env
    config["dry_run"] = True
    activation, _ = await setup_activation(env)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    clock[0] += HOUR
    await runtime.tick()
    clock[0] += 5000
    await runtime.tick()
    assert len(client.calls) == 1
    assert (await model.PlacementIntent.get()).state == "completed"
    assert await model.OpenTrades.filter(lifecycle_mode="accumulation").exists()
    assert activation.account_scope != accumulation_account_scope(
        {**config, "dry_run": False}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["rebind_account", "declare_ownership"])
async def test_demo_inventory_cannot_be_rebound_into_live_ownership(env, action):
    from service.accumulation.account_rebind import AccumulationAccountRebind
    from service.accumulation.ownership_declaration import (
        AccumulationOwnershipDeclaration,
    )
    from service.accumulation.state import AccumulationConflictError

    adapter, client, _, config, *_ = env
    config["dry_run"] = True
    activation, _ = await setup_activation(env)
    config["dry_run"] = False
    request = {
        "symbol": activation.symbol,
        "action": action,
        "operation_id": "cross-environment-declaration",
        "expected_revision": activation.revision,
    }
    if action == "declare_ownership":
        request.update(confirmation=activation.symbol, note="Review ownership")
        service = AccumulationOwnershipDeclaration(adapter)
    else:
        service = AccumulationAccountRebind(adapter)
    with pytest.raises(AccumulationConflictError, match="Demo and live"):
        await service.submit(request)
    assert not client.calls and not await model.AccumulationLifecycleOperation.exists()


@pytest.mark.asyncio
async def test_demo_signal_loader_runs_asap_registration_and_strategy_buy(
    env, monkeypatch
):
    from service.signals.admission import get_active_open_symbols
    from service.signals.runner import Signal

    adapter, client, clock, config, *_ = env
    await _entry_service(env, monkeypatch, signal="asap")
    config.update(dry_run=True, bo=25)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    queue = asyncio.Queue()
    signal = Signal(queue)
    signal.accumulation_entry = runtime.entry
    try:
        await signal._reload_plugin(dict(config))
        assert signal.signal_name == "asap" and signal._task is not None
        assert await asyncio.wait_for(queue.get(), 2) == ["BTC/USDC"]
        activation = await model.AccumulationActivation.get(symbol="BTC/USDC")
        assert activation.state == "enabled" and not client.calls
        assert await get_active_open_symbols() == ["BTC/USDC"]
        await runtime.tick()  # ASAP opens immediately; no strategy candle is required.
        assert len(client.calls) == 1
        assert (await model.PlacementIntent.get()).state == "completed"
    finally:
        await signal.shutdown()
        await runtime.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("begin_number", [1, 2, 3, 4])
async def test_asap_reload_cancellation_during_sqlite_begin_keeps_database_available(
    env, monkeypatch, begin_number
):
    from service.signals.runner import Signal
    from tortoise.backends.sqlite.client import SqliteTransactionWrapper
    from tortoise.connection import connections

    adapter, _, _, config, *_ = env
    await _entry_service(env, monkeypatch, signal="asap")
    config["dry_run"] = True
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    signal = Signal(asyncio.Queue())
    signal.accumulation_entry = runtime.entry
    entered = asyncio.Event()
    release = asyncio.Event()
    original = SqliteTransactionWrapper.begin
    connection = connections.get("default")

    begins = 0

    async def interrupted_begin(self):
        nonlocal begins
        begins += 1
        if begins == begin_number:
            entered.set()
            await release.wait()
        await original(self)

    monkeypatch.setattr(SqliteTransactionWrapper, "begin", interrupted_begin)
    try:
        await signal._reload_plugin(dict(config))
        await asyncio.wait_for(entered.wait(), 1)
        assert signal._task is not None
        signal._task.cancel()
        await asyncio.sleep(0)  # Deliver cancellation while transaction entry is gated.
        release.set()
        await asyncio.wait_for(signal.shutdown(), 2)
        assert (
            await asyncio.wait_for(model.AccumulationActivation.all().count(), 0.3) == 1
        )
    finally:
        release.set()
        # A failing reproduction must not leave the isolated test connection stuck.
        if connection._lock.locked():
            connection._lock.release()
        await signal.shutdown()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_asap_initial_buy_does_not_wait_for_strategy_history_and_survives_restart(
    env, monkeypatch
):
    """ASAP buys at a rising ask without a candle; strategy warmup follows the fill."""
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, clock, config, *_ = env
    config["bo"] = 25
    client.ask = "110"  # Above every historical close; no dip signal exists.
    history = AsyncMock(side_effect=AccumulationStateError("history unavailable"))
    monkeypatch.setattr(adapter, "candles", history)
    assert (await service.asap())[0].reason == "ENABLED"
    assert not (await model.AccumulationActivation.get()).observations_initialized
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    assert len(client.calls) == 1
    history.assert_not_awaited()
    holding = await model.OpenTrades.get(symbol="BTC/USDC")
    assert holding.lifecycle_mode == "accumulation" and holding.amount > 0
    opportunity = await model.AccumulationOpportunity.get(is_initial_entry=True)
    assert opportunity.consumed_at is not None
    activation = await model.AccumulationActivation.get()
    assert activation.consumption_revision == 0
    assert activation.execution_guard_json is None  # No invented ATR for ASAP.
    await runtime.tick()
    assert history.await_count == 1  # Only subsequent buys require strategy history.
    assert len(client.calls) == 1
    restarted = AccumulationRuntime(adapter)
    assert await restarted.startup()
    await restarted.tick()
    assert len(client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", ["budget", "paused", "unknown_response"])
async def test_asap_base_order_keeps_capital_pause_and_single_submission_guards(
    env, monkeypatch, blocker
):
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, clock, config, *_ = env
    config["bo"] = 25
    assert (await service.asap())[0].reason == "ENABLED"
    if blocker == "budget":
        client.balance["free"]["USDC"] = "1"
    elif blocker == "paused":
        config["trading_paused"] = True
    else:
        client.failure = TimeoutError("response lost")
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    await runtime.tick()
    assert len(client.calls) == (1 if blocker == "unknown_response" else 0)
    assert not await model.OpenTrades.exists()
    if blocker == "unknown_response":
        assert (await model.PlacementIntent.get()).state == "indeterminate"
        assert await model.AccumulationOpportunity.filter(
            unresolved_slot=(await model.AccumulationActivation.get()).id
        ).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_candidate", [False, True])
@pytest.mark.parametrize("fill_price", ["60", "59.5"])
async def test_initial_fill_then_strategy_rebase_and_dip_uses_normal_guard(
    env, monkeypatch, legacy_candidate, fill_price
):
    """ASAP fills anchor spacing, including old candidates and a runtime restart."""
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, clock, config, *_ = env
    config["bo"] = 25

    async def actual_fill():
        symbol, _, side, amount, _, params = client.calls[-1]
        client.response = {
            "id": "initial-actual-fill",
            "clientOrderId": params["clientOrderId"],
            "symbol": symbol,
            "side": side,
            "status": "closed",
            "filled": amount,
            "cost": str(Decimal(amount) * Decimal(fill_price)),
            "timestamp": clock[0],
            "fees": [{"currency": "USDC", "cost": "0"}],
        }

    client.on_submit = actual_fill
    await service.asap()
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    assert len(client.calls) == 1
    client.on_submit = None
    client.response = None
    holding = await model.OpenTrades.get()
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    await runtime.tick()  # Warmup follows the immediate base order.
    activation = await model.AccumulationActivation.get()
    assert activation.observations_initialized
    clock[0] += HOUR
    if legacy_candidate:
        rows = await adapter.candles(activation.symbol, AccumulationParameters())
        market = calculate_accumulation_market(
            rows, AccumulationParameters(), close_ms=601 * HOUR
        )
        await model.AccumulationOpportunity.create(
            activation=activation,
            generation=activation.generation,
            strategy_version_id=activation.strategy_version_id,
            observation_epoch=activation.observation_epoch,
            signal_close_ms=market.close_ms,
            expires_at_ms=market.close_ms + HOUR,
            signal_price=market.close,
            signal_atr=market.atr,
            signal_peak=market.peak,
        )
    await runtime.tick()
    clock[0] += 5000
    await runtime.tick()
    assert len(client.calls) == 1  # A decline from 98 to 60 is still at the BO price.
    activation = await model.AccumulationActivation.get()
    assert runtime.status["BTC/USDC"] == "WAIT_REARM"
    assert runtime.wait_conditions["BTC/USDC"]["levels"]
    assert activation.consumption_revision == 1
    guard_json = activation.execution_guard_json
    guard = json.loads(guard_json)
    initial = await model.AccumulationOpportunity.get(is_initial_entry=True)
    assert guard["opportunity_id"] == str(initial.id)
    assert Decimal(guard["signal_price"]) == Decimal(fill_price)
    assert Decimal(guard["signal_atr"]) > 0
    assert guard["signal_close_ms"] == NOW
    assert initial.consumption_revision == 1
    assert initial.signal_atr == "0"  # The original ASAP evidence stays immutable.

    restarted = AccumulationRuntime(adapter)
    assert await restarted.startup()
    await restarted.tick()
    clock[0] += 5000
    await restarted.tick()
    assert len(client.calls) == 1
    assert (await model.AccumulationActivation.get()).execution_guard_json == guard_json

    # A genuinely deeper completed decline can buy after the restart.
    original = adapter.candles
    deeper = (
        Decimal(guard["signal_price"]) - Decimal(guard["signal_atr"]) - 1
    ).quantize(Decimal("0.01"), rounding=ROUND_DOWN)

    async def declining_history(*args, **kwargs):
        rows = list(await original(*args, **kwargs))
        rows[-1] = replace(rows[-1], low=str(deeper - 1), close=str(deeper))
        return rows

    monkeypatch.setattr(adapter, "candles", declining_history)
    client.ask = str(deeper)
    clock[0] += HOUR
    await restarted.tick()
    clock[0] += 5000
    await restarted.tick()
    assert len(client.calls) == 2, restarted.status
    activation = await model.AccumulationActivation.get()
    assert activation.consumption_revision == 2
    assert json.loads(activation.execution_guard_json)["opportunity_id"] != str(
        initial.id
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing_checkpoint", "wrong_deal", "timestamp"])
async def test_initial_spacing_requires_owned_settled_fill_evidence(
    env, monkeypatch, invalid
):
    """Missing BO evidence cannot silently restore unspaced first-dip buying."""
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, clock, *_ = env
    await service.asap()
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    holding = await model.OpenTrades.get()
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    checkpoint = await model.AccumulationFillCheckpoint.get()
    if invalid == "missing_checkpoint":
        await checkpoint.delete()
    elif invalid == "wrong_deal":
        checkpoint.deal_id = "another-cycle"
        await checkpoint.save()
    else:
        checkpoint.evidence_json = '{"timestamp_ms": null}'
        await checkpoint.save()
    await runtime.tick()
    clock[0] += HOUR
    await runtime.tick()
    clock[0] += 5000
    await runtime.tick()
    assert len(client.calls) == 1
    assert runtime.status["BTC/USDC"] == "WAIT_DATA"
    activation = await model.AccumulationActivation.get()
    assert activation.consumption_revision == 0
    assert activation.execution_guard_json is None


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_requested", [False, True])
async def test_runtime_resumes_pending_asap_entry_with_same_request_and_buys_bo(
    env, monkeypatch, retry_requested
):
    """A pre-upgrade validation failure must not permanently park an ASAP signal."""
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, _, config, *_ = env
    original = adapter.readiness
    monkeypatch.setattr(
        adapter,
        "readiness",
        AsyncMock(side_effect=AccumulationStateError("old warmup failed")),
    )
    entry = (await service.asap())[0]
    if retry_requested:
        await service.submit_staged(await _staged_payload(entry))
    latest = await model.AccumulationLifecycleOperation.all().order_by("-id").first()
    operation_id = latest.operation_id
    before = await model.AccumulationLifecycleOperation.all().count()
    monkeypatch.setattr(adapter, "readiness", original)
    config["bo"] = 100
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    assert len(client.calls) == 1
    assert (await model.PlacementIntent.get()).requested_quote == 100
    assert (
        await model.AccumulationLifecycleOperation.get(operation_id=operation_id)
    ).status == "applied"
    assert await model.AccumulationLifecycleOperation.all().count() == before
    await runtime.tick()
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_runtime_does_not_automatically_adopt_pending_csv_inventory(
    env, monkeypatch
):
    service, _ = await _entry_service(env, monkeypatch)
    adapter, client, *_ = env
    entry = (await service.csv(ENTRY_CSV))[0]
    client.balance["free"]["BTC"] = "2"
    adapter.readiness = AsyncMock(wraps=adapter.readiness)
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    adapter.readiness.assert_not_awaited()
    assert (
        await model.AccumulationLifecycleOperation.get(operation_id=entry.operation_id)
    ).status == "pending"
    assert not client.calls and not await model.OpenTrades.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocker", ["pause", "abandon", "quarantine", "account"])
async def test_pending_asap_recovery_preserves_operator_and_account_blocks(
    env, monkeypatch, blocker
):
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, _, config, *_ = env
    original = adapter.readiness
    monkeypatch.setattr(
        adapter, "readiness", AsyncMock(side_effect=AccumulationStateError("not ready"))
    )
    entry = (await service.asap())[0]
    monkeypatch.setattr(adapter, "readiness", original)
    if blocker == "pause":
        config["trading_paused"] = True
    elif blocker == "abandon":
        await service.submit_staged(await _staged_payload(entry, "abandon_entry"))
    elif blocker == "quarantine":
        await model.AccumulationLifecycleOperation.filter(
            operation_id=entry.operation_id
        ).update(status="quarantined")
    else:
        config["key"] = "different-account"
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    assert not client.calls and not await model.OpenTrades.exists()


@pytest.mark.asyncio
async def test_shutdown_during_pending_asap_validation_does_not_place_bo(
    env, monkeypatch
):
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, *_ = env
    original = adapter.readiness
    monkeypatch.setattr(
        adapter, "readiness", AsyncMock(side_effect=AccumulationStateError("not ready"))
    )
    await service.asap()
    runtime = AccumulationRuntime(adapter)

    async def stop_after_validation(request):
        ready = await original(request)
        runtime.request_stop()
        return ready

    monkeypatch.setattr(adapter, "readiness", stop_after_validation)
    assert await runtime.startup()
    await runtime.tick()
    assert not client.calls and not await model.PlacementIntent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["buy", "wallet", "sale"])
@pytest.mark.parametrize(
    "evidence",
    [
        "account_update",
        "unknown_timestamp",
        "other_venue",
        "future_update",
        "slow_request",
    ],
)
async def test_balance_freshness_distinguishes_account_updates_from_observation(
    env, path, evidence
):
    """Binance updateTime can be old even on a freshly authenticated response."""
    adapter, client, clock, config, *_ = env
    client.balance["free"]["BTC"] = "1"
    stamp = clock[0] - 27 * HOUR
    client.balance["timestamp"] = stamp
    client.balance["info"] = {"updateTime": stamp}
    if evidence == "other_venue":
        client.id = "bybit"
    elif evidence == "unknown_timestamp":
        client.balance["info"] = {}
    elif evidence == "future_update":
        client.balance["timestamp"] = clock[0] + 1
        client.balance["info"]["updateTime"] = clock[0] + 1
    elif evidence == "slow_request":
        original = client.fetch_balance

        async def delayed():
            result = await original()
            clock[0] += 10001
            return result

        client.fetch_balance = delayed

    async def read():
        if path == "buy":
            return (
                await adapter.read_inputs("BTC/USDC", config)
            ).funding.observed_at_ms
        if path == "wallet":
            return (await adapter.account_inventory("BTC/USDC", config)).observed_at_ms
        return (await adapter.sale_inputs("BTC/USDC", "0.1", config)).observed_at_ms

    if evidence == "account_update":
        assert await read() == clock[0]
        assert client.balance["timestamp"] == stamp
    else:
        with pytest.raises(AccumulationStateError, match="stale|future"):
            await read()
    assert not client.calls


@pytest.mark.asyncio
async def test_asap_can_open_bo_from_fresh_binance_balance_with_old_account_update(
    env, monkeypatch
):
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, clock, *_ = env
    stamp = clock[0] - 27 * HOUR
    client.balance.update(timestamp=stamp, info={"updateTime": stamp})
    assert (await service.asap())[0].reason == "ENABLED"
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    assert len(client.calls) == 1
    assert (await model.PlacementIntent.get()).state == "completed"


async def archive_dust(env, activation, operation_id="archive-dust"):
    from service.accumulation.dust import archive_accumulation_dust

    return await archive_accumulation_dust(
        {
            "symbol": activation.symbol,
            "action": "archive_dust",
            "operation_id": operation_id,
            "expected_revision": activation.revision,
            "previous_operation_id": "operator-sale",
        },
        env[0],
    )


@pytest.mark.asyncio
async def test_archive_dust_preserves_exact_inventory_history_and_idempotency(env):
    from service.accumulation.dust import archive_accumulation_dust
    from service.accumulation.status import get_accumulation_status

    activation, holding = await close_with_remainder(env, "0.00048")
    before = holding.accumulation_remaining_cost
    orders = await model.TradeExecutions.all().count()
    checkpoints = await model.AccumulationFillCheckpoint.all().count()
    revision = activation.revision
    result = await archive_dust(env, activation)
    assert result.status == "applied" and result.state == "stopped"
    await activation.refresh_from_db()
    assert activation.holding_id is None and activation.explicitly_paused
    assert activation.revision == revision + 1
    assert not await model.OpenTrades.exists()
    archived = await model.UnsellableTrades.get(deal_id=holding.deal_id)
    evidence = json.loads(archived.accumulation_inventory_json)
    assert evidence["inventory"]["quantity"] == "0.00048"
    assert evidence["inventory"]["remaining_cost"] == before
    assert (
        evidence["inventory"]["disposal_proceeds"]
        == holding.accumulation_disposal_proceeds
    )
    assert evidence["account_scope"] == activation.account_scope
    assert await model.TradeExecutions.all().count() == orders
    assert await model.AccumulationFillCheckpoint.all().count() == checkpoints
    assert not await model.ClosedTrades.exists()
    assert len(env[1].calls) == 2  # Original buy and sale only.
    snapshot = await get_accumulation_status(activation.symbol, wait_reasons={})
    assert not snapshot["inventory_restore_required"]
    original = {
        "symbol": activation.symbol,
        "action": "archive_dust",
        "operation_id": "archive-dust",
        "expected_revision": revision,
        "previous_operation_id": "operator-sale",
    }
    assert await archive_accumulation_dust(original, env[0]) == result
    assert await model.UnsellableTrades.all().count() == 1
    # Reactivation is an explicit independent command; archived coins remain unmanaged.
    await AccumulationLifecycleService().submit(
        {
            "symbol": activation.symbol,
            "action": "reactivate",
            "operation_id": "start-after-dust",
            "expected_revision": activation.revision,
        },
        account_scope=activation.account_scope,
    )
    assert await model.UnsellableTrades.all().count() == 1


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_archive_recognizes_the_custody_fee_in_quote_units(env):
    """The archive deducts the base fee converted at the venue bid mark."""
    _adapter, client, clock, *_ = env
    activation, _holding = await close_with_remainder(env, "0.00048")
    # The archive marks the custody fee at the venue bid, never at the
    # holding's last mark price (which accumulation mode never writes).
    client.ask = "100"
    client.book_timestamp = clock[0]
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json=json.dumps(
            [
                {
                    "amount": "1.5",
                    "counted": True,
                    "counted_ms": 0,
                    "direction": "out",
                    "fee": "0.0003",
                    "final_since_ms": 0,
                    "first_seen_ms": 0,
                    "internal": False,
                    "movement_id": "m1",
                    "observed_ms": 0,
                    "status": "final",
                    "txid": "chain-tx-1",
                }
            ],
            sort_keys=True,
        ),
    )
    before = await model.AccumulationReturnTotals.get(activation=activation)
    before_quote = Decimal(before.realized_quote)
    result = await archive_dust(env, activation)
    assert result.status == "applied"
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    # 0.0003 BTC * 100 archive price = 0.03 USDC; deducting the base value
    # unconverted (the pre-fix behavior) would pin 0.0003 instead.
    assert Decimal(totals.realized_quote) == before_quote - Decimal("0.03")
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0"
    assert json.loads(custody.ledger_json)[0].get("fee_recognized_ms") is not None
    # The charge is durable, and the daily aggregate moves with the total.
    fees = json.loads(custody.recognized_fees_json)
    assert len(fees) == 1
    assert Decimal(fees[0]["quote"]) == Decimal("0.03")
    day = await model.AccumulationReturnDay.get(
        activation=activation, date=fees[0]["date"]
    )
    assert Decimal(day.profit) == Decimal("-0.03")


@pytest.mark.asyncio
async def test_archive_creates_the_totals_row_before_recognizing_the_fee(env):
    """Without a totals row the charge must still land, not be recognized and
    lost: the row is created before the ledger marks the fee."""
    _adapter, client, clock, *_ = env
    activation, _holding = await close_with_remainder(env, "0.00048")
    client.ask = "100"
    client.book_timestamp = clock[0]
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json=json.dumps(
            [
                {
                    "amount": "1.5",
                    "counted": True,
                    "counted_ms": 0,
                    "direction": "out",
                    "fee": "0.0003",
                    "final_since_ms": 0,
                    "first_seen_ms": 0,
                    "internal": False,
                    "movement_id": "m1",
                    "observed_ms": 0,
                    "status": "final",
                    "txid": "chain-tx-1",
                }
            ],
            sort_keys=True,
        ),
    )
    await model.AccumulationReturnTotals.all().delete()
    assert not await model.AccumulationReturnTotals.exists()
    result = await archive_dust(env, activation)
    assert result.status == "applied"
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    assert Decimal(totals.realized_quote) == Decimal("-0.03")
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0"
    fees = json.loads(custody.recognized_fees_json)
    assert len(fees) == 1
    assert Decimal(fees[0]["quote"]) == Decimal("0.03")
    day = await model.AccumulationReturnDay.get(
        activation=activation, date=fees[0]["date"]
    )
    assert Decimal(day.profit) == Decimal("-0.03")


@pytest.mark.asyncio
async def test_archive_keeps_the_custody_fee_unrecognized_without_a_price(
    env,
    monkeypatch,
):
    """No fresh venue mark: the fee is kept, never deducted unit-mixed."""
    _adapter, client, clock, *_ = env
    activation, _holding = await close_with_remainder(env, "0.00048")
    # The mark feed is older than the evidence window: no usable mark. The
    # sale evidence (the order book) stays fresh; only the ticker feed that
    # mark_quotes reads is stale.
    client.has = {"fetchTickers": True}

    async def stale_tickers(symbols):
        return {
            symbol: {"bid": "60", "timestamp": clock[0] - 10001} for symbol in symbols
        }

    client.fetch_tickers = stale_tickers
    warnings: list[str] = []
    monkeypatch.setattr(
        "service.accumulation.dust.logging.warning",
        lambda message, *args: warnings.append(message),
    )
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json=json.dumps(
            [
                {
                    "amount": "1.5",
                    "counted": True,
                    "counted_ms": 0,
                    "direction": "out",
                    "fee": "0.0003",
                    "final_since_ms": 0,
                    "first_seen_ms": 0,
                    "internal": False,
                    "movement_id": "m1",
                    "observed_ms": 0,
                    "status": "final",
                    "txid": "chain-tx-1",
                }
            ],
            sort_keys=True,
        ),
    )
    before = await model.AccumulationReturnTotals.get(activation=activation)
    before_quote = Decimal(before.realized_quote)
    result = await archive_dust(env, activation)
    assert result.status == "applied"
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    assert Decimal(totals.realized_quote) == before_quote  # fee not deducted
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0.0003"  # kept for a usable close
    assert json.loads(custody.ledger_json)[0].get("fee_recognized_ms") is None
    assert any(
        "Custody fee left unrecognized at archive" in warning for warning in warnings
    )


@pytest.mark.asyncio
async def test_archive_survives_a_mark_fetch_failure(env, monkeypatch):
    """The ticker endpoint is down while the sale evidence is fresh: the
    archive must proceed instead of stalling, with the fee kept for a
    usable close."""
    adapter, client, clock, *_ = env
    activation, _holding = await close_with_remainder(env, "0.00048")
    client.ask = "100"
    client.book_timestamp = clock[0]

    async def broken_mark_quotes(symbols, config):
        raise RuntimeError("ticker endpoint unavailable")

    monkeypatch.setattr(adapter, "mark_quotes", broken_mark_quotes)
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json=json.dumps(
            [
                {
                    "amount": "1.5",
                    "counted": True,
                    "counted_ms": 0,
                    "direction": "out",
                    "fee": "0.0003",
                    "final_since_ms": 0,
                    "first_seen_ms": 0,
                    "internal": False,
                    "movement_id": "m1",
                    "observed_ms": 0,
                    "status": "final",
                    "txid": "chain-tx-1",
                }
            ],
            sort_keys=True,
        ),
    )
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    before_quote = Decimal(totals.realized_quote)
    result = await archive_dust(env, activation)
    assert result.status == "applied"
    await totals.refresh_from_db()
    assert Decimal(totals.realized_quote) == before_quote  # fee not deducted
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0.0003"  # kept for a usable close
    assert json.loads(custody.ledger_json)[0].get("fee_recognized_ms") is None
    assert json.loads(custody.recognized_fees_json) == []


@pytest.mark.asyncio
async def test_archive_skips_the_mark_fetch_without_a_pending_fee(env, monkeypatch):
    """No custody fee pending: no mark to convert, so the extra market-data
    call is skipped entirely."""
    adapter, client, clock, *_ = env
    activation, _holding = await close_with_remainder(env, "0.00048")
    client.ask = "100"
    client.book_timestamp = clock[0]

    async def unexpected_mark_quotes(symbols, config):
        raise AssertionError("mark_quotes must not run without a pending fee")

    monkeypatch.setattr(adapter, "mark_quotes", unexpected_mark_quotes)
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0",
        dust_tolerance="0.0003",
    )
    result = await archive_dust(env, activation)
    assert result.status == "applied"


@pytest.mark.asyncio
async def test_owned_base_allows_the_latched_deficit_for_buys(env):
    """Design D5: a latched position keeps admitting buys. The off-exchange
    base and the pending transfer fee are not an encumbrance - the custody
    row's allowance covers them - while a deficit the ledger does not
    explain still blocks."""
    adapter, client, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="10",
    )
    activation.holding_id = holding.id
    await activation.save()
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="4",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    # 10 owned - 4 off-exchange - 0.0003 fee deducted from the return:
    # the custody-justified deficit passes the guard.
    await adapter._owned_base("BTC/USDC", "5.9997", client=client)
    # A real encumbrance the ledger does not explain still blocks the buy.
    with pytest.raises(AccumulationStateError, match="missing or encumbered"):
        await adapter._owned_base("BTC/USDC", "5.9", client=client)


@pytest.mark.asyncio
async def test_buy_preflight_admits_a_venue_omitted_zero_base(env):
    """The buy-side sibling of the sale guard's verified zero (7050b63): a
    venue that omits a zero-balance asset from every balance section
    proves the free base is zero, so a fully swept position - all base on
    the wallet, the custody allowance covering the off-exchange quantity -
    keeps admitting buys, the design the ownership guard's docstring
    states. Pre-fix the raw None raised before the allowance applied."""
    adapter, client, clock, config, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="10",
    )
    activation.holding_id = holding.id
    await activation.save()
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="10",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    # The venue reports no position in the base at all (exchanges omit
    # zero-balance assets): free, used and total all lack the asset.
    del client.balance["free"]["BTC"]
    client.book_timestamp = clock[0]
    inputs = await adapter.read_inputs("BTC/USDC", config)
    assert inputs.ask_price == "60"


@pytest.mark.asyncio
async def test_buy_preflight_still_blocks_an_encumbered_omitted_free_base(env):
    """A base that is present in another balance section without a free
    value is an encumbrance the deficit logic must see: the verified-zero
    normalization does not apply, and the buy preflight fails closed
    exactly as before."""
    adapter, client, clock, config, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="10",
    )
    activation.holding_id = holding.id
    await activation.save()
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="10",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    client.balance = {
        "free": {"USDC": "1000"},
        "used": {"USDC": "0", "BTC": "10"},
    }
    client.book_timestamp = clock[0]
    with pytest.raises(AccumulationStateError):
        await adapter.read_inputs("BTC/USDC", config)


@pytest.mark.asyncio
async def test_owned_base_ignores_a_stale_scope_custody_row(env):
    """A ledger observed under another credential scope is stale evidence
    for the current account: it must not widen the allowed deficit (the
    rebind reset is the repair), and the guard fails closed meanwhile."""
    adapter, client, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="10",
    )
    activation.holding_id = holding.id
    await activation.save()
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="rotated-credential",
        off_exchange_base="4",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    # The same 5.9997 free that the in-scope row would explain is now an
    # unexplained deficit: no allowance, guard blocks.
    with pytest.raises(AccumulationStateError, match="missing or encumbered"):
        await adapter._owned_base("BTC/USDC", "5.9997", client=client)


@pytest.mark.asyncio
async def test_sale_inputs_clamps_the_sale_to_the_free_base(env):
    """A sale can never spend base the venue does not hold free: the close
    is sized to min(net, free) truncated to precision, and with nothing
    free the size path waits instead of selling."""
    from service.accumulation.exchange import AccumulationSaleSizeError

    adapter, client, clock, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="10",
    )
    activation.holding_id = holding.id
    await activation.save()
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    client.balance["free"]["BTC"] = "9.9997"
    client.ask = "100"
    client.book_timestamp = clock[0]
    inputs = await adapter.sale_inputs("BTC/USDC", "10", adapter.config())
    # 9.9997 truncated to the 0.001 step: sized down to the free base,
    # never up to the recorded net.
    assert inputs.amount == "9.999"
    # Everything off-exchange: the guard admits the position, but the sale
    # has nothing free to spend and waits for the base to come back.
    await model.AccumulationCustody.filter(activation=activation).delete()
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="9.9997",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    client.balance["free"]["BTC"] = "0"
    with pytest.raises(AccumulationSaleSizeError) as caught:
        await adapter.sale_inputs("BTC/USDC", "10", adapter.config())
    assert caught.value.reason == "WAIT_PRECISION"


@pytest.mark.asyncio
async def test_sale_inputs_reserves_the_co_located_positions_base(env):
    """A sale can never sell the base a co-located position still owns.

    10 BTC accumulation + 5 BTC classic DCA on another quote pair, a
    0.0003 BTC custody fee deducted from the shared wallet, the coins
    fully returned: the close is sized against the free base minus the
    DCA position's 5, so the DCA position's base stays intact and the
    fee residual stays on this position's side of the ledger instead of
    stranding the DCA sell leg.
    """
    adapter, client, clock, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="10",
    )
    activation.holding_id = holding.id
    await activation.save()
    await model.OpenTrades.create(
        symbol="BTC/USDT",
        lifecycle_mode="classic_dca",
        deal_id="dca-deal-1",
        amount=5.0,
    )
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    client.balance["free"]["BTC"] = "14.9997"
    client.ask = "100"
    client.book_timestamp = clock[0]
    inputs = await adapter.sale_inputs("BTC/USDC", "10", adapter.config())
    # 14.9997 free minus the 5 the DCA position still owns is 9.9997
    # sellable: sized down to the free base after the reservation, never
    # up to the recorded net.
    assert inputs.amount == "9.999"


@pytest.mark.asyncio
async def test_sibling_latch_does_not_reserve_its_off_exchange_base(env):
    """A sibling's custody-justified deficit is not on the venue.

    The sibling is fully latched (its whole base moved to hardware), so it
    reserves none of the shared wallet: the current position's fully
    on-venue close sizes to the free base instead of zero, where the
    recorded-quantity reservation would leave the position with no exit
    while the sibling stands latched.
    """
    adapter, client, clock, config, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="1",
    )
    activation.holding_id = holding.id
    await activation.save()
    sibling = await model.AccumulationActivation.create(
        symbol="BTC/USDT",
        account_scope=accumulation_account_scope(config),
        state="enabled",
    )
    sibling_holding = await model.OpenTrades.create(
        symbol="BTC/USDT",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="1",
    )
    sibling.holding_id = sibling_holding.id
    await sibling.save()
    await model.AccumulationCustody.create(
        activation=sibling,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="1",
        custody_fee_base="0",
        dust_tolerance="0",
        ledger_json="[]",
    )
    client.balance["free"]["BTC"] = "1"
    client.ask = "100"
    client.book_timestamp = clock[0]
    inputs = await adapter.sale_inputs("BTC/USDC", "1", adapter.config())
    # The sibling's latched base is not on the venue: nothing of the free
    # base is reserved, the full on-venue position is sellable.
    assert inputs.amount == "1"


@pytest.mark.asyncio
async def test_requested_above_the_current_holding_cannot_subtract_into_a_sibling(
    env,
):
    """The request subtracts from the current holding only.

    A request larger than the current holding's claim must not reserve
    less of the sibling's base than the sibling owns: the old total-level
    clamp let the excess subtract into the sibling's claim, so the sale
    could spend base a co-located position still needs.
    """
    adapter, client, clock, config, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="1",
    )
    activation.holding_id = holding.id
    await activation.save()
    sibling = await model.AccumulationActivation.create(
        symbol="BTC/USDT",
        account_scope=accumulation_account_scope(config),
        state="enabled",
    )
    sibling_holding = await model.OpenTrades.create(
        symbol="BTC/USDT",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="1",
    )
    sibling.holding_id = sibling_holding.id
    await sibling.save()
    client.balance["free"]["BTC"] = "2"
    client.ask = "100"
    client.book_timestamp = clock[0]
    inputs = await adapter.sale_inputs("BTC/USDC", "1.5", adapter.config())
    # The sibling's whole base is reserved; the sale is capped by the
    # current position's own on-venue base, not by the request.
    assert inputs.amount == "1"


@pytest.mark.asyncio
async def test_archive_rejects_unavailable_inventory_as_dust(env):
    """A size restriction is not dust proof when the base is off-exchange.

    The close sized to zero because nothing is free (everything
    off-exchange, the operator's tolerance above the counted total):
    the archive must reject. The recorded 1 BTC is unavailable inventory,
    not a sub-quantum remainder the position still holds on the venue,
    and the holding must survive for the base to come back.
    """
    from service.accumulation.state import AccumulationStateError

    adapter, client, *_ = env
    activation, holding = await close_with_remainder(env, "1")
    client.balance["free"]["BTC"] = "0"
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="1",
        custody_fee_base="0",
        dust_tolerance="1",
        ledger_json="[]",
    )
    with pytest.raises(AccumulationStateError, match="not dust"):
        await archive_dust(env, activation)
    assert not await model.UnsellableTrades.exists()
    assert await model.OpenTrades.get(id=holding.id)
    # The close path holds the position as well: the archive rejection
    # returns None, so the close waits for the base instead of deleting
    # the holding.
    result = await AccumulationCommandExecutor(env[0]).execute("operator-sale")
    assert result.reason == "WAIT_REMAINDER"
    assert not await model.UnsellableTrades.exists()
    assert await model.OpenTrades.get(id=holding.id)


@pytest.mark.asyncio
async def test_archive_fails_clean_on_an_unreadable_fee_record(env):
    """A corrupt fee record must not leak a raw decode error through the
    archive: the runtime classifies it as expected state damage, and the
    fee stays pending for the operator's reconcile repair."""
    from service.accumulation.state import AccumulationStateError

    _adapter, client, clock, *_ = env
    activation, _holding = await close_with_remainder(env, "0.00048")
    client.ask = "100"
    client.book_timestamp = clock[0]
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json=json.dumps(
            [
                {
                    "amount": "1.5",
                    "counted": True,
                    "counted_ms": 0,
                    "direction": "out",
                    "fee": "0.0003",
                    "final_since_ms": 0,
                    "first_seen_ms": 0,
                    "internal": False,
                    "movement_id": "m1",
                    "observed_ms": 0,
                    "status": "final",
                    "txid": "chain-tx-1",
                }
            ],
            sort_keys=True,
        ),
        recognized_fees_json="{broken",
    )
    with pytest.raises(AccumulationStateError, match="unreadable"):
        await archive_dust(env, activation)
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0.0003"
    assert json.loads(custody.ledger_json)[0].get("fee_recognized_ms") is None
    assert custody.recognized_fees_json == "{broken"


@pytest.mark.asyncio
async def test_close_with_a_fee_residual_sells_the_free_base_and_archives(env):
    """After a complete return the transfer fee leaves the free balance
    below the recorded net: the close sells exactly the free base (clamped
    to precision), the sub-lot residual archives as dust, and the fee is
    recognized there - the cycle completes instead of failing the
    ownership preflight on the fee-deducted balance."""
    adapter, client, clock, *_ = env
    activation, holding = await manual_sale(env)
    net = Decimal(holding.accumulation_net_quantity)
    # A coarse amount step makes the fee residual smaller than one trading
    # quantum: genuinely unsellable, provable by the size path.
    client.markets["BTC/USDC"]["precision"]["amount"] = 0.01
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",  # everything is back on the venue
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json=json.dumps(
            [
                {
                    "amount": "1.5",
                    "counted": True,
                    "counted_ms": 0,
                    "direction": "out",
                    "fee": "0.0003",
                    "final_since_ms": 0,
                    "first_seen_ms": 0,
                    "internal": False,
                    "movement_id": "m1",
                    "observed_ms": 0,
                    "status": "final",
                    "txid": "chain-tx-1",
                }
            ],
            sort_keys=True,
        ),
    )
    client.balance["free"]["BTC"] = format(net - Decimal("0.0003"), "f")
    client.ask = "100"
    client.book_timestamp = clock[0]
    result = await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert result.state == "applied"
    assert result.reason == "DUST_ARCHIVED"
    # The sale was clamped to the free base, not the recorded net.
    expected_amount = client.amount_to_precision(
        "BTC/USDC", format(net - Decimal("0.0003"), "f")
    )
    assert client.calls[-1][3] == expected_amount
    # The residual archived as dust and the fee was recognized at the
    # venue mark.
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0"
    fees = json.loads(custody.recognized_fees_json)
    assert len(fees) == 1
    assert Decimal(fees[0]["quote"]) == Decimal("0.03")  # 0.0003 * 100
    day = await model.AccumulationReturnDay.get(
        activation=activation, date=fees[0]["date"]
    )
    assert Decimal(day.profit) == Decimal("-0.03")
    dust = await model.UnsellableTrades.get()
    assert dust.amount == float(net - Decimal(expected_amount))
    await activation.refresh_from_db()
    assert activation.state == "stopped"
    assert not await model.OpenTrades.exists()


@pytest.mark.asyncio
async def test_archive_proves_a_fee_only_remainder_without_free_base(env):
    """The proven custody fee bounds the dust proof.

    The close sold the entire free base; the recorded remainder is the
    transfer fee itself, which never sat in the free balance. At a fine
    amount step the remainder is many quanta, so only the fee the custody
    row proves paid off the venue can bound it - the archive recognizes it
    as a realized cost instead of stranding the position with no sale and
    no exit.
    """
    adapter, client, clock, *_ = env
    activation, holding = await close_with_remainder(env, "0.0003")
    client.balance["free"]["BTC"] = "0"
    # A fine amount step: the remainder is thirty trading quanta, far
    # outside the sub-lot margin, and only the proven fee can bound it.
    client.markets["BTC/USDC"]["precision"]["amount"] = 0.00001
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    client.ask = "100"
    client.book_timestamp = clock[0]
    result = await archive_dust(env, activation)
    assert result.status == "applied"
    assert result.state == "stopped"
    # The fee was recognized at the venue mark, as on the coarse-step path
    # the standing e2e regression pins.
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0"
    fees = json.loads(custody.recognized_fees_json)
    assert len(fees) == 1
    assert Decimal(fees[0]["quote"]) == Decimal("0.03")  # 0.0003 * 100
    dust = await model.UnsellableTrades.get()
    assert dust.amount == float(Decimal("0.0003"))
    await activation.refresh_from_db()
    assert activation.state == "stopped" and activation.holding_id is None
    assert not await model.OpenTrades.exists()


@pytest.mark.asyncio
async def test_archive_proves_a_fee_only_remainder_when_the_venue_omits_the_base(env):
    """A venue that omits a zero-balance asset proves the free base is zero.

    Exchanges omit zero-balance assets from their balance payloads. The
    sale guard must read that omission as a verified zero - not as missing
    evidence that raises before sizing - so a fee-only remainder the
    transfer fee already consumed off the venue can archive instead of
    stranding the close with no operator exit.
    """
    adapter, client, clock, *_ = env
    activation, holding = await close_with_remainder(env, "0.0003")
    del client.balance["free"]["BTC"]
    client.markets["BTC/USDC"]["precision"]["amount"] = 0.00001
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    client.ask = "100"
    client.book_timestamp = clock[0]
    result = await archive_dust(env, activation)
    assert result.status == "applied"
    assert result.state == "stopped"
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0"
    fees = json.loads(custody.recognized_fees_json)
    assert len(fees) == 1
    assert Decimal(fees[0]["quote"]) == Decimal("0.03")  # 0.0003 * 100
    dust = await model.UnsellableTrades.get()
    assert dust.amount == float(Decimal("0.0003"))
    await activation.refresh_from_db()
    assert activation.state == "stopped" and activation.holding_id is None
    assert not await model.OpenTrades.exists()


@pytest.mark.asyncio
async def test_archive_born_totals_row_is_rebuilt_from_the_evidence(env):
    """The totals row the archive creates must be rebuildable.

    A pre-branch position has no totals rows of its own; the row the
    archive's get_or_create births stands in for the whole lifetime. With
    the model defaults (contributed zero, provenance complete) the
    maintenance rebuild never matched it, and the row kept only the fee
    charge with the position's history gone from lifetime P&L. The born
    row is now incomplete, so the rebuild re-books contributed and
    realized from the execution evidence and subtracts the durable
    recognized-fee record exactly once.
    """
    adapter, client, clock, *_ = env
    activation, _holding = await close_with_remainder(env, "0.0003")
    buy_amount = Decimal(client.calls[0][3])
    price = Decimal(client.calls[0][4])
    # Simulate a pre-branch position: no totals rows of its own, only the
    # durable execution evidence.
    await model.AccumulationReturnTotals.filter(activation=activation).delete()
    client.balance["free"]["BTC"] = "0"
    client.markets["BTC/USDC"]["precision"]["amount"] = 0.00001
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    client.ask = "100"
    client.book_timestamp = clock[0]
    result = await archive_dust(env, activation)
    assert result.status == "applied" and result.state == "stopped"
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    # The born row is rebuild-eligible and carries the fee charge only.
    assert totals.contributed_quote is None
    assert totals.provenance_complete is False
    assert Decimal(totals.realized_quote) == Decimal("-0.03")
    from service.accumulation.performance import ensure_return_totals

    await ensure_return_totals()
    await totals.refresh_from_db()
    # The rebuild re-books the pre-branch evidence: the contributions
    # survive, and realized is the execution evidence with the fee
    # deducted exactly once - not once at archive and once at rebuild.
    sale = await model.TradeExecutions.get(role="accumulation_sell")
    delta = json.loads(sale.metadata_json)["accumulation"]["delta"]
    quote = activation.symbol.split("/")[1]
    sale_delta = (
        Decimal(delta["quote_cost"])
        - Decimal(delta["fees"].get(quote, "0"))
        - Decimal(delta["allocated_basis"])
    )
    assert Decimal(totals.contributed_quote) == buy_amount * price
    assert totals.provenance_complete is True
    assert Decimal(totals.realized_quote) == sale_delta - Decimal("0.03")


@pytest.mark.asyncio
async def test_archive_rejects_sellable_or_unsettled_inventory_without_changes(env):
    from service.accumulation.state import AccumulationConflictError

    activation, holding = await close_with_remainder(env, "1")
    with pytest.raises(AccumulationConflictError, match="sellable"):
        await archive_dust(env, activation)
    assert not await model.UnsellableTrades.exists()
    placement = await model.PlacementIntent.get(
        id=(
            await model.AccumulationLifecycleOperation.get(operation_id="operator-sale")
        ).placement_id
    )
    placement.state = "indeterminate"
    await placement.save()
    with pytest.raises(AccumulationConflictError, match="reconciliation"):
        await archive_dust(env, activation)
    assert await model.OpenTrades.exists()


@pytest.mark.asyncio
async def test_archive_rejects_inventory_race_and_retries_after_atomic_rollback(
    env, monkeypatch
):
    from service.accumulation.state import AccumulationConflictError

    activation, holding = await close_with_remainder(env, "0.00048")
    actual = env[0].sale_inputs

    async def changed(*args, **kwargs):
        await model.OpenTrades.filter(id=holding.id).update(
            accumulation_remaining_cost="999"
        )
        return await actual(*args, **kwargs)

    monkeypatch.setattr(env[0], "sale_inputs", changed)
    with pytest.raises(AccumulationConflictError, match="changed"):
        await archive_dust(env, activation)
    assert not await model.UnsellableTrades.exists()
    await model.OpenTrades.filter(id=holding.id).update(
        accumulation_remaining_cost=holding.accumulation_remaining_cost
    )
    monkeypatch.setattr(env[0], "sale_inputs", actual)
    original = model.AccumulationLifecycleOperation.create
    monkeypatch.setattr(
        model.AccumulationLifecycleOperation,
        "create",
        AsyncMock(side_effect=RuntimeError("disk failure")),
    )
    with pytest.raises(RuntimeError, match="disk failure"):
        await archive_dust(env, activation)
    assert not await model.UnsellableTrades.exists()
    assert await model.OpenTrades.exists()
    await activation.refresh_from_db()
    assert activation.state == "closing"
    monkeypatch.setattr(model.AccumulationLifecycleOperation, "create", original)
    assert (await archive_dust(env, activation)).status == "applied"


@pytest.mark.asyncio
async def test_archive_dust_minimum_check_freshness_and_scope(env, monkeypatch):
    from service.accumulation.dust import archive_accumulation_dust
    from service.accumulation.state import AccumulationConflictError

    activation, _ = await close_with_remainder(
        env, "0.05"
    )  # Precision allows it, notional does not.
    original = env[0].sale_inputs

    async def stale(*args, **kwargs):
        try:
            return await original(*args, **kwargs)
        finally:
            env[2][0] += 10001

    monkeypatch.setattr(env[0], "sale_inputs", stale)
    with pytest.raises(AccumulationConflictError, match="evidence changed"):
        await archive_dust(env, activation)
    assert not await model.UnsellableTrades.exists()
    monkeypatch.setattr(env[0], "sale_inputs", original)
    assert (await archive_dust(env, activation)).status == "applied"
    row = await model.UnsellableTrades.get()
    assert json.loads(row.accumulation_inventory_json)["restriction"] == "WAIT_MINIMUM"
    # Reusing an ID for another command is rejected even after archive success.
    with pytest.raises(AccumulationConflictError, match="another request"):
        await archive_accumulation_dust(
            {
                "symbol": activation.symbol,
                "action": "archive_dust",
                "operation_id": "archive-dust",
                "expected_revision": activation.revision + 1,
                "previous_operation_id": "operator-sale",
            },
            env[0],
        )


@pytest.mark.asyncio
async def test_sale_inputs_min_amount_bound_raises_the_dust_class(env):
    """A fee-clamped remainder can pass the minimum notional yet fall
    below the venue minimum amount (limits.amount.min implying a larger
    notional): it raises the WAIT_MINIMUM-class error with the balance
    evidence the archive proof re-derives, never the bare
    WAIT_SIZE_LIMIT that stranded it in Closing with no archive path."""
    from service.accumulation.exchange import AccumulationSaleSizeError

    adapter, client, clock, *_ = env
    activation, _ = await setup_activation(env)
    holding = await model.OpenTrades.create(
        symbol="BTC/USDC",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="0.09",
    )
    activation.holding_id = holding.id
    await activation.save()
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json="[]",
    )
    client.markets["BTC/USDC"]["precision"]["amount"] = 0.0001
    client.markets["BTC/USDC"]["limits"] = {
        "cost": {"min": 5},
        "amount": {"min": 0.1, "max": 100},
    }
    client.balance["free"]["BTC"] = "0.09"
    client.ask = "60"
    client.book_timestamp = clock[0]
    with pytest.raises(AccumulationSaleSizeError) as caught:
        await adapter.sale_inputs("BTC/USDC", "0.09", adapter.config())
    # 0.09 * 60 = 5.4 passes the minimum notional; 0.09 < 0.1 does not
    # pass the venue minimum amount.
    assert caught.value.reason == "WAIT_MINIMUM"
    assert caught.value.free_base == "0.09"
    assert caught.value.other_on_venue_base == "0"
    assert caught.value.quantum == "0.0001"
    # A max-bound failure stays a plain size limit, without dust evidence.
    client.markets["BTC/USDC"]["limits"] = {
        "cost": {"min": 5},
        "amount": {"min": 0.001, "max": 0.05},
    }
    with pytest.raises(AccumulationSaleSizeError) as max_bound:
        await adapter.sale_inputs("BTC/USDC", "0.09", adapter.config())
    assert max_bound.value.reason == "WAIT_SIZE_LIMIT"
    assert max_bound.value.free_base is None


@pytest.mark.asyncio
async def test_archive_accepts_the_min_amount_restriction_as_dust(env):
    """End to end: a remainder that passes the minimum notional yet falls
    below the venue minimum amount is archiveable - the restriction is
    the dust class and the proof re-derives the dust arithmetic from the
    evidence it carries."""
    activation, holding = await close_with_remainder(env, "0.09")
    client = env[1]
    client.markets["BTC/USDC"]["precision"]["amount"] = 0.0001
    client.markets["BTC/USDC"]["limits"] = {
        "cost": {"min": 5},
        "amount": {"min": 0.1, "max": 100},
    }
    # 0.09 * 60 = 5.4 passes the notional floor; 0.09 < 0.1 does not
    # pass the venue minimum amount: the archive is the unstranding.
    assert (await archive_dust(env, activation)).status == "applied"
    row = await model.UnsellableTrades.get()
    assert json.loads(row.accumulation_inventory_json)["restriction"] == "WAIT_MINIMUM"


@pytest.mark.asyncio
async def test_archive_refuses_a_max_bound_restriction_as_not_dust(env, monkeypatch):
    """A max-bound failure is not dust proof: the archive refuses it
    without changing the holding, leaving the operator the split-or-wait
    decision instead of deleting the inventory."""
    from service.accumulation.exchange import AccumulationSaleSizeError
    from service.accumulation.state import AccumulationConflictError

    activation, holding = await close_with_remainder(env, "0.09")

    async def max_bound(*args, **kwargs):
        raise AccumulationSaleSizeError("WAIT_SIZE_LIMIT")

    monkeypatch.setattr(env[0], "sale_inputs", max_bound)
    with pytest.raises(AccumulationConflictError, match="not proof of dust"):
        await archive_dust(env, activation)
    assert not await model.UnsellableTrades.exists()
    assert await model.OpenTrades.exists()


@pytest.mark.asyncio
async def test_archive_is_reachable_through_runtime_without_placing_an_order(env):
    activation, _ = await close_with_remainder(env, "0.00048")
    runtime = AccumulationRuntime(env[0])
    runtime._started = True
    result = await runtime.submit_command(
        {
            "symbol": activation.symbol,
            "action": "archive_dust",
            "operation_id": "archive-via-runtime",
            "expected_revision": activation.revision,
            "previous_operation_id": "operator-sale",
        }
    )
    assert result.status == "applied"
    assert len(env[1].calls) == 2


@pytest.mark.asyncio
async def test_archive_backup_round_trip_retains_exact_record_and_empty_registration(
    env, monkeypatch
):
    from types import SimpleNamespace

    from service.accumulation.status import get_accumulation_status
    from service.operations.backup import BackupService

    activation, holding = await close_with_remainder(env, "0.00048")
    await archive_dust(env, activation)
    await model.StrategyDefinition.create(
        slug="accumulation_dip_v1", name="Accumulate", active_version=1
    )
    await model.AppConfig.create(key="timezone", value="UTC", value_type="str")
    snapshot = await BackupService().export_backup(True)
    exact = snapshot["trade_data"]["unsellable_trades"][0][
        "accumulation_inventory_json"
    ]
    monkeypatch.setattr(
        "service.operations.backup.Config.instance",
        AsyncMock(
            return_value=SimpleNamespace(
                reload=AsyncMock(),
                snapshot=lambda: {},
                _acquire_write_lock=AsyncMock(return_value=asyncio.Lock()),
            )
        ),
    )
    monkeypatch.setattr(
        BackupService, "_refresh_required_history", AsyncMock(return_value=([], []))
    )
    await BackupService().restore_backup(snapshot, restore_trade_data=True)
    archived = await model.UnsellableTrades.get(deal_id=holding.deal_id)
    assert archived.accumulation_inventory_json == exact
    result = await get_accumulation_status(activation.symbol, wait_reasons={})
    assert result["state"] == "stopped" and not result["inventory_restore_required"]
    assert not await model.OpenTrades.exists()


@pytest.mark.asyncio
async def test_concurrent_dust_archives_have_one_atomic_winner(env, monkeypatch):
    from service.accumulation.state import AccumulationConflictError

    activation, _ = await close_with_remainder(env, "0.00048")
    original = env[0].sale_inputs
    ready = asyncio.Event()
    arrivals = 0

    async def simultaneous(*args, **kwargs):
        nonlocal arrivals
        arrivals += 1
        if arrivals == 8:
            ready.set()
        await ready.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(env[0], "sale_inputs", simultaneous)
    results = await asyncio.gather(
        *(archive_dust(env, activation, f"archive-{i}") for i in range(8)),
        return_exceptions=True,
    )
    assert sum(not isinstance(row, BaseException) for row in results) == 1
    assert sum(isinstance(row, AccumulationConflictError) for row in results) == 7
    assert await model.UnsellableTrades.all().count() == 1
    assert (
        await model.AccumulationLifecycleOperation.filter(action="archive_dust").count()
        == 1
    )
    assert not await model.OpenTrades.exists()
    assert len(env[1].calls) == 2


@pytest.mark.asyncio
async def test_existing_database_adds_archive_column_without_losing_unsellable_rows(
    env,
):
    from service.infra.database import Database

    connection = Tortoise.get_connection("default")
    await model.UnsellableTrades.create(symbol="BTC/USDC", amount=0.01, cost=1)
    await connection.execute_script(
        "ALTER TABLE unsellabletrades DROP COLUMN accumulation_inventory_json;"
    )
    database = Database()
    database.db_url = env[4]
    await database._ensure_trade_ledger_columns()
    await database._ensure_trade_ledger_columns()
    row = await model.UnsellableTrades.get(symbol="BTC/USDC")
    assert row.amount == 0.01 and row.cost == 1
    assert row.accumulation_inventory_json is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "incomplete_fees",
        "unlinked_holding",
        "wrong_close",
        "stale_revision",
        "wrong_account",
    ],
)
async def test_archive_rejects_invalid_ownership_and_settlement_evidence(env, failure):
    from service.accumulation.dust import archive_accumulation_dust
    from service.accumulation.state import AccumulationConflictError

    activation, holding = await close_with_remainder(env, "0.00048")
    payload = {
        "symbol": activation.symbol,
        "action": "archive_dust",
        "operation_id": "archive-invalid",
        "expected_revision": activation.revision,
        "previous_operation_id": "operator-sale",
    }
    if failure == "incomplete_fees":
        checkpoint = await model.AccumulationFillCheckpoint.get(
            deal_id=holding.deal_id, placement__side="sell"
        )
        checkpoint.fees_complete = False
        await checkpoint.save()
    elif failure == "unlinked_holding":
        activation.holding_id = None
        await activation.save()
    elif failure == "wrong_close":
        payload["previous_operation_id"] = "another-close"
    elif failure == "stale_revision":
        payload["expected_revision"] -= 1
    else:
        env[3]["key"] = "different-account"
    with pytest.raises(AccumulationConflictError):
        await archive_accumulation_dust(payload, env[0])
    assert not await model.UnsellableTrades.exists()
    assert await model.OpenTrades.exists()
    assert len(env[1].calls) == 2


@pytest.mark.asyncio
async def test_archived_zero_fees_match_equivalent_checkpoint_decimal_spellings(env):
    from service.accumulation.status import get_accumulation_status

    activation, holding = await close_with_remainder(env, "0.00048")
    checkpoint = await model.AccumulationFillCheckpoint.get(
        deal_id=holding.deal_id, placement__side="sell"
    )
    inventory = json.loads(checkpoint.inventory_json)
    inventory["fees"]["USDC"] = "0.00000000"
    checkpoint.inventory_json = json.dumps(inventory)
    await checkpoint.save()
    holding.accumulation_fees_json = json.dumps(
        {"totals": inventory["fees"], "pending_reports": 0}
    )
    await holding.save()
    await archive_dust(env, activation)
    status = await get_accumulation_status(activation.symbol, wait_reasons={})
    assert status["inventory_restore_required"] is False


@pytest.mark.asyncio
async def test_archive_dust_accepts_unplaced_retry_after_settled_sale(env):
    from service.accumulation.dust import archive_accumulation_dust

    activation, holding = await close_with_remainder(env, "0.0000048")
    await retry_remainder(activation)
    await activation.refresh_from_db()
    result = await archive_accumulation_dust(
        {
            "symbol": activation.symbol,
            "action": "archive_dust",
            "operation_id": "archive-after-retry",
            "expected_revision": activation.revision,
            "previous_operation_id": "retry-sale",
        },
        env[0],
    )
    assert result.state == "stopped"
    archived = await model.UnsellableTrades.get(deal_id=holding.deal_id)
    assert (
        json.loads(archived.accumulation_inventory_json)["inventory"]["quantity"]
        == "0.0000048"
    )
    assert len(env[1].calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("remainder", ["0.05", "0.0000048"])
async def test_runtime_archives_legacy_closing_dust_on_startup(env, remainder):
    from service.accumulation.status import get_accumulation_status

    activation, holding = await close_with_remainder(env, remainder)
    before = holding.accumulation_remaining_cost
    original_quantity = holding.accumulation_net_quantity
    runtime = AccumulationRuntime(env[0])
    assert await runtime.startup()
    await runtime.tick()
    await activation.refresh_from_db()
    assert activation.state == "stopped" and activation.holding_id is None
    archive = await model.UnsellableTrades.get(deal_id=holding.deal_id)
    inventory = json.loads(archive.accumulation_inventory_json)["inventory"]
    assert inventory["quantity"] == original_quantity
    assert Decimal(inventory["quantity"]) == Decimal(remainder)
    assert inventory["remaining_cost"] == before
    assert len(env[1].calls) == 2
    status = await get_accumulation_status(activation.symbol, wait_reasons={})
    assert not status["inventory_restore_required"]
    await runtime.tick()
    assert await model.UnsellableTrades.all().count() == 1
    assert len(env[1].calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["fees", "unsettled", "external_order", "stale", "wallet"]
)
async def test_automatic_archive_retains_close_when_evidence_is_incomplete(env, fault):
    activation, holding = await close_with_remainder(env, "0.0000048")
    adapter, client, clock, *_ = env
    placement = await model.PlacementIntent.get(side="sell")
    if fault == "fees":
        checkpoint = await model.AccumulationFillCheckpoint.get(placement=placement)
        checkpoint.fees_complete = False
        await checkpoint.save()
    elif fault == "unsettled":
        placement.state = "indeterminate"
        await placement.save()
    elif fault == "external_order":
        client.open_orders = [{"symbol": activation.symbol, "id": "unmanaged"}]
    elif fault == "stale":
        client.book_timestamp = clock[0] - 10001
    elif fault == "wallet":
        client.balance["free"]["BTC"] = "0"
    assert (
        await AccumulationCommandExecutor(adapter)._archive_remainder("operator-sale")
        is None
    )
    await activation.refresh_from_db()
    assert activation.state == "closing" and activation.holding_id == holding.id
    assert not await model.UnsellableTrades.exists()
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_concurrent_automatic_dust_archival_preserves_one_exact_archive(env):
    activation, holding = await close_with_remainder(env, "0.0000048")
    outcomes = await asyncio.gather(
        *(
            AccumulationCommandExecutor(env[0]).execute("operator-sale")
            for _ in range(8)
        ),
        return_exceptions=True,
    )
    assert any(
        getattr(result, "reason", None) == "DUST_ARCHIVED" for result in outcomes
    )
    await activation.refresh_from_db()
    assert activation.state == "stopped" and activation.holding_id is None
    assert await model.UnsellableTrades.filter(deal_id=holding.deal_id).count() == 1
    assert (
        await model.AccumulationLifecycleOperation.filter(action="archive_dust").count()
        == 1
    )
    assert len(env[1].calls) == 2


@pytest.mark.asyncio
async def test_unplaced_retry_cannot_archive_predecessor_with_incomplete_fees(env):
    from service.accumulation.dust import archive_accumulation_dust
    from service.accumulation.state import AccumulationConflictError

    activation, _ = await close_with_remainder(env, "0.0000048")
    await retry_remainder(activation)
    checkpoint = await model.AccumulationFillCheckpoint.get(placement__side="sell")
    checkpoint.fees_complete = False
    await checkpoint.save()
    await activation.refresh_from_db()
    with pytest.raises(AccumulationConflictError, match="checkpoint"):
        await archive_accumulation_dust(
            dict(
                symbol=activation.symbol,
                action="archive_dust",
                operation_id="invalid-chain-archive",
                expected_revision=activation.revision,
                previous_operation_id="retry-sale",
            ),
            env[0],
        )
    assert not await model.UnsellableTrades.exists()


@pytest.mark.asyncio
async def test_partial_sale_never_archives_unsellable_remainder(env):
    adapter, client, *_ = env
    activation, holding = await manual_sale(env, "sell_partial")
    holding.accumulation_net_quantity = "1.0000048"
    await holding.save()
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    assert (
        await AccumulationCommandExecutor(adapter).execute("operator-sale")
    ).reason == "SETTLED"
    await activation.refresh_from_db()
    await holding.refresh_from_db()
    assert activation.state == "enabled"
    assert Decimal(holding.accumulation_net_quantity) == Decimal("0.0000048")
    assert not await model.UnsellableTrades.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_reactivation", [False, True])
async def test_new_asap_cycle_buys_fresh_base_order_without_old_consumption_or_candle_wait(
    env, monkeypatch, legacy_reactivation
):
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, clock, config, *_ = env
    client.ask = "65"  # Leave a full ATR of spacing before the strategy dip at 60.
    await service.asap()
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    client.ask = "60"
    client.balance["free"]["BTC"] = (
        await model.OpenTrades.get()
    ).accumulation_net_quantity
    await runtime.tick()
    clock[0] += HOUR
    await runtime.tick()
    clock[0] += 5000
    await runtime.tick()
    assert len(client.calls) == 2
    activation = await model.AccumulationActivation.get()
    old_generation = activation.generation
    old_guard = activation.execution_guard_json
    old_consumption = activation.consumption_revision
    holding = await model.OpenTrades.get(id=activation.holding_id)
    old_deal = holding.deal_id
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    await runtime.submit_command(
        dict(
            symbol=activation.symbol,
            action="close",
            operation_id="cycle-close",
            expected_revision=activation.revision,
        )
    )
    await runtime.tick()
    await activation.refresh_from_db()
    assert activation.state == "stopped"
    await runtime.submit_command(
        dict(
            symbol=activation.symbol,
            action="reactivate",
            operation_id="cycle-reactivate",
            expected_revision=activation.revision,
        )
    )
    await runtime.commands.execute("cycle-reactivate")
    await activation.refresh_from_db()
    assert activation.generation != old_generation
    if legacy_reactivation:
        # Reproduce the already-reactivated empty cycle on port 8140.
        activation.consumption_revision = old_consumption
        activation.execution_guard_json = old_guard
        await activation.save()
    before = len(client.calls)
    original_candles = adapter.candles
    history = AsyncMock(side_effect=AccumulationStateError("no fresh candles"))
    monkeypatch.setattr(adapter, "candles", history)
    restarted = AccumulationRuntime(adapter)
    assert await restarted.startup()
    await restarted.tick()
    assert len(client.calls) == before + 1
    assert client.calls[-1][2] == "buy"
    history.assert_not_awaited()
    await activation.refresh_from_db()
    fresh = await model.OpenTrades.get(id=activation.holding_id)
    assert fresh.deal_id != old_deal
    assert (
        activation.consumption_revision == 0 and activation.execution_guard_json is None
    )
    assert (
        await model.AccumulationOpportunity.filter(
            generation=activation.generation,
            is_initial_entry=True,
            consumed_at__isnull=False,
        ).count()
        == 1
    )
    assert await model.AccumulationFillCheckpoint.filter(deal_id=old_deal).count() == 3
    await restarted.tick()
    assert len(client.calls) == before + 1
    # Restoring market inputs must let this new cycle initialize observations.
    # A successful BO alone does not prove the strategy can run afterwards.
    monkeypatch.setattr(adapter, "candles", original_candles)
    client.balance["free"]["BTC"] = fresh.accumulation_net_quantity
    restarted.notify(activation.symbol)  # Market-input recovery wakes the runtime.
    await restarted.tick()
    await activation.refresh_from_db()
    assert activation.observations_initialized
    assert type(activation.baseline_close_ms) is int
    assert len(client.calls) == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("new_holding", [False, True])
async def test_verified_dust_transfer_keeps_realized_returns_and_new_holding_performance(
    env, new_holding
):
    from service.accumulation.performance import accumulation_performance

    adapter, client, clock, *_ = env
    activation, holding = await close_with_remainder(env, "0.0000048")
    old_deal = holding.deal_id
    await archive_dust(env, activation)
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    realized = Decimal(totals.realized_quote)
    # Reproduce the pre-fix cache already present on port 8140.
    totals.provenance_complete = False
    await totals.save()
    if new_holding:
        await activation.refresh_from_db()
        lifecycle = AccumulationLifecycleService(adapter.readiness)
        await lifecycle.submit(
            dict(
                symbol=activation.symbol,
                action="reactivate",
                operation_id="returns-reactivate",
                expected_revision=activation.revision,
            ),
            account_scope=activation.account_scope,
        )
        await lifecycle.complete_rebase(
            "returns-reactivate", account_scope=activation.account_scope
        )
        runtime = AccumulationRuntime(adapter)
        assert await runtime.startup()
        clock[0] += HOUR
        await runtime.tick()
        clock[0] += 5000
        await runtime.tick()
        await activation.refresh_from_db()
        assert activation.holding_id is not None
        fresh = await model.OpenTrades.get(id=activation.holding_id)
        assert fresh.deal_id != old_deal
    report = await accumulation_performance(adapter)
    assert report["complete"] and report["history_complete"]
    group = report["by_quote"][0]
    assert Decimal(group["realized"]) == realized
    expected = Decimal(0)
    if new_holding:
        expected = Decimal(fresh.accumulation_net_quantity) * Decimal(
            client.ask
        ) - Decimal(fresh.accumulation_remaining_cost)
    assert Decimal(group["unrealized"]) == expected
    assert Decimal(group["total_return"]) == realized + expected
    assert sum(Decimal(day["profit"]) for day in report["realized_by_date"]) == realized
    assert await model.UnsellableTrades.filter(deal_id=old_deal).exists()
    assert await model.AccumulationFillCheckpoint.filter(deal_id=old_deal).count() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "missing_record",
        "changed_snapshot",
        "unknown_basis",
        "missing_fees",
        "changed_checkpoint",
    ],
)
async def test_dust_transfer_never_restores_profit_from_unverified_evidence(env, fault):
    from service.accumulation.performance import accumulation_performance

    activation, holding = await close_with_remainder(env, "0.0000048")
    await archive_dust(env, activation)
    assert (await accumulation_performance(env[0]))["complete"]
    archive = await model.UnsellableTrades.get(deal_id=holding.deal_id)
    if fault == "missing_record":
        await archive.delete()
    elif fault in {"changed_snapshot", "unknown_basis"}:
        evidence = json.loads(archive.accumulation_inventory_json)
        if fault == "changed_snapshot":
            evidence["inventory"]["remaining_cost"] = "0"
        else:
            evidence["inventory"]["basis_provenance"] = "unknown"
        archive.accumulation_inventory_json = json.dumps(evidence)
        await archive.save()
    else:
        checkpoint = await model.AccumulationFillCheckpoint.get(
            deal_id=holding.deal_id, placement__side="sell"
        )
        if fault == "missing_fees":
            checkpoint.fees_complete = False
        else:
            inventory = json.loads(checkpoint.inventory_json)
            inventory["remaining_cost"] = "0"
            checkpoint.inventory_json = json.dumps(inventory)
        await checkpoint.save()
    report = await accumulation_performance(env[0])
    assert not report["complete"] and not report["history_complete"]
    assert report["by_quote"][0]["total_return"] is None
    assert report["realized_by_date"] == []


@pytest.mark.asyncio
async def test_verified_dust_transfer_restores_dashboard_profit_and_chart_snapshot(
    env, monkeypatch
):
    from types import SimpleNamespace

    from service.accumulation import performance as performance
    from service.analytics import Statistic

    activation, _ = await close_with_remainder(env, "0.0000048")
    await archive_dust(env, activation)
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    totals.provenance_complete = False
    await totals.save()
    rebuild = AsyncMock(wraps=performance._historical_state)
    monkeypatch.setattr(performance, "_historical_state", rebuild)
    report = await performance.accumulation_performance(env[0])
    assert (await performance.accumulation_performance(env[0])) == report
    rebuild.assert_awaited_once()
    runtime = SimpleNamespace(
        ready=True, adapter=env[0], performance=AsyncMock(return_value=report)
    )
    # Bind through the real lifespan graph, as app.py does; the
    # Statistic instance below must see the bound performance reader.
    from service.runtime_services import (
        activate_runtime_services,
        build_runtime_services,
        deactivate_runtime_services,
        reset_runtime_services_for_testing,
    )

    services = build_runtime_services(accumulation=runtime)
    activate_runtime_services(services)
    try:
        statistic = Statistic()
        monkeypatch.setattr(statistic, "_get_sum_value", AsyncMock(return_value=0))
        monkeypatch.setattr(
            statistic, "_get_profit_rows_since", AsyncMock(return_value=[])
        )
        await statistic.invalidate_profit_caches()
        result = await statistic._get_profit_base_cached()
    finally:
        deactivate_runtime_services(services)
        reset_runtime_services_for_testing()
    assert result["performance_complete"]
    assert result["performance_scope"] == "all_trades"
    assert result["profit_history_scope"] == "all_verified_executions"
    points = await statistic.get_profit_overall_timeline()
    assert points and points[-1]["profit_overall"] == result["profit_overall"]


@pytest.mark.asyncio
@pytest.mark.parametrize("temporarily_unavailable", [False, True])
async def test_restart_rebuilds_uninitialized_legacy_null_baseline_without_buying(
    env, monkeypatch, temporarily_unavailable
):
    """Recover the exact post-BO state observed on the running installation."""
    service, _ = await _entry_service(env, monkeypatch, signal="asap")
    adapter, client, *_ = env
    await service.asap()
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    assert len(client.calls) == 1
    activation = await model.AccumulationActivation.get()
    holding = await model.OpenTrades.get(id=activation.holding_id)
    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    activation.observation_epoch += 1
    activation.observations_initialized = False
    activation.baseline_close_ms = None
    await activation.save()

    original_candles = adapter.candles
    if temporarily_unavailable:
        monkeypatch.setattr(
            adapter, "candles", AsyncMock(side_effect=AccumulationStateError("offline"))
        )
    restarted = AccumulationRuntime(adapter)
    assert await restarted.startup()
    if temporarily_unavailable:
        await activation.refresh_from_db()
        assert activation.baseline_close_ms is None
        assert not activation.observations_initialized
        assert len(client.calls) == 1
        monkeypatch.setattr(adapter, "candles", original_candles)
        await restarted.tick()
    await activation.refresh_from_db()
    assert activation.observations_initialized
    assert activation.baseline_close_ms == 600 * HOUR
    assert activation.consumption_revision == 0
    assert activation.execution_guard_json is None
    assert activation.holding_id == holding.id
    await holding.refresh_from_db()
    assert holding.accumulation_net_quantity == client.balance["free"]["BTC"]
    await restarted.tick()
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_initialized_observations_cannot_normalize_a_null_baseline(env):
    activation, _ = await setup_activation(env)
    activation.baseline_close_ms = None
    await activation.save()
    with pytest.raises(AccumulationStateError, match="Invalid baseline_close_ms"):
        await load_accumulation_context(str(activation.id), activation.account_scope)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fee_fields", ["0.001;BTC;net;", "0.1;USDC;gross;", "0.01;BNB;net;0.2"]
)
async def test_fee_aware_csv_returns_survive_buy_close_and_cache_rebuild(
    env, monkeypatch, fee_fields
):
    """Declared purchase basis participates in returns without inventing native fills."""
    from service.accumulation.performance import accumulation_performance

    service, _ = await _entry_service(env, monkeypatch)
    adapter, client, clock, *_ = env
    client.balance["free"]["BTC"] = "5"
    csv = (
        "date;symbol;price;amount;fee;fee_currency;amount_type;fee_quote_value\n1970-01-02;BTC/USDC;60;1;"
        + fee_fields
    )
    result = (await service.csv(csv))[0]
    assert result.reason == "ENABLED"
    assert (await service.csv(csv))[0].reason == "ALREADY_REGISTERED"
    holding = await model.OpenTrades.get()
    assert holding.accumulation_basis_provenance == "csv_declared_fees"
    assert (
        not holding.execution_history_complete
    )  # Still a declaration, not exchange evidence.
    assert not await model.TradeExecutions.exists()
    assert not await model.AccumulationFillCheckpoint.exists()
    report = await accumulation_performance(adapter)
    assert report["complete"] and report["history_complete"], report
    assert report["includes_csv_declarations"]
    expected = Decimal(holding.accumulation_net_quantity) * 60 - Decimal(
        holding.accumulation_remaining_cost
    )
    assert Decimal(report["by_quote"][0]["total_return"]) == expected

    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    await runtime.tick()
    clock[0] += HOUR
    await runtime.tick()
    clock[0] += 5000
    await runtime.tick()
    assert len(client.calls) == 1
    assert await model.TradeExecutions.all().count() == 1  # Only the new exchange buy.
    holding = await model.OpenTrades.get()
    report = await accumulation_performance(adapter)
    assert report["complete"], report
    expected = Decimal(holding.accumulation_net_quantity) * 60 - Decimal(
        holding.accumulation_remaining_cost
    )
    assert Decimal(report["by_quote"][0]["total_return"]) == expected

    client.balance["free"]["BTC"] = holding.accumulation_net_quantity
    activation = await model.AccumulationActivation.get()
    await runtime.submit_command(
        dict(
            symbol=activation.symbol,
            action="close",
            operation_id="csv-fee-close",
            expected_revision=activation.revision,
        )
    )
    await runtime.tick()
    report = await accumulation_performance(adapter)
    assert report["complete"] and report["history_complete"], report
    realized = report["by_quote"][0]["realized"]
    assert Decimal(realized) < 0  # The exchange rounds the sale quantity down.
    assert not await model.OpenTrades.exists()
    await model.AccumulationReturnTotals.all().delete()
    rebuilt = await accumulation_performance(adapter)
    assert rebuilt["complete"] and rebuilt["history_complete"], rebuilt
    assert rebuilt["by_quote"][0]["realized"] == realized


@pytest.mark.asyncio
async def test_close_fee_charge_survives_the_totals_rebuild(env):
    """The quote-denominated custody fee charge is durable, not cache state.

    The rebuild recomputes totals from execution evidence alone; the fee
    lives on the custody row, and the rebuild must subtract it so the
    re-derived totals match what the live close showed.
    """
    from service.accumulation.performance import accumulation_performance

    adapter, client, _, *_ = env
    activation, _holding = await manual_sale(env)
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope=activation.account_scope,
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        ledger_json=json.dumps(
            [
                {
                    "amount": "1.5",
                    "counted": True,
                    "counted_ms": 0,
                    "direction": "out",
                    "fee": "0.0003",
                    "final_since_ms": 0,
                    "first_seen_ms": 0,
                    "internal": False,
                    "movement_id": "m1",
                    "observed_ms": 0,
                    "status": "final",
                    "txid": "chain-tx-1",
                }
            ],
            sort_keys=True,
        ),
    )
    result = await AccumulationCommandExecutor(adapter).execute("operator-sale")
    assert result.reason == "SETTLED"

    report = await accumulation_performance(adapter)
    assert report["complete"] and report["history_complete"], report
    realized = report["by_quote"][0]["realized"]

    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    fees = json.loads(custody.recognized_fees_json)
    assert len(fees) == 1
    assert Decimal(fees[0]["quote"]) > 0
    fee_date = fees[0]["date"]
    # The lifetime total and the day rows both carry the charge.
    days = await model.AccumulationReturnDay.filter(activation=activation).all()
    assert any(day.date == fee_date for day in days)
    assert sum((Decimal(day.profit) for day in days), Decimal(0)) == Decimal(realized)

    # Drop the derived caches: the rebuild lands on the same realized.
    await model.AccumulationReturnTotals.all().delete()
    await model.AccumulationReturnDay.all().delete()
    rebuilt = await accumulation_performance(adapter)
    assert rebuilt["complete"] and rebuilt["history_complete"], rebuilt
    assert rebuilt["by_quote"][0]["realized"] == realized
    rebuilt_days = await model.AccumulationReturnDay.filter(activation=activation).all()
    assert sum((Decimal(day.profit) for day in rebuilt_days), Decimal(0)) == Decimal(
        realized
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing_origin", "changed_fee"])
async def test_fee_aware_csv_does_not_trust_missing_or_inconsistent_origin(
    env, monkeypatch, fault
):
    from service.accumulation.performance import accumulation_performance

    service, _ = await _entry_service(env, monkeypatch)
    env[1].balance["free"]["BTC"] = "5"
    await service.csv(
        "date;symbol;price;amount;fee;fee_currency\n1970-01-02;BTC/USDC;60;1;0.1;USDC"
    )
    assert (await accumulation_performance(env[0]))["complete"]
    operation = await model.AccumulationLifecycleOperation.get(action="activate")
    receipt = json.loads(operation.request_json)
    if fault == "missing_origin":
        del receipt["_csv_deal_id"]
    else:
        receipt["imported_inventory"]["entries"][0][3] = "0.2"
    operation.request_json = json.dumps(receipt)
    await operation.save()
    assert not (await accumulation_performance(env[0]))["complete"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields,quantity,cost,fee",
    [
        ("0.99;0.01;BTC;net;", "0.99", "60", "0.6"),
        ("1;0.1;USDC;gross;", "1", "60.1", "0.1"),
        ("1;0.01;BNB;net;0.2", "1", "60.2", "0.2"),
    ],
)
async def test_classic_csv_fee_import_persists_net_coins_and_fee_inclusive_cost(
    env, fields, quantity, cost, fee
):
    from service.signals.csv_import import CSVSignalImportService

    content = (
        "date;symbol;price;amount;fee;fee_currency;amount_type;fee_quote_value\n1970-01-02;BTC/USDC;60;"
        + fields
    )
    await CSVSignalImportService().import_from_csv(content, "USDC", 1)
    holding = await model.OpenTrades.get()
    trade = await model.Trades.get()
    assert Decimal(str(holding.amount)) == Decimal(quantity)
    assert Decimal(str(holding.cost)) == Decimal(cost)
    assert Decimal(str(trade.ordersize)) == Decimal(cost)
    assert trade.fee == pytest.approx(float(Decimal(fee) / Decimal("60")))
    assert not env[1].calls


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_accumulation_order_logs_report_real_effects_without_duplicate_fills(
    env, monkeypatch, caplog, uncertain
):
    import logging

    adapter, client, _, config, *_ = env
    operation = await prepared(env)
    logger = logging.getLogger("orders")
    monkeypatch.setattr(logger, "propagate", True)
    caplog.set_level(logging.INFO, logger="orders")
    if uncertain:
        client.failure = ccxt.RequestTimeout("credential-that-must-not-appear")
    executor = AccumulationBuyExecutor(adapter)
    result = await executor.execute(operation)
    records = [item.getMessage() for item in caplog.records if item.name == "orders"]
    assert any("Order submitting" in text and operation in text for text in records)
    if uncertain:
        assert result.state == "indeterminate"
        assert any("requires reconciliation" in text for text in records)
        assert not any("fill persisted" in text for text in records)
    else:
        assert result.state == "completed"
        assert any(
            "Order fill persisted" in text and "199.98" in text for text in records
        )
        assert (await model.AccumulationFillCheckpoint.get()).terminal
        intent = await model.PlacementIntent.get(operation_id=operation)
        await persist_accumulation_order(
            operation,
            json.loads(intent.result_json),
            account_scope=accumulation_account_scope(config),
            exchange_name="binance",
            config=config,
        )
    before = len([item for item in caplog.records if item.name == "orders"])
    await executor.execute(operation)
    assert len([item for item in caplog.records if item.name == "orders"]) == before
    assert len(client.calls) == 1
    assert "credential-that-must-not-appear" not in caplog.text


@pytest.mark.asyncio
async def test_failed_accounting_does_not_log_committed_fill(env, monkeypatch, caplog):
    import logging

    adapter, *_ = env
    operation = await prepared(env)
    monkeypatch.setattr(logging.getLogger("orders"), "propagate", True)
    caplog.set_level(logging.INFO, logger="orders")
    monkeypatch.setattr(
        model.AccumulationFillCheckpoint,
        "update_or_create",
        AsyncMock(side_effect=OperationalError("disk failure")),
    )
    with pytest.raises(OperationalError):
        await AccumulationBuyExecutor(adapter).execute(operation)
    assert not any(
        "Order fill persisted" in record.getMessage() for record in caplog.records
    )
    assert not await model.AccumulationFillCheckpoint.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("fee_columns", [False, True])
async def test_csv_purchase_history_keeps_declared_base_and_native_buy_separate(
    env, monkeypatch, fee_columns
):
    from service.accumulation.csv_accounting import declared_purchase_history
    from service.ledger import Trades

    service, _ = await _entry_service(env, monkeypatch)
    env[1].balance["free"]["BTC"] = "5"
    # The four-column format is gone (MSV 6.3.0.0); unknown fees are now
    # declared with blank fee cells in the fee-aware format.
    header = "date;symbol;price;amount;fee;fee_currency"
    row = "1970-01-02;BTC/USDC;60;1" + (";0.1;USDC" if fee_columns else ";;")
    await service.csv(header + "\n" + row)
    holding = await model.OpenTrades.get()
    history = await declared_purchase_history(holding.deal_id)
    assert history["declaration_status"] == "available"
    declared = history["declared_purchases"]
    assert len(declared) == 1
    assert declared[0]["provenance"] == "csv_declaration"
    assert declared[0]["price"] == "60"
    assert declared[0]["amount"] == "1"
    assert Decimal(declared[0]["ordersize"]) == Decimal("60.1" if fee_columns else "60")
    assert declared[0]["fees_known"] == fee_columns
    # CSV imports stay declarations, never invented exchange execution rows.
    assert await Trades().get_trade_executions(holding.deal_id) == []
    from uuid import uuid4

    assert (await declared_purchase_history(str(uuid4())))["declared_purchases"] == []
    assert (await declared_purchase_history("bad-deal"))["declared_purchases"] == []

    receipt = await model.AccumulationLifecycleOperation.get(action="activate")
    original = receipt.request_json
    request = json.loads(original)
    request["imported_inventory"]["entries"][0][1] = "999"
    receipt.request_json = json.dumps(request)
    await receipt.save()
    invalid = await declared_purchase_history(holding.deal_id)
    assert invalid == {"declared_purchases": [], "declaration_status": "unavailable"}
    # A subsequent deal cannot borrow the unchanged receipt from the older cycle.
    await model.OpenTrades.filter(id=holding.id).update(deal_id=str(uuid4()))
    assert (await declared_purchase_history((await model.OpenTrades.get()).deal_id))[
        "declared_purchases"
    ] == []


@pytest.mark.asyncio
async def test_csv_history_accepts_large_valid_declaration_without_status_payload_growth(
    env, monkeypatch
):
    from dataclasses import replace

    import service.accumulation.csv_accounting as csv_accounting
    from service.accumulation.csv_accounting import (
        csv_inventory_origins,
        declared_purchase_history,
    )
    from service.accumulation.imports import AccumulationImport

    service, _ = await _entry_service(env, monkeypatch)
    env[1].balance["free"]["BTC"] = "5"
    await service.csv(
        "date;symbol;price;amount;fee;fee_currency;amount_type\n1970-01-02;BTC/USDC;60;1;;;net"
    )
    holding = await model.OpenTrades.get()
    origins = await csv_inventory_origins(None, deal_id=holding.deal_id)
    key, origin = next(iter(origins.items()))
    declaration = AccumulationImport.from_dict(
        {
            "symbol": "BTC/USDC",
            "entries": [
                (86400000 + index, "1", "1", None, None, "net", None)
                for index in range(10000)
            ],
            "quantity": "10000",
            "cost": "10000",
        }
    )
    monkeypatch.setattr(
        csv_accounting,
        "csv_inventory_origins",
        AsyncMock(return_value={key: replace(origin, declaration=declaration)}),
    )
    history = await declared_purchase_history(holding.deal_id)
    assert len(history["declared_purchases"]) == 10000
    assert history["declared_purchases"][-1]["timestamp"] == "86409999"


@pytest.mark.asyncio
async def test_csv_origin_query_requires_exact_adopted_deal_not_substring_receipt_match(
    env, monkeypatch
):
    from uuid import uuid4

    from service.accumulation.csv_accounting import declared_purchase_history

    service, _ = await _entry_service(env, monkeypatch)
    env[1].balance["free"]["BTC"] = "5"
    await service.csv(
        "date;symbol;price;amount;fee;fee_currency;amount_type\n1970-01-02;BTC/USDC;60;1;;;net"
    )
    receipt = await model.AccumulationLifecycleOperation.get(action="activate")
    request = json.loads(receipt.request_json)
    other_deal = str(uuid4())
    request["note"] = other_deal
    receipt.request_json = json.dumps(request)
    await receipt.save()
    result = await declared_purchase_history(other_deal)
    assert result["declared_purchases"] == []


@pytest.mark.asyncio
async def test_exchange_timeframe_drives_candles_rebase_and_priority_without_hourly_buys(
    env, monkeypatch
):
    from service.marketdata.data_timeframes import timeframe_to_milliseconds

    adapter, client, clock, config, *_ = env
    # Four-hour warmup needs more than the hourly fixture's 600-hour history.
    clock[0] += 2400 * HOUR
    activation, _ = await setup_activation(env)
    calls = []

    async def history(_config, _symbol, timeframe, **kwargs):
        calls.append(timeframe)
        interval = timeframe_to_milliseconds(timeframe)
        close = clock[0] // interval * interval
        count = kwargs["max_candles"]
        rows = [
            [close - (count - i) * interval, "98", "100", "98", "98", "1"]
            for i in range(count)
        ]
        rows[-1] = [close - interval, "98", "98", "59", "60", "1"]
        return rows

    monkeypatch.setattr(
        adapter.exchange,
        "get_history_for_symbol_batched",
        AsyncMock(side_effect=history),
    )
    runtime = AccumulationRuntime(adapter)
    assert await runtime.startup()
    old_epoch = (await model.AccumulationActivation.get()).observation_epoch
    config["timeframe"] = "4h"
    await runtime.tick()
    await activation.refresh_from_db()
    assert activation.observation_epoch > old_epoch
    context = await load_accumulation_context(
        str(activation.id), activation.account_scope
    )
    assert context.observations["timeframe"] == "4h"
    assert not client.calls
    calls.clear()
    clock[0] += HOUR
    runtime.notify(activation.symbol)
    await runtime.tick()
    assert not client.calls
    assert all(value == "4h" for value in calls)
    clock[0] += 3 * HOUR
    await runtime.tick()
    clock[0] += 5000
    await runtime.tick()
    assert len(client.calls) == 1
    assert calls and all(value == "4h" for value in calls)
    intent = await model.PlacementIntent.get()
    policy = json.loads(json.loads(intent.request_json)["metadata_json"])[
        "accumulation"
    ]
    assert policy["timeframe"] == "4h"
    assert policy["sizing_policy"] == "fresh_decline_v1"
    execution = await model.TradeExecutions.get()
    assert execution.timeframe == "4h"
    assert (
        json.loads(execution.metadata_json)["accumulation"]["sizing_policy"]
        == "fresh_decline_v1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["legacy_policy", "timeframe"])
async def test_unsubmitted_old_sizing_or_timeframe_cannot_place_after_policy_change(
    env, changed
):
    adapter, client, _, config, *_ = env
    operation = await prepared(env)
    row = await model.PlacementIntent.get(operation_id=operation)
    if changed == "legacy_policy":
        request = json.loads(row.request_json)
        metadata = json.loads(request["metadata_json"])
        metadata["accumulation"].pop("sizing_policy")
        request["metadata_json"] = json.dumps(metadata)
        row.request_json = json.dumps(request)
        await row.save()
    else:
        config["timeframe"] = "4h"
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.reason == "WAIT_STATE"
    assert not client.calls
    await row.refresh_from_db()
    assert row.state == "rejected"


@pytest.mark.asyncio
async def test_small_fresh_drop_below_old_peak_does_not_place_maximum_buy(
    env, monkeypatch
):
    adapter, client, clock, *_ = env

    async def history(*args, **kwargs):
        count = kwargs["max_candles"]
        close = clock[0] // HOUR * HOUR
        rows = [
            [close - (count - i) * HOUR, "98", "100", "98", "98", "1"]
            for i in range(count)
        ]
        rows[-2] = [close - 2 * HOUR, "98", "98", "59", "61", "1"]
        rows[-1] = [close - HOUR, "61", "62", "59", "60", "1"]
        return rows

    monkeypatch.setattr(
        adapter.exchange,
        "get_history_for_symbol_batched",
        AsyncMock(side_effect=history),
    )
    operation = await prepared(env)
    intent = await model.PlacementIntent.get(operation_id=operation)
    # Old peak sizing requested roughly 200 from this 1000-quote wallet.
    # The new decline is only 61 -> 60, so request and real fill stay near 2%.
    assert Decimal("19") < Decimal(str(intent.requested_quote)) <= Decimal("20")
    result = await AccumulationBuyExecutor(adapter).execute(operation)
    assert result.state == "completed"
    checkpoint = await model.AccumulationFillCheckpoint.get()
    assert Decimal("19") < Decimal(checkpoint.quote_cost) <= Decimal("20")
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_runtime_failure_logs_are_sanitized_coalesced_and_recover(caplog):
    import logging as std_logging
    from types import SimpleNamespace
    from unittest.mock import Mock

    from service.accumulation.runtime import AccumulationRuntime

    adapter = Mock()
    adapter.account_scope = AsyncMock(return_value="account")
    runtime = AccumulationRuntime(adapter)
    activation = SimpleNamespace(id="activation", symbol="BTC/USDC")
    with caplog.at_level(std_logging.INFO, logger="accumulation"):
        error = ccxt.NetworkError("secret-key=credential / signed request payload")
        runtime.lifecycle.rebase_enabled = AsyncMock(
            side_effect=[error, error, None, error]
        )
        assert not await runtime._rebase(activation)
        assert not await runtime._rebase(activation)
        assert await runtime._rebase(activation)
        assert not await runtime._rebase(activation)
    assert [r.levelname for r in caplog.records if r.name == "accumulation"] == [
        "WARNING",
        "INFO",
        "WARNING",
    ]
    assert "NetworkError" in caplog.text
    assert "credential" not in caplog.text
    assert "secret-key" not in caplog.text


@pytest.mark.asyncio
async def test_runtime_failure_log_names_state_error_invariant(caplog):
    """Our own invariant failures name the invariant, not just the exception class.

    An :class:`AccumulationStateError` message is static, non-secret diagnostic
    text, so the failure line includes it and the WARNING reads as a self-explanatory
    symptom. Coalescence is preserved: a repeat with the same (wait, class)
    fingerprint logs nothing, so a stuck symbol never spams one line per tick.
    """
    import logging as std_logging
    from unittest.mock import Mock

    from service.accumulation.runtime import AccumulationRuntime

    adapter = Mock()
    adapter.account_scope = AsyncMock(return_value="account")
    runtime = AccumulationRuntime(adapter)
    message = "Pinned strategy identity does not match."
    with caplog.at_level(std_logging.INFO, logger="accumulation"):
        runtime._failed(
            "BTC/USDC", "evaluation", "WAIT_DATA", AccumulationStateError(message)
        )
        runtime._failed(
            "BTC/USDC", "evaluation", "WAIT_DATA", AccumulationStateError(message)
        )
    records = [r for r in caplog.records if r.name == "accumulation"]
    assert [r.levelname for r in records] == ["WARNING"]
    assert "AccumulationStateError" in caplog.text
    assert "Pinned strategy identity does not match." in caplog.text
    assert "symbol=BTC/USDC" in caplog.text
    assert "stage=evaluation" in caplog.text
    assert "wait=WAIT_DATA" in caplog.text
    assert runtime.status["BTC/USDC"] == "WAIT_DATA"


@pytest.mark.asyncio
async def test_runtime_failure_log_keeps_exchange_payloads_redacted(caplog):
    """Exchange/timeout/OSError failures stay type-only; the message never leaks.

    This pins the redaction contract on the changed line: a non-
    AccumulationStateError carries no stringified payload into the log, even
    though its type name is still enough to triage the failure.
    """
    import logging as std_logging
    from unittest.mock import Mock

    from service.accumulation.runtime import AccumulationRuntime

    adapter = Mock()
    adapter.account_scope = AsyncMock(return_value="account")
    runtime = AccumulationRuntime(adapter)
    with caplog.at_level(std_logging.INFO, logger="accumulation"):
        runtime._failed(
            "BTC/USDC",
            "evaluation",
            "WAIT_DATA",
            ccxt.NetworkError("api_key=SECRET nonce=42 signed request payload"),
        )
    records = [r for r in caplog.records if r.name == "accumulation"]
    assert [r.levelname for r in records] == ["WARNING"]
    assert "NetworkError" in caplog.text
    assert "api_key=SECRET" not in caplog.text
    assert "nonce=42" not in caplog.text
    assert "request payload" not in caplog.text
    assert runtime.status["BTC/USDC"] == "WAIT_DATA"
