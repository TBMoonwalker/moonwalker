"""Real-database regression coverage for accumulation storage boundaries."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import model
import pytest
import pytest_asyncio
from service.accumulation.contracts import (
    AccumulationIdentity,
    AccumulationLifecycle,
    AccumulationStateError,
    canonical_decimal,
    decode_observations,
    encode_observations,
)
from service.accumulation.state import (
    AccumulationConflictError,
    load_accumulation_context,
    save_accumulation_observations,
)
from service.orders.admission.capital_budget import (
    canonical_decimal as capital_budget_canonical_decimal,
)
from service.orders.contracts.lifecycle_snapshot import (
    LifecycleSnapshotIdentity,
    snapshots_match,
)
from service.orders.exchange.evidence_types import (
    canonical_decimal as exchange_canonical_decimal,
)
from service.strategies.persistence import delete_custom_strategy
from service.trading import canonical_decimal as trading_canonical_decimal
from service.trading import parse_lifecycle_mode
from tortoise import Tortoise
from tortoise.exceptions import IntegrityError, OperationalError


@pytest_asyncio.fixture
async def accumulation_db(tmp_path):
    db_url = f"sqlite://{tmp_path / 'accumulation.sqlite'}"
    await Tortoise.init(db_url=db_url, modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    yield db_url
    await Tortoise.close_connections()


async def _activation(**overrides):
    definition = await model.StrategyDefinition.create(
        slug="custom_accumulate", name="Accumulation fixture", active_version=1
    )
    version = await model.StrategyVersion.create(
        strategy_slug=definition.slug,
        version=1,
        ir_json="{}",
        validation_json="{}",
        explanation="Storage fixture only",
    )
    return await model.AccumulationActivation.create(
        symbol="BTC/USDC",
        account_scope="test-account",
        strategy_version=version,
        baseline_close_ms=1000,
        **overrides,
    )


async def _context(activation):
    return await load_accumulation_context(str(activation.id), activation.account_scope)


@pytest.mark.asyncio
async def test_stopped_activation_survives_holding_delete_and_restart(accumulation_db):
    holding = await model.OpenTrades.create(symbol="BTC/USDC")
    activation = await _activation(state="stopped", holding=holding)
    generation = activation.generation
    await holding.delete()
    await Tortoise.close_connections()
    await Tortoise.init(db_url=accumulation_db, modules={"models": ["model"]})
    restored = await model.AccumulationActivation.get(id=activation.id)
    assert restored.state == "stopped"
    assert restored.holding_id is None
    assert restored.generation == generation
    assert restored.explicitly_paused
    with pytest.raises(IntegrityError):
        await model.AccumulationActivation.create(
            symbol="BTC/USDC", account_scope="different-account"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["enabled", "paused", "stopped"])
async def test_pinned_strategy_cannot_be_deleted_or_auto_updated(
    accumulation_db, state
):
    activation = await _activation(state=state)
    await model.StrategyVersion.create(
        strategy_slug="custom_accumulate",
        version=2,
        ir_json="{}",
        validation_json="{}",
        explanation="New version",
    )
    await model.StrategyDefinition.filter(slug="custom_accumulate").update(
        active_version=2
    )
    assert (await _context(activation)).identity.strategy_version == 1
    with pytest.raises(PermissionError, match="referenced by accumulation"):
        await delete_custom_strategy("custom_accumulate")
    with pytest.raises(IntegrityError):
        await model.StrategyVersion.filter(id=activation.strategy_version_id).delete()
    assert await model.StrategyDefinition.filter(slug="custom_accumulate").exists()
    # Explicitly unbinding an unused activation releases the reference.
    activation.strategy_version_id = None
    await activation.save()
    await delete_custom_strategy("custom_accumulate")


@pytest.mark.asyncio
async def test_observations_distinguish_first_use_corruption_and_missing_state(
    accumulation_db,
):
    activation = await _activation(
        consumption_revision=7, execution_guard_json='{"anchor":"97"}'
    )
    initial = await _context(activation)
    assert initial.observations is None
    updated = await save_accumulation_observations(
        initial.identity, {"recovery_high": "100"}, 2000
    )
    assert updated.revision == 1
    assert updated.consumption_revision == 7
    await activation.refresh_from_db()
    assert activation.execution_guard_json == '{"anchor":"97"}'
    assert (await _context(activation)).observations == {"recovery_high": "100"}
    await model.AccumulationStrategyState.all().update(value_json="broken JSON")
    with pytest.raises(AccumulationStateError, match="Corrupt"):
        await _context(activation)
    await model.AccumulationStrategyState.all().delete()
    with pytest.raises(AccumulationStateError, match="missing or inconsistent"):
        await _context(activation)


@pytest.mark.asyncio
async def test_competing_observation_writes_have_one_winner(accumulation_db):
    activation = await _activation()
    expected = (await _context(activation)).identity
    results = await asyncio.gather(
        save_accumulation_observations(expected, {"winner": 1}, 2000),
        save_accumulation_observations(expected, {"winner": 2}, 2000),
        return_exceptions=True,
    )
    assert sum(isinstance(result, AccumulationIdentity) for result in results) == 1
    assert sum(isinstance(result, AccumulationConflictError) for result in results) == 1
    assert await model.AccumulationStrategyState.all().count() == 1
    current = await _context(activation)
    with pytest.raises(AccumulationConflictError, match="timestamp"):
        await save_accumulation_observations(current.identity, {}, 1500)


@pytest.mark.asyncio
async def test_observation_failure_rolls_back_activation_revision(
    accumulation_db, monkeypatch
):
    activation = await _activation()
    expected = (await _context(activation)).identity

    async def fail_write(*args, **kwargs):
        raise OperationalError("simulated disk failure")

    monkeypatch.setattr(model.AccumulationStrategyState, "update_or_create", fail_write)
    with pytest.raises(OperationalError, match="disk failure"):
        await save_accumulation_observations(expected, {}, 2000)
    assert (await _context(activation)).identity == expected
    assert (await _context(activation)).observations is None
    with pytest.raises(AccumulationStateError, match="account scope"):
        await load_accumulation_context(str(activation.id), "other-account")


@pytest.mark.asyncio
async def test_database_read_failure_is_not_empty_state(accumulation_db, monkeypatch):
    activation = await _activation()

    def fail_read(*args, **kwargs):
        raise OperationalError("database unavailable")

    monkeypatch.setattr(model.AccumulationStrategyState, "get_or_none", fail_read)
    with pytest.raises(OperationalError, match="unavailable"):
        await _context(activation)


@pytest.mark.asyncio
async def test_journal_deduplicates_candles_and_retains_placement_links(
    accumulation_db,
):
    activation = await _activation()
    values = dict(
        activation=activation,
        generation=activation.generation,
        strategy_version_id=activation.strategy_version_id,
        observation_epoch=0,
        signal_close_ms=2000,
        expires_at_ms=3000,
        signal_price="97",
        signal_atr="2",
        unresolved_slot=activation.id,
    )
    opportunity = await model.AccumulationOpportunity.create(**values)
    with pytest.raises(IntegrityError):
        await model.AccumulationOpportunity.create(
            **{**values, "unresolved_slot": None}
        )
    with pytest.raises(IntegrityError):
        await model.AccumulationOpportunity.create(
            **{**values, "signal_close_ms": 3000}
        )
    placement = await model.PlacementIntent.create(
        operation_id="attempt-1",
        exchange_name="test",
        symbol="BTC/USDC",
        action="buy",
        side="buy",
        order_type="market",
        state="unknown",
    )
    await model.AccumulationAttempt.create(opportunity=opportunity, placement=placement)
    with pytest.raises(IntegrityError):
        await model.AccumulationAttempt.create(
            opportunity=opportunity, placement=placement
        )
    with pytest.raises(IntegrityError):
        await placement.delete()
    with pytest.raises(IntegrityError):
        await opportunity.delete()
    await model.AccumulationActivation.filter(id=activation.id).update(
        strategy_version_id=None
    )
    with pytest.raises(PermissionError, match="accumulation"):
        await delete_custom_strategy("custom_accumulate")


@pytest.mark.asyncio
async def test_snapshot_binds_all_accumulation_identity_fields(accumulation_db):
    activation = await _activation()
    identity = (await _context(activation)).identity
    trade = {
        "symbol": "BTC/USDC",
        "lifecycle_mode": "accumulation",
        "accumulation_identity": identity.to_dict(),
    }
    snapshot = LifecycleSnapshotIdentity.from_trade(trade, {})
    assert LifecycleSnapshotIdentity.from_dict(snapshot.to_dict()) == snapshot
    for field, value in {
        "account_scope": "other",
        "generation": "11111111-1111-4111-8111-111111111111",
        "state": "paused",
        "explicitly_paused": False,
        "strategy_version_id": 99,
        "strategy_slug": "other",
        "strategy_version": 2,
        "observation_epoch": 1,
        "baseline_close_ms": 2000,
        "revision": 1,
        "consumption_revision": 1,
    }.items():
        changed = replace(identity, **{field: value})
        assert not snapshots_match(
            snapshot, {**trade, "accumulation_identity": changed.to_dict()}, {}
        )
    with pytest.raises(AccumulationStateError):
        LifecycleSnapshotIdentity.from_trade(
            {"symbol": "BTC/USDC", "lifecycle_mode": "accumulation"}, {}
        )


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "1e1000000", 1.25, "bad"])
def test_money_rejects_nonfinite_negative_and_float_values(value):
    with pytest.raises(AccumulationStateError):
        canonical_decimal(value)


@pytest.mark.parametrize(
    "value",
    [
        # 130/129-char fixed-point expansions of 6-char inputs ...
        "1e-128",
        "1e-127",
        # ... and 129/130/251-char expansions from coefficient digits.
        "1e128",
        "2.5e-127",
        "9." + "9" * 122 + "e128",
    ],
)
def test_money_rejects_expansions_beyond_the_length_bound(value):
    # The input string is inside the length and exponent bounds, but the
    # canonical form is not: accepting it would persist a value this same
    # contract rejects on re-canonicalization (the round-trip is total).
    with pytest.raises(AccumulationStateError):
        canonical_decimal(value)


def test_money_accepts_bounded_expansions_and_round_trips():
    # Exactly at the 128-char bound on both sides ...
    assert canonical_decimal("1e-126") == "0." + "0" * 125 + "1"
    assert canonical_decimal("1e127") == "1" + "0" * 127
    # ... and every accepted value's canonical form re-parses through
    # the same contract without raising.
    for value in ("0", "0.1", "1", "123.456", "1e-28", "1e-126", "1e127"):
        once = canonical_decimal(value)
        assert len(once) <= 128
        assert canonical_decimal(once) == once


def test_exact_decimals_observation_bounds_and_legacy_modes():
    assert (
        canonical_decimal("0.123456789123456789123456789")
        == "0.123456789123456789123456789"
    )
    assert parse_lifecycle_mode(None) == "classic_dca"
    assert parse_lifecycle_mode("") == "classic_dca"
    with pytest.raises(ValueError):
        parse_lifecycle_mode("mystery")
    for value in ({"bad": float("nan")}, {"too_large": "x" * 32768}, []):
        with pytest.raises(AccumulationStateError):
            encode_observations(value)
    for raw, schema in (("{}", 2), ("null", 1), ('{"x":NaN}', 1)):
        with pytest.raises(AccumulationStateError):
            decode_observations(raw, schema)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0", "0"),
        ("0.00", "0"),
        ("-0", "0"),
        ("-0.00", "0"),
        ("0.0", "0"),
        ("0e5", "0"),
        # At-bound inputs whose canonical form stays short: these isolate
        # the input-length and exponent limits from the output bound.
        ("0" * 128, "0"),
        ("0e128", "0"),
        ("0e-128", "0"),
        ("1.2300", "1.2300"),
        ("0.10", "0.10"),
        ("100.00", "100.00"),
        ("123.456", "123.456"),
        ("1e-28", "0." + "0" * 27 + "1"),
        ("1e-126", "0." + "0" * 125 + "1"),
        ("1e127", "1" + "0" * 127),
        ("0.123456789123456789123456789", "0.123456789123456789123456789"),
    ],
)
@pytest.mark.parametrize("positive", [False, True])
def test_bounded_decimal_wrappers_agree_on_valid_values(value, expected, positive):
    # Value: protects=Phase 4 #5's shared validator against drift between
    # the trading leaf and its exchange/accumulation wrappers; fails_when=
    # a wrapper reimplements bounds or normalizes differently (trailing
    # zeros, signed zero, at-bound expansions); why_new=the leaf move
    # replaced one delegation chain with two wrappers; seam=none (pure
    # functions); no_claim=reservation arithmetic (see test_capital_budget).
    if positive and expected == "0":
        pytest.skip("zero is invalid when positivity is required")
    assert trading_canonical_decimal(value, positive=positive) == expected
    assert exchange_canonical_decimal(value, positive=positive) == expected
    assert canonical_decimal(value, positive=positive) == expected
    # Round-trip: an accepted canonical form re-parses through every wrapper.
    assert trading_canonical_decimal(expected, positive=positive) == expected
    assert exchange_canonical_decimal(expected, positive=positive) == expected
    assert canonical_decimal(expected, positive=positive) == expected


@pytest.mark.parametrize(
    "value",
    [
        # Non-strings, including binary floats and booleans.
        1.25,
        1,
        None,
        True,
        # Malformed strings and nonfinite / negative values.
        "",
        " ",
        "bad",
        "1,000",
        "NaN",
        "Infinity",
        "-Infinity",
        "-1",
        "-0.5",
        # Input length bound (129 chars). "1" * 129 also exceeds the
        # output bound, so the zero-padded case below isolates the
        # input-length check itself.
        "1" * 129,
        "0" * 129,
        # Absolute exponent bound (129 > 128). The "1e..." forms also
        # exceed the output bound; the zero forms normalize to "0"
        # (short output), so they isolate the exponent check itself.
        "1e129",
        "1e-129",
        "0e129",
        "0e-129",
        # Fixed-point expansion beyond the 128-char output bound.
        "1e-128",
        "1e-127",
        "1e128",
        "2.5e-127",
        "9." + "9" * 122 + "e128",
    ],
)
@pytest.mark.parametrize("positive", [False, True])
def test_bounded_decimal_wrappers_agree_on_invalid_values(value, positive):
    # Value: protects=exception compatibility after the leaf move; fails_when=
    # a wrapper swallows, retypes or drops the cause; why_new=the wrappers
    # translate differently (exchange stays ValueError, accumulation
    # raises AccumulationStateError); seam=none; no_claim=DB behavior.
    with pytest.raises(ValueError) as trading_error:
        trading_canonical_decimal(value, positive=positive)
    with pytest.raises(ValueError) as exchange_error:
        exchange_canonical_decimal(value, positive=positive)
    # The exchange wrapper must stay a plain ValueError, not the
    # accumulation domain error.
    assert type(exchange_error.value) is ValueError
    assert not isinstance(exchange_error.value, AccumulationStateError)
    with pytest.raises(AccumulationStateError) as accumulation_error:
        canonical_decimal(value, positive=positive)
    assert str(trading_error.value) == str(exchange_error.value)
    assert str(accumulation_error.value) == str(exchange_error.value)
    # Accumulation translation chains the leaf ValueError.
    assert isinstance(accumulation_error.value.__cause__, ValueError)


@pytest.mark.parametrize("value", ["0", "0.00", "-0", "-0.00", "0e5"])
def test_bounded_decimal_wrappers_reject_zero_when_positive(value):
    with pytest.raises(ValueError):
        trading_canonical_decimal(value, positive=True)
    with pytest.raises(ValueError) as exchange_error:
        exchange_canonical_decimal(value, positive=True)
    assert type(exchange_error.value) is ValueError
    with pytest.raises(AccumulationStateError) as accumulation_error:
        canonical_decimal(value, positive=True)
    assert isinstance(accumulation_error.value.__cause__, ValueError)
    # Without positivity the same inputs normalize to plain zero.
    assert trading_canonical_decimal(value) == "0"
    assert exchange_canonical_decimal(value) == "0"
    assert canonical_decimal(value) == "0"


def test_bounded_decimal_is_owned_by_the_trading_leaf():
    # Value: protects=Phase 4 #5's ownership move; fails_when=contracts
    # or evidence_types redefines the validator locally or imports it
    # from the other wrapper instead of the leaf; why_new=the move is a
    # re-export/delegation, not a definition, in both old modules;
    # seam=none (runtime identity + AST import shape).
    import ast
    from pathlib import Path

    from service.accumulation import contracts
    from service.orders.exchange import evidence_types

    assert trading_canonical_decimal.__module__ == "service.trading.bounded_decimal"
    assert exchange_canonical_decimal.__module__ == (
        "service.orders.exchange.evidence_types"
    )
    assert canonical_decimal.__module__ == "service.accumulation.contracts"
    for module, forbidden in (
        (contracts, "service.orders.exchange.evidence_types"),
        (evidence_types, "service.accumulation.contracts"),
    ):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        imported_modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        assert forbidden not in imported_modules, module.__name__
        assert "service.trading" in imported_modules, module.__name__
        defined = {
            node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
        }
        # Both wrappers define a delegating function of this name; the
        # leaf owns the implementation, so neither defines the bounds
        # logic itself (the delegation check above pins the import).
        assert "canonical_decimal" in defined, module.__name__


@pytest.mark.parametrize(
    ("wrapper_name", "translates_to_state_error"),
    [
        ("exchange", False),
        ("accumulation", True),
        ("capital_budget", True),
    ],
)
def test_bounded_decimal_wrappers_delegate_to_trading_leaf(
    wrapper_name, translates_to_state_error
):
    # Value: protects=Phase 4 #5's delegation, not just its import shape;
    # fails_when=a wrapper reimplements bounds locally while keeping the
    # service.trading import (the AST ownership test would still pass);
    # why_new=the AST test pins imports and definitions, not calls;
    # seam=monkeypatched module-level bounded_decimal binding.
    from service.accumulation import contracts
    from service.orders.admission import capital_budget as capital_budget_module
    from service.orders.exchange import evidence_types

    modules = {
        "exchange": evidence_types,
        "accumulation": contracts,
        "capital_budget": capital_budget_module,
    }
    wrappers = {
        "exchange": exchange_canonical_decimal,
        "accumulation": canonical_decimal,
        "capital_budget": capital_budget_canonical_decimal,
    }
    module = modules[wrapper_name]
    wrapper = wrappers[wrapper_name]
    original = module.bounded_decimal

    calls: list[tuple[str, bool]] = []

    def recording(value, *, positive=False):
        calls.append((value, positive))
        return "7.5-sentinel"

    module.bounded_decimal = recording
    try:
        assert wrapper("12.3400", positive=True) == "7.5-sentinel"
        assert wrapper("0") == "7.5-sentinel"
    finally:
        module.bounded_decimal = original
    assert calls == [("12.3400", True), ("0", False)]

    sentinel_error = ValueError("sentinel decimal failure")

    def raising(value, *, positive=False):
        raise sentinel_error

    module.bounded_decimal = raising
    try:
        if translates_to_state_error:
            with pytest.raises(AccumulationStateError) as excinfo:
                wrapper("bad", positive=True)
            assert str(excinfo.value) == "sentinel decimal failure"
            assert excinfo.value.__cause__ is sentinel_error
        else:
            # The exchange wrapper propagates the leaf error untouched.
            with pytest.raises(ValueError) as excinfo:
                wrapper("bad", positive=True)
            assert excinfo.value is sentinel_error
    finally:
        module.bounded_decimal = original


def test_legacy_snapshot_roundtrip_and_explicit_unknown_mode():
    old = LifecycleSnapshotIdentity.from_trade({"symbol": "BTC/USDC"}, {}).to_dict()
    old.pop("lifecycle_mode")
    old.pop("accumulation_identity")
    expected = LifecycleSnapshotIdentity.from_dict(old)
    assert snapshots_match(
        expected, {"symbol": "BTC/USDC", "lifecycle_mode": "classic_dca"}, {}
    )
    with pytest.raises(ValueError):
        LifecycleSnapshotIdentity.from_dict({**old, "lifecycle_mode": "unknown"})


def _identity_payload(**overrides):
    payload = {
        "activation_id": "11111111-1111-4111-8111-111111111111",
        "account_scope": "test-account",
        "generation": "22222222-2222-4222-8222-222222222222",
        "state": "enabled",
        "explicitly_paused": False,
        "strategy_version_id": 3,
        "strategy_slug": "custom_accumulate",
        "strategy_version": 1,
        "observation_epoch": 0,
        "baseline_close_ms": 1000,
        "revision": 4,
        "consumption_revision": 2,
    }
    payload.update(overrides)
    return payload


def test_identity_parser_normalizes_uuids_and_round_trips():
    identity = AccumulationIdentity.from_dict(
        _identity_payload(
            activation_id="AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA",
            generation="BBBBBBBB-BBBB-4BBB-8BBB-BBBBBBBBBBBB",
        )
    )

    assert identity.activation_id == "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    assert identity.generation == "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    assert identity.state == "enabled"
    assert identity.to_dict() == _identity_payload(
        activation_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        generation="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    )
    assert AccumulationIdentity.from_dict(identity.to_dict()) == identity


def test_identity_is_frozen():
    identity = AccumulationIdentity.from_dict(_identity_payload())

    with pytest.raises(AttributeError):
        identity.revision = 99
    assert replace(identity, revision=99) != identity


@pytest.mark.parametrize(
    "payload",
    [
        # Missing and extra fields.
        {k: v for k, v in _identity_payload().items() if k != "revision"},
        _identity_payload(extra_field=True),
        # Non-dict payload.
        "not-an-identity",
        # Non-boolean pause flag.
        _identity_payload(explicitly_paused=1),
        # Invalid lifecycle state and malformed UUIDs.
        _identity_payload(state="bogus"),
        _identity_payload(activation_id="not-a-uuid"),
        _identity_payload(generation=""),
        # Text fields: empty, whitespace-only and over the limit.
        _identity_payload(account_scope=" "),
        _identity_payload(strategy_slug="x" * 97),
        # Integer fields: bool, float, string and below the minimum.
        _identity_payload(strategy_version_id=True),
        _identity_payload(strategy_version=1.5),
        _identity_payload(revision="4"),
        _identity_payload(strategy_version_id=0),
        _identity_payload(revision=-1),
    ],
)
def test_identity_parser_rejects_invalid_payloads(payload):
    with pytest.raises(AccumulationStateError):
        AccumulationIdentity.from_dict(payload)


def test_identity_types_are_shared_with_trading():
    # Value: protects=accumulation/contracts re-exporting the trading leaf's
    # identity types as the same objects (one exception type, one identity
    # equality); fails_when=contracts redefines any of the three types
    # locally or imports them from anywhere but service.trading, forking
    # exception handlers or identity checks; why_new=Phase 4 #4 moved the
    # types, so import compatibility is a re-export, not a definition;
    # seam=none (runtime identity + AST import shape); no_claim=runtime
    # wiring beyond identity and import shape.
    import ast
    from pathlib import Path

    import service.trading
    from service.accumulation import contracts

    for name in (
        "AccumulationIdentity",
        "AccumulationLifecycle",
        "AccumulationStateError",
    ):
        assert getattr(contracts, name) is getattr(service.trading, name), name
        assert getattr(service.trading, name).__module__ == (
            "service.trading.accumulation_identity"
        ), name
    tree = ast.parse(Path(contracts.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "service.trading"
        for alias in node.names
    }
    assert {
        "AccumulationIdentity",
        "AccumulationLifecycle",
        "AccumulationStateError",
    } <= imported
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.ClassDef, ast.FunctionDef))
    }
    assert not (
        {
            "AccumulationIdentity",
            "AccumulationLifecycle",
            "AccumulationStateError",
            "_integer",
            "_text",
        }
        & defined
    )


# Value: protects=_text's isinstance guard at every call site (UUID fields
# inside the try, account_scope/strategy_slug outside it) against a
# regression that drops it; fails_when=a non-string text value leaks
# AttributeError/TypeError instead of AccumulationStateError; why_new=the
# invalid-payload parametrize covers empty/whitespace/over-limit strings
# but no non-string value, so the isinstance sub-condition was unpinned;
# seam=none (parser only); no_claim=integer/bool/state validation.
@pytest.mark.parametrize(
    "payload",
    [
        _identity_payload(activation_id=123),
        _identity_payload(generation=123),
        _identity_payload(account_scope=123),
        _identity_payload(strategy_slug=None),
    ],
)
def test_identity_parser_rejects_non_string_text_fields(payload):
    with pytest.raises(AccumulationStateError):
        AccumulationIdentity.from_dict(payload)


# Value: protects=the serialized AccumulationLifecycle vocabulary moved
# verbatim into the trading leaf; fails_when=a member is renamed, removed,
# added, or its persisted value changes; why_new=from_dict tests exercise
# only "enabled"/"paused", so the other six values were pinned only
# indirectly through DB lifecycle flows, not at the parser boundary;
# seam=none (enum + parser round-trip); no_claim=state-machine transitions.
def test_accumulation_lifecycle_values_are_pinned_and_round_trip():
    assert {member.name: member.value for member in AccumulationLifecycle} == {
        "VALIDATING": "validating",
        "ENABLED": "enabled",
        "BLOCKED": "blocked",
        "PAUSED": "paused",
        "SWITCHING": "switching",
        "SELLING_PARTIAL": "selling_partial",
        "CLOSING": "closing",
        "STOPPED": "stopped",
    }
    for value in AccumulationLifecycle:
        identity = AccumulationIdentity.from_dict(_identity_payload(state=value.value))
        assert identity.state is value
        assert AccumulationIdentity.from_dict(identity.to_dict()) == identity
