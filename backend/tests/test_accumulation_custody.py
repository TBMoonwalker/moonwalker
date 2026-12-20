"""Hardware-wallet custody verification and regression coverage.

Design record: docs/designs/accumulation-hardware-wallet-custody.md
"""

from __future__ import annotations

import ast
import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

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
    custody_expansion_length,
    custody_fee_quote_bounded,
    custody_ledger_entries,
    custody_ledger_entry_valid,
    custody_ledger_totals,
    custody_ledger_valid,
    custody_quantity_bounded,
    recognized_fees_entry_valid,
)
from service.accumulation.custody import (
    CUSTODY_EPSILON,
    CUSTODY_FINALITY_HORIZON_MS,
    CUSTODY_POLL_MS,
    AccumulationCustodyBlockedError,
    AccumulationCustodyDetector,
    _ledger,
    _ledger_valid,
    _next_cursor,
    custody_total_unexplained,
    custody_totals_disagree,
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
from service.accumulation.state import AccumulationConflictError
from service.orders.contracts.lifecycle_mutation import (
    LifecycleMutationCoordinator,
    lifecycle_mutation_coordinator,
)
from service.orders.exchange.evidence_types import canonical_decimal
from service.orders.placement.intents import (
    PlacementIntentService,
    PlacementIntentState,
)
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
    withdraw_type=None,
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
    if withdraw_type is not None:
        info["withdrawType"] = withdraw_type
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
    # The deposit vocabulary is the current /sapi/v1/capital/deposit/hisrec
    # documentation: a successful return (1, success) must reach final so
    # the latch can release - ccxt's unified mapping agrees (1: ok) - and
    # the credited-but-locked state (6) is a completed deposit.
    deposit_cases = [
        ("1", STATUS_FINAL),  # success (ccxt unified says ok)
        ("6", STATUS_FINAL),  # credited but cannot withdraw (complete)
        ("2", STATUS_FAILED),  # rejected
        ("7", STATUS_FAILED),  # wrong deposit
        ("8", STATUS_PENDING),  # waiting user confirm
        ("0", STATUS_PENDING),  # pending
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
    """Unpinned venues fall back to the generic text vocabulary."""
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
        assert normalize_movements("okx", [(entry, MOVEMENT_OUT)])[0].status == (
            expected
        ), raw_status


# Raw v5 rows exactly as captured in the pinned ccxt 4.5.93 bybit parser
# docstrings (real API responses), plus the pinned parse_transaction_status
# behavior they verify: string codes are mapped, numeric v5 deposit codes are
# passed through.
_BYBIT_V5_DEPOSIT_CONFIRMED = {
    "coin": "BTC",
    "chain": "BTC",
    "amount": "5",
    "txID": "0b038ea12fa1575e2d66693db3c346b700d4b28347afc39f80321cf089acc960",
    "status": 3,
    "toAddress": "1A1zP1",
    "tag": "",
    "depositFee": "",
    "successAt": "1665142507000",
    "confirmations": "10000",
    "txIndex": "",
    "blockHash": "",
}
_BYBIT_V5_DEPOSIT_WAITING = {
    **_BYBIT_V5_DEPOSIT_CONFIRMED,
    "amount": "2",
    "txID": "pending-tx-1",
    "status": 1,
    "successAt": None,
    "createTime": "1665142507000",
    "confirmations": "0",
}
_BYBIT_V5_WITHDRAWAL_SUCCESS = {
    "coin": "USDT",
    "chain": "ETH",
    "amount": "26",
    "txID": "chain-out-1",
    "status": "success",
    "toAddress": "15638072681@163.com",
    "tag": "",
    "withdrawFee": "0",
    "createTime": "1669711121000",
    "updateTime": "1669711380000",
    "withdrawId": "9801",
    "withdrawType": 1,
}
_BYBIT_V5_WITHDRAWAL_PENDING = {
    **_BYBIT_V5_WITHDRAWAL_SUCCESS,
    "amount": "77",
    "txID": "",
    "status": "SecurityCheck",
    "toAddress": "0x99ced129603abc771c0dabe935c326ff6c86645d",
    "withdrawFee": "10",
    "createTime": "1670922217000",
    "updateTime": "1670922217000",
    "withdrawId": "9976",
    "withdrawType": 0,
}


def test_bybit_status_vocabulary_is_pinned_to_the_unified_parser_output():
    """Only the pinned parser's unified statuses decide for bybit venues."""
    cases = [
        ("ok", STATUS_FINAL),  # confirmed (mapped from v3 'success'/'3')
        ("success", STATUS_FINAL),
        ("blockchainconfirmed", STATUS_FINAL),
        (3, STATUS_FINAL),  # v5 deposit: confirmed (numeric passes through)
        ("pending", STATUS_PENDING),
        ("processing", STATUS_PENDING),
        ("securitycheck", STATUS_PENDING),
        ("unknown", STATUS_PENDING),
        (0, STATUS_PENDING),  # v5 deposit: email sent
        (1, STATUS_PENDING),  # v5 deposit: waiting
        (2, STATUS_PENDING),  # v5 deposit: confirming
        ("fail", STATUS_FAILED),
        ("failed", STATUS_FAILED),
        ("canceled", STATUS_FAILED),
        ("rejected", STATUS_FAILED),
        (4, STATUS_FAILED),  # v5 deposit: failed
        (5, STATUS_PENDING),  # a future code fails safe, never final
        ("brand-new-status", STATUS_PENDING),
    ]
    for raw_status, expected in cases:
        entry, _ = _entry(status=raw_status)
        assert normalize_movements("bybit", [(entry, MOVEMENT_OUT)])[0].status == (
            expected
        ), raw_status
        # Bybit-EU inherits the pinned parser, and the adapter reports the
        # ccxt client ID ``bybiteu``: the canonicalization must keep the
        # numeric v5 codes reaching final for the real venue ID.
        assert (
            normalize_movements("bybiteu", [(entry, MOVEMENT_IN)])[0].status == expected
        ), raw_status
    # The v5 rollback family is deposit-specific (withdrawStatus is the
    # string vocabulary above): the finalized outcome of a blockchain
    # rollback of a credited deposit, pinned from Bybit's v5 enum
    # definitions. 70012 keeps the credit valid - a counted return must not
    # revert; 70011 has the credit deducted; 7 and 70013 are unresolved.
    for raw_status, expected in [
        (7, STATUS_PENDING),  # rollback processing
        (70011, STATUS_FAILED),  # deposit rolled back, no final credit
        (70012, STATUS_FINAL),  # remains successful after rollback review
        (70013, STATUS_PENDING),  # rollback failed, pending manual review
    ]:
        entry, _ = _entry(status=raw_status)
        assert normalize_movements("bybit", [(entry, MOVEMENT_IN)])[0].status == (
            expected
        ), raw_status
        assert (
            normalize_movements("bybiteu", [(entry, MOVEMENT_IN)])[0].status == expected
        ), raw_status


@pytest.mark.asyncio
async def test_bybit_rollback_review_pass_keeps_the_return_counted(
    custody_db, monkeypatch
):
    """A credited return that loses and regains finality through a Bybit
    rollback review must end where the venue says the credit stands.

    A confirmed return releases the latch. A blockchain rollback moves the
    record to rollback processing (7): the final evidence is withdrawn, the
    counted return reverts, and the latch re-holds. The review then passes
    (70012, the credit remains valid): the final status is restored and the
    return is counted again once its horizon elapses. Pre-fix, 70012 was
    unmapped and read as pending forever: the counted return reverted and
    never came back, a genuine sale latched indefinitely.
    """
    _spy_notifications(monkeypatch)
    activation = await _activation()
    withdrawal = _movement(movement_id="w1", amount="1.5", fee="0.0003")
    deposit = _movement(movement_id="d1", direction=MOVEMENT_IN, amount="1.5")
    adapter, state = _detector_adapter(movements=[withdrawal])
    detector = AccumulationCustodyDetector(adapter)

    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True
    # The return arrives final and counts once its horizon elapses.
    state["now"] = T0 + HORIZON + 2 * MINUTE
    state["movements"] = [withdrawal, deposit]
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + 2 * HORIZON + 2 * MINUTE
    assert (await detector.observe(activation, CONFIG)).latched is False
    # The blockchain rollback is in flight: the pinned table maps the
    # venue's rollback-processing code to pending, so the return's final
    # evidence is withdrawn and the latch re-holds over the off-exchange
    # coins.
    state["now"] = T0 + 2 * HORIZON + 4 * MINUTE
    state["movements"] = [
        withdrawal,
        _movement(
            movement_id="d1",
            direction=MOVEMENT_IN,
            amount="1.5",
            status=STATUS_PENDING,
        ),
    ]
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "1.5"
    # The review passes: the pinned table maps the venue's 70012 to final -
    # the credit remains valid. Final again, and counted once its horizon
    # elapses: the latch releases on the venue's own evidence.
    state["movements"] = [
        withdrawal,
        _movement(
            movement_id="d1",
            direction=MOVEMENT_IN,
            amount="1.5",
            status=STATUS_FINAL,
        ),
    ]
    state["now"] = T0 + 3 * HORIZON + 4 * MINUTE
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + 4 * HORIZON + 4 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"


def test_bybit_rollback_failed_withdrawal_stops_pinning_the_cursor():
    """A withdrawal the venue rolled back (70011) is failed, not pending:
    it resolves out of the evidence window instead of pinning the cursor at
    its venue timestamp forever and freezing the since-filtered fetch."""
    entry = dict(
        LEDGER_WITHDRAWAL,
        movement_id="w2",
        counted=False,
        counted_ms=None,
        final_since_ms=None,
        status=STATUS_PENDING,
    )
    assert _next_cursor(0, [entry], T0 + 10 * HORIZON) == (T0 - 10 * MINUTE) + HORIZON
    # The fold records the venue's 70011 (deposit rolled back) as failed.
    entry["status"] = STATUS_FAILED
    assert _next_cursor(0, [entry], T0 + 10 * HORIZON) == T0 + 10 * HORIZON


def test_pinned_bybit_deposit_evidence_is_counted():
    """A confirmed bybit deposit is usable evidence, never dropped.

    The pinned parser sets no unified id on v5 deposit records, and the v5
    API reports the status numerically: the movement must keep its stable
    chain identity and still reach final, or the latch can never release.
    """
    parsed = ccxt.bybit().parse_transaction(_BYBIT_V5_DEPOSIT_CONFIRMED)
    assert parsed["id"] is None  # the premise the regression protects
    entry = {
        "info": _BYBIT_V5_DEPOSIT_CONFIRMED,
        "id": parsed["id"],
        "txid": parsed["txid"],
        "timestamp": parsed["timestamp"],
        "currency": "BTC",
        "amount": 5,
        "status": parsed["status"],
        "fee": None,
    }
    movements = normalize_movements("bybit", [(entry, MOVEMENT_IN)])
    assert len(movements) == 1  # before the fix: [] (dropped: no unified id)
    assert movements[0].status == STATUS_FINAL
    assert movements[0].movement_id == (
        "txid:0b038ea12fa1575e2d66693db3c346b700d4b28347afc39f80321cf089acc960"
    )
    assert movements[0].internal is False


@pytest.mark.asyncio
async def test_pinned_bybit_parser_output_flows_through_the_adapter(monkeypatch):
    """Seam: the pinned parser's own captured rows reach the detector usable."""
    parser = ccxt.bybit()
    client = _fake_client(
        withdrawals=[
            parser.parse_transaction(_BYBIT_V5_WITHDRAWAL_SUCCESS),
            parser.parse_transaction(_BYBIT_V5_WITHDRAWAL_PENDING),
        ],
        deposits=[
            parser.parse_transaction(_BYBIT_V5_DEPOSIT_CONFIRMED),
            parser.parse_transaction(_BYBIT_V5_DEPOSIT_WAITING),
        ],
    )
    client.id = "bybit"
    adapter = AccumulationExchangeAdapter(
        lambda: {"exchange": "bybit", "currency": "USDC"}
    )
    monkeypatch.setattr(
        adapter, "_client", AsyncMock(return_value=client), raising=False
    )
    movements = await adapter.account_movements(
        {"exchange": "bybit", "currency": "USDC"}, "BTC/USDC", 0
    )
    by_id = {m.movement_id: m for m in movements}
    # withdrawType 1 = an off-chain transfer to another Bybit account (the
    # captured row even carries an email address): on-exchange, never latches.
    assert by_id["9801"].direction == "out"
    assert by_id["9801"].status == STATUS_FINAL
    assert by_id["9801"].internal is True
    # withdrawType 0 = a genuine on-chain withdrawal.
    assert by_id["9976"].direction == "out"
    assert by_id["9976"].status == STATUS_PENDING
    assert by_id["9976"].internal is False
    deposits = [m for m in movements if m.direction == "in"]
    assert len(deposits) == 2
    confirmed = [m for m in deposits if m.status == STATUS_FINAL]
    assert len(confirmed) == 1
    assert confirmed[0].movement_id.startswith("txid:")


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


def test_bybit_offchain_transfer_type_is_internal_and_never_latches():
    """Bybit withdrawType 1 is an off-chain transfer: internal, never custody.

    The captured v5 row (email-address destination) must classify internal so a
    transfer to another Bybit account can never open the sell latch, while an
    on-chain (withdrawType 0) withdrawal keeps its external status.
    """
    # Off-chain transfer to another Bybit account.
    entry, _ = _entry(withdraw_type=1, status=STATUS_FINAL)
    movement = normalize_movements("bybit", [(entry, MOVEMENT_OUT)])[0]
    assert movement.internal is True
    # The same row reported under the ccxt EU client ID is also internal.
    movement = normalize_movements("bybiteu", [(entry, MOVEMENT_OUT)])[0]
    assert movement.internal is True
    # On-chain withdrawal is external and final.
    entry, _ = _entry(withdraw_type=0, status="ok")
    movement = normalize_movements("bybiteu", [(entry, MOVEMENT_OUT)])[0]
    assert movement.internal is False
    assert movement.status == STATUS_FINAL


def test_bybiteu_canonicalizes_to_the_pinned_bybit_status_table():
    """The adapter's ccxt client ID reaches the numeric v5 status mapping."""
    # A confirmed v5 deposit (numeric status 3) must reach final under the real
    # client ID; before canonicalization it fell through to pending.
    parsed = ccxt.bybit().parse_transaction(_BYBIT_V5_DEPOSIT_CONFIRMED)
    entry = {
        "info": _BYBIT_V5_DEPOSIT_CONFIRMED,
        "id": parsed["id"],
        "txid": parsed["txid"],
        "timestamp": parsed["timestamp"],
        "currency": "BTC",
        "amount": 5,
        "status": parsed["status"],
        "fee": None,
    }
    movements = normalize_movements("bybiteu", [(entry, MOVEMENT_IN)])
    assert movements[0].status == STATUS_FINAL
    assert movements[0].venue == "bybit-eu"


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


def _reconciliation_marker(
    marker_id="reconciliation-test-op",
    direction=MOVEMENT_IN,
    amount="1",
    declared="0",
    covered=(),
    now_ms=T0,
):
    """The ledger marker a RECONCILE command writes: operator authority for
    the declared off-exchange total, standing in for the unsettled venue
    evidence it declares against."""
    return {
        "movement_id": marker_id,
        "txid": None,
        "direction": direction,
        "amount": amount,
        "fee": "0",
        "internal": False,
        "first_seen_ms": now_ms,
        "observed_ms": now_ms,
        "status": STATUS_FINAL,
        "final_since_ms": now_ms,
        "counted": True,
        "counted_ms": now_ms,
        "reconciliation": True,
        "declared": declared,
        "covered": list(covered),
    }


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
async def test_reconciliation_marker_is_absorbed_when_the_venue_reproduces_the_declaration(
    custody_db, monkeypatch
):
    """A settled declaration must not keep offsetting later moves.

    W1 (out 1) latches; the operator reconciles to a declared 0 off-exchange
    (marker in 1, negating the withdrawal). The return D1 (in 1) then
    settles, so the venue evidence (1 out + 1 in = 0) reproduces the
    declaration: the marker is absorbed, the settled cycle is NOT surplus
    cleared, and a later fresh withdrawal W2 latches normally instead of
    being eaten by the stale declared delta.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    adapter, state = _detector_adapter(fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)

    w1 = _movement(movement_id="w1", amount="1", observed_at_ms=T0 - 10 * MINUTE)
    d1_pending = _movement(
        movement_id="d1",
        direction=MOVEMENT_IN,
        status=STATUS_PENDING,
        amount="1",
        observed_at_ms=T0 - 10 * MINUTE,
    )
    d1_final = _movement(
        movement_id="d1",
        direction=MOVEMENT_IN,
        amount="1",
        observed_at_ms=T0 - 10 * MINUTE,
    )
    state["movements"] = [w1, d1_pending]
    first = await detector.observe(activation, CONFIG)
    assert first.latched is False and first.off_exchange_base == "0"

    state["now"] = T0 + HORIZON
    latched_obs = await detector.observe(activation, CONFIG)
    assert latched_obs.latched is True and latched_obs.off_exchange_base == "1"
    kinds = [call.args[0]["kind"] for call in notify.await_args_list]
    assert kinds == ["latched"]

    # The operator declares 0 off-exchange: W1's withdrawal is negated, the
    # return is expected. The RECONCILE command writes the marker and the
    # declared total to the column in the same save; the simulation must
    # match, or the row is exactly the unexplained-total corruption the
    # fold must refuse to zero out.
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    ledger = json.loads(row.ledger_json)
    ledger.append(_reconciliation_marker(now_ms=T0 + HORIZON))
    row.ledger_json = json.dumps(ledger, sort_keys=True, separators=(",", ":"))
    row.off_exchange_base = "0"
    await row.save()

    # D1 goes final at T0+2H and counts at T0+3H: the venue evidence
    # (W1 + D1) reproduces the declared 0 and the marker is absorbed in the
    # same poll, with no surplus clearing of the settled cycle.
    state["now"] = T0 + 2 * HORIZON
    state["movements"] = [w1, d1_final]
    await detector.observe(activation, CONFIG)

    state["now"] = T0 + 3 * HORIZON
    absorbed_obs = await detector.observe(activation, CONFIG)
    assert absorbed_obs.latched is False
    assert absorbed_obs.off_exchange_base == "0"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    ledger = {e["movement_id"]: e for e in json.loads(row.ledger_json)}
    marker = ledger["reconciliation-test-op"]
    assert marker["reconciliation"] is True
    assert marker["cleared"] is True
    # The settled cycle is intact: without the absorption the stale delta
    # drives the total negative and the surplus clearing wipes W1 and D1,
    # which then eats the fresh withdrawal below.
    assert ledger["w1"].get("cleared") is not True
    assert ledger["d1"].get("cleared") is not True
    kinds = [call.args[0]["kind"] for call in notify.await_args_list]
    assert "reconciliation_absorbed" in kinds
    assert "cleared" not in kinds

    # A fresh withdrawal latches normally on top of the absorbed state.
    w2_pending = _movement(
        movement_id="w2",
        status=STATUS_PENDING,
        amount="0.8",
        observed_at_ms=T0 + 4 * HORIZON,
    )
    w2_final = _movement(
        movement_id="w2",
        amount="0.8",
        observed_at_ms=T0 + 4 * HORIZON,
    )
    state["now"] = T0 + 4 * HORIZON
    state["movements"] = [w1, d1_final, w2_pending]
    await detector.observe(activation, CONFIG)
    state["now"] = T0 + 5 * HORIZON
    state["movements"] = [w1, d1_final, w2_final]
    await detector.observe(activation, CONFIG)
    state["now"] = T0 + 6 * HORIZON
    w2_obs = await detector.observe(activation, CONFIG)
    assert w2_obs.latched is True
    assert w2_obs.off_exchange_base == "0.8"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    ledger = {e["movement_id"]: e for e in json.loads(row.ledger_json)}
    assert ledger["w2"].get("cleared") is not True


@pytest.mark.asyncio
async def test_reconciliation_marker_absorbs_when_a_fresh_withdrawal_counts_in_the_same_poll(
    custody_db, monkeypatch
):
    """A fresh withdrawal maturing in the same poll the declared context's
    return counts latches normally instead of being erased.

    W1 (out 1) latches; the operator reconciles to a declared 0 off-exchange
    (marker in 1). The return D1 (in 1) and a fresh withdrawal W2 (out 0.4)
    both count in the SAME poll: the whole-poll venue net (0.4) misses the
    declared 0, but the declared context (W1 + D1 = 0) has settled, so the
    marker retires on its own cycle's evidence and W2 latches at 0.4 instead
    of being wiped by the surplus clear with no latch.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    adapter, state = _detector_adapter(fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)

    w1 = _movement(movement_id="w1", amount="1", observed_at_ms=T0 - 10 * MINUTE)
    d1_final = _movement(
        movement_id="d1",
        direction=MOVEMENT_IN,
        amount="1",
        observed_at_ms=T0 - 10 * MINUTE,
    )
    w2_final = _movement(
        movement_id="w2",
        amount="0.4",
        observed_at_ms=T0 - 10 * MINUTE,
    )
    state["movements"] = [
        w1,
        _movement(
            movement_id="d1",
            direction=MOVEMENT_IN,
            status=STATUS_PENDING,
            amount="1",
            observed_at_ms=T0 - 10 * MINUTE,
        ),
        _movement(
            movement_id="w2",
            status=STATUS_PENDING,
            amount="0.4",
            observed_at_ms=T0 - 10 * MINUTE,
        ),
    ]
    first = await detector.observe(activation, CONFIG)
    assert first.latched is False and first.off_exchange_base == "0"

    state["now"] = T0 + HORIZON
    latched_obs = await detector.observe(activation, CONFIG)
    assert latched_obs.latched is True and latched_obs.off_exchange_base == "1"

    # The operator declares 0 off-exchange: W1's withdrawal is negated, the
    # return is expected. The RECONCILE command writes the marker and the
    # declared total to the column in the same save; the simulation must
    # match, or the row is exactly the unexplained-total corruption the
    # fold must refuse to zero out.
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    ledger = json.loads(row.ledger_json)
    ledger.append(_reconciliation_marker(now_ms=T0 + HORIZON))
    row.ledger_json = json.dumps(ledger, sort_keys=True, separators=(",", ":"))
    row.off_exchange_base = "0"
    await row.save()

    # D1 and W2 both go final at T0+2H and COUNT in the same poll at T0+3H.
    state["now"] = T0 + 2 * HORIZON
    state["movements"] = [w1, d1_final, w2_final]
    await detector.observe(activation, CONFIG)
    state["now"] = T0 + 3 * HORIZON
    co_obs = await detector.observe(activation, CONFIG)
    # The declared context (W1 + D1) reproduces the 0: the marker retires on
    # its own cycle's evidence and the fresh withdrawal latches at 0.4.
    assert co_obs.latched is True
    assert co_obs.off_exchange_base == "0.4"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    ledger = {e["movement_id"]: e for e in json.loads(row.ledger_json)}
    marker = ledger["reconciliation-test-op"]
    assert marker["cleared"] is True
    # The fresh withdrawal survives: no surplus clear wiped the cycle.
    assert ledger["w2"]["counted"] is True
    assert ledger["w2"].get("cleared") is not True
    assert ledger["w1"].get("cleared") is not True
    assert ledger["d1"].get("cleared") is not True
    kinds = [call.args[0]["kind"] for call in notify.await_args_list]
    assert "reconciliation_absorbed" in kinds
    assert "latched" in kinds
    assert "cleared" not in kinds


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
async def test_counted_move_losing_finality_is_uncounted(custody_db, monkeypatch):
    """A counted move the venue re-reports as pending loses its count.

    The finality evidence was withdrawn, so a stale move can no longer hold
    the latch (a stale withdrawal) nor release it (a stale deposit): the total
    reverts and the operator is notified, instead of the move staying counted
    from a single cached final sighting.
    """
    _spy_notifications(monkeypatch)
    activation = await _activation()
    adapter, state = _detector_adapter(
        movements=[_movement(amount="2")], fee_default="0.0003"
    )
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True

    state["now"] = T0 + HORIZON + 5 * MINUTE
    state["movements"] = [_movement(amount="2", status=STATUS_PENDING)]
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
async def test_reverted_return_reopens_a_cleared_cycle(custody_db, monkeypatch):
    """A returned-then-failed deposit reopens the cleared cycle.

    Clearing a fee residual marks both sides of the transfer cycle cleared on
    the assumption the cycle closed. If the deposit later fails, the surviving
    withdrawal's contribution must come back into the total so the latch
    re-holds; before the fix the total stayed zero and the sell gate remained
    open over coins still in cold storage.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    withdrawal = _movement(movement_id="w1", amount="1.0", fee="0.0003")
    adapter, state = _detector_adapter(movements=[withdrawal], fee_default="0.01")
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True

    # The operator returns everything but the fee residual (0.995 of 1.0).
    state["now"] = T0 + HORIZON + 2 * MINUTE
    state["movements"] = [
        withdrawal,
        _movement(movement_id="d1", direction=MOVEMENT_IN, amount="0.995"),
    ]
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + 2 * HORIZON + 2 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False  # the residual cleared the cycle
    assert result.off_exchange_base == "0"

    # The returned deposit then fails: the cycle reopens, the withdrawal's
    # contribution returns, and the latch re-holds with a "still blocked" note.
    state["now"] = T0 + 2 * HORIZON + 7 * MINUTE
    state["movements"] = [
        withdrawal,
        _movement(
            movement_id="d1",
            direction=MOVEMENT_IN,
            amount="0.995",
            status=STATUS_FAILED,
        ),
    ]
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "1.0"
    messages = [call.args[0]["message"] for call in notify.await_args_list]
    assert any("stays blocked" in message for message in messages)


@pytest.mark.asyncio
async def test_vanished_final_withdrawal_never_latches_from_cached_sighting(
    custody_db, monkeypatch
):
    """A final move the venue no longer returns never counts from cache.

    Promotion requires fresh, matching final evidence: a cached final
    sighting alone may be a rolled-back move the venue stopped returning.
    Counting from the cache would latch a vanished withdrawal.
    """
    _spy_notifications(monkeypatch)
    activation = await _activation()
    withdrawal = _movement(movement_id="w1", amount="1.5", fee="0.0003")
    adapter, state = _detector_adapter(movements=[withdrawal], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)

    assert (await detector.observe(activation, CONFIG)).latched is False
    # The venue stops returning the move (rolled back, or the record aged
    # out of the window): past the horizon the cached final sighting must
    # not count.
    state["now"] = T0 + 2 * HORIZON
    state["movements"] = []
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"
    entries = json.loads(
        (await model.AccumulationCustody.get(activation_id=activation.id)).ledger_json
    )
    assert entries[0]["counted"] is False


@pytest.mark.asyncio
async def test_vanished_final_deposit_never_releases_the_latch(custody_db, monkeypatch):
    """A vanished return does not release the latch.

    The cached final deposit that the venue stopped returning cannot count:
    the withdrawal's contribution stays in the total and the sell gate holds
    over coins the venue no longer says are back.
    """
    _spy_notifications(monkeypatch)
    activation = await _activation()
    withdrawal = _movement(movement_id="w1", amount="1.5", fee="0.0003")
    deposit = _movement(movement_id="d1", direction=MOVEMENT_IN, amount="1.5")
    adapter, state = _detector_adapter(movements=[withdrawal], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)

    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True
    # The return appears final, starts debouncing, then vanishes from the
    # venue history before its horizon: it must not count and release the
    # latch.
    state["now"] = T0 + HORIZON + 2 * MINUTE
    state["movements"] = [withdrawal, deposit]
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + 2 * HORIZON + 2 * MINUTE
    state["movements"] = [withdrawal]
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "1.5"


@pytest.mark.asyncio
async def test_revert_reopens_only_the_reverted_entry_clearing_group(
    custody_db, monkeypatch
):
    """A reversal reopens only its own clearing group, not every cycle.

    Two independent cycles each clear their residuals. When the second
    return later loses finality, only its own group reopens: the first
    cycle's cleared residual stays cleared and cannot cancel the new
    withdrawal's contribution.
    """
    _spy_notifications(monkeypatch)
    activation = await _activation()
    wa = _movement(movement_id="wa", amount="1.0", fee="0.0003")
    da = _movement(movement_id="da", direction=MOVEMENT_IN, amount="1.005")
    wb = _movement(movement_id="wb", amount="2.0", fee="0")
    db_ = _movement(movement_id="db", direction=MOVEMENT_IN, amount="1.995")
    adapter, state = _detector_adapter(movements=[], fee_default="0.01")
    detector = AccumulationCustodyDetector(adapter)

    # Cycle A: withdrawal, then a surplus return that clears the cycle.
    state["movements"] = [wa]
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + HORIZON + 2 * MINUTE
    state["movements"] = [wa, da]
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + 2 * HORIZON + 2 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"

    # Cycle B: a larger withdrawal, then a residual return that clears it.
    state["now"] = T0 + 2 * HORIZON + 5 * MINUTE
    state["movements"] = [wa, da, wb]
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + 3 * HORIZON + 5 * MINUTE
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + 3 * HORIZON + 7 * MINUTE
    state["movements"] = [wa, da, wb, db_]
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + 4 * HORIZON + 7 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"

    # The second return loses finality: only its own group reopens.
    state["now"] = T0 + 4 * HORIZON + 12 * MINUTE
    state["movements"] = [
        wa,
        da,
        wb,
        _movement(
            movement_id="db",
            direction=MOVEMENT_IN,
            amount="1.995",
            status=STATUS_PENDING,
        ),
    ]
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    # Only cycle B reopens: the total is the full 2.0, not 2.0 minus the
    # resurrected cycle-A residual.
    assert result.off_exchange_base == "2.0"
    entries = {
        entry["movement_id"]: entry
        for entry in json.loads(
            (
                await model.AccumulationCustody.get(activation_id=activation.id)
            ).ledger_json
        )
    }
    assert entries["wa"]["cleared"] is True
    assert entries["da"]["cleared"] is True
    assert entries["wb"].get("cleared") is not True
    assert entries["db"].get("cleared") is not True


@pytest.mark.asyncio
async def test_reconciliation_survives_settlement_of_the_covered_move(
    custody_db, monkeypatch
):
    """The declared value stands when the move it covered settles.

    A withdrawal still debouncing: the operator declares 1 BTC off-exchange
    (delta -1 against the projected 2). When the withdrawal later matures
    and is counted, the reconciliation marker is not erased by the surplus
    clearing: the total lands on the declared 1, not the venue's 2.
    """
    _spy_command_notifications(monkeypatch)
    activation = await _activation()
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="none",
        ledger_json=json.dumps(
            [
                dict(
                    LEDGER_WITHDRAWAL,
                    movement_id="w1",
                    amount="2",
                    fee="0",
                    counted=False,
                    counted_ms=None,
                    final_since_ms=None,
                    status="pending",
                )
            ],
            sort_keys=True,
        ),
    )
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-settle-1",
        "expected_revision": activation.revision,
        "off_exchange_base": "1",
        "custody_revision": 0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.off_exchange_base == "1"
    marker = json.loads(row.ledger_json)[1]
    assert marker["reconciliation"] is True
    assert marker["amount"] == "1"
    assert marker["direction"] == "in"
    assert marker["covered"] == ["w1"]

    # The withdrawal matures: final, debouncing, then counted.
    withdrawal = _movement(movement_id="w1", amount="2", fee="0")
    adapter, state = _detector_adapter(movements=[withdrawal], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)
    state["now"] = T0 + HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "1"  # declared, while the move settles
    state["now"] = T0 + 2 * HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    # Pre-fix this read 2: the surplus clearing had erased the operator's
    # reconciliation and the withdrawal counted at its full amount.
    assert result.off_exchange_base == "1"
    entries = {
        entry["movement_id"]: entry
        for entry in json.loads(
            (
                await model.AccumulationCustody.get(activation_id=activation.id)
            ).ledger_json
        )
    }
    assert entries["reconciliation-rc-settle-1"].get("cleared") is not True


@pytest.mark.asyncio
async def test_release_flip_stays_truthful_while_a_marker_holds_the_latch(
    custody_db, monkeypatch
):
    """Ruling (b) 2026-12-09: a returned/cleared flip must never claim
    "unblocked" while the persisted total still exceeds tolerance.

    An over-returned deposit surplus-clears the cycle and emits a
    `returned` flip, but an outstanding out-direction reconciliation
    marker keeps the persisted total above tolerance, so the sell gate
    stays engaged. The notification must then say the sell stays blocked
    instead of telling the operator to close over coins in cold storage.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    withdrawal_ledger = dict(LEDGER_WITHDRAWAL, movement_id="w1", amount="2", fee="0")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="none",
        ledger_json=json.dumps([withdrawal_ledger], sort_keys=True),
    )
    service = AccumulationLifecycleService(None)
    reconciled = await service.submit(
        {
            "symbol": "BTC/USDC",
            "action": "reconcile_custody",
            "operation_id": "rc-marker-out-1",
            "expected_revision": activation.revision,
            "off_exchange_base": "4",
            "custody_revision": 0,
        },
        account_scope="account-1",
    )
    assert reconciled.status == "applied"

    w1 = _movement(movement_id="w1", amount="2", fee="0")
    d1 = _movement(movement_id="d1", direction=MOVEMENT_IN, amount="6")
    adapter, state = _detector_adapter(movements=[w1, d1], fee_default="0")
    detector = AccumulationCustodyDetector(adapter)

    # First sighting of the deposit debounces; the declared 4 holds the latch.
    state["now"] = T0 + HORIZON + 2 * MINUTE
    first = await detector.observe(activation, CONFIG)
    assert first.latched is True

    # The deposit matures and over-returns: the cycle surplus-clears and the
    # `returned` flip fires, while the out-marker keeps the total at 2.
    state["now"] = T0 + 3 * HORIZON + 2 * MINUTE
    second = await detector.observe(activation, CONFIG)
    assert second.latched is True
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert Decimal(row.off_exchange_base) == Decimal("2")

    kinds = [call.args[0]["kind"] for call in notify.await_args_list]
    assert "returned" in kinds
    returned_messages = [
        call.args[0]["message"]
        for call in notify.await_args_list
        if call.args[0]["kind"] == "returned"
    ]
    assert returned_messages, "expected a returned flip notification"
    assert any("stays blocked" in message for message in returned_messages)
    # The payload's off-exchange field must agree with the message: the
    # marker holds the persisted total, not the event-scoped zero.
    returned_payloads = [
        call.args[0]
        for call in notify.await_args_list
        if call.args[0]["kind"] == "returned"
    ]
    assert all(payload.get("off_exchange_base") == "2" for payload in returned_payloads)


@pytest.mark.asyncio
async def test_cleared_flip_stays_truthful_while_a_marker_holds_the_latch(
    custody_db, monkeypatch
):
    """The cleared sibling of ruling (b): a cycle that clears with a residual
    while an outstanding out-direction marker holds the latch must also say
    "stays blocked", never "unblocked".

    State-machine untested cell (batched state-machines reader, 2026-12-09):
    cleared x marker-holds-latch. The deposit here leaves a residual inside
    tolerance (after = 0.0001 <= 0.0003), so the fold takes the cleared
    branch instead of the surplus-clear/returned branch; the marker keeps the
    persisted total at 2 and the sell gate engaged.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    withdrawal_ledger = dict(LEDGER_WITHDRAWAL, movement_id="w1", amount="2", fee="0")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="none",
        ledger_json=json.dumps([withdrawal_ledger], sort_keys=True),
    )
    service = AccumulationLifecycleService(None)
    reconciled = await service.submit(
        {
            "symbol": "BTC/USDC",
            "action": "reconcile_custody",
            "operation_id": "rc-marker-out-2",
            "expected_revision": activation.revision,
            "off_exchange_base": "4",
            "custody_revision": 0,
        },
        account_scope="account-1",
    )
    assert reconciled.status == "applied"

    w1 = _movement(movement_id="w1", amount="2", fee="0")
    # Residual inside tolerance: before(4) - 3.9999 = 0.0001 <= tolerance.
    d1 = _movement(movement_id="d1", direction=MOVEMENT_IN, amount="3.9999")
    adapter, state = _detector_adapter(movements=[w1, d1], fee_default="0")
    detector = AccumulationCustodyDetector(adapter)

    state["now"] = T0 + HORIZON + 2 * MINUTE
    first = await detector.observe(activation, CONFIG)
    assert first.latched is True

    state["now"] = T0 + 3 * HORIZON + 2 * MINUTE
    second = await detector.observe(activation, CONFIG)
    assert second.latched is True
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert Decimal(row.off_exchange_base) == Decimal("2")

    kinds = [call.args[0]["kind"] for call in notify.await_args_list]
    assert "cleared" in kinds, f"expected a cleared flip, got {kinds}"
    cleared_messages = [
        call.args[0]["message"]
        for call in notify.await_args_list
        if call.args[0]["kind"] == "cleared"
    ]
    assert cleared_messages, "expected a cleared flip notification"
    assert any("stays blocked" in message for message in cleared_messages)
    # Same payload/message agreement rule as the returned sibling: the
    # cleared cycle's event can report zero off-exchange while the marker
    # still holds the persisted total.
    cleared_payloads = [
        call.args[0]
        for call in notify.await_args_list
        if call.args[0]["kind"] == "cleared"
    ]
    assert all(payload.get("off_exchange_base") == "2" for payload in cleared_payloads)


@pytest.mark.asyncio
async def test_fold_refreshes_normalized_evidence_on_later_sightings(
    custody_db, monkeypatch
):
    """Amounts, fees and the internal classification refresh on every
    sighting; they are never frozen at the first one.

    A pending withdrawal is commonly first reported without its fee, which
    the venue fills in at finality; the fold must pick the fee up, and a
    venue correction of a counted amount re-counts at the corrected value.
    """
    _spy_notifications(monkeypatch)
    activation = await _activation()
    pending = _movement(
        movement_id="w1",
        amount="1.5",
        fee="0",
        status=STATUS_PENDING,
    )
    adapter, state = _detector_adapter(movements=[pending], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False

    # The venue finalizes the move with its fee.
    state["now"] = T0 + 5 * MINUTE
    state["movements"] = [
        _movement(movement_id="w1", amount="1.5", fee="0.0003"),
    ]
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON + 5 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "1.5"
    # The fee reported at finality is the one the ledger keeps, so the
    # next close recognizes it.
    assert result.custody_fee_base == "0.0003"

    # The venue then corrects the counted amount: the total follows the
    # corrected record.
    state["now"] = T0 + HORIZON + 10 * MINUTE
    state["movements"] = [
        _movement(movement_id="w1", amount="1.4", fee="0.0003"),
    ]
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "1.4"


@pytest.mark.asyncio
async def test_later_internal_classification_never_latches(custody_db, monkeypatch):
    """A sighting that classifies a cached move as internal voids the latch
    path: an on-exchange move never latches, and a counted one is reverted.
    """
    _spy_notifications(monkeypatch)
    activation = await _activation()
    pending = _movement(
        movement_id="w1",
        amount="1.5",
        fee="0",
        status=STATUS_PENDING,
        txid=None,
    )
    adapter, state = _detector_adapter(movements=[pending], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False

    # The venue identifies the move as an on-exchange transfer only after
    # it was seen external and reached final.
    state["now"] = T0 + 5 * MINUTE
    state["movements"] = [_movement(movement_id="w1", amount="1.5", fee="0")]
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON + 5 * MINUTE
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["now"] = T0 + HORIZON + 10 * MINUTE
    state["movements"] = [
        _movement(movement_id="w1", amount="1.5", fee="0", internal=True),
    ]
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"
    entries = json.loads(
        (await model.AccumulationCustody.get(activation_id=activation.id)).ledger_json
    )
    assert entries[0]["internal"] is True
    assert entries[0]["counted"] is False


def test_counted_move_stays_pinned_for_the_reversal_window():
    """The cursor pins a counted move for one more horizon, then releases.

    Venues can still report a rollback of a counted move inside the
    finality horizon; the fetch window must keep the move visible so a
    reversal cannot escape the lookback, and it must not pin forever.
    """
    entry = dict(LEDGER_WITHDRAWAL, counted=True, counted_ms=T0 + HORIZON)
    # Guard window live (strictly inside the horizon): the cursor stays at
    # the venue timestamp + horizon, so a rollback report is still in range.
    cursor = _next_cursor(0, [entry], now=T0 + 2 * HORIZON - 1)
    assert cursor == (T0 - 10 * MINUTE) + HORIZON
    # Guard window elapsed (the boundary counts as elapsed): nothing pins the
    # window; it advances.
    cursor = _next_cursor(0, [entry], now=T0 + 2 * HORIZON)
    assert cursor == T0 + 2 * HORIZON


def test_counted_then_cleared_move_keeps_its_reversal_pin():
    """The clear does not end a counted move's one-horizon cursor pin.

    A cycle that just closed (a fee residual retained) is exactly the state
    in which a venue rollback report can still arrive; dropping the cleared
    entry before the counted-horizon check let the window slide past the
    move in the same poll that cleared it, so the reversal escaped the
    lookback.
    """
    entry = dict(LEDGER_WITHDRAWAL, cleared=True, cleared_ms=T0 + 2 * HORIZON)
    # Strictly inside the counted horizon: the pin survives the clear.
    cursor = _next_cursor(0, [entry], now=T0 + 2 * HORIZON - 1)
    assert cursor == (T0 - 10 * MINUTE) + HORIZON
    # The boundary counts as elapsed, as for an un-cleared counted move.
    cursor = _next_cursor(0, [entry], now=T0 + 2 * HORIZON)
    assert cursor == T0 + 2 * HORIZON
    # A cleared entry that never counted is done and pins nothing.
    done = dict(LEDGER_WITHDRAWAL, counted=False, cleared=True, cleared_ms=T0)
    cursor = _next_cursor(0, [done], now=T0 + HORIZON)
    assert cursor == T0 + HORIZON


@pytest.mark.asyncio
async def test_rollback_of_a_just_cleared_return_still_relatches_the_latch(
    custody_db, monkeypatch
):
    """A venue rollback inside the reversal window of a just-cleared return
    must stay in the fetch, revert the closed cycle and re-hold the latch.

    The fee-residual clear closed the W1/D1 cycle in the same poll D1
    counted; without the cleared-counted pin the cursor advanced past the
    moves' venue timestamp and a rollback report with the original venue
    timestamp escaped the lookback, leaving the total at the dust residual
    with the sell gate open.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    state = {"now": T0, "movements": []}
    adapter = SimpleNamespace(
        clock_ms=lambda: state["now"],
        account_scope=AsyncMock(side_effect=lambda *args: "account-1"),
        movement_capability=AsyncMock(side_effect=lambda *args: True),
        account_movements=AsyncMock(
            side_effect=lambda config, symbol, since: [
                m for m in state["movements"] if m.observed_at_ms >= since
            ]
        ),
        custody_balance=AsyncMock(side_effect=lambda *args: ("0", "0", "0.0003")),
        custody_fee_default=AsyncMock(side_effect=lambda *args: "0.0003"),
    )
    detector = AccumulationCustodyDetector(adapter)

    w1 = _movement(movement_id="w1", amount="1.0003", fee="0.0003")
    d1_pending = _movement(
        movement_id="d1",
        direction=MOVEMENT_IN,
        status=STATUS_PENDING,
        amount="1.0",
        observed_at_ms=T0 - 10 * MINUTE,
    )
    d1_final = _movement(movement_id="d1", direction=MOVEMENT_IN, amount="1.0")
    d1_failed = _movement(
        movement_id="d1",
        direction=MOVEMENT_IN,
        status=STATUS_FAILED,
        amount="1.0",
    )
    state["movements"] = [w1, d1_pending]
    assert (await detector.observe(activation, CONFIG)).latched is False

    state["now"] = T0 + HORIZON
    state["movements"] = [w1, d1_final]
    latched_obs = await detector.observe(activation, CONFIG)
    assert latched_obs.latched is True
    assert latched_obs.off_exchange_base == "1.0003"

    state["now"] = T0 + 2 * HORIZON
    cleared_obs = await detector.observe(activation, CONFIG)
    # The return counts; the fee residual (0.0003) retains the cycle as
    # cleared entries (total reset to zero, residual journaled), and the
    # cursor pins the moves' venue timestamp for the reversal window instead
    # of advancing to now.
    assert cleared_obs.latched is False
    assert cleared_obs.off_exchange_base == "0"
    assert "cleared" in [call.args[0]["kind"] for call in notify.await_args_list]
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.last_seen_cursor == (T0 - 10 * MINUTE) + HORIZON

    # The venue rolls the return back with the original venue timestamp,
    # inside the one-horizon reversal window of the just-cleared return.
    state["now"] = T0 + 2 * HORIZON + 2 * MINUTE
    state["movements"] = [w1, d1_failed]
    rolled_obs = await detector.observe(activation, CONFIG)
    assert rolled_obs.latched is True
    assert rolled_obs.off_exchange_base == "1.0003"
    assert "reverted" in [call.args[0]["kind"] for call in notify.await_args_list]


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
async def test_capability_refusal_keeps_the_balance_backstop_running(
    custody_db, monkeypatch
):
    """The balance backstop is independent of the movement history.

    A capability refusal must not silence the comparison: the last
    committed total is still the operator's accounting, and the standing
    mismatch keeps surfacing through the outage instead of waiting for the
    history to come back.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)  # 1.5 off-exchange
    adapter, _state = _detector_adapter(
        capability=False, balance=("9", "0", "0.00000001")
    )
    detector = AccumulationCustodyDetector(adapter)

    first = await detector.observe(activation, CONFIG)
    assert first is not None and first.capability is False
    # 10 owned - 1.5 off-exchange = 8.5 expected on the venue; 9 is there.
    assert first.cross_check == "venue_surplus"
    assert [call.args[0]["kind"] for call in notify.await_args_list] == ["cross_check"]


@pytest.mark.asyncio
async def test_movement_history_failure_keeps_the_balance_backstop_running(
    custody_db, monkeypatch
):
    """A down history endpoint must not silence the balance backstop.

    The comparison runs on the persisted row before the failure
    propagates to the runtime's failure marker: the outage that creates
    the deficit is exactly the outage in which the backstop must keep
    talking.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)  # 1.5 off-exchange
    adapter, _state = _detector_adapter(balance=("9", "0", "0.00000001"))
    adapter.account_movements = AsyncMock(side_effect=ConnectionError("down"))
    detector = AccumulationCustodyDetector(adapter)

    with pytest.raises(ConnectionError):
        await detector.observe(activation, CONFIG)
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.last_cross_check == "venue_surplus"
    assert [call.args[0]["kind"] for call in notify.await_args_list] == ["cross_check"]


@pytest.mark.asyncio
async def test_capability_probe_failure_keeps_the_balance_backstop_running(
    custody_db, monkeypatch
):
    """A capability probe that dies with a transport error must not silence
    the balance backstop.

    The probe propagates transport and authentication errors (the detector
    backs off and alerts instead of silently degrading) - but a
    history-endpoint-only outage leaves the balance endpoint healthy, and
    that is exactly the outage in which the standing mismatch must keep
    surfacing. The comparison runs on the persisted row before the failure
    propagates to the runtime's failure marker.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)  # 1.5 off-exchange
    adapter, _state = _detector_adapter(balance=("9", "0", "0.00000001"))
    adapter.movement_capability = AsyncMock(side_effect=ConnectionError("down"))
    detector = AccumulationCustodyDetector(adapter)

    with pytest.raises(ConnectionError):
        await detector.observe(activation, CONFIG)
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.last_cross_check == "venue_surplus"
    assert [call.args[0]["kind"] for call in notify.await_args_list] == ["cross_check"]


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
    # The standing backstop compares even the zero ledger: while the full
    # withdrawal is still in transit (uncounted) the venue balance already
    # reflects it, so the in-transit deficit is surfaced as a diagnostic.
    first = await detector.observe(activation, CONFIG)
    assert first.latched is False
    assert first.cross_check == "venue_deficit"

    state["now"] = T0 + HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    # The withdrawal counted: the ledger explains the venue, the in-transit
    # deficit resolves, and the coins are legitimately away.
    assert result.cross_check is None
    assert [call.args[0]["kind"] for call in notify.await_args_list] == [
        "cross_check",
        "latched",
    ]

    # The move ages out of the venue window and is never reported again;
    # then it reverses off-chain and the coins come back to the venue.
    state["movements"] = []
    state["balance"] = ("10", "0", "0.00000001")
    state["now"] = T0 + HORIZON + 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True  # still held: the safe direction
    assert result.cross_check == "venue_surplus"  # but surfaced, not silent
    assert [call.args[0]["kind"] for call in notify.await_args_list] == [
        "cross_check",
        "latched",
        "cross_check",
    ]

    # The same mismatch does not re-alert on the next cross-check.
    state["now"] += 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_surplus"
    assert len(notify.await_args_list) == 3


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


@pytest.mark.asyncio
async def test_cross_check_scopes_the_expectation_to_the_whole_base(
    custody_db, monkeypatch
):
    """The balance read is the unified-account total, which also carries
    co-located same-base positions: a classic DCA deal on another quote
    pair must not read as a standing venue surplus."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await model.OpenTrades.create(
        symbol="BTC/USD",
        deal_id="dca-1",
        lifecycle_mode="classic_dca",
        amount=5.0,
    )
    adapter, state = _detector_adapter(
        movements=[_movement(amount="2")],
        balance=("13", "0", "0.00000001"),  # 10 owned - 2 away + 5 DCA
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    # The standing backstop compares the zero ledger too: the in-transit
    # withdrawal surfaces as a deficit diagnostic until it counts.
    first = await detector.observe(activation, CONFIG)
    assert first.latched is False
    assert first.cross_check == "venue_deficit"
    state["now"] = T0 + HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.cross_check is None  # the co-located DCA base is expected
    assert [call.args[0]["kind"] for call in notify.await_args_list] == [
        "cross_check",
        "latched",
    ]

    # A real surplus on top of the co-located base is still surfaced.
    state["balance"] = ("15", "0", "0.00000001")
    state["now"] += 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_surplus"
    assert (
        sum(
            1
            for call in notify.await_args_list
            if call.args[0]["kind"] == "cross_check"
        )
        == 2
    )

    # And a deficit against the whole-base expectation still is.
    state["balance"] = ("11", "0", "0.00000001")
    state["now"] += 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_deficit"


@pytest.mark.asyncio
async def test_cross_check_scopes_co_located_accumulation_off_exchange(
    custody_db, monkeypatch
):
    """A sibling accumulation position on the same base netted out its own
    off-exchange total: the unified balance carries both positions, and
    each ledger explains its share."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    version = await model.StrategyVersion.create(
        strategy_slug="accumulation",
        version=2,
        ir_json="{}",
        validation_json="{}",
        explanation="fixture",
    )
    other = await model.AccumulationActivation.create(
        symbol="BTC/EUR",
        account_scope="account-1",
        state="enabled",
        explicitly_paused=False,
        strategy_version=version,
    )
    other_holding = await model.OpenTrades.create(
        symbol="BTC/EUR",
        lifecycle_mode="accumulation",
        accumulation_net_quantity="4",
    )
    other.holding_id = other_holding.id
    await other.save()
    await model.AccumulationCustody.create(
        activation=other,
        venue="binance",
        scope="account-1",
        off_exchange_base="3",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="active",
        ledger_json="[]",
    )
    adapter, state = _detector_adapter(
        movements=[_movement(amount="2")],
        # (10 owned - 2 away) + (4 owned - 3 away) = 9
        balance=("9", "0", "0.00000001"),
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    # The standing backstop compares the zero ledger too: the in-transit
    # withdrawal surfaces as a deficit diagnostic until it counts.
    first = await detector.observe(activation, CONFIG)
    assert first.latched is False
    assert first.cross_check == "venue_deficit"
    state["now"] = T0 + HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.cross_check is None
    assert [call.args[0]["kind"] for call in notify.await_args_list] == [
        "cross_check",
        "latched",
    ]


@pytest.mark.asyncio
async def test_cross_check_transition_clears_the_acknowledgment(
    custody_db, monkeypatch
):
    """An acceptance is per mismatch: a kind change or a resolution retires
    it, so a fresh or different mismatch alerts on its own authority."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    adapter, state = _detector_adapter(
        movements=[_movement(amount="4")],
        balance=("4", "0", "0.00000001"),  # expected 6: a 2 BTC UI sale
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)).latched is False
    state["now"] = T0 + HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.cross_check == "venue_deficit"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    row.cross_check_acknowledged_at_ms = T0 + HORIZON + MINUTE
    await row.save()

    # Steady state: the accepted mismatch does not re-alert.
    state["now"] += 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_deficit"
    assert (
        sum(
            1
            for call in notify.await_args_list
            if call.args[0]["kind"] == "cross_check"
        )
        == 1
    )

    # The coins return, plus an unexplained extra: the kind flips and the
    # old acceptance is retired, so the new mismatch alerts.
    state["balance"] = ("10", "0", "0.00000001")
    state["now"] += 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_surplus"
    await row.refresh_from_db()
    assert row.cross_check_acknowledged_at_ms is None
    assert (
        sum(
            1
            for call in notify.await_args_list
            if call.args[0]["kind"] == "cross_check"
        )
        == 2
    )

    # The balance settles at the expectation: resolution retires the record.
    state["balance"] = ("6", "0", "0.00000001")
    state["now"] += 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check is None
    await row.refresh_from_db()
    assert row.last_cross_check == "none"
    assert row.cross_check_acknowledged_at_ms is None

    # A later surplus of the same kind is a fresh mismatch: it alerts again.
    state["balance"] = ("10", "0", "0.00000001")
    state["now"] += 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_surplus"
    assert (
        sum(
            1
            for call in notify.await_args_list
            if call.args[0]["kind"] == "cross_check"
        )
        == 3
    )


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
async def test_stale_scope_row_never_latches_the_current_account(custody_db):
    """The latch reads the row's scope, not just its total: evidence
    observed under another credential is inert for the current account
    (the rebind reset re-anchors it; until then the ownership guard still
    requires the coins on the current account)."""
    from service.accumulation.lifecycle import _custody_latched

    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)  # scope "account-1"
    connection = Tortoise.get_connection("default")
    assert await _custody_latched(activation, connection, "account-1") is True
    assert await _custody_latched(activation, connection, "rotated-scope") is False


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
async def test_dropped_second_retry_close_walks_to_the_original_close_state(
    custody_db,
):
    """A dropped retry of a retry must roll back to the original close's
    pre-close state: an intermediate retry carries "closing" itself, so a
    one-hop rollback would strand the activation in "closing" with no
    pending operation and no available operator command."""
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
    await model.AccumulationLifecycleOperation.create(
        operation_id="retry_close-1",
        activation=activation,
        action="retry_close",
        request_json=json.dumps({"previous_operation_id": "close-0"}),
        status="continued",
        reason="explicit_close_retry",
        previous_state="closing",
        previous_paused=False,
        result_state="closing",
        result_revision=activation.revision,
    )
    await model.AccumulationLifecycleOperation.create(
        operation_id="retry_close-2",
        activation=activation,
        action="retry_close",
        request_json=json.dumps({"previous_operation_id": "retry_close-1"}),
        status="pending",
        previous_state="closing",
        previous_paused=False,
        result_state="closing",
        result_revision=activation.revision,
    )
    await _latched_custody(activation)

    config = {"exchange": "binance", "currency": "USDC"}
    executor = AccumulationCommandExecutor(_sale_adapter(config, T0))
    result = await executor._drop_sale_if_custody_blocked(
        "retry_close-2", "account-1", "BTC/USDC"
    )
    assert result == AccumulationExecutionResult(
        "retry_close-2", "rejected", "OFF_EXCHANGE_CUSTODY_ACTIVE"
    )
    await activation.refresh_from_db()
    assert activation.state == "enabled"  # re-issue-able, not stuck in "closing"
    assert activation.explicitly_paused is False
    assert activation.reason == "OFF_EXCHANGE_CUSTODY_ACTIVE"
    dropped = await model.AccumulationLifecycleOperation.get(
        operation_id="retry_close-2"
    )
    assert dropped.status == "rejected"
    assert dropped.result_state == "enabled"
    assert not await model.PlacementIntent.exists()


@pytest.mark.asyncio
async def test_reconcile_custody_is_allowed_while_closing(custody_db, monkeypatch):
    """The operator releases the latch beside an in-flight close: the
    declaration commits on the custody row while the pending close stays
    current (no revision bump, no wait-reason overwrite)."""
    notify = _spy_command_notifications(monkeypatch)
    activation = await _activation(state="closing", holding_quantity="10")
    await _pending_sale_operation(activation, "close")
    await _latched_custody_with_ledger(activation)
    service = AccumulationLifecycleService(None)
    revision = activation.revision

    payload = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-closing-1",
        "expected_revision": revision,
        "off_exchange_base": "0",
        "custody_revision": 0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_reconciled"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.off_exchange_base == "0"
    assert row.state == "none"
    await activation.refresh_from_db()
    assert activation.state == "closing"
    assert activation.revision == revision
    close = await model.AccumulationLifecycleOperation.get(operation_id="close-1")
    assert close.status == "pending"
    assert close.result_revision == activation.revision
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconcile_repairs_an_unreadable_fee_record(custody_db, monkeypatch):
    """The close and archive readers reject a fee record they cannot read
    instead of dropping a recognized charge; the reconcile is the repair
    path, and the repair is journaled on the command result."""
    _notify = _spy_command_notifications(monkeypatch)
    activation = await _activation(state="closing", holding_quantity="10")
    await _latched_custody_with_ledger(activation)
    await model.AccumulationCustody.filter(activation_id=activation.id).update(
        recognized_fees_json="{broken"
    )
    service = AccumulationLifecycleService(None)
    result = await service.submit(
        {
            "symbol": "BTC/USDC",
            "action": "reconcile_custody",
            "operation_id": "rc-fees-1",
            "expected_revision": activation.revision,
            "off_exchange_base": "0",
            "custody_revision": 0,
        },
        account_scope="account-1",
    )
    assert result.status == "applied"
    assert result.reason == "custody_reconciled_fee_record_repaired"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.recognized_fees_json == "[]"
    operation = await model.AccumulationLifecycleOperation.get(operation_id="rc-fees-1")
    assert operation.reason == "custody_reconciled_fee_record_repaired"


@pytest.mark.asyncio
async def test_reconcile_repairs_a_container_invalid_ledger(custody_db, monkeypatch):
    """A ledger the container gate rejects (a duplicate movement id) must not
    survive the reconcile: appending the marker to the damaged list would
    report success while the detector's fold stays refused forever and the
    latch unrepairable. The declaration replaces the damaged evidence, so
    the ledger resets to just the new marker and the repair is journaled."""
    _notify = _spy_command_notifications(monkeypatch)
    activation = await _activation(state="closing", holding_quantity="10")
    await _latched_custody_with_ledger(activation)
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    ledger = json.loads(row.ledger_json)
    ledger.append(dict(ledger[0]))  # duplicate movement id: container invalid
    damaged_json = json.dumps(ledger, sort_keys=True)
    assert not custody_ledger_valid(damaged_json)
    await model.AccumulationCustody.filter(activation_id=activation.id).update(
        ledger_json=damaged_json
    )
    service = AccumulationLifecycleService(None)
    result = await service.submit(
        {
            "symbol": "BTC/USDC",
            "action": "reconcile_custody",
            "operation_id": "rc-ledger-1",
            "expected_revision": activation.revision,
            "off_exchange_base": "0",
            "custody_revision": 0,
        },
        account_scope="account-1",
    )
    assert result.status == "applied"
    assert result.reason == "custody_reconciled_ledger_repaired"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    # The damaged entries are gone: only the marker the declaration wrote
    # remains, and the container gate now admits the ledger, so the next
    # poll folds fresh venue evidence instead of refusing it.
    entries = json.loads(row.ledger_json)
    assert len(entries) == 1
    assert entries[0]["reconciliation"] is True
    assert entries[0]["declared"] == "0"
    assert entries[0]["covered"] == []
    assert custody_ledger_valid(row.ledger_json)
    assert row.recognized_fees_json == "[]"
    assert row.custody_fee_base == "0"
    assert row.off_exchange_base == "0"
    operation = await model.AccumulationLifecycleOperation.get(
        operation_id="rc-ledger-1"
    )
    assert operation.reason == "custody_reconciled_ledger_repaired"


@pytest.mark.asyncio
async def test_reconcile_delta_is_computed_against_the_projected_total(
    custody_db, monkeypatch
):
    """A reconciliation declares the post-settlement truth and stays
    authoritative across the poll cadence.

    A deposit still debouncing is not counted yet but will be on the next
    finality pass, so its contribution is already inside the operator's
    declaration. Computing the delta against the counted total alone
    double-counts the pending move: a reconciliation entry cancels it once,
    the finality pass counts it again, and the total drops below tolerance,
    releasing the latch over coins still in cold storage. The declaration is
    persisted as ledger evidence even when the delta is zero: the marker
    records the declared value and the unsettled moves it already accounts
    for, so the next poll cannot overwrite it with the counted total, and
    the venue residual clearing cannot erase it while its window is open.
    """
    _spy_command_notifications(monkeypatch)
    activation = await _activation()
    pending_deposit = dict(
        LEDGER_WITHDRAWAL,
        movement_id="d1",
        direction="in",
        amount="1",
        fee="0",
        counted=False,
        counted_ms=None,
        final_since_ms=None,
        status="pending",
        txid=None,
    )
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([LEDGER_WITHDRAWAL, pending_deposit], sort_keys=True),
    )
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-pending-1",
        "expected_revision": activation.revision,
        # Post-settlement truth: the pending 1.0 return lands, 0.5 stays out.
        "off_exchange_base": "0.5",
        "custody_revision": 0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_reconciled"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.off_exchange_base == "0.5"
    assert row.state == "active"
    # The delta against the projected total (1.5 - 1.0) is zero, but the
    # declaration is persisted as ledger evidence anyway: the zero-delta
    # marker records the declared value and the unsettled move it already
    # accounts for, so the pending move is counted exactly once and the
    # declaration survives the poll cadence.
    entries = json.loads(row.ledger_json)
    ids = [entry["movement_id"] for entry in entries]
    assert ids == ["m1", "d1", "reconciliation-rc-pending-1"]
    marker = entries[2]
    assert marker["reconciliation"] is True
    assert marker["declared"] == "0.5"
    assert marker["covered"] == ["d1"]
    assert marker["amount"] == "0"
    assert marker["counted"] is True

    # While the return is still debouncing the declaration stays
    # authoritative: the poll's counted total (1.5) does not overwrite it.
    # The deposit then settles: the finality pass counts it, the
    # reconciliation window closes, and the total lands on the declared
    # 0.5, still latched. With the pre-fix counted-only poll the first
    # observation would have re-persisted 1.5, reblocking a sale the
    # operator had just reconciled.
    adapter, state = _detector_adapter(
        movements=[
            _movement(amount="1.5", fee="0.0003"),
            _movement(movement_id="d1", direction=MOVEMENT_IN, amount="1"),
        ],
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    state["now"] = T0 + 2 * HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "0.5"  # the declaration, not the counted total
    state["now"] = T0 + 3 * HORIZON
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "0.5"


@pytest.mark.asyncio
async def test_set_custody_tolerance_is_allowed_while_closing(custody_db, monkeypatch):
    """Tolerance re-declaration beside an in-flight close applies on the
    custody row and leaves the pending close current."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(state="closing", holding_quantity="10")
    await _pending_sale_operation(activation, "close")
    await _latched_custody_with_ledger(activation)
    service = AccumulationLifecycleService(None)
    revision = activation.revision

    payload = {
        "symbol": "BTC/USDC",
        "action": "set_custody_tolerance",
        "operation_id": "ct-closing-1",
        "expected_revision": revision,
        "dust_tolerance": "2",
        "custody_revision": 0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_tolerance_updated"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.dust_tolerance == "2"
    assert row.dust_tolerance_source == "operator"
    await activation.refresh_from_db()
    assert activation.state == "closing"
    assert activation.revision == revision
    close = await model.AccumulationLifecycleOperation.get(operation_id="close-1")
    assert close.status == "pending"
    assert close.result_revision == activation.revision


@pytest.mark.asyncio
async def test_set_custody_tolerance_is_allowed_while_selling_partial(
    custody_db, monkeypatch
):
    """A pending partial sale that failed its custody preflight must not
    lock out its own recovery: the review-based custody commands are
    admitted beside selling_partial exactly as beside closing. They
    mutate only the custody row and never authorize the sale - the
    sale's own retry preflight re-checks the latch from the custody
    row before submission.

    Before the fix the command was refused with "This lifecycle
    already has work in progress" (PAUSE is refused for
    selling_partial too), so a stuck partial sale had no normal
    operator recovery: no reconcile, no acknowledge, no tolerance."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(state="selling_partial", holding_quantity="10")
    await _pending_sale_operation(activation, "sell_partial", requested_quantity="5")
    await _latched_custody_with_ledger(activation)
    service = AccumulationLifecycleService(None)
    revision = activation.revision

    payload = {
        "symbol": "BTC/USDC",
        "action": "set_custody_tolerance",
        "operation_id": "ct-selling-partial-1",
        "expected_revision": revision,
        "dust_tolerance": "2",
        "custody_revision": 0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_tolerance_updated"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.dust_tolerance == "2"
    assert row.dust_tolerance_source == "operator"
    await activation.refresh_from_db()
    assert activation.state == "selling_partial"
    assert activation.revision == revision  # not advanced: sale stays current
    sale = await model.AccumulationLifecycleOperation.get(operation_id="sell_partial-1")
    assert sale.status == "pending"
    assert sale.result_revision == activation.revision


@pytest.mark.asyncio
async def test_set_custody_tolerance_rejects_an_unreadable_ledger(
    custody_db, monkeypatch
):
    """A tolerance update must not re-derive the total from unreadable
    evidence: it is rejected so the latch holds until the operator reconciles.

    Before the fix, the command's parser dropped the corrupt entry, summed to
    zero, and overwrote the persisted off-exchange total, releasing the latch.
    """
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    corrupt = dict(LEDGER_WITHDRAWAL, amount="1.2xyz")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([corrupt], sort_keys=True),
    )
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "set_custody_tolerance",
        "operation_id": "ct-unreadable-1",
        "expected_revision": activation.revision,
        "dust_tolerance": "2",
        "custody_revision": 0,
    }
    with pytest.raises(AccumulationStateError):
        await service.submit(payload, account_scope="account-1")
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    # The latch and the last known total are untouched.
    assert row.off_exchange_base == "1.5"
    assert row.dust_tolerance == "0.0003"
    assert row.state == "active"


@pytest.mark.asyncio
async def test_set_custody_tolerance_rejects_an_undercounting_ledger(
    custody_db, monkeypatch
):
    """A tolerance update must not re-derive the total from a ledger
    that under-sums it: a syntactically valid ledger whose entries
    count toward nothing re-derives a zero total, which would zero an
    unexplained positive total and release the latch. The command is
    rejected so the latch holds until the operator reconciles.

    Before the fix, an ordinary tolerance change on a corrupted row
    overwrote the persisted total with the re-derived zero - the one
    remaining path that could silently release the sell latch over
    coins still off-exchange.
    """
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    entry = dict(
        LEDGER_WITHDRAWAL,
        movement_id="m-gone",
        counted=False,
        counted_ms=None,
    )
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([entry], sort_keys=True),
    )
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "set_custody_tolerance",
        "operation_id": "ct-undercount-1",
        "expected_revision": activation.revision,
        "dust_tolerance": "2",
        "custody_revision": 0,
    }
    with pytest.raises(AccumulationStateError):
        await service.submit(payload, account_scope="account-1")
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    # The latch and the last known total are untouched.
    assert row.off_exchange_base == "1.5"
    assert row.dust_tolerance == "0.0003"
    assert row.state == "active"


@pytest.mark.asyncio
async def test_dropped_sell_partial_rolls_back_to_enabled(custody_db):
    """The untested matrix cell: sell_partial x custody_drop."""
    activation = await _activation(state="selling_partial", holding_quantity="10")
    await _pending_sale_operation(activation, "sell_partial", requested_quantity="5")
    await _latched_custody(activation)

    config = {"exchange": "binance", "currency": "USDC"}
    executor = AccumulationCommandExecutor(_sale_adapter(config, T0))
    result = await executor._drop_sale_if_custody_blocked(
        "sell_partial-1", "account-1", "BTC/USDC"
    )
    assert result == AccumulationExecutionResult(
        "sell_partial-1", "rejected", "OFF_EXCHANGE_CUSTODY_ACTIVE"
    )
    await activation.refresh_from_db()
    assert activation.state == "enabled"
    assert activation.reason == "OFF_EXCHANGE_CUSTODY_ACTIVE"
    operation = await model.AccumulationLifecycleOperation.get(
        operation_id="sell_partial-1"
    )
    assert operation.status == "rejected"
    assert operation.result_state == "enabled"
    assert not await model.PlacementIntent.exists()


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
            {
                "quote_cost": "100",
                "filled": "10",
                "allocated_basis": "90",
                "fees": {"USDC": "1"},
            },
            side="sell",
            timestamp_ms=T0,
            connection=connection,
        )
    totals = await model.AccumulationReturnTotals.get(activation=activation)
    # Sell profit 100 - 1 (fee) - 90 (basis) - 0.0003 BTC * 10 (close mark).
    # The base-denominated transfer fee is converted to quote at this close's
    # mark; pinning the unit-mixed value (8.9997) is the regression.
    assert Decimal(totals.realized_quote) == Decimal("8.997")
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0"  # cycle reset, no double attribution
    # The quote-denominated charge is durable: the rebuild subtracts it.
    fees = json.loads(custody.recognized_fees_json)
    assert len(fees) == 1
    assert fees[0]["date"] == (
        datetime.fromtimestamp(T0 / 1000, timezone.utc).date().isoformat()
    )
    assert Decimal(fees[0]["quote"]) == Decimal("0.003")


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


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_close_without_a_sell_mark_keeps_the_fee_unrecognized(custody_db):
    """Without a usable sell mark the fee is kept, never deducted unit-mixed."""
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
    # No mark in the delta: the base fee cannot be priced, so it stays.
    assert Decimal(totals.realized_quote) == Decimal("9")
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    assert custody.custody_fee_base == "0.0003"  # kept for a usable close
    ledger = json.loads(custody.ledger_json)
    assert all(entry.get("fee_recognized_ms") is None for entry in ledger)


@pytest.mark.asyncio
async def test_recognized_fee_is_not_recounted_by_the_next_poll(
    custody_db, monkeypatch
):
    """A close marks the ledger; the poll's recompute keeps the column at zero."""
    from service.accumulation.return_totals import record_return_delta
    from tortoise.transactions import in_transaction

    activation = await _activation(holding_quantity="10")
    await model.AccumulationReturnTotals.create(activation=activation)
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([LEDGER_WITHDRAWAL], sort_keys=True),
        last_seen_cursor=T0 - 10 * MINUTE,
    )
    inventory = SimpleNamespace(
        quantity="0", remaining_cost="0", basis_provenance="exchange_fills"
    )
    async with in_transaction() as connection:
        await record_return_delta(
            activation,
            inventory,
            {
                "quote_cost": "15",
                "filled": "10",
                "allocated_basis": "12",
                "fees": {},
            },
            side="sell",
            timestamp_ms=T0,
            connection=connection,
        )
    custody = await model.AccumulationCustody.get(activation_id=activation.id)
    # The close deducts 0.0003 BTC * 1.5 mark and marks the ledger entry.
    assert custody.custody_fee_base == "0"
    entry = json.loads(custody.ledger_json)[0]
    assert entry["fee_recognized_ms"] == T0

    # The next poll recomputes the fee column from the ledger (and the cursor
    # advances, so the row is rewritten). Without the mark the fee would be
    # counted again and charged a second time on the next close.
    _notify = _spy_notifications(monkeypatch)
    adapter, _state = _detector_adapter(movements=[])
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result.custody_fee_base == "0"
    fresh = await model.AccumulationCustody.get(activation_id=activation.id)
    assert fresh.custody_fee_base == "0"
    assert json.loads(fresh.ledger_json)[0]["fee_recognized_ms"] == T0


def test_custody_totals_mirror_excludes_recognized_fees():
    """The command-side mirror agrees with the detector's recompute."""
    from service.accumulation.lifecycle import _custody_totals

    marked = dict(LEDGER_WITHDRAWAL)
    marked["fee_recognized_ms"] = T0
    unmarked = dict(LEDGER_WITHDRAWAL)
    unmarked["movement_id"] = "m2"
    unmarked["fee"] = "0.0001"
    total, fee_total = _custody_totals([marked, unmarked])
    # Only the unmarked fee is still chargeable at the next close.
    assert fee_total == Decimal("0.0001")
    # The off-exchange total is unaffected by the recognition mark.
    assert total == Decimal("3.0")


def test_shared_ledger_totals_fold_counts_only_outstanding_moves():
    """The contracts fold is the one arithmetic every surface reads.

    Counted outbound adds and counted inbound subtracts; uncounted,
    internal and cleared entries stay out of the total. Fees count until
    they are recognized - clearing a total does not retire a fee - and a
    cleared entry's fee still contributes until recognition. The detector
    fold and the operator commands read this one function, so the mixed
    ledger below pins both halves of the shared contract.
    """
    outbound = dict(LEDGER_WITHDRAWAL)
    returned = dict(
        LEDGER_WITHDRAWAL, movement_id="m2", direction="in", amount="0.5", fee="0.0001"
    )
    pending = dict(LEDGER_WITHDRAWAL, movement_id="m3", counted=False)
    internal = dict(LEDGER_WITHDRAWAL, movement_id="m4", internal=True, amount="9")
    cleared = dict(
        LEDGER_WITHDRAWAL, movement_id="m5", cleared=True, amount="7", fee="0.0002"
    )
    recognized = dict(
        LEDGER_WITHDRAWAL,
        movement_id="m6",
        amount="0.25",
        fee="0.0004",
        fee_recognized_ms=T0,
    )
    entries = custody_ledger_entries(
        json.dumps([outbound, returned, pending, internal, cleared, recognized])
    )
    assert len(entries) == 6
    total, fee_total = custody_ledger_totals(entries)
    # 1.5 out - 0.5 in + 0.25 out; pending, internal and cleared stay out.
    assert total == Decimal("1.25")
    # 0.0003 + 0.0001 + the cleared entry's 0.0002; the recognized
    # 0.0004 is frozen with its durable P&L record and stays out.
    assert fee_total == Decimal("0.0006")


@pytest.mark.asyncio
async def test_reanchored_cross_check_surfaces_a_move_missed_in_the_gap(
    custody_db, monkeypatch
):
    """A stale baseline re-anchors; the forced check compares even empty ledgers."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    # The row was last polled five horizons ago with an empty ledger (e.g.
    # after downtime); a withdrawal inside the gap is not in it.
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="none",
        ledger_json="[]",
        last_seen_cursor=T0 - 5 * HORIZON,
    )
    adapter, _state = _detector_adapter(
        movements=[],
        balance=("2", "0", "0.00000001"),  # 8 BTC left the venue in the gap
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.cross_check == "venue_deficit"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.last_seen_cursor == T0  # re-anchored to now
    assert row.last_cross_check == "venue_deficit"
    assert any(call.args[0]["kind"] == "cross_check" for call in notify.await_args_list)


@pytest.mark.asyncio
async def test_steady_state_polls_do_not_bump_the_review_revision(
    custody_db, monkeypatch
):
    """Fetch bookkeeping must not invalidate an operator review.

    In steady state the fold advances the cursor to now on every poll, and
    a re-anchor flaps the force marker in the same poll: neither is a
    custody change, so the review revision stands until an event or a
    visible field moves, and a review that spans a poll boundary commits
    against the revision it reviewed.
    """
    notify = _spy_notifications(monkeypatch)
    activation = await _activation()
    adapter, state = _detector_adapter()
    detector = AccumulationCustodyDetector(adapter)
    # First poll: the reset creates the row and moves the revision once.
    state["now"] = T0
    first = await detector.observe(activation, CONFIG)
    assert first.latched is False
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    revision = row.revision
    assert revision == 1
    # Steady-state poll: the cursor advances to now and the row is saved,
    # but nothing operator-visible moved, so the revision stands.
    state["now"] = T0 + CUSTODY_POLL_MS
    await detector.observe(activation, CONFIG)
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.last_seen_cursor == T0 + CUSTODY_POLL_MS
    assert row.revision == revision
    # The re-anchor flaps the force marker in the same poll as the cursor
    # jump: still bookkeeping, still no bump.
    state["now"] = T0 + 3 * HORIZON + CUSTODY_POLL_MS
    await detector.observe(activation, CONFIG)
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.last_seen_cursor == T0 + 3 * HORIZON + CUSTODY_POLL_MS
    assert row.cross_check_force is True
    assert row.revision == revision
    # A ledger change is visible: the revision moves with it.
    state["now"] = T0 + 3 * HORIZON + 2 * CUSTODY_POLL_MS
    state["movements"] = [
        _movement(
            movement_id="w1",
            amount="1",
            observed_at_ms=T0 + 3 * HORIZON,
        )
    ]
    await detector.observe(activation, CONFIG)
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.revision == revision + 1
    # The latch event is visible too: one more move, no more.
    state["now"] = T0 + 4 * HORIZON + 2 * CUSTODY_POLL_MS
    latched = await detector.observe(activation, CONFIG)
    assert latched.latched is True
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.revision == revision + 2
    assert "latched" in [call.args[0]["kind"] for call in notify.await_args_list]


@pytest.mark.asyncio
async def test_midflight_operator_commit_survives_the_stale_fold(custody_db):
    """An operator commit landing while exchange I/O is in flight is not clobbered."""
    activation = await _activation(holding_quantity="10")
    row = await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([LEDGER_WITHDRAWAL], sort_keys=True),
        last_seen_cursor=T0 - 10 * MINUTE,
    )
    reached = asyncio.Event()
    release = asyncio.Event()
    adapter, _state = _detector_adapter(movements=[])
    original_movements = adapter.account_movements

    async def gated_movements(*args, **kwargs):
        reached.set()
        await release.wait()
        return await original_movements(*args, **kwargs)

    adapter.account_movements = gated_movements
    detector = AccumulationCustodyDetector(adapter)
    task = asyncio.create_task(detector.observe(activation, CONFIG))
    await reached.wait()
    # The operator's reconciliation commits while the poll's exchange I/O is
    # still in flight. The fee stays recorded until a close recognizes it.
    ledger = json.loads(row.ledger_json)
    # The marker carries the shape the reconcile command writes (covered and
    # declared included) so the container validator admits it and the fold
    # actually runs against the committed declaration.
    ledger.append(
        {
            "movement_id": "reconciliation-op-1",
            "direction": "in",
            "amount": "1.5",
            "fee": "0",
            "counted": True,
            "internal": False,
            "status": "final",
            "first_seen_ms": T0,
            "observed_ms": T0,
            "reconciliation": True,
            "declared": "0",
            "covered": ["m1"],
        }
    )
    row.off_exchange_base = "0"
    row.state = "none"
    row.ledger_json = json.dumps(ledger, sort_keys=True)
    row.latched_since_ms = None
    await row.save()
    release.set()
    result = await task
    assert result.latched is False
    fresh = await model.AccumulationCustody.get(activation_id=activation.id)
    # The committed declaration survives; the stale snapshot is not written
    # back over it.
    assert fresh.off_exchange_base == "0"
    assert fresh.state == "none"
    assert fresh.custody_fee_base == "0.0003"
    ids = [entry["movement_id"] for entry in json.loads(fresh.ledger_json)]
    assert "reconciliation-op-1" in ids
    assert "m1" in ids


def test_cursor_never_slides_past_an_unresolved_movement():
    """A pending move pins the query window at its venue timestamp.

    The history fetch is filtered by the venue's ``since``, so the pin must key
    on the venue's own timestamp (observed_ms), not on when the bot first saw
    the move: a withdrawal first seen minutes after its venue timestamp would
    otherwise fall out of the results before the finality horizon and be
    counted from a single cached sighting.
    """
    pending_entry = dict(LEDGER_WITHDRAWAL)
    pending_entry.update(
        status="pending", counted=False, counted_ms=None, final_since_ms=None
    )
    # LEDGER_WITHDRAWAL: first_seen_ms=T0, observed_ms=T0-10min. The pin keys
    # on the venue timestamp, not the first sighting.
    assert _next_cursor(T0, [pending_entry], T0 + 10 * HORIZON) == (
        T0 - 10 * MINUTE + HORIZON
    )
    # A legacy entry without a venue timestamp falls back to first sighting.
    legacy = dict(pending_entry)
    del legacy["observed_ms"]
    assert _next_cursor(T0, [legacy], T0 + 10 * HORIZON) == T0 + HORIZON
    # A resolved ledger (counted or failed) lets the window track the clock.
    assert _next_cursor(T0, [LEDGER_WITHDRAWAL], T0 + 10 * HORIZON) == T0 + 10 * HORIZON
    failed_entry = dict(LEDGER_WITHDRAWAL)
    failed_entry.update(status="failed", counted=False)
    assert _next_cursor(T0, [failed_entry], T0 + 10 * HORIZON) == T0 + 10 * HORIZON
    assert _next_cursor(T0, [], T0 + 10 * HORIZON) == T0 + 10 * HORIZON


@pytest.mark.asyncio
async def test_stale_baseline_with_unresolved_move_does_not_reanchor(custody_db):
    """A pending move keeps the evidence window open past the re-anchor point."""
    activation = await _activation(holding_quantity="10")
    pending_entry = dict(LEDGER_WITHDRAWAL)
    pending_entry.update(
        status="pending", counted=False, counted_ms=None, final_since_ms=None
    )
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="none",
        ledger_json=json.dumps([pending_entry], sort_keys=True),
        last_seen_cursor=T0,
    )
    adapter, state = _detector_adapter(movements=[])
    state["now"] = T0 + 10 * HORIZON  # far past the 2*HORIZON re-anchor point
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    # Without the pin the cursor would re-anchor to now (T0 + 10*HORIZON) and
    # the pending move would age out of the evidence before it settles. The
    # pin keys on the venue timestamp (observed_ms = T0 - 10min), not the
    # first sighting (T0).
    assert row.last_seen_cursor == T0 - 10 * MINUTE + HORIZON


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

# A counted 0.5 withdrawal beside a still-pending 28-digit withdrawal:
# their sum carries into a 29th significant digit in the detector's
# 28-digit context, so the declaration that names the exact sum does
# not round-trip the re-derivation.
CARRY_LEDGER = [
    {
        "amount": "0.5",
        "counted": True,
        "counted_ms": T0,
        "direction": "out",
        "fee": "0.0003",
        "final_since_ms": T0,
        "first_seen_ms": T0,
        "internal": False,
        "movement_id": "m1",
        "observed_ms": T0 - 10 * MINUTE,
        "status": "final",
        "txid": "chain-tx-1",
    },
    {
        "amount": "0.7345678901234567890123456789",
        "counted": False,
        "direction": "out",
        "fee": "0",
        "final_since_ms": T0,
        "first_seen_ms": T0,
        "internal": False,
        "movement_id": "m2",
        "observed_ms": T0 - MINUTE,
        "status": "final",
        "txid": "chain-tx-2",
    },
]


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
        "custody_revision": 0,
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
async def test_reconcile_stores_the_rederived_total_on_a_carrying_declaration(
    custody_db, monkeypatch
):
    """The persisted total is the detector's own re-derivation, never the
    raw operator input: 0.5 plus the 28-digit pending move carries into
    a 29th significant digit, so the declaration does not round-trip
    the 28-digit context. Storing the raw value would leave stored !=
    derived - the restore gate's exact agreement would reject the
    instance's own backup and the fold's one-directional check would
    freeze - while the re-derivation agrees by construction."""
    notify = _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps(list(CARRY_LEDGER), sort_keys=True),
    )
    service = AccumulationLifecycleService(None)
    declared = "1.2345678901234567890123456789"
    payload = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-1",
        "expected_revision": activation.revision,
        "off_exchange_base": declared,
        "custody_revision": 0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_reconciled"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    # The re-derivation rounds the 29-significant-digit carry to 28
    # digits: it differs from the raw declaration, and it is exactly
    # the value the restore gate and the fold re-derive.
    assert row.off_exchange_base == "1.234567890123456789012345679"
    assert row.off_exchange_base != declared
    assert row.state == "active"
    assert row.custody_fee_base == "0.0003"
    entries = json.loads(row.ledger_json)
    assert [entry["movement_id"] for entry in entries] == [
        "m1",
        "m2",
        "reconciliation-rc-1",
    ]
    marker = entries[2]
    assert marker["direction"] == "in"
    assert marker["amount"] == "0.0000000000000000000000000001"
    assert marker["counted"] is True
    assert marker["reconciliation"] is True
    assert marker["declared"] == declared
    assert marker["covered"] == ["m2"]
    # The exact restore gate re-derives the stored total from the
    # ledger: agreement by construction, in either rounding direction.
    assert not custody_totals_disagree(
        entries,
        Decimal(row.off_exchange_base),
        Decimal(row.custody_fee_base),
    )
    # The operator's statement stays in the notification payload.
    sent = notify.await_args_list[-1].args[0]
    assert sent["off_exchange_base"] == declared
    assert declared in sent["message"]


@pytest.mark.asyncio
async def test_reconcile_stores_the_rederived_total_on_a_29_digit_declaration(
    custody_db, monkeypatch
):
    """A 29-significant-digit declaration against a closed window: the
    marker's delta rounds down in the 28-digit context, so the stored
    total falls below the raw declaration - the direction that, before
    this fix, also froze the fold's one-directional check."""
    notify = _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([dict(CARRY_LEDGER[0])], sort_keys=True),
    )
    service = AccumulationLifecycleService(None)
    declared = "0.73456789012345678901234567891"
    payload = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-1",
        "expected_revision": activation.revision,
        "off_exchange_base": declared,
        "custody_revision": 0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    # The 29th significant digit does not survive the 28-digit context:
    # the re-derivation is stored, the raw declaration is journaled in
    # the marker and the notification.
    assert row.off_exchange_base == "0.7345678901234567890123456789"
    assert row.off_exchange_base != declared
    assert row.state == "active"
    entries = json.loads(row.ledger_json)
    marker = entries[1]
    assert marker["direction"] == "out"
    assert marker["amount"] == "0.2345678901234567890123456789"
    assert marker["declared"] == declared
    assert marker["covered"] == []
    # Both the exact restore gate and the fold's one-directional check
    # agree with the stored total.
    assert not custody_totals_disagree(
        entries,
        Decimal(row.off_exchange_base),
        Decimal(row.custody_fee_base),
    )
    assert not custody_total_unexplained(
        entries,
        Decimal(row.off_exchange_base),
        Decimal(row.custody_fee_base),
    )
    sent = notify.await_args_list[-1].args[0]
    assert sent["off_exchange_base"] == declared


@pytest.mark.asyncio
async def test_reconcile_stacked_markers_keep_the_rederived_total(
    custody_db, monkeypatch
):
    """A second declaration while the first reconciliation window is
    still open stacks a second marker; the stored total keeps keying
    off the detector's re-derivation over the whole entry set."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps(list(CARRY_LEDGER), sort_keys=True),
    )
    service = AccumulationLifecycleService(None)
    first = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-1",
        "expected_revision": activation.revision,
        "off_exchange_base": "1.2345678901234567890123456789",
        "custody_revision": 0,
    }
    result = await service.submit(first, account_scope="account-1")
    assert result.status == "applied"
    await activation.refresh_from_db()
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    second = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-2",
        "expected_revision": activation.revision,
        "off_exchange_base": "1.2",
        "custody_revision": row.revision,
    }
    result = await service.submit(second, account_scope="account-1")
    assert result.status == "applied"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.off_exchange_base == "1.200000000000000000000000000"
    assert row.state == "active"
    entries = json.loads(row.ledger_json)
    assert [entry["movement_id"] for entry in entries] == [
        "m1",
        "m2",
        "reconciliation-rc-1",
        "reconciliation-rc-2",
    ]
    assert entries[2]["declared"] == "1.2345678901234567890123456789"
    assert entries[3]["declared"] == "1.2"
    assert entries[3]["amount"] == "0.034567890123456789012345679"
    assert not custody_totals_disagree(
        entries,
        Decimal(row.off_exchange_base),
        Decimal(row.custody_fee_base),
    )


@pytest.mark.asyncio
async def test_reconcile_updates_the_latched_since_bookkeeping(custody_db, monkeypatch):
    """The command flips the latch like the fold: a release clears the
    detected-since, a re-latch starts a fresh one, and a still-latched
    declaration keeps the original detection."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    row.latched_since_ms = T0
    await row.save()
    service = AccumulationLifecycleService(None)

    # Still latched: the original detection is kept.
    result = await service.submit(
        {
            "symbol": "BTC/USDC",
            "action": "reconcile_custody",
            "operation_id": "rc-1",
            "expected_revision": activation.revision,
            "off_exchange_base": "3",
            "custody_revision": row.revision,
        },
        account_scope="account-1",
    )
    assert result.status == "applied"
    await activation.refresh_from_db()
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.state == "active"
    assert row.latched_since_ms == T0

    # Within tolerance: the latch releases, the detected-since clears.
    result = await service.submit(
        {
            "symbol": "BTC/USDC",
            "action": "reconcile_custody",
            "operation_id": "rc-2",
            "expected_revision": activation.revision,
            "off_exchange_base": "0",
            "custody_revision": row.revision,
        },
        account_scope="account-1",
    )
    assert result.status == "applied"
    await activation.refresh_from_db()
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.state == "none"
    assert row.latched_since_ms is None

    # Back above the threshold: a fresh detection, not the stale one.
    result = await service.submit(
        {
            "symbol": "BTC/USDC",
            "action": "reconcile_custody",
            "operation_id": "rc-3",
            "expected_revision": activation.revision,
            "off_exchange_base": "3",
            "custody_revision": row.revision,
        },
        account_scope="account-1",
    )
    assert result.status == "applied"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.state == "active"
    assert row.latched_since_ms is not None
    assert row.latched_since_ms > T0


@pytest.mark.asyncio
async def test_set_custody_tolerance_updates_the_latched_since_bookkeeping(
    custody_db, monkeypatch
):
    """The tolerance command flips the latch like the fold: releasing it
    clears the detected-since, re-crossing the new threshold starts a
    fresh one, and a still-latched threshold keeps the original."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    row.latched_since_ms = T0
    await row.save()
    service = AccumulationLifecycleService(None)

    def tolerance_payload(operation_id, dust_tolerance, revision):
        return {
            "symbol": "BTC/USDC",
            "action": "set_custody_tolerance",
            "operation_id": operation_id,
            "expected_revision": activation.revision,
            "dust_tolerance": dust_tolerance,
            "custody_revision": revision,
        }

    # A still-latched threshold: the original detection is kept.
    result = await service.submit(
        tolerance_payload("tol-1", "0.0001", row.revision),
        account_scope="account-1",
    )
    assert result.status == "applied"
    await activation.refresh_from_db()
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.state == "active"
    assert row.latched_since_ms == T0

    # Above the total: the latch releases, the detected-since clears.
    result = await service.submit(
        tolerance_payload("tol-2", "2", row.revision),
        account_scope="account-1",
    )
    assert result.status == "applied"
    await activation.refresh_from_db()
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.state == "dust_pending"
    assert row.latched_since_ms is None

    # Back below the total: a fresh detection, not the stale one.
    result = await service.submit(
        tolerance_payload("tol-3", "0.0001", row.revision),
        account_scope="account-1",
    )
    assert result.status == "applied"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.state == "active"
    assert row.latched_since_ms is not None
    assert row.latched_since_ms > T0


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
        "custody_revision": 0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    # The stored total is the detector's own re-derivation (the 1.5
    # ledger entry plus the marker delta) in the pipeline's canonical
    # form: numerically the declared value, string form normalized -
    # the same contract as the tolerance command's write.
    assert row.off_exchange_base == "4.0"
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
        "custody_revision": 0,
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
            "custody_revision": 0,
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
        "custody_revision": 0,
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
            "custody_revision": 0,
        }
        with pytest.raises(AccumulationStateError):
            AccumulationCommand.from_dict(payload)


@pytest.mark.asyncio
async def test_set_custody_tolerance_rejects_an_expanding_exponent_form(custody_db):
    # "1e-128" is inside the parser's length and exponent bounds, but its
    # canonical form is 130 characters: admitting it would persist a value
    # the fold's own re-canonicalization rejects on every poll.
    payload = {
        "symbol": "BTC/USDC",
        "action": "set_custody_tolerance",
        "operation_id": "tol-bound",
        "expected_revision": 0,
        "dust_tolerance": "1e-128",
        "custody_revision": 0,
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
            "custody_revision": 0,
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
    # The standing backstop compares the zero ledger too: the in-transit
    # withdrawal surfaces as a deficit diagnostic until it counts.
    first = await detector.observe(activation, CONFIG)
    assert first.latched is False
    assert first.cross_check == "venue_deficit"
    state["now"] = T0 + HORIZON
    assert (await detector.observe(activation, CONFIG)).latched is True
    state["movements"] = []
    state["balance"] = ("10", "0", "0.00000001")
    state["now"] = T0 + HORIZON + 15 * MINUTE
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_surplus"
    # in-transit deficit + latched + venue surplus
    assert len(notify.await_args_list) == 3

    # A fresh detector (process restart) sees the persisted kind: no re-alert.
    state["now"] += 15 * MINUTE
    restarted = AccumulationCustodyDetector(adapter)
    result = await restarted.observe(activation, CONFIG)
    assert result.cross_check == "venue_surplus"
    assert len(notify.await_args_list) == 3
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
    assert len(notify.await_args_list) == 3


# ---------------------------------------------------------------------------
# Runtime wiring, poll cadence and the adapter custody seams
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_observe_custody_is_gated_and_failure_never_masks_trading_status(
    custody_db, monkeypatch
):
    """Value card:

    protects: the tick-level custody wiring (dry-run and state gates, failure
        containment) in AccumulationRuntime._observe_custody.
    fails_when: a custody poll runs under dry run, an exception escapes the
        detector and crashes the trading tick, or a custody failure is
        recorded into the trading status surface.
    why_new: the detector is covered at its own seam; the runtime wiring that
        decides when it runs and what a failure may touch was untested.
    seam: runtime._observe_custody with the detector's observe spied.
    """
    runtime = _runtime_with_fake_adapter()
    activation = await _activation()

    observe = AsyncMock()
    monkeypatch.setattr(runtime.custody, "observe", observe)

    await runtime._observe_custody(activation, {"dry_run": True})
    observe.assert_not_awaited()

    await runtime._observe_custody(activation, {"dry_run": False})
    assert observe.await_count == 1

    failing = AsyncMock(side_effect=AccumulationStateError("boom"))
    monkeypatch.setattr(runtime.custody, "observe", failing)
    await runtime._observe_custody(activation, {"dry_run": False})
    failing.assert_awaited_once()
    assert runtime._failures[(activation.symbol, "custody")] == (
        "WAIT_CUSTODY",
        "AccumulationStateError",
    )
    # The trading status is never written by a custody failure.
    assert runtime.status.get(activation.symbol) is None

    # An unexpected ledger/accounting bug (outside the expected-failure tuple)
    # is contained the same way: it must never escape and crash the trading
    # tick. Before the fix a fold KeyError propagated and took down the
    # lifespan task.
    key_error = AsyncMock(side_effect=KeyError("amount"))
    monkeypatch.setattr(runtime.custody, "observe", key_error)
    await runtime._observe_custody(activation, {"dry_run": False})
    key_error.assert_awaited_once()
    assert runtime._failures[(activation.symbol, "custody")] == (
        "WAIT_CUSTODY",
        "KeyError",
    )
    assert runtime.status.get(activation.symbol) is None

    activation.state = "enabled"
    await activation.save()
    monkeypatch.setattr(runtime.custody, "observe", AsyncMock())
    await runtime._observe_custody(activation, {"dry_run": False})
    assert (activation.symbol, "custody") not in runtime._failures


@pytest.mark.asyncio
async def test_status_fingerprint_includes_the_custody_rows(custody_db):
    """Value card:

    protects: publish_status' fingerprint must change when the custody
        dimension changes, so every connected dashboard client re-renders a
        latch flip without a trading input.
    fails_when: a custody row is dropped from the fingerprint (the dashboard
        goes stale on latches) or an unchanged tick re-publishes (spam).
    why_new: the fingerprint gained a custody projection with this feature and
        had no regression guard.
    seam: runtime.publish_status with the status-event hub faked.
    """
    runtime = _runtime_with_fake_adapter()
    runtime.status_events = SimpleNamespace(connected=True, publish=MagicMock())
    activation = await _activation()

    await runtime.publish_status()
    assert runtime.status_events.publish.call_count == 1

    await runtime.publish_status()
    assert runtime.status_events.publish.call_count == 1

    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1.5",
        dust_tolerance="0.0003",
        state="active",
        latched_since_ms=T0,
    )
    await runtime.publish_status()
    assert runtime.status_events.publish.call_count == 2

    await runtime.publish_status()
    assert runtime.status_events.publish.call_count == 2


@pytest.mark.asyncio
async def test_tolerance_falls_back_to_fee_evidence_then_epsilon(custody_db):
    """Value card:

    protects: the dust-tolerance derivation chain when the venue publishes no
        fee config: the max observed withdrawal fee, then the fixed epsilon.
        The threshold decides when a residual re-latches the sell leg.
    fails_when: the fallback regresses (an empty or zero tolerance latches on
        any sub-tolerance residual, or the derivation crashes the poll).
    why_new: every existing detector test feeds a venue fee; only the first
        link of the chain was exercised.
    seam: the detector with custody_fee_default faked to None.
    """
    activation = await _activation()
    adapter, _state = _detector_adapter(
        movements=[_movement(amount="1.5", fee="0.0004")]
    )
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(activation, CONFIG)) is not None
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.dust_tolerance == "0.0004"
    assert row.dust_tolerance_source == "derived"

    version = await model.StrategyVersion.get(strategy_slug="accumulation", version=1)
    other = await model.AccumulationActivation.create(
        symbol="ETH/USDC",
        account_scope="account-1",
        state="enabled",
        explicitly_paused=False,
        strategy_version=version,
    )
    adapter, _state = _detector_adapter(movements=[_movement(amount="1", fee="0")])
    detector = AccumulationCustodyDetector(adapter)
    assert (await detector.observe(other, CONFIG)) is not None
    row = await model.AccumulationCustody.get(activation_id=other.id)
    assert row.dust_tolerance == CUSTODY_EPSILON


@pytest.mark.asyncio
async def test_poll_cadence_gates_ticks_and_failure_backs_off(custody_db):
    """Value card:

    protects: the detector's 90-second poll cadence (a tick before the next
        due time is a no-op) and the faster backoff after a failed poll.
    fails_when: the detector polls on every tick (API load) or a failed poll
        keeps the long cadence (slow recovery) or a healthy poll is skipped.
    why_new: existing tests only ever observe at the exact due instant; the
        not-yet-due and backoff branches had no assertion.
    seam: the detector's cadence bookkeeping through observe() itself.
    """
    activation = await _activation()
    adapter, state = _detector_adapter(movements=[_movement()], fee_default="0.0003")
    detector = AccumulationCustodyDetector(adapter)

    assert (await detector.observe(activation, CONFIG)) is not None
    assert await detector.observe(activation, CONFIG) is None
    state["now"] = T0 + CUSTODY_POLL_MS - 1
    assert await detector.observe(activation, CONFIG) is None
    state["now"] = T0 + CUSTODY_POLL_MS
    assert (await detector.observe(activation, CONFIG)) is not None

    failing = SimpleNamespace(
        clock_ms=lambda: T0,
        account_scope=AsyncMock(side_effect=AccumulationStateError("boom")),
        movement_capability=AsyncMock(return_value=True),
        account_movements=AsyncMock(return_value=[]),
        custody_balance=AsyncMock(return_value=("0", "0", "0")),
        custody_fee_default=AsyncMock(return_value="0.0003"),
    )
    detector = AccumulationCustodyDetector(failing)
    with pytest.raises(AccumulationStateError):
        await detector.observe(activation, CONFIG)
    assert detector._next_poll_ms["BTC/USDC"] == T0 + CUSTODY_POLL_MS // 3


@pytest.mark.asyncio
async def test_custody_fee_default_and_balance_adapter_seams(monkeypatch):
    """Value card:

    protects: the real adapter custody seams - the venue fee-config parse
        (withdraw/deposit per network, errors and missing capability answer
        None) and the cross-check balance read (missing base is zero, market
        quantum, malformed wallet evidence fails).
    fails_when: a fee is silently dropped from the max (a too-small tolerance
        re-latches), an error leaks out of a capability-style read, or a
        malformed balance crashes the cross-check instead of failing safe.
    why_new: detector tests fake both seams; only the real implementations
        were left unexercised.
    seam: AccumulationExchangeAdapter with the ccxt client faked.
    """

    def fee_client(fees, *, has_fee=True, raises=None):
        return SimpleNamespace(
            id="binance",
            has={
                "fetchWithdrawals": True,
                "fetchDeposits": True,
                "fetchDepositWithdrawFees": has_fee,
            },
            markets={},
            fetch_deposit_withdraw_fees=AsyncMock(
                return_value=fees, side_effect=raises
            ),
        )

    fees = {
        "BTC": {
            "withdraw": {"fee": "0.0001"},
            "deposit": {"fee": "0.0002"},
            "networks": {"BSC": {"withdraw": {"fee": "0.0004"}}},
        }
    }
    adapter = _adapter_with_client(monkeypatch, fee_client(fees))
    assert (
        await adapter.custody_fee_default({"exchange": "binance"}, "BTC/USDC")
        == "0.0004"
    )

    adapter = _adapter_with_client(
        monkeypatch, fee_client({}, raises=ccxt.BaseError("no fees"))
    )
    assert (
        await adapter.custody_fee_default({"exchange": "binance"}, "BTC/USDC") is None
    )

    adapter = _adapter_with_client(monkeypatch, fee_client({}, has_fee=False))
    assert (
        await adapter.custody_fee_default({"exchange": "binance"}, "BTC/USDC") is None
    )

    def balance_client(balance):
        return SimpleNamespace(
            id="binance",
            has={},
            markets={"BTC/USDC": {"precision": {"amount": 0.00000001}}},
            fetch_balance=AsyncMock(return_value=balance),
        )

    adapter = _adapter_with_client(
        monkeypatch,
        balance_client({"free": {"BTC": "2"}, "used": {"BTC": "1"}}),
    )
    assert await adapter.custody_balance({"exchange": "binance"}, "BTC/USDC") == (
        "2",
        "1",
        "0.00000001",
    )

    adapter = _adapter_with_client(
        monkeypatch, balance_client({"free": {}, "used": {}})
    )
    assert await adapter.custody_balance({"exchange": "binance"}, "BTC/USDC") == (
        "0",
        "0",
        "0.00000001",
    )

    adapter = _adapter_with_client(monkeypatch, balance_client({"free": None}))
    with pytest.raises(AccumulationStateError):
        await adapter.custody_balance({"exchange": "binance"}, "BTC/USDC")


# ---------------------------------------------------------------------------
# Operator attestation of the exchange key scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attestation_records_the_key_scope_statement(custody_db, monkeypatch):
    """The recorded statement commits, journals and reaches the projection."""
    notify = _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)
    service = AccumulationLifecycleService(None)

    payload = {
        "symbol": "BTC/USDC",
        "action": "attest_custody_key_scope",
        "operation_id": "att-1",
        "expected_revision": activation.revision,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_key_scope_attested"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.key_scope_attested is True
    assert row.attested_at_ms is not None and row.attested_at_ms > 0
    # An acknowledgment, not a money event: nothing is sent, nothing moves.
    assert notify.await_count == 0

    operation = await model.AccumulationLifecycleOperation.get(operation_id="att-1")
    assert operation.status == "applied"
    assert operation.reason == "custody_key_scope_attested"

    from service.accumulation.status import get_accumulation_status

    detail = await get_accumulation_status("BTC/USDC", wait_reasons={})
    assert detail["custody"]["key_scope_attested"] is True


@pytest.mark.asyncio
async def test_attestation_requires_an_initialized_custody_row(custody_db):
    activation = await _activation()
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "attest_custody_key_scope",
        "operation_id": "att-2",
        "expected_revision": activation.revision,
    }
    with pytest.raises(AccumulationStateError):
        await service.submit(payload, account_scope="account-1")
    assert (
        await model.AccumulationLifecycleOperation.filter(operation_id="att-2").count()
        == 0
    )


def test_attest_command_rejects_unknown_parameters():
    """The statement carries no parameters; a smuggled one is a new command."""
    valid = {
        "symbol": "BTC/USDC",
        "action": "attest_custody_key_scope",
        "operation_id": "att-3",
        "expected_revision": 0,
    }
    command = AccumulationCommand.from_dict(valid)
    assert command.off_exchange_base is None
    assert command.dust_tolerance is None

    for extra in ("off_exchange_base", "dust_tolerance"):
        payload = {**valid, extra: "1"}
        with pytest.raises(AccumulationStateError):
            AccumulationCommand.from_dict(payload)


@pytest.mark.asyncio
async def test_acknowledge_records_the_cross_check_acceptance(custody_db, monkeypatch):
    """The R3-1 branch: an accepted mismatch stops re-firing without touching
    the total, the latch or the ledger."""
    notify = _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation, cross_check="venue_surplus")
    service = AccumulationLifecycleService(None)

    payload = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-1",
        "expected_revision": activation.revision,
        "custody_revision": 0,
        "cross_check": "venue_surplus",
        "cross_check_ms": T0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_cross_check_acknowledged"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.cross_check_acknowledged_at_ms is not None
    assert row.cross_check_acknowledged_at_ms > 0
    # An acceptance, not a money event: nothing is sent, nothing moves.
    assert row.off_exchange_base == "1.5"
    assert row.state == "active"
    assert row.last_cross_check == "venue_surplus"
    assert row.last_cross_check_ms == T0
    assert json.loads(row.ledger_json) == [LEDGER_WITHDRAWAL]
    assert notify.await_count == 0

    operation = await model.AccumulationLifecycleOperation.get(operation_id="ack-1")
    assert operation.status == "applied"
    assert operation.reason == "custody_cross_check_acknowledged"

    from service.accumulation.status import get_accumulation_status

    detail = await get_accumulation_status("BTC/USDC", wait_reasons={})
    assert detail["custody"]["cross_check_acknowledged_ms"] == (
        row.cross_check_acknowledged_at_ms
    )


@pytest.mark.asyncio
async def test_acknowledge_requires_a_standing_mismatch(custody_db):
    """Nothing to accept: without a standing mismatch there is no loop to
    stop, and pre-empting one would swallow the next alert."""
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation, cross_check="none")
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-2",
        "expected_revision": activation.revision,
        # A review of a mismatch the row no longer carries: the identity
        # fields must still be valid to reach the standing-mismatch check.
        "custody_revision": 0,
        "cross_check": "venue_surplus",
        "cross_check_ms": 0,
    }
    with pytest.raises(AccumulationStateError):
        await service.submit(payload, account_scope="account-1")
    assert (
        await model.AccumulationLifecycleOperation.filter(operation_id="ack-2").count()
        == 0
    )


@pytest.mark.asyncio
async def test_acknowledge_requires_an_initialized_custody_row(custody_db):
    activation = await _activation()
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-3",
        "expected_revision": activation.revision,
        "custody_revision": 0,
        "cross_check": "venue_surplus",
        "cross_check_ms": 0,
    }
    with pytest.raises(AccumulationStateError):
        await service.submit(payload, account_scope="account-1")
    assert (
        await model.AccumulationLifecycleOperation.filter(operation_id="ack-3").count()
        == 0
    )


@pytest.mark.asyncio
async def test_acknowledge_is_allowed_while_closing(custody_db, monkeypatch):
    """The stranded-sale case: the mismatch stands beside an in-flight close
    and a held latch, so the acceptance must be reachable there, not only
    while idle."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(state="closing", holding_quantity="10")
    await _pending_sale_operation(activation, "close")
    await _latched_custody_with_ledger(activation, cross_check="venue_surplus")
    service = AccumulationLifecycleService(None)
    revision = activation.revision

    payload = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-closing-1",
        "expected_revision": revision,
        "custody_revision": 0,
        "cross_check": "venue_surplus",
        "cross_check_ms": T0,
    }
    result = await service.submit(payload, account_scope="account-1")
    assert result.status == "applied"
    assert result.reason == "custody_cross_check_acknowledged"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.cross_check_acknowledged_at_ms is not None
    await activation.refresh_from_db()
    assert activation.state == "closing"
    assert activation.revision == revision


@pytest.mark.asyncio
async def test_acknowledged_mismatch_survives_a_reconcile_declaration(
    custody_db, monkeypatch
):
    """A reconciliation re-asserts the standing mismatch, it does not resolve
    it: resetting here would re-fire the exact alert the operator accepted on
    the next cross-check cycle."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation, cross_check="venue_surplus")
    service = AccumulationLifecycleService(None)
    revision = activation.revision

    ack = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-rc-1",
        "expected_revision": revision,
        "custody_revision": 0,
        "cross_check": "venue_surplus",
        "cross_check_ms": T0,
    }
    assert (await service.submit(ack, account_scope="account-1")).status == "applied"
    await activation.refresh_from_db()

    # The ack moved the custody row: the declaration must review the row as
    # the ack left it, not the row as the review began.
    reconcile = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-ack-1",
        "expected_revision": activation.revision,
        "off_exchange_base": "1.5",
        "custody_revision": 1,
    }
    assert (
        await service.submit(reconcile, account_scope="account-1")
    ).status == "applied"

    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.last_cross_check == "venue_surplus"  # not reset to "none"
    assert row.last_cross_check_ms == T0
    assert row.cross_check_acknowledged_at_ms is not None


@pytest.mark.asyncio
async def test_acknowledge_rejects_a_review_outlived_by_another_client(
    custody_db, monkeypatch
):
    """Two dashboards reviewing the same view beside an in-flight close,
    where the activation revision deliberately does not advance: the first
    acknowledgment commits and moves the custody row, so the second -
    identical, still on the reviewed revision - is a custody-revision
    conflict, not a double write."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(state="closing", holding_quantity="10")
    await _pending_sale_operation(activation, "close")
    await _latched_custody_with_ledger(activation, cross_check="venue_surplus")
    service = AccumulationLifecycleService(None)
    revision = activation.revision
    first = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-race-1",
        "expected_revision": revision,
        "custody_revision": 0,
        "cross_check": "venue_surplus",
        "cross_check_ms": T0,
    }
    assert (await service.submit(first, account_scope="account-1")).status == "applied"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.revision == 1
    await activation.refresh_from_db()
    # The closing path keeps the activation revision put: the stale second
    # review passes the activation check and is caught by the custody row.
    assert activation.revision == revision
    second = {**first, "operation_id": "ack-race-2"}
    with pytest.raises(AccumulationConflictError, match="reviewed"):
        await service.submit(second, account_scope="account-1")
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.revision == 1
    assert (
        await model.AccumulationLifecycleOperation.filter(
            operation_id="ack-race-2"
        ).count()
        == 0
    )


@pytest.mark.asyncio
async def test_acknowledge_rejects_a_changed_mismatch_identity(custody_db, monkeypatch):
    """The acknowledgment confirms the mismatch it named: after the
    comparison flips the kind, the surplus-side review cannot accept the
    deficit that stands in its place."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation, cross_check="venue_surplus")
    # The detector's kind transition: a fresh mismatch retires the old
    # record and moves the row the in-flight review no longer matches.
    await model.AccumulationCustody.filter(activation_id=activation.id).update(
        last_cross_check="venue_deficit",
        last_cross_check_ms=T0 + 1000,
        cross_check_acknowledged_at_ms=None,
        revision=1,
    )
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-flip-1",
        "expected_revision": activation.revision,
        "custody_revision": 1,
        "cross_check": "venue_surplus",
        "cross_check_ms": T0,
    }
    with pytest.raises(AccumulationConflictError, match="mismatch changed"):
        await service.submit(payload, account_scope="account-1")


@pytest.mark.asyncio
async def test_acknowledge_rejects_a_stale_revision_with_the_same_mismatch(
    custody_db, monkeypatch
):
    """The revision gate stands on its own: the mismatch is unchanged, but
    a command that moved the row in between outlives the review."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation, cross_check="venue_surplus")
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    row.revision = 1  # e.g. a tolerance change the review did not see
    await row.save()
    service = AccumulationLifecycleService(None)
    payload = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-stale-1",
        "expected_revision": activation.revision,
        "custody_revision": 0,
        "cross_check": "venue_surplus",
        "cross_check_ms": T0,
    }
    with pytest.raises(AccumulationConflictError, match="reviewed"):
        await service.submit(payload, account_scope="account-1")


@pytest.mark.asyncio
async def test_reconcile_rejects_a_stale_custody_review(custody_db, monkeypatch):
    """A declaration commits over the ledger it reviewed; beside an
    in-flight close (where the activation revision does not advance) the
    row that moved on since - a prior declaration - is not the operator's
    view."""
    _spy_command_notifications(monkeypatch)
    activation = await _activation(state="closing", holding_quantity="10")
    await _pending_sale_operation(activation, "close")
    await _latched_custody_with_ledger(activation)
    service = AccumulationLifecycleService(None)
    revision = activation.revision
    current = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-stale-1",
        "expected_revision": revision,
        "off_exchange_base": "0",
        "custody_revision": 0,
    }
    assert (
        await service.submit(current, account_scope="account-1")
    ).status == "applied"
    stale = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rc-stale-2",
        "expected_revision": revision,
        "off_exchange_base": "0",
        "custody_revision": 0,  # the review began before rc-stale-1
    }
    with pytest.raises(AccumulationConflictError, match="reviewed"):
        await service.submit(stale, account_scope="account-1")
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.revision == 1
    ledger = json.loads(row.ledger_json)
    assert [
        e.get("movement_id", "").startswith("reconciliation-") for e in ledger
    ].count(True) == 1


@pytest.mark.asyncio
async def test_set_custody_tolerance_rejects_a_stale_custody_review(
    custody_db, monkeypatch
):
    _spy_command_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)
    service = AccumulationLifecycleService(None)
    await model.AccumulationCustody.filter(activation_id=activation.id).update(
        revision=1
    )
    payload = {
        "symbol": "BTC/USDC",
        "action": "set_custody_tolerance",
        "operation_id": "tol-stale-1",
        "expected_revision": activation.revision,
        "dust_tolerance": "2",
        "custody_revision": 0,
    }
    with pytest.raises(AccumulationConflictError, match="reviewed"):
        await service.submit(payload, account_scope="account-1")
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.dust_tolerance == "0.0003"  # untouched


def test_acknowledge_command_rejects_unknown_parameters():
    """The acceptance carries only the reviewed mismatch identity; a
    smuggled parameter is a new command."""
    valid = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-4",
        "expected_revision": 0,
        "custody_revision": 0,
        "cross_check": "venue_surplus",
        "cross_check_ms": 0,
    }
    command = AccumulationCommand.from_dict(valid)
    assert command.off_exchange_base is None
    assert command.dust_tolerance is None
    assert command.custody_revision == 0
    assert command.cross_check == "venue_surplus"
    assert command.cross_check_ms == 0

    for extra in ("off_exchange_base", "dust_tolerance"):
        payload = {**valid, extra: "1"}
        with pytest.raises(AccumulationStateError):
            AccumulationCommand.from_dict(payload)
    # A mismatch identity that is not a kind is not an acknowledgment.
    for kind in ("none", "", "venue", "venue_unknown", 1):
        payload = {**valid, "cross_check": kind}
        with pytest.raises(AccumulationStateError):
            AccumulationCommand.from_dict(payload)


def test_review_commands_reject_a_missing_or_malformed_reviewed_revision():
    """A malformed review is a client error, not a 500 at the commit gate.

    A null or mistyped custody_revision used to pass the parser (the
    presence gate checked the key, the None guard skipped validation) and
    exploded at the commit gate's assert: a 500 that turned into a silent
    conflict under -O. The parser now requires a usable revision for the
    review-based actions, and an unhashable mismatch identity is a bad
    kind, not a TypeError.
    """
    reconcile = {
        "symbol": "BTC/USDC",
        "action": "reconcile_custody",
        "operation_id": "rec-g1",
        "expected_revision": 0,
        "off_exchange_base": "0",
        "custody_revision": 0,
    }
    assert AccumulationCommand.from_dict(reconcile).custody_revision == 0
    for bad in (None, "0", 0.0, -1, [0], {}):
        payload = {**reconcile, "custody_revision": bad}
        with pytest.raises(AccumulationStateError):
            AccumulationCommand.from_dict(payload)

    ack = {
        "symbol": "BTC/USDC",
        "action": "acknowledge_custody_cross_check",
        "operation_id": "ack-g1",
        "expected_revision": 0,
        "custody_revision": 0,
        "cross_check": "venue_surplus",
        "cross_check_ms": 0,
    }
    assert AccumulationCommand.from_dict(ack).cross_check == "venue_surplus"
    for bad in ([], {"kind": "venue_surplus"}):
        payload = {**ack, "cross_check": bad}
        with pytest.raises(AccumulationStateError):
            AccumulationCommand.from_dict(payload)


@pytest.mark.asyncio
async def test_credential_change_clears_the_attestation(custody_db):
    """A new key voids the old statement: the operator re-attests it."""
    activation = await _activation()
    row = await _latched_custody_with_ledger(activation)
    row.key_scope_attested = True
    row.attested_at_ms = T0
    await row.save()

    adapter, state = _detector_adapter(movements=[])
    detector = AccumulationCustodyDetector(adapter)
    activation.account_scope = "account-2"
    await activation.save()
    state["scope"] = "account-2"
    state["now"] = T0 + HORIZON + CUSTODY_POLL_MS
    result = await detector.observe(activation, CONFIG)
    assert result is not None and result.latched is False
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.key_scope_attested is False
    assert row.attested_at_ms is None


# ---------------------------------------------------------------------------
# Dry-run status surface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_projection_shows_the_disabled_note(custody_db):
    """The custody status surface states that detection is disabled in dry run."""
    from service.accumulation.status import (
        get_accumulation_status,
        list_accumulation_status,
    )

    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)

    page = await list_accumulation_status(wait_reasons={}, dry_run=True)
    listed = page["activations"][0]
    # Stale live evidence stays visible, with the note alongside it.
    assert listed["custody"]["latched"] is True
    assert listed["custody"]["disabled"] == "dry_run"

    detail = await get_accumulation_status("BTC/USDC", wait_reasons={}, dry_run=True)
    assert detail["custody"]["disabled"] == "dry_run"
    assert detail["custody"]["off_exchange_base"] == "1.5"


@pytest.mark.asyncio
async def test_live_projection_has_no_dry_run_note(custody_db):
    """Live mode and the default both project the row without the note."""
    from service.accumulation.status import list_accumulation_status

    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)

    page = await list_accumulation_status(wait_reasons={}, dry_run=False)
    assert "disabled" not in page["activations"][0]["custody"]
    # The omitted argument defaults to live: same surface, no note.
    page = await list_accumulation_status(wait_reasons={})
    assert "disabled" not in page["activations"][0]["custody"]

    # No row: live mode stays null, dry run states the note alone.
    version = await model.StrategyVersion.get(strategy_slug="accumulation", version=1)
    bare = await model.AccumulationActivation.create(
        symbol="ETH/USDC",
        account_scope="account-1",
        state="enabled",
        explicitly_paused=False,
        strategy_version=version,
    )
    page = await list_accumulation_status(wait_reasons={}, dry_run=False)
    bare_listing = [
        item for item in page["activations"] if item["activation_id"] == str(bare.id)
    ][0]
    assert bare_listing["custody"] is None
    page = await list_accumulation_status(wait_reasons={}, dry_run=True)
    bare_listing = [
        item for item in page["activations"] if item["activation_id"] == str(bare.id)
    ][0]
    assert bare_listing["custody"] == {"disabled": "dry_run"}


# ---------------------------------------------------------------------------
# Pass 2 review fixes: lock discipline, durable force, corrupt evidence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custody_row_write_runs_under_the_symbol_mutation_lock(
    custody_db,
    monkeypatch,
):
    """The custody row save runs while the coordinator's symbol lock is held.

    The write must serialize against every other lifecycle mutation of the
    symbol; a write outside the lock could clobber an operator commit that
    landed while the poll's exchange I/O was in flight.
    """
    activation = await _activation(holding_quantity="10")
    await _latched_custody_with_ledger(activation)
    # A final movement after the cursor makes the fold change the row, so
    # the save path is exercised rather than skipped as an unchanged fold.
    adapter, _state = _detector_adapter(
        movements=[_movement(movement_id="m2")],
        balance=("7", "0", "0.00000001"),  # matches the folded total exactly
    )
    original_save = model.AccumulationCustody.save

    async def prelocked_save(self, *args, **kwargs):
        lifecycle_mutation_coordinator.assert_prelocked(activation.symbol)
        return await original_save(self, *args, **kwargs)

    monkeypatch.setattr(model.AccumulationCustody, "save", prelocked_save)
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result is not None
    assert result.latched is True


@pytest.mark.asyncio
async def test_failed_cross_check_keeps_the_forced_comparison_pending(
    custody_db,
    monkeypatch,
):
    """A balance read that fails mid cross-check leaves the persisted force
    and the due marker in place, so the next poll retries the comparison
    instead of deferring it for a full cross-check interval."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    # A stale baseline: the re-anchor persists the force marker before the
    # (forced) comparison that fails on the balance read.
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="none",
        ledger_json="[]",
        last_seen_cursor=T0 - 5 * HORIZON,
    )
    adapter, state = _detector_adapter(
        movements=[],
        balance=("2", "0", "0.00000001"),  # 8 BTC left the venue in the gap
        fee_default="0.0003",
    )
    original_balance = adapter.custody_balance
    balance_calls = 0

    async def flaky_balance(*args, **kwargs):
        nonlocal balance_calls
        balance_calls += 1
        if balance_calls == 1:
            raise ccxt.NetworkError("balance feed dropped")
        return await original_balance(*args, **kwargs)

    adapter.custody_balance = flaky_balance
    detector = AccumulationCustodyDetector(adapter)
    with pytest.raises(ccxt.NetworkError):
        await detector.observe(activation, CONFIG)
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.cross_check_force is True  # persisted by the re-anchor write
    assert row.last_seen_cursor == T0  # re-anchored to now
    assert row.last_cross_check == "none"  # the comparison never completed
    assert detector._next_cross_check_ms.get("BTC/USDC", 0) == 0
    # Next poll: the carried force re-enters; the retry completes the
    # comparison and clears the marker.
    state["now"] = T0 + CUSTODY_POLL_MS + 1
    result = await detector.observe(activation, CONFIG)
    assert result.cross_check == "venue_deficit"
    assert balance_calls == 2
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.cross_check_force is False
    assert row.last_cross_check == "venue_deficit"
    assert any(call.args[0]["kind"] == "cross_check" for call in notify.await_args_list)


def test_ledger_parser_rejects_field_corrupt_entries():
    """Corrupt entries fail the arithmetic schema every consumer reads
    unguarded: the parser drops them and the container gate reports the
    ledger unreadable."""
    valid = dict(LEDGER_WITHDRAWAL)
    corrupt = dict(valid, movement_id="m-corrupt", direction="sideways")
    entries = _ledger(json.dumps([valid, corrupt]))
    assert [entry["movement_id"] for entry in entries] == ["m1"]
    assert _ledger_valid(json.dumps([valid, corrupt])) is False
    assert _ledger_valid(json.dumps([valid])) is True
    assert _ledger_valid("[]") is True
    assert _ledger_valid("this is not a ledger") is False
    assert _ledger_valid("{") is False


def test_ledger_parser_rejects_negative_ids_and_bad_marker_covered():
    """Corruption that changes the arithmetic must not pass the schema.

    A negative counted move clamps the total to zero and releases the latch
    on the first poll; a duplicated id collapses two entries into one
    identity while the total sums both; a non-list covered on a
    reconciliation marker is a TypeError out of the fold. All three are
    corrupt backups, never runtime writes: the schema rejects them and the
    container gate keeps the last known threshold.
    """
    negative_amount = dict(LEDGER_WITHDRAWAL, amount="-1.5")
    negative_fee = dict(LEDGER_WITHDRAWAL, fee="-0.0003")
    assert _ledger_valid(json.dumps([negative_amount])) is False
    assert _ledger_valid(json.dumps([negative_fee])) is False
    # Zero is a quantity, not corruption.
    assert _ledger_valid(json.dumps([dict(LEDGER_WITHDRAWAL, amount="0")])) is True
    duplicate = [LEDGER_WITHDRAWAL, dict(LEDGER_WITHDRAWAL, movement_id="m1")]
    assert _ledger_valid(json.dumps(duplicate)) is False
    non_string_id = dict(LEDGER_WITHDRAWAL, movement_id=1)
    assert _ledger_valid(json.dumps([non_string_id])) is False
    marker = _reconciliation_marker(covered=["m1"])
    assert _ledger_valid(json.dumps([LEDGER_WITHDRAWAL, marker])) is True
    for covered in ("m1", 5, ["m1", 1], None):
        bad_marker = _reconciliation_marker()
        bad_marker["covered"] = covered
        assert _ledger_valid(json.dumps([LEDGER_WITHDRAWAL, bad_marker])) is False
    # A non-reconciliation entry's covered key is not read by the fold.
    stray = dict(LEDGER_WITHDRAWAL, covered="ignored")
    assert _ledger_valid(json.dumps([stray])) is True


def test_ledger_schema_requires_amount_and_fee_presence():
    """A counted entry missing amount or fee is corrupt, never a silent zero.

    The fold reads ``entry["amount"]`` unguarded, so the schema must reject a
    missing value instead of defaulting it and later raising KeyError out of
    the poll.
    """
    no_amount = dict(LEDGER_WITHDRAWAL, movement_id="m-no-amount")
    del no_amount["amount"]
    no_fee = dict(LEDGER_WITHDRAWAL, movement_id="m-no-fee")
    del no_fee["fee"]
    # Both are dropped by the parser...
    assert _ledger(json.dumps([LEDGER_WITHDRAWAL, no_amount, no_fee])) == [
        LEDGER_WITHDRAWAL
    ]
    # ...and either one makes the container unreadable.
    assert _ledger_valid(json.dumps([LEDGER_WITHDRAWAL, no_amount])) is False
    assert _ledger_valid(json.dumps([no_fee])) is False


def test_ledger_valid_rejects_non_dict_and_idless_elements():
    """Every element is validated: [{}] or a bare string is unreadable.

    Skipping invalid elements before the all() check let ``[{}]`` pass and the
    next cursor write replace an active custody total with zero.
    """
    assert _ledger_valid(json.dumps([{}])) is False
    assert _ledger_valid(json.dumps(["garbage"])) is False
    assert (
        _ledger_valid(json.dumps([LEDGER_WITHDRAWAL, {"movement_id": "m-x"}])) is False
    )


def test_ledger_valid_types_the_boolean_flags_and_optional_timestamps():
    """The fold reads the flags by truthiness: a string flag is a live
    boolean, so the schema types the flags as bool and the optional
    timestamps as int - a corrupted counted flag must be an invalid
    ledger, never a silently dropped withdrawal."""
    entry = dict(LEDGER_WITHDRAWAL)
    assert _ledger_valid(json.dumps([entry])) is True

    # A truthy "false" string drops a counted withdrawal from the total
    # (latch-release direction) and a truthy "false" internal keeps a
    # counted move out of the fold: neither may validate.
    assert _ledger_valid(json.dumps([dict(entry, counted="false")])) is False
    assert _ledger_valid(json.dumps([dict(entry, internal="false")])) is False
    assert _ledger_valid(json.dumps([dict(entry, reconciliation="true")])) is False
    assert _ledger_valid(json.dumps([dict(entry, cleared="false")])) is False
    assert _ledger_valid(json.dumps([dict(entry, counted_ms="123")])) is False
    assert _ledger_valid(json.dumps([dict(entry, observed_ms=True)])) is False


def test_ledger_valid_requires_the_counted_and_internal_flags_present():
    """Both writers emit ``counted`` and ``internal`` on every venue entry,
    so an absent flag is corruption, never a silent un-count: the fold's
    ``entry.get("counted")`` reads a stripped key as uncounted and drops a
    counted withdrawal from the total (the latch-release direction)."""
    entry = dict(LEDGER_WITHDRAWAL)
    no_counted = dict(entry)
    del no_counted["counted"]
    no_internal = dict(entry)
    del no_internal["internal"]
    # A stripped flag is invalid at the entry and the container level...
    assert _ledger_valid(json.dumps([no_counted])) is False
    assert _ledger_valid(json.dumps([no_internal])) is False
    # ...and a null flag is present-but-not-a-bool: invalid as well.
    assert _ledger_valid(json.dumps([dict(entry, counted=None)])) is False
    assert _ledger_valid(json.dumps([dict(entry, internal=None)])) is False
    # The entry parser drops the corrupt element like every other invalid one.
    assert _ledger(json.dumps([LEDGER_WITHDRAWAL, no_counted])) == [LEDGER_WITHDRAWAL]


def test_ledger_valid_rejects_the_empty_or_absent_stored_string():
    """An empty stored string (or an absent one) is not an empty ledger:
    the falsy "[]" coercion would let a positive off-exchange total
    restore without ledger evidence and fold to a zero total - the latch
    releasing over coins still off-exchange. "[]" stays the canonical
    empty ledger."""
    assert _ledger_valid("") is False
    assert custody_ledger_valid(None) is False
    assert _ledger_valid("[]") is True


def test_custody_quantities_are_bounded_to_the_display_expansion():
    """The dashboard and the rebuild expand a persisted custody quantity
    to fixed-point notation: an unbounded exponent or coefficient is a
    DoS, not a quantity, while every value the canonical writer can emit
    stays valid. The bound is the writer's output space, not its input
    length."""
    assert custody_quantity_bounded(Decimal("1.5"))
    assert custody_quantity_bounded(Decimal("0"))
    assert custody_quantity_bounded(Decimal("1E+128"))  # ~129 fixed-point digits
    assert not custody_quantity_bounded(Decimal("1E+129"))  # past the exponent bound
    assert custody_quantity_bounded(
        Decimal("1" + "0" * 249)  # 250 digits: a fold-written column
    )
    assert not custody_quantity_bounded(Decimal("1" + "0" * 255 + "1"))  # 257 digits
    assert custody_quantity_bounded(Decimal("0.0001"))
    assert not custody_quantity_bounded(Decimal("-0.0001"))
    assert not custody_quantity_bounded(Decimal("NaN"))


def test_custody_expansion_length_never_expands():
    """The display-bound length is arithmetic on the digits and exponent."""
    assert custody_expansion_length(Decimal("0")) == 1
    assert custody_expansion_length(Decimal("1.5")) == 3
    assert custody_expansion_length(Decimal("100")) == 3
    assert custody_expansion_length(Decimal("0.0001")) == 6
    assert custody_expansion_length(Decimal("-1.5")) == 4
    assert custody_expansion_length(Decimal("1E+128")) == 129
    # Fixed-point keeps zero's negative exponent; a non-negative
    # exponent has no fractional part.
    assert custody_expansion_length(Decimal("0E-3")) == 5
    assert custody_expansion_length(Decimal("0E+2")) == 1
    assert custody_expansion_length(Decimal("-0E+2")) == 2
    assert custody_expansion_length(Decimal("0E-128")) == 130
    assert custody_expansion_length(Decimal("0E-10000")) == 10002


def test_zero_with_exponent_stays_bounded_or_rejected():
    """Zero keeps its exponent in fixed-point notation, so the bound
    must account for it: 0E-128 expands to 130 chars (still within the
    display bound, and the exponent pre-check would keep it valid),
    while 0E-129 and 0E-10000 exceed it and must be rejected, never
    expanded."""
    assert custody_quantity_bounded(Decimal("0E-128"))
    assert not custody_quantity_bounded(Decimal("0E-129"))
    assert not custody_quantity_bounded(Decimal("0E-10000"))
    assert custody_quantity_bounded(Decimal("0E+2"))


def test_ledger_entry_quantities_cannot_carry_an_unbounded_expansion():
    """The nested entry quantities reach the same fixed-point sinks as the
    custody columns: an exponent the column validator rejects must be
    invalid in the entry, never a quantity the dashboard expands."""
    good = dict(LEDGER_WITHDRAWAL)
    assert custody_ledger_entry_valid(good)
    assert not custody_ledger_entry_valid(dict(good, amount="1E+999999999"))
    assert not custody_ledger_valid(json.dumps([dict(good, amount="1E+999999999")]))
    assert custody_ledger_entry_valid(dict(good, amount="1E+128"))
    assert not custody_ledger_entry_valid(dict(good, fee="1" + "0" * 255 + "1"))


def test_recognized_fee_quotes_cannot_carry_an_unbounded_expansion():
    """The fee quote is formatted and persisted by the returns rebuild:
    anything past the fee-quote display bound is a DoS, not a charge.
    The bound is the fee-quote contract (the accounting context's
    output space), not the base-quantity bound: a 401-digit quote is
    past the base bound but stays valid, a 1025-digit quote is past
    the fee-quote bound."""
    assert recognized_fees_entry_valid({"date": "2026-11-20", "quote": "5"})
    assert recognized_fees_entry_valid({"date": "2026-11-20", "quote": "1E+128"})
    assert recognized_fees_entry_valid({"date": "2026-11-20", "quote": "1E+129"})
    assert recognized_fees_entry_valid({"date": "2026-11-20", "quote": "1" + "0" * 400})
    assert recognized_fees_entry_valid({"date": "2026-11-20", "quote": "1E+1023"})
    assert not recognized_fees_entry_valid({"date": "2026-11-20", "quote": "1E+1024"})
    assert not recognized_fees_entry_valid(
        {"date": "2026-11-20", "quote": "1" + "0" * 1024}
    )


def test_fee_quote_bound_covers_the_prec512_writer():
    """The fee quote's legitimate output space is set by the 512-digit
    accounting context: an ordinary 3:1-ratio close (quote_cost=100,
    filled=3, fee_base=0.0003) writes a 516-char fixed-point quote,
    past the base bound - it must stay valid, while the unbounded
    vector stays rejected."""
    with localcontext() as context:
        context.prec = 512
        quote = Decimal("0.0003") * (Decimal("100") / Decimal("3"))
    assert len(format(quote, "f")) == 516
    assert custody_fee_quote_bounded(quote)
    assert recognized_fees_entry_valid({"date": "2026-11-20", "quote": str(quote)})
    assert not custody_fee_quote_bounded(Decimal("1E+100000000"))
    assert not recognized_fees_entry_valid(
        {"date": "2026-11-20", "quote": "1E+100000000"}
    )
    assert not custody_fee_quote_bounded(Decimal("-1"))
    assert not custody_fee_quote_bounded(Decimal("NaN"))


def test_rebuild_reader_drops_out_of_bound_fee_quotes():
    """The maintenance rebuild's lenient reader must not expand an
    out-of-bound quote on the event loop: it drops the entry the way
    it drops every other malformed one, and keeps the legitimate
    prec-512 quote."""
    from service.accumulation.performance import _recognized_fees

    with localcontext() as context:
        context.prec = 512
        quote = Decimal("0.0003") * (Decimal("100") / Decimal("3"))
    raw = json.dumps(
        [
            {"date": "2026-11-20", "quote": str(quote)},
            {"date": "2026-11-21", "quote": "1E+100000000"},
        ]
    )
    fees = _recognized_fees(raw)
    assert fees == [("2026-11-20", quote)]


def test_safe_decimal_does_not_expand_beyond_the_display_bound():
    """The display boundary returns unknown instead of allocating a huge
    string: a crafted or corrupted quantity past the bound is presented
    the way every other corrupt value is."""
    from service.accumulation.status import _safe_decimal

    assert _safe_decimal("1.5") == "1.5"
    assert _safe_decimal("1E+128") == "1" + "0" * 128
    assert _safe_decimal("1E+999999999") is None
    assert _safe_decimal("1" + "0" * 255 + "1") is None
    assert _safe_decimal("NaN") is None
    # Zero keeps its exponent in fixed-point: 0E-10000 would expand to
    # 10,002 chars, so it reads as unknown instead of allocating; a
    # bounded zero shape displays normally.
    assert _safe_decimal("0E-10000") is None
    assert _safe_decimal("0E-3") == "0.000"
    assert _safe_decimal("0E+2") == "0"


@pytest.mark.asyncio
async def test_empty_stored_ledger_string_never_folds_to_zero(
    custody_db,
    monkeypatch,
):
    """A persisted row with a positive total and an empty stored ledger
    string is unreadable evidence, never an empty ledger: the poll keeps
    the last known total and latch and the forced cross-check surfaces
    the deficit, instead of the fold zeroing the total and releasing the
    latch over coins still off-exchange."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="2.5",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="active",
        ledger_json="",
        last_seen_cursor=T0 - 10 * MINUTE,
    )
    adapter, _state = _detector_adapter(
        movements=[],
        balance=("5", "0", "0.00000001"),  # expected 7.5: a deficit
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "2.5"  # never zeroed by the fold
    assert result.cross_check == "venue_deficit"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.ledger_json == ""  # never guessed at
    assert row.off_exchange_base == "2.5"
    assert row.last_seen_cursor == T0 - 10 * MINUTE  # the window is held
    assert row.last_cross_check == "venue_deficit"  # the alert is persisted
    assert [call.args[0]["kind"] for call in notify.await_args_list] == ["cross_check"]


@pytest.mark.asyncio
async def test_entryless_ledger_with_positive_total_never_folds_to_zero(
    custody_db,
    monkeypatch,
):
    """A valid EMPTY ledger list carrying a positive persisted total is
    the same corruption as the empty stored string: no writer emits it,
    and the ordinary fold would derive a zero total from the empty list
    and release the latch over coins still off-exchange. The poll keeps
    the last known total and latch and forces the cross-check, exactly
    like the unreadable container."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="2.5",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="active",
        ledger_json="[]",  # syntactically valid, evidentially empty
        last_seen_cursor=T0 - 10 * MINUTE,
    )
    adapter, _state = _detector_adapter(
        movements=[],
        balance=("5", "0", "0.00000001"),  # expected 7.5: a deficit
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "2.5"  # never zeroed by the fold
    assert result.cross_check == "venue_deficit"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.ledger_json == "[]"  # never rewritten
    assert row.off_exchange_base == "2.5"
    assert row.last_seen_cursor == T0 - 10 * MINUTE  # the window is held
    assert row.last_cross_check == "venue_deficit"  # the alert is persisted
    assert [call.args[0]["kind"] for call in notify.await_args_list] == ["cross_check"]


@pytest.mark.asyncio
async def test_undercounting_ledger_with_positive_total_never_folds_to_zero(
    custody_db,
    monkeypatch,
):
    """A non-empty ledger whose entries count toward nothing is the
    same corruption as the entry-less one: no writer emits a positive
    total the entries cannot re-derive, and the ordinary fold would
    persist the derived zero and release the latch over coins still
    off-exchange. The poll keeps the last known total and latch and
    forces the cross-check, exactly like the unreadable container."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    entry = dict(
        LEDGER_WITHDRAWAL,
        movement_id="m-gone",  # not in this poll: never recounted
        counted=False,
        counted_ms=None,
    )
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="2.5",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([entry], sort_keys=True),
        last_seen_cursor=T0 - 10 * MINUTE,
    )
    adapter, _state = _detector_adapter(
        movements=[],
        balance=("5", "0", "0.00000001"),  # expected 7.5: a deficit
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "2.5"  # never zeroed by the fold
    assert result.cross_check == "venue_deficit"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.ledger_json == json.dumps([entry], sort_keys=True)
    assert row.off_exchange_base == "2.5"
    assert row.last_seen_cursor == T0 - 10 * MINUTE  # the window is held
    assert row.last_cross_check == "venue_deficit"  # the alert is persisted
    assert [call.args[0]["kind"] for call in notify.await_args_list] == ["cross_check"]


@pytest.mark.asyncio
async def test_over_bound_rederivation_holds_the_latch_and_the_window(
    custody_db,
    monkeypatch,
):
    """A venue movement whose 28-digit-context sum re-expands past the
    writer's expansion bound must not roll back the fold on every poll:
    pre-fix, the canonical write raised and both operator repairs failed
    the same re-derivation, so the latch could never update and the
    cross-check went silent. The fold now holds like the corruption
    branch - the last persisted threshold, the held cursor, the
    cross-check on the persisted evidence - until the entry leaves the
    finality window (the venue keeps reporting it, so the hold persists).
    """
    _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([dict(LEDGER_WITHDRAWAL)], sort_keys=True),
        last_seen_cursor=T0 - 10 * MINUTE,
    )
    # One in-contract 128-char amount: the 28-digit rounding of the sum
    # re-expands to the 129-char fixed-point form the writer rejects.
    huge = _movement(
        movement_id="huge",
        amount="9" * 128,
        observed_at_ms=T0 - 10 * MINUTE,
    )
    adapter, state = _detector_adapter(
        movements=[huge],
        balance=("0", "0", "0.00000001"),  # the coins are gone: a deficit
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    first = await detector.observe(
        activation, CONFIG
    )  # the huge move is still debouncing
    assert first.latched is True and first.off_exchange_base == "1.5"
    state["now"] = T0 + HORIZON
    second = await detector.observe(
        activation, CONFIG
    )  # counted: the re-derivation is over-bound
    assert second.latched is True
    assert second.off_exchange_base == "1.5"  # never replaced by the over-bound sum
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.off_exchange_base == "1.5"
    assert row.last_seen_cursor == T0  # the window is held at the last written cursor
    ledger_after_hold = row.ledger_json
    # The second consecutive hold: the entry is never counted into the
    # persisted ledger and the write never raises.
    state["now"] = T0 + HORIZON + CUSTODY_POLL_MS
    third = await detector.observe(activation, CONFIG)
    assert third.latched is True and third.off_exchange_base == "1.5"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.ledger_json == ledger_after_hold
    assert row.last_seen_cursor == T0
    assert row.last_cross_check == "venue_deficit"  # the backstop alert ran on the hold


@pytest.mark.asyncio
async def test_over_bound_first_fold_holds_the_empty_state(custody_db, monkeypatch):
    """The fresh-activation variant: when the first COUNTED re-derivation
    is over-bound, the fold holds on the model-default row (zero total,
    no latch) instead of raising, and the cross-check keeps running on
    the persisted evidence."""
    _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    adapter, state = _detector_adapter(
        movements=[
            _movement(
                movement_id="huge",
                amount="9" * 128,
                observed_at_ms=T0 - 10 * MINUTE,
            )
        ],
        balance=("0", "0", "0.00000001"),
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    first = await detector.observe(
        activation, CONFIG
    )  # the huge move is still debouncing
    assert first.latched is False and first.off_exchange_base == "0"
    state["now"] = T0 + HORIZON
    second = await detector.observe(
        activation, CONFIG
    )  # counted: the re-derivation is over-bound
    assert second.latched is False and second.off_exchange_base == "0"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.off_exchange_base == "0"  # the over-bound sum is never persisted
    assert row.last_cross_check == "venue_deficit"  # the backstop alert ran on the hold


def test_fold_sum_of_in_bound_amounts_can_reexpand_past_the_writer_bound():
    """The class the fold hold guards: in the detector's default 28-digit
    context, a sum of individually in-contract venue amounts can round to
    a Decimal whose canonical expansion exceeds the 128-char writer bound,
    which canonical_decimal rejects (the W34 admission contract)."""
    total = sum((Decimal("5e127"), Decimal("5e127")), Decimal(0))
    assert len(format(total, "f")) > 128
    with pytest.raises(ValueError):
        canonical_decimal(str(total))
    # The parent-reproduced single-entry figure: one 128-char in-contract
    # amount rounds to the same 129-char expansion.
    one = sum((Decimal("9" * 128),), Decimal(0))
    assert str(one) == "1.000000000000000000000000000E+128"
    assert len(format(one, "f")) == 129


@pytest.mark.asyncio
async def test_entryless_ledger_with_zero_total_still_folds_normally(
    custody_db,
):
    """The canonical empty state stays end to end: a zero total with an
    empty ledger is consistent evidence, and the fold runs normally."""
    activation = await _activation(holding_quantity="10")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="0",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="none",
        ledger_json="[]",
        last_seen_cursor=T0 - 10 * MINUTE,
    )
    adapter, _state = _detector_adapter(
        movements=[],
        balance=("10", "0", "0.00000001"),  # everything on the venue
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result.latched is False
    assert result.off_exchange_base == "0"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.off_exchange_base == "0"
    assert row.ledger_json == "[]"


@pytest.mark.asyncio
async def test_corrupt_ledger_entry_keeps_the_latch_and_holds_the_window(
    custody_db,
):
    """A field-level corruption in the ledger is unreadable evidence: the
    poll keeps the last known total and latch, holds the window, and forces
    the cross-check instead of crashing or releasing the sell gate."""
    activation = await _activation(holding_quantity="10")
    corrupt = dict(LEDGER_WITHDRAWAL, amount="1.2xyz")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="1.5",
        custody_fee_base="0.0003",
        dust_tolerance="0.0003",
        state="active",
        ledger_json=json.dumps([corrupt], sort_keys=True),
        last_seen_cursor=T0 - 10 * MINUTE,
    )
    adapter, _state = _detector_adapter(
        movements=[],
        balance=("8.5", "0", "0.00000001"),  # 8.5 + the latched 1.5 = 10
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True  # the last known total still latches
    assert result.off_exchange_base == "1.5"
    assert result.cross_check is None  # the venue matches: nothing to alert
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.ledger_json == json.dumps([corrupt], sort_keys=True)  # untouched
    assert row.off_exchange_base == "1.5"
    assert row.last_seen_cursor == T0 - 10 * MINUTE  # the window is held


@pytest.mark.asyncio
async def test_unreadable_ledger_container_surfaces_the_deficit(
    custody_db,
    monkeypatch,
):
    """A container the ledger parser cannot read keeps the last known total
    and lets the forced cross-check compare it against the venue balance."""
    notify = _spy_notifications(monkeypatch)
    activation = await _activation(holding_quantity="10")
    await model.AccumulationCustody.create(
        activation=activation,
        venue="binance",
        scope="account-1",
        off_exchange_base="2.5",
        custody_fee_base="0",
        dust_tolerance="0.0003",
        state="active",
        ledger_json="this is not a ledger",
        last_seen_cursor=T0 - 10 * MINUTE,
    )
    adapter, _state = _detector_adapter(
        movements=[],
        balance=("5", "0", "0.00000001"),  # expected 7.5: a deficit
        fee_default="0.0003",
    )
    detector = AccumulationCustodyDetector(adapter)
    result = await detector.observe(activation, CONFIG)
    assert result.latched is True
    assert result.off_exchange_base == "2.5"
    assert result.cross_check == "venue_deficit"
    row = await model.AccumulationCustody.get(activation_id=activation.id)
    assert row.ledger_json == "this is not a ledger"  # never guessed at
    assert row.last_seen_cursor == T0 - 10 * MINUTE  # the window is held
    assert row.last_cross_check == "venue_deficit"  # the alert is persisted
    assert any(call.args[0]["kind"] == "cross_check" for call in notify.await_args_list)
