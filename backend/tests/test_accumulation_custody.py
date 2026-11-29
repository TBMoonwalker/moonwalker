"""Hardware-wallet custody verification and regression coverage.

Design record: docs/designs/accumulation-hardware-wallet-custody.md
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import ccxt.async_support as ccxt
import model
import pytest
import pytest_asyncio
from service.accumulation.accounting import persist_accumulation_order
from service.accumulation.commands import (
    AccumulationCommand,
    AccumulationCommandResult,
)
from service.accumulation.contracts import (
    OFF_EXCHANGE_CUSTODY_ACTIVE,
    AccumulationStateError,
)
from service.accumulation.custody import (
    CUSTODY_FINALITY_HORIZON_MS,
    CUSTODY_POLL_MS,
    AccumulationCustodyBlockedError,
    AccumulationCustodyDetector,
)
from service.accumulation.exchange import (
    AccumulationExchangeAdapter,
    AccumulationSaleInputs,
)
from service.accumulation.execution import AccumulationExecutionResult
from service.accumulation.lifecycle import AccumulationLifecycleService
from service.accumulation.movements import (
    MOVEMENT_IN,
    MOVEMENT_OUT,
    STATUS_FAILED,
    STATUS_FINAL,
    STATUS_PENDING,
    AccountMovement,
    normalize_movements,
)
from service.accumulation.performance import accumulation_performance
from service.accumulation.runtime import AccumulationRuntime
from service.accumulation.sales import AccumulationCommandExecutor
from service.lifecycle_mutation import LifecycleMutationCoordinator
from service.placement_intents import PlacementIntentService, PlacementIntentState
from service.trading_maintenance import TradingMaintenanceBarrier
from tortoise import Tortoise


@pytest_asyncio.fixture
async def custody_db(tmp_path, monkeypatch):
    url = f"sqlite://{tmp_path / 'custody.sqlite'}"
    await Tortoise.init(db_url=url, modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    coordinator = LifecycleMutationCoordinator(TradingMaintenanceBarrier())
    for module in (
        "accumulation.accounting",
        "accumulation.lifecycle",
        "accumulation.repair",
        "accumulation.account_rebind",
    ):
        monkeypatch.setattr(
            f"service.{module}.lifecycle_mutation_coordinator", coordinator
        )
    yield url
    await Tortoise.close_connections()


async def _buy():
    version = await model.StrategyVersion.create(
        strategy_slug="accumulation",
        version=1,
        ir_json="{}",
        validation_json="{}",
        explanation="fixture",
    )
    activation = await model.AccumulationActivation.create(
        symbol="BTC/USDC",
        account_scope="account-1",
        state="enabled",
        explicitly_paused=False,
        strategy_version=version,
    )
    opportunity = await model.AccumulationOpportunity.create(
        activation=activation,
        generation=activation.generation,
        strategy_version=version,
        observation_epoch=0,
        signal_close_ms=1000,
        expires_at_ms=int(
            (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000
        ),
        signal_price="97",
        signal_atr="2",
        unresolved_slot=activation.id,
    )
    placement = await model.PlacementIntent.create(
        operation_id="buy-1",
        symbol="BTC/USDC",
        exchange_name="binance",
        exchange_order_id="exchange-buy-1",
        side="buy",
        action="buy",
        order_type="market",
        state="accepted",
        reserved_quote=1000,
    )
    await model.AccumulationAttempt.create(opportunity=opportunity, placement=placement)
    return activation


def _order(*, filled="10", cost="100", status="closed", fees=None, side="buy"):
    return {
        "id": f"exchange-{side}-1",
        "symbol": "BTC/USDC",
        "side": side,
        "filled": filled,
        "cost": cost,
        "status": status,
        "timestamp": 2000,
        "fees": [{"currency": "USDC", "cost": "0"}] if fees is None else fees,
    }


async def _persist(order, operation_id="buy-1"):
    return await persist_accumulation_order(
        operation_id,
        order,
        account_scope="account-1",
        exchange_name="binance",
        config={"exchange": "binance"},
    )


async def _complete(operation_id="buy-1"):
    await PlacementIntentService().transition(
        operation_id, PlacementIntentState.COMPLETED
    )


def _performance_adapter(balance):
    """Performance adapter whose balance reads are spied but never required."""
    return SimpleNamespace(
        config=lambda: {"exchange": "binance"},
        account_scope=AsyncMock(return_value="account-1"),
        clock_ms=lambda: 1000,
        mark_quotes=AsyncMock(
            return_value={"BTC/USDC": {"bid": "12", "observed_at_ms": 1000}}
        ),
        fetch_balance=AsyncMock(return_value=balance),
    )


@pytest.mark.asyncio
async def test_valuation_is_independent_of_the_live_balance(custody_db):
    """Premise #1: a custody move must not move the recorded numbers.

    The operator may withdraw the entire position to a hardware wallet. The
    live exchange balance then drops to zero while the recorded position,
    average cost, valuation and uPNL must be byte-identical, because they are
    derived from the bot's own fills, never from the live balance.
    """
    await _buy()
    await _persist(_order(fees=[{"currency": "USDC", "cost": "1"}]))
    await _complete()

    before_adapter = _performance_adapter({})
    baseline = await accumulation_performance(before_adapter)
    assert baseline["complete"]
    group = baseline["by_quote"][0]
    holding = baseline["holdings"][0]
    # Ledger-derived expectations (quantity 10 bought for 100 + 1 fee).
    assert Decimal(holding["quantity"]) == 10
    assert Decimal(holding["remaining_cost"]) == 101
    assert Decimal(holding["average_cost"]) == Decimal("10.1")
    assert Decimal(holding["market_value"]) == 120
    assert Decimal(group["unrealized"]) == 19
    assert Decimal(group["realized"]) == 0
    assert Decimal(group["total_return"]) == 19

    # The operator has swept the whole position into a wallet: the venue
    # balance for the base asset is now zero.
    swept_adapter = _performance_adapter(
        {"BTC": {"total": "0", "free": "0", "used": "0"}}
    )
    after = await accumulation_performance(swept_adapter)
    # The entire performance snapshot is identical: position, average cost,
    # valuation and uPNL all survive the move.
    assert after == baseline

    # Structural proof: the valuation path never reads the live balance.
    before_adapter.fetch_balance.assert_not_awaited()
    swept_adapter.fetch_balance.assert_not_awaited()


def _entry(
    *,
    movement_id="1",
    direction=MOVEMENT_OUT,
    status=STATUS_PENDING,
    raw_status=None,
    amount="1",
    fee=None,
    fee_currency="BTC",
    internal=None,
    transfer_type=None,
    txid=None,
    info_txid=None,
    timestamp=1_700_000_000_000,
    currency="BTC",
):
    """Build a ccxt-shaped unified withdrawal/deposit entry."""
    info = {}
    if raw_status is not None:
        info["status"] = raw_status
    if transfer_type is not None:
        info["transferType"] = transfer_type
    if info_txid is not None:
        info["txId"] = info_txid
    entry = {
        "id": movement_id,
        "txid": txid,
        "timestamp": timestamp,
        "currency": currency,
        "amount": amount,
        "status": status,
        "internal": internal,
        "info": info,
    }
    if fee is not None:
        entry["fee"] = {"currency": fee_currency, "cost": fee}
    return entry, direction


def test_binance_status_vocabularies_are_pinned_from_the_raw_payload():
    """The unified status is untrusted; the raw numeric code decides."""
    cases = [
        # (raw status, expected) for withdrawals, then deposits.
        ("6", STATUS_FINAL),  # withdrawal success
        ("5", STATUS_FAILED),  # withdrawal failed
        ("4", STATUS_FAILED),  # withdrawal canceled (ccxt unified says pending!)
        ("3", STATUS_PENDING),  # waiting for arrival
        ("2", STATUS_PENDING),  # waiting for your confirmation
        ("1", STATUS_PENDING),  # confirming
        ("0", STATUS_PENDING),  # email sent
    ]
    for raw_status, expected in cases:
        entry, _ = _entry(raw_status=raw_status)
        assert normalize_movements("binance", [(entry, MOVEMENT_OUT)])[0].status == (
            expected
        ), raw_status
    deposit_cases = [
        ("6", STATUS_FINAL),  # confirmed
        ("7", STATUS_FAILED),  # failed
        ("1", STATUS_PENDING),  # confirming (ccxt unified says ok!)
        ("0", STATUS_PENDING),  # email sent
    ]
    for raw_status, expected in deposit_cases:
        entry, _ = _entry(raw_status=raw_status)
        assert normalize_movements("binance", [(entry, MOVEMENT_IN)])[0].status == (
            expected
        ), raw_status
    # An unknown code fails safe to pending, never final.
    entry, _ = _entry(raw_status="9")
    assert normalize_movements("binance", [(entry, MOVEMENT_OUT)])[0].status == (
        STATUS_PENDING
    )


def test_text_status_vocabularies_fail_safe_to_pending():
    for raw_status, expected in [
        ("Withdraw Success", STATUS_FINAL),
        ("success", STATUS_FINAL),
        ("Withdraw Failed", STATUS_FAILED),
        ("canceled", STATUS_FAILED),
        ("Pending", STATUS_PENDING),
        ("Confirming", STATUS_PENDING),
        ("A Brand New Status", STATUS_PENDING),
        (None, STATUS_PENDING),
    ]:
        entry, _ = _entry(raw_status=raw_status)
        assert normalize_movements("bybit", [(entry, MOVEMENT_OUT)])[0].status == (
            expected
        ), raw_status


def test_internal_transfers_are_classified_before_direction():
    """Sign-based direction must never count an on-exchange transfer."""
    # Record amounts are positive magnitudes; direction comes from the record
    # kind, so classification must not rely on a sign.
    # Unified internal flag (Binance transferType != 0).
    entry, _ = _entry(internal=True)
    assert normalize_movements("binance", [(entry, MOVEMENT_OUT)])[0].internal is True
    # Raw transferType without the unified flag.
    entry, _ = _entry(transfer_type=1)
    assert normalize_movements("binance", [(entry, MOVEMENT_OUT)])[0].internal is True
    # The "Internal transfer" txid prefix (raw info, before ccxt strips it).
    entry, _ = _entry(info_txid="Internal transfer 513766279")
    assert normalize_movements("binance", [(entry, MOVEMENT_OUT)])[0].internal is True
    # A negative amount is not movement evidence and is dropped, never counted.
    entry, _ = _entry(amount="-5")
    assert normalize_movements("binance", [(entry, MOVEMENT_OUT)]) == []
    # Ordinary external movement.
    entry, _ = _entry(amount="5")
    assert normalize_movements("binance", [(entry, MOVEMENT_OUT)])[0].internal is False


def test_fee_is_attributed_only_in_the_base_asset():
    entry, _ = _entry(fee="0.0001")
    assert normalize_movements("binance", [(entry, MOVEMENT_OUT)])[0].fee == "0.0001"
    entry, _ = _entry(fee="2", fee_currency="USDT")
    assert normalize_movements("binance", [(entry, MOVEMENT_OUT)])[0].fee == "0"
    entry, _ = _entry()
    assert normalize_movements("binance", [(entry, MOVEMENT_OUT)])[0].fee == "0"


def test_unusable_movement_evidence_is_dropped_never_guessed():
    entries = [
        _entry(movement_id="")[0],
        _entry(amount="oops")[0],
        _entry()[0] | {"timestamp": None},
        _entry()[0] | {"currency": None},
        "not-a-dict",
    ]
    assert (
        normalize_movements("binance", [(entry, MOVEMENT_OUT) for entry in entries])
        == []
    )
    usable, _ = _entry(txid="chain-tx")
    movement = normalize_movements("binance", [(usable, MOVEMENT_OUT)])[0]
    assert movement.txid == "chain-tx"
    assert movement.venue == "binance"
    assert movement.observed_at_ms == 1_700_000_000_000
    assert movement.raw is usable


MUTATING_CCXT_METHODS = frozenset(
    {
        "withdraw",
        "create_order",
        "create_orders",
        "cancel_order",
        "cancel_orders",
        "cancel_all_orders",
        "edit_order",
        "post_order",
        "transfer",
        "transfer_funds",
        "create_transfer",
        "create_deposit",
        "create_withdrawal",
        "create_deposit_address",
        "create_deposit_request",
        "load_funds",
        "set_leverage",
        "set_margin_mode",
        "set_position_mode",
    }
)

CUSTODY_MODULES = (
    "service/accumulation/movements.py",
    "service/accumulation/exchange.py",
    "service/accumulation/custody.py",
)


def _called_and_imported_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
        elif isinstance(node, ast.Import):
            names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names)
    return names


def test_custody_path_is_read_only_by_construction():
    """No capital-mutating ccxt method is callable from the custody path."""
    backend = Path(__file__).resolve().parents[1]
    for relative in CUSTODY_MODULES:
        path = backend / relative
        if not path.exists():
            continue  # custody.py lands with the detector; then it is scanned.
        offenders = _called_and_imported_names(path) & MUTATING_CCXT_METHODS
        assert not offenders, f"{relative}: {sorted(offenders)}"


def _fake_client(withdrawals=None, deposits=None, *, has=None, raises=None):
    withdraw = AsyncMock(return_value=withdrawals or [])
    if raises is not None:
        withdraw.side_effect = raises
    return SimpleNamespace(
        id="binance",
        has=has
        if has is not None
        else {"fetchWithdrawals": True, "fetchDeposits": True},
        markets={"BTC/USDC": {"spot": True, "active": True, "symbol": "BTC/USDC"}},
        fetch_withdrawals=withdraw,
        fetch_deposits=AsyncMock(return_value=deposits or []),
    )


def _adapter_with_client(monkeypatch, client):
    adapter = AccumulationExchangeAdapter(
        lambda: {"exchange": "binance", "currency": "USDC"}
    )
    monkeypatch.setattr(
        adapter, "_client", AsyncMock(return_value=client), raising=False
    )
    return adapter


@pytest.mark.asyncio
async def test_account_movements_seam_normalizes_both_directions(monkeypatch):
    withdrawal, _ = _entry(
        movement_id="w1",
        raw_status=6,
        amount="2",
        fee="0.0001",
        txid="chain-out",
    )
    deposit, _ = _entry(
        movement_id="d1",
        direction=MOVEMENT_IN,
        raw_status=6,
        amount="2",
        txid="chain-in",
    )
    client = _fake_client(withdrawals=[withdrawal], deposits=[deposit])
    adapter = _adapter_with_client(monkeypatch, client)
    movements = await adapter.account_movements({"exchange": "binance"}, "BTC/USDC", 0)
    assert [(m.direction, m.movement_id) for m in movements] == [
        ("out", "w1"),
        ("in", "d1"),
    ]
    assert all(m.status == STATUS_FINAL for m in movements)
    assert client.fetch_withdrawals.await_count == 1
    assert client.fetch_deposits.await_count == 1


@pytest.mark.asyncio
async def test_account_movements_rejects_a_capability_less_venue(monkeypatch):
    client = _fake_client(has={})
    adapter = _adapter_with_client(monkeypatch, client)
    with pytest.raises(AccumulationStateError):
        await adapter.account_movements({"exchange": "binance"}, "BTC/USDC", 0)
    client.fetch_withdrawals.assert_not_awaited()
    client.fetch_deposits.assert_not_awaited()


@pytest.mark.asyncio
async def test_capability_probe_returns_false_only_on_capability_refusal(monkeypatch):
    # Missing method: capability refusal, no API call.
    client = _fake_client(has={})
    adapter = _adapter_with_client(monkeypatch, client)
    assert (
        await adapter.movement_capability({"exchange": "binance"}, "BTC/USDC") is False
    )
    client.fetch_withdrawals.assert_not_awaited()

    # NotSupported answer (the binance fetch_ledger-style trap): capability refusal.
    client = _fake_client(raises=ccxt.NotSupported("venue refuses withdrawals"))
    adapter = _adapter_with_client(monkeypatch, client)
    assert (
        await adapter.movement_capability({"exchange": "binance"}, "BTC/USDC") is False
    )

    # A transport error is not a capability refusal: it must propagate.
    client = _fake_client(raises=ccxt.NetworkError("down"))
    adapter = _adapter_with_client(monkeypatch, client)
    with pytest.raises(ccxt.NetworkError):
        await adapter.movement_capability({"exchange": "binance"}, "BTC/USDC")

    # A normal answer: capability present.
    client = _fake_client(withdrawals=[_entry(raw_status=6)[0]])
    adapter = _adapter_with_client(monkeypatch, client)
    assert (
        await adapter.movement_capability({"exchange": "binance"}, "BTC/USDC") is True
    )


# ---------------------------------------------------------------------------
# Custody detector: debounce, latch, revert, clear, cross-check
# ---------------------------------------------------------------------------

T0 = 1_700_000_000_000
HORIZON = CUSTODY_FINALITY_HORIZON_MS
MINUTE = 60 * 1_000
CONFIG = {"dry_run": False, "market": "spot", "exchange": "binance"}


def _movement(
    movement_id="m1",
    direction=MOVEMENT_OUT,
    status=STATUS_FINAL,
    amount="1.5",
    fee="0",
    internal=False,
    txid="chain-tx-1",
    observed_at_ms=T0 - 10 * MINUTE,
):
    """One normalized base-asset movement as the adapter would deliver it."""
    return AccountMovement(
        venue="binance",
        direction=direction,
        status=status,
        amount=amount,
        fee=fee,
        movement_id=movement_id,
        txid=txid,
        internal=internal,
        observed_at_ms=observed_at_ms,
    )


def _detector_adapter(
    *,
    scope="account-1",
    capability=True,
    movements=(),
    balance=("0", "0", "0.00000001"),
    fee_default=None,
):
    """Stateful fake of the adapter surface the detector consumes."""
    state = {
        "now": T0,
        "scope": scope,
        "capability": capability,
        "movements": list(movements),
        "balance": balance,
        "fee_default": fee_default,
    }
    adapter = SimpleNamespace(
        clock_ms=lambda: state["now"],
        account_scope=AsyncMock(side_effect=lambda *args: state["scope"]),
        movement_capability=AsyncMock(side_effect=lambda *args: state["capability"]),
        account_movements=AsyncMock(side_effect=lambda *args: list(state["movements"])),
        custody_balance=AsyncMock(side_effect=lambda *args: state["balance"]),
        custody_fee_default=AsyncMock(side_effect=lambda *args: state["fee_default"]),
    )
    return adapter, state


async def _activation(state="enabled", scope="account-1", holding_quantity=None):
    version = await model.StrategyVersion.create(
        strategy_slug="accumulation",
        version=1,
        ir_json="{}",
        validation_json="{}",
        explanation="fixture",
    )
    activation = await model.AccumulationActivation.create(
        symbol="BTC/USDC",
        account_scope=scope,
        state=state,
        explicitly_paused=False,
        strategy_version=version,
    )
    if holding_quantity is not None:
        holding = await model.OpenTrades.create(
            symbol="BTC/USDC",
            lifecycle_mode="accumulation",
            accumulation_net_quantity=holding_quantity,
        )
        activation.holding_id = holding.id
        await activation.save()
    return activation


def _spy_notifications(monkeypatch):
    notify = AsyncMock()
    monkeypatch.setattr(
        "service.accumulation.custody.notify_accumulation_custody", notify
    )
    return notify


@pytest.mark.asyncio
async def test_final_withdrawal_latches_after_the_debounce_horizon(
    custody_db, monkeypatch
):
    """Detect: a final withdrawal latches only after the 60-minute horizon."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    adapter, state = _detector_adapter(
        movements=[_movement(amount="1.5", fee="0.0003")], fee_default="0.0003"
    )
    detector = AccumulationCustodyDetector(adapter)

    first = await detector.observe(activation, CONFIG)
    assert first is not None and first.capability
    assert first.latched is False
    assert first.off_exchange_base == "0"
    assert first.state == "none"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.dust_tolerance == "0.0003"
    assert (
        await model.AccumulationLifecycleOperation.filter(activation=activation).count()
        == 0
    )
    notify.assert_not_awaited()

    state["now"] = T0 + HORIZON
    second = await detector.observe(activation, CONFIG)
    assert second.latched is True
    assert second.off_exchange_base == "1.5"
    assert second.state == "active"
    assert second.latched_since_ms == T0 + HORIZON
    assert second.custody_fee_base == "0.0003"
    audit = await model.AccumulationLifecycleOperation.filter(
        activation=activation, action="custody_move"
    ).first()
    assert audit.status == "applied"
    assert audit.reason == "custody_latched"
    assert audit.requested_quantity == "1.5"
    assert [call.args[0]["kind"] for call in notify.await_args_list] == ["latched"]
    assert "1.5" in notify.await_args_list[0].args[0]["message"]


@pytest.mark.asyncio
async def test_pending_or_failed_move_never_latches(custody_db, monkeypatch):
    """A pending move that fails inside or after the horizon never counts."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    adapter, state = _detector_adapter(
        movements=[_movement(status=STATUS_PENDING)], fee_default="0.0003"
    )
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False

    state["now"] = T0 + 2 * HORIZON
    state["movements"] = [_movement(status=STATUS_FAILED)]
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"
    assert (
        await model.AccumulationLifecycleOperation.filter(activation=activation).count()
        == 0
    )
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_final_move_that_fails_before_debounce_never_latches(custody_db):
    """R1-2: a final status that reverses inside the window never latches."""
    activation = await _activation()
    adapter, state = _detector_adapter(movements=[_movement()], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False

    state["now"] = T0 + 30 * MINUTE
    state["movements"] = [_movement(status=STATUS_FAILED)]
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"
    assert (
        await model.AccumulationLifecycleOperation.filter(activation=activation).count()
        == 0
    )


@pytest.mark.asyncio
async def test_counted_move_revert_releases_the_latch(custody_db, monkeypatch):
    """R1-2: a counted move that fails reverts the total and releases."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    adapter, state = _detector_adapter(
        movements=[_movement(amount="2")], fee_default="0.0003"
    )
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True

    state["now"] = T0 + HORIZON + 5 * MINUTE
    state["movements"] = [_movement(amount="2", status=STATUS_FAILED)]
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"
    reasons = [
        row.reason
        for row in await model.AccumulationLifecycleOperation.filter(
            activation=activation, action="custody_move"
        ).all()
    ]
    assert reasons == ["custody_latched", "custody_reverted"]
    assert [call.args[0]["kind"] for call in notify.await_args_list] == [
        "latched",
        "reverted",
    ]
    assert "custody released" in notify.await_args_list[1].args[0]["message"]


@pytest.mark.asyncio
async def test_final_deposit_returns_and_clears_custody(custody_db, monkeypatch):
    """A full return releases the latch; a fee-short return clears the residual."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    withdrawal = _movement(amount="1.5", fee="0.0003")
    adapter, state = _detector_adapter(movements=[withdrawal], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True

    # The operator returns the full amount minus the transfer fee.
    state["now"] = T0 + HORIZON + 2 * MINUTE
    state["movements"] = [
        withdrawal,
        _movement(movement_id="d1", direction=MOVEMENT_IN, amount="1.4997"),
    ]
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + 2 * HORIZON + 2 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"
    assert result.state == "none"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    # The residual is retained in the ledger as the cleared event, never
    # discarded, while the running total is reset to zero.
    ledger = json.loads(row.ledger_json)
    assert len(ledger) == 2
    assert all(entry["cleared"] is True for entry in ledger)
    reasons = [
        row.reason
        for row in await model.AccumulationLifecycleOperation.filter(
            activation=activation, action="custody_move"
        ).all()
    ]
    assert reasons == ["custody_latched", "custody_cleared"]
    assert [call.args[0]["kind"] for call in notify.await_args_list] == [
        "latched",
        "cleared",
    ]

    # The cleared residual cannot re-latch a subsequent move on its own, but
    # a new withdrawal starts a fresh cycle.
    new_withdrawal = _movement(
        movement_id="w2",
        amount="1",
        observed_at_ms=T0 + 2 * HORIZON + 4 * MINUTE,
    )
    state["movements"] = [withdrawal, new_withdrawal]
    state["now"] = T0 + 2 * HORIZON + 4 * MINUTE
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + 3 * HORIZON + 4 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "1"


@pytest.mark.asyncio
async def test_full_deposit_return_notifies_returned(custody_db, monkeypatch):
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    withdrawal = _movement(amount="1.5", fee="0.0003")
    deposit = _movement(movement_id="d1", direction=MOVEMENT_IN, amount="1.5")
    adapter, state = _detector_adapter(movements=[withdrawal], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + HORIZON + 2 * MINUTE
    state["movements"] = [withdrawal, deposit]
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + 2 * HORIZON + 2 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.off_exchange_base == "0"
    assert [call.args[0]["kind"] for call in notify.await_args_list] == [
        "latched",
        "returned",
    ]


@pytest.mark.asyncio
async def test_internal_transfers_are_recorded_but_never_latch(custody_db):
    """Funding<->trading or sub-account moves stay on the exchange."""
    activation = await _activation()
    internal = _movement(amount="5", internal=True)
    adapter, state = _detector_adapter(movements=[internal], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)
    state["now"] = T0 + 2 * HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    ledger = json.loads(row.ledger_json)
    assert len(ledger) == 1
    assert ledger[0]["internal"] is True
    assert ledger[0]["counted"] is False


@pytest.mark.asyncio
async def test_capability_less_venue_disables_detection(custody_db, monkeypatch):
    """D8/R1-8: no capability, no rows, no latch; re-probed each run."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    adapter, state = _detector_adapter(capability=False)
    detector = AccumulationCustodyDetector(adapter)

    first = await detector.observe(activation, CONFIG)
    assert first is not None and first.capability is False
    assert (
        await model.AccumulationCustody.filter(activation_id=activation.id).count() == 0
    )
    notify.assert_not_awaited()

    # Capability re-appears (venue restored or changed): detection resumes.
    state["capability"] = True
    state["now"] = T0 + CUSTODY_POLL_MS
    state["movements"] = [_movement(amount="1")]
    state["fee_default"] = "0.0003"
    second = await detector.observe(activation, CONFIG)
    assert second.capability is True
    assert (
        await model.AccumulationCustody.filter(activation_id=activation.id).count() == 1
    )


@pytest.mark.asyncio
async def test_dry_run_is_a_full_no_op(custody_db, monkeypatch):
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    adapter, _state = _detector_adapter(movements=[_movement()])
    detector = AccumulationCustodyDetector(adapter)
    config = dict(CONFIG, dry_run=True)
    assert await detector.observe(activation, config) is None
    assert (
        await model.AccumulationCustody.filter(activation_id=activation.id).count() == 0
    )
    adapter.account_scope.assert_not_awaited()
    adapter.account_movements.assert_not_awaited()
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_credential_change_resets_the_custody_row(custody_db):
    """A row observed under one credential never latches another account."""
    activation = await _activation()
    adapter, state = _detector_adapter(movements=[_movement(amount="2")])
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True

    # The operator revalidated the activation under new credentials.
    activation.account_scope = "account-2"
    await activation.save()
    state["scope"] = "account-2"
    state["movements"] = []
    state["now"] = T0 + HORIZON + CUSTODY_POLL_MS
    result = await detector.observe(activation, CONFIG)
    assert result is not None and result.latched is False
    assert result.off_exchange_base == "0"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.scope == "account-2"
    assert json.loads(row.ledger_json) == []


@pytest.mark.asyncio
async def test_stale_activation_scope_leaves_the_row_alone(custody_db):
    """No revalidation, no detector access: the row is untouched."""
    activation = await _activation()
    adapter, state = _detector_adapter(movements=[_movement(amount="2")])
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True

    state["scope"] = "rotated-key"
    state["now"] = T0 + HORIZON + CUSTODY_POLL_MS
    assert await detector.observe(activation, CONFIG) is None
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert Decimal(row.off_exchange_base) == 2


@pytest.mark.asyncio
async def test_aged_out_reversal_is_surfaced_never_silent(custody_db, monkeypatch):
    """R2-1: the cross-check backstop fires when coins return out of window.

    The venue no longer reports the move (aged out), the persisted final flag
    is trusted, and the latch stays held - but the mismatch is surfaced for
    reconcile, so the sell leg is never silently stranded.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    adapter, state = _detector_adapter(
        movements=[_movement(amount="10")],
        balance=("0", "0", "0.00000001"),
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False

    state["now"] = T0 + HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.cross_check is None  # coins are legitimately away
    assert [call.args[0]["kind"] for call in notify.await_args_list] == ["latched"]

    # The move ages out of the venue window and is never reported again;
    # then it reverses off-chain and the coins come back to the venue.
    state["movements"] = []
    state["balance"] = ("10", "0", "0.00000001")
    state["now"] = T0 + HORIZON + 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True  # still held: the safe direction
    assert result.cross_check == "venue_surplus"  # but surfaced, not silent
    assert [call.args[0]["kind"] for call in notify.await_args_list] == [
        "latched",
        "cross_check",
    ]

    # The same mismatch does not re-alert on the next cross-check.
    state["now"] += 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_surplus"
    assert len(notify.await_args_list) == 2


@pytest.mark.asyncio
async def test_cross_check_surfaces_a_venue_deficit(custody_db, monkeypatch):
    """Coins the venue no longer holds (a UI sale) are surfaced too."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    adapter, state = _detector_adapter(
        movements=[_movement(amount="4")],
        balance=("4", "0", "0.00000001"),  # operator sold 2 on the UI
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.cross_check == "venue_deficit"
    assert any(call.args[0]["kind"] == "cross_check" for call in notify.await_args_list)


# ---------------------------------------------------------------------------
# Sell-leg latch: the single chokepoint and the drop semantics
# ---------------------------------------------------------------------------


def _sale_adapter(config, now_ms, scope="account-1"):
    return SimpleNamespace(
        config=lambda: dict(config),
        clock_ms=lambda: now_ms,
        account_scope=AsyncMock(return_value=scope),
        exchange=SimpleNamespace(),
        readiness=None,
    )


async def _pending_sale_operation(
    activation, action, *, requested_quantity=None, previous_operation_id=None
):
    request = {}
    if previous_operation_id is not None:
        request["previous_operation_id"] = previous_operation_id
    return await model.AccumulationLifecycleOperation.create(
        operation_id=f"{action}-1",
        activation=activation,
        action=action,
        request_json=json.dumps(request, sort_keys=True),
        status="pending",
        previous_state="enabled",
        previous_paused=False,
        result_state=activation.state,
        result_revision=activation.revision,
        requested_quantity=requested_quantity,
    )


async def _latched_custody(activation, off="10"):
    return await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base=off,
        dust_tolerance="0.0003",
        state="active",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["close", "retry_close", "sell_partial"])
async def test_no_sale_can_be_authorized_while_custody_is_active(custody_db, action):
    """R1-3: none of the three exit commands authorizes a sale while latched."""
    state = {
        "close": "closing",
        "retry_close": "closing",
        "sell_partial": "selling_partial",
    }[action]
    activation = await _activation(state=state, holding_quantity="10")
    if action == "retry_close":
        await model.AccumulationLifecycleOperation.create(
            operation_id="close-0",
            activation=activation,
            action="close",
            request_json="{}",
            status="continued",
            reason="explicit_close_retry",
            previous_state="enabled",
            previous_paused=False,
            result_state="closing",
            result_revision=activation.revision,
        )
    await _pending_sale_operation(
        activation,
        action,
        requested_quantity="5" if action == "sell_partial" else None,
        previous_operation_id="close-0" if action == "retry_close" else None,
    )
    await _latched_custody(activation)

    config = {"exchange": "binance", "currency": "USDC"}
    executor = AccumulationCommandExecutor(_sale_adapter(config, T0))
    inputs = AccumulationSaleInputs(amount="10", observed_at_ms=T0)
    with pytest.raises(AccumulationCustodyBlockedError):
        await executor._claim_sale(
            f"{action}-1", config, "10", activation.revision, inputs
        )
    assert not await model.PlacementIntent.exists()


@pytest.mark.asyncio
async def test_unlatched_sale_authorizes_normally(custody_db):
    activation = await _activation(state="closing", holding_quantity="10")
    await _pending_sale_operation(activation, "close")
    await _latched_custody(activation, off="0")

    config = {"exchange": "binance", "currency": "USDC"}
    executor = AccumulationCommandExecutor(_sale_adapter(config, T0))
    inputs = AccumulationSaleInputs(amount="10", observed_at_ms=T0)
    row = await executor._claim_sale(
        "close-1", config, "10", activation.revision, inputs
    )
    assert row is not None
    assert row.side == "sell"


@pytest.mark.asyncio
async def test_blocked_close_is_dropped_not_auto_resumed(custody_db):
    """D9: the pending command is rejected and the state rolled back."""
    activation = await _activation(state="closing", holding_quantity="10")
    await _pending_sale_operation(activation, "close")
    await _latched_custody(activation)

    config = {"exchange": "binance", "currency": "USDC"}
    executor = AccumulationCommandExecutor(_sale_adapter(config, T0))
    result = await executor._drop_sale_if_custody_blocked(
        "close-1", "account-1", "BTC/USDC"
    )
    assert result == AccumulationExecutionResult(
        "close-1", "rejected", "OFF_EXCHANGE_CUSTODY_ACTIVE"
    )
    await activation.refresh_from_db()
    assert activation.state == "enabled"
    assert activation.explicitly_paused is False
    assert activation.reason == "OFF_EXCHANGE_CUSTODY_ACTIVE"
    operation = await model.AccumulationLifecycleOperation.get(operation_id="close-1")
    assert operation.status == "rejected"
    assert operation.reason == "OFF_EXCHANGE_CUSTODY_ACTIVE"
    assert not await model.PlacementIntent.exists()


@pytest.mark.asyncio
async def test_dropped_retry_close_rolls_back_before_the_close_chain(custody_db):
    """A dropped retry_close must leave a re-issue-able activation, not a dead end."""
    activation = await _activation(state="closing", holding_quantity="10")
    await model.AccumulationLifecycleOperation.create(
        operation_id="close-0",
        activation=activation,
        action="close",
        request_json="{}",
        status="continued",
        reason="explicit_close_retry",
        previous_state="enabled",
        previous_paused=False,
        result_state="closing",
        result_revision=activation.revision,
    )
    await _pending_sale_operation(
        activation, "retry_close", previous_operation_id="close-0"
    )
    await _latched_custody(activation)

    config = {"exchange": "binance", "currency": "USDC"}
    executor = AccumulationCommandExecutor(_sale_adapter(config, T0))
    result = await executor._drop_sale_if_custody_blocked(
        "retry_close-1", "account-1", "BTC/USDC"
    )
    assert result == AccumulationExecutionResult(
        "retry_close-1", "rejected", "OFF_EXCHANGE_CUSTODY_ACTIVE"
    )
    await activation.refresh_from_db()
    assert activation.state == "enabled"  # re-issue-able, not stuck in "closing"
    operation = await model.AccumulationLifecycleOperation.get(
        operation_id="retry_close-1"
    )
    assert operation.status == "rejected"


@pytest.mark.asyncio
async def test_unlatched_sale_is_not_dropped(custody_db):
    activation = await _activation(state="closing", holding_quantity="10")
    await _pending_sale_operation(activation, "close")
    await _latched_custody(activation, off="0")

    config = {"exchange": "binance", "currency": "USDC"}
    executor = AccumulationCommandExecutor(_sale_adapter(config, T0))
    assert (
        await executor._drop_sale_if_custody_blocked("close-1", "account-1", "BTC/USDC")
        is None
    )
    await activation.refresh_from_db()
    assert activation.state == "closing"


# ---------------------------------------------------------------------------
# Custody transfer fees in the realized P&L
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custody_fee_is_recognized_in_realized_pnl_at_close(custody_db):
    """The accumulated transfer fee is an explicit cost line at close."""
    from service.accumulation.return_totals import record_return_delta
    from tortoise.transactions import in_transaction

    activation = await _activation(holding_quantity="10")
    await model.AccumulationReturnTotals.create(activation=activation)
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
    )
    inventory = SimpleNamespace(
        quantity="0", remaining_cost="0", basis_provenance="exchange_fills"
    )
    async with in_transaction() as connection:
        await record_return_delta(
            activation,
            inventory,
            {"quote_cost": "100", "allocated_basis": "90", "fees": {"USDC": "1"}},
            side="sell",
            timestamp_ms=T0,
            connection=connection,
        )
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    # Sell profit 100 - 1 (fee) - 90 (basis) - 0.0003 (custody transfer fee).
    assert Decimal(totals.realized_quote) == Decimal("8.9997")
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0"  # cycle reset, no double attribution


@pytest.mark.asyncio
async def test_partial_sell_does_not_recognize_the_custody_fee(custody_db):
    from service.accumulation.return_totals import record_return_delta
    from tortoise.transactions import in_transaction

    activation = await _activation(holding_quantity="10")
    await model.AccumulationReturnTotals.create(activation=activation)
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
    )
    inventory = SimpleNamespace(
        quantity="5", remaining_cost="45", basis_provenance="exchange_fills"
    )
    async with in_transaction() as connection:
        await record_return_delta(
            activation,
            inventory,
            {"quote_cost": "50", "allocated_basis": "45", "fees": {"USDC": "0.5"}},
            side="sell",
            timestamp_ms=T0,
            connection=connection,
        )
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    assert Decimal(totals.realized_quote) == Decimal("4.5")  # no custody fee yet
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0.0003"


# ---------------------------------------------------------------------------
# Submit-time rejection and the ARCHIVE_DUST gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_and_sell_partial_are_rejected_at_submit_time(custody_db):
    activation = await _activation(holding_quantity="10")
    await _latched_custody(activation)
    service = AccumulationLifecycleService(None)

    close_payload = {
        "symbol": "BTC/USDC",
        "action": "close",
        "operation_id": "close-1",
        "expected_revision": activation.revision,
    }
    result = await service.submit(close_payload, account_scope="account-1")
    assert result.status == "rejected"
    assert result.reason == OFF_EXCHANGE_CUSTODY_ACTIVE
    await activation.refresh_from_db()
    assert activation.state == "enabled"  # no state transition

    # The re-issued command sees the same gate until custody clears.
    await activation.refresh_from_db()
    retry_payload = dict(
        close_payload, operation_id="close-2", expected_revision=activation.revision
    )
    result = await service.submit(retry_payload, account_scope="account-1")
    assert result.status == "rejected"
    assert result.reason == OFF_EXCHANGE_CUSTODY_ACTIVE

    await model.AccumulationCustody.all().update(off_exchange_base="0")
    await activation.refresh_from_db()
    payload = {
        "symbol": "BTC/USDC",
        "action": "sell_partial",
        "operation_id": "sp-1",
        "expected_revision": activation.revision,
        "quantity": "5",
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "pending"
    await activation.refresh_from_db()
    assert activation.state == "selling_partial"


def _runtime_with_fake_adapter():
    adapter = SimpleNamespace(
        exchange=SimpleNamespace(),
        account_scope=AsyncMock(return_value="account-1"),
        readiness=None,
        config=lambda: {},
        clock_ms=lambda: T0,
    )
    return AccumulationRuntime(adapter)


@pytest.mark.asyncio
async def test_archive_dust_is_gated_while_custody_is_active(custody_db, monkeypatch):
    """Gap 1: the only non-sale teardown path cannot beat the latch."""
    archived = AsyncMock(
        return_value=AccumulationCommandResult(
            "dust-2", str(1), "applied", "stopped", 1, None
        )
    )
    monkeypatch.setattr("service.accumulation.dust.archive_accumulation_dust", archived)
    activation = await _activation(holding_quantity="10")
    await _latched_custody(activation, off="1")
    runtime = _runtime_with_fake_adapter()
    payload = {
        "symbol": "BTC/USDC",
        "action": "archive_dust",
        "operation_id": "dust-1",
        "expected_revision": activation.revision,
        "previous_operation_id": "close-1",
    }
    result = await runtime._archive_dust_gated(payload, "account-1")
    assert result.status == "rejected"
    assert result.reason == OFF_EXCHANGE_CUSTODY_ACTIVE
    archived.assert_not_awaited()
    operation = await model.AccumulationLifecycleOperation.get(operation_id="dust-1")
    assert operation.status == "rejected"
    assert operation.reason == OFF_EXCHANGE_CUSTODY_ACTIVE
    await activation.refresh_from_db()
    assert activation.state == "enabled"

    # Cleared custody releases the gate for a fresh command identity.
    await model.AccumulationCustody.all().update(off_exchange_base="0")
    released = await runtime._archive_dust_gated(
        dict(payload, operation_id="dust-2"), "account-1"
    )
    assert released.status == "applied"
    assert archived.await_count == 1


# ---------------------------------------------------------------------------
# Operator commands over the custody ledger: reconcile and re-tolerance
# ---------------------------------------------------------------------------

LEDGER_WITHDRAWAL = {
    "amount": "1.5",
    "counted": True,
    "counted_ms": T0 + HORIZON,
    "direction": "out",
    "fee": "0.0003",
    "final_since_ms": T0,
    "first_seen_ms": T0,
    "internal": False,
    "movement_id": "m1",
    "observed_ms": T0 - 10 * MINUTE,
    "status": "final",
    "txid": "chain-tx-1",
}


async def _latched_custody_with_ledger(activation, cross_check="none"):
    return await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([LEDGER_WITHDRAWAL], sort_keys=True),
        last_cross_check=cross_check,
        last_cross_check_ms=T0 if cross_check != "none" else 0,
    )


def _spy_command_notifications(monkeypatch):
    notify = AsyncMock()
    monkeypatch.setattr(
        "service.accumulation.lifecycle.notify_accumulation_custody", notify
    )
    monkeypatch.setattr(
        "service.accumulation.lifecycle._custody_config",
        AsyncMock(return_value={}),
    )
    return notify


@pytest.mark.asyncio
async def test_reconcile_declares_the_off_exchange_total(custody_db, monkeypatch):
    """The operator's declaration commits into the ledger and releases the latch."""
    notify = _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation, cross_check="venue_surplus")
    service = AccumulationLifecycleService(None)

    payload = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-1",
        "expected_revision": activation.revision,
        "off_exchange_base": "0",
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_reconciled"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.off_exchange_base == "0"
    assert row.state == "none"
    assert row.last_cross_check == "none"
    assert row.last_cross_check_ms == 0
    # The fee stays recorded until the close recognizes it.
    assert row.custody_fee_base == "0.0003"
    ledger = json.loads(row.ledger_json)
    assert len(ledger) == 2
    reconciliation = ledger[1]
    assert reconciliation["movement_id"] == "reconciliation-rc-1"
    assert reconciliation["direction"] == "in"
    assert reconciliation["amount"] == "1.5"
    assert reconciliation["counted"] is True
    assert reconciliation["reconciliation"] is True

    operation = await model.AccumulationLifecycleOperation.get(operation_id="rc-1")
    assert operation.status == "applied"
    assert operation.reason == "custody_reconciled"
    assert [call.args[0]["kind"] for call in notify.await_args_list] == ["reconciled"]

    # The reconciled total is below tolerance: the re-issued close proceeds.
    await activation.refresh_from_db()
    close_payload = {
        "symbol": "BTC/USDC",
        "action": "close",
        "operation_id": "close-1",
        "expected_revision": activation.revision,
    }
    result = await service.submit(close_payload, account_scope="account-1")
    assert result.status == "pending"
    await activation.refresh_from_db()
    assert activation.state == "closing"


@pytest.mark.asyncio
async def test_reconcile_declarating_more_base_stays_latched(custody_db, monkeypatch):
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-2",
        "expected_revision": activation.revision,
        "off_exchange_base": "4",
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.off_exchange_base == "4"
    assert row.state == "active"
    await activation.refresh_from_db()
    close_payload = {
        "symbol": "BTC/USDC",
        "action": "close",
        "operation_id": "close-2",
        "expected_revision": activation.revision,
    }
    result = await service.submit(close_payload, account_scope="account-1")
    assert result.status == "rejected"
    assert result.reason == OFF_EXCHANGE_CUSTODY_ACTIVE


@pytest.mark.asyncio
async def test_reconcile_requires_an_initialized_custody_row(custody_db):
    activation = await _activation()
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-3",
        "expected_revision": activation.revision,
        "off_exchange_base": "0",
    }
    with pytest.raises(AccumulationStateError):
        await service.submit(payload, account_scope="account-1")
    assert (
        await model.AccumulationLifecycleOperation.filter(operation_id="rc-3").count()
        == 0
    )


@pytest.mark.asyncio
async def test_reconcile_validates_the_declared_quantity(custody_db):
    for value in ("-0.5", "1e308", "not-a-number", ""):
        payload = {
            "symbol": "BTC/USDC",
            "action": "reconcile_custody",
            "operation_id": "rc-4",
            "expected_revision": 0,
            "off_exchange_base": value,
        }
        with pytest.raises(AccumulationStateError):
            AccumulationCommand.from_dict(payload)


@pytest.mark.asyncio
async def test_set_custody_tolerance_releases_the_latch(custody_db):
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "set_custody_tolerance",
        "operation_id": "tol-1",
        "expected_revision": activation.revision,
        "dust_tolerance": "2",
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_tolerance_updated"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.dust_tolerance == "2"
    assert row.dust_tolerance_source == "operator"
    assert row.state == "dust_pending"  # off-exchange but within tolerance
    operation = await model.AccumulationLifecycleOperation.get(operation_id="tol-1")
    assert operation.status == "applied"
    assert operation.reason == "custody_tolerance_updated"

    # The operator's tolerance is the threshold: the close now proceeds.
    await activation.refresh_from_db()
    close_payload = {
        "symbol": "BTC/USDC",
        "action": "close",
        "operation_id": "close-3",
        "expected_revision": activation.revision,
    }
    result = await service.submit(close_payload, account_scope="account-1")
    assert result.status == "pending"


@pytest.mark.asyncio
async def test_set_custody_tolerance_validates_positive(custody_db):
    for value in ("0", "-1", "abc"):
        payload = {
            "symbol": "BTC/USDC",
            "action": "set_custody_tolerance",
            "operation_id": "tol-2",
            "expected_revision": 0,
            "dust_tolerance": value,
        }
        with pytest.raises(AccumulationStateError):
            AccumulationCommand.from_dict(payload)


# ---------------------------------------------------------------------------
# Dashboard projection and the persisted cross-check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_projection_exposes_the_custody_dimension(custody_db):
    from service.accumulation.status import (
        get_accumulation_status,
        list_accumulation_status,
    )

    activation = await _activation(holding_quantity="10")
    row = await _latched_custody_with_ledger(activation, cross_check="venue_surplus")
    ledger = json.loads(row.ledger_json)
    ledger.append(
        {
            "movement_id": "d1",
            "txid": "chain-tx-2",
            "direction": "in",
            "amount": "0.2",
            "fee": "0",
            "internal": False,
            "first_seen_ms": T0,
            "observed_ms": T0,
            "status": "pending",
            "final_since_ms": None,
            "counted": False,
        }
    )
    row.ledger_json = json.dumps(ledger, sort_keys=True)
    await row.save()

    service = AccumulationLifecycleService(None)
    result = await service.submit(
        {
            "symbol": "BTC/USDC",
            "action": "set_custody_tolerance",
            "operation_id": "tol-proj",
            "expected_revision": activation.revision,
            "dust_tolerance": "0.0003",
        },
        account_scope="account-1",
    )
    assert result.status == "applied"

    page = await list_accumulation_status(wait_reasons={})
    listed = page["activations"][0]
    assert listed["custody"]["latched"] is True
    assert listed["custody"]["off_exchange_base"] == "1.5"
    assert listed["custody"]["cross_check"] == "venue_surplus"
    # The operator command above committed an explicit tolerance.
    assert listed["custody"]["dust_tolerance_source"] == "operator"

    detail = await get_accumulation_status("BTC/USDC", wait_reasons={})
    assert detail["custody"]["latched"] is True
    movements = detail["custody_movements"]
    assert [m["movement_id"] for m in movements] == ["m1", "d1"]
    assert movements[1]["counted"] is False
    assert detail["older_custody_movements"] is False
    tolerance_ops = [
        op for op in detail["operations"] if op["action"] == "set_custody_tolerance"
    ]
    # The operator's committed value is projected, not hidden in the request.
    assert tolerance_ops[0]["dust_tolerance"] == "0.0003"


@pytest.mark.asyncio
async def test_cross_check_is_not_realerted_after_a_restart(custody_db, monkeypatch):
    """The persisted mismatch kind dedupes across detector instances."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    adapter, state = _detector_adapter(
        movements=[_movement(amount="10")],
        balance=("0", "0", "0.00000001"),
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["movements"] = []
    state["balance"] = ("10", "0", "0.00000001")
    state["now"] = T0 + HORIZON + 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_surplus"
    assert len(notify.await_args_list) == 2  # latched + cross_check

    # A fresh detector (process restart) sees the persisted kind: no re-alert.
    state["now"] += 15 * MINUTE
    restarted = AccumulationCustodyDetector(adapter)
    result = await restarted.observe(activation, CONFIG)
    assert result.cross_check == "venue_surplus"
    assert len(notify.await_args_list) == 2
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.last_cross_check == "venue_surplus"

    # The operator returns part of the coins; the venue deposit shrinks the
    # ledger to the venue balance and the mismatch resolves by itself.
    deposit = _movement(
        movement_id="d1",
        direction=MOVEMENT_IN,
        amount="5",
        observed_at_ms=T0 + 2 * HORIZON,
    )
    state["balance"] = ("5", "0", "0.00000001")
    state["movements"] = [deposit]
    state["now"] = T0 + 2 * HORIZON
    assert (await restarted.observe(activation, CONFIG)).cross_check == (
        "venue_surplus"  # deposit not yet final-stable
    )
    state["now"] += HORIZON
    result = await restarted.observe(activation, CONFIG)
    assert result.cross_check is None
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.last_cross_check == "none"
    assert len(notify.await_args_list) == 2
