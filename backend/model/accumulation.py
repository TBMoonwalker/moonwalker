"""Durable accumulation identities, observations and opportunity history.

These records are independent of OpenTrades: an activation can exist before
the first purchase and must survive deletion of a fully closed holding.
"""

from uuid import uuid4

from tortoise import fields
from tortoise.models import Model


class AccumulationActivation(Model):
    """Retain a symbol's lifecycle and immutable strategy binding across closes."""

    id = fields.UUIDField(primary_key=True, default=uuid4)
    symbol = fields.CharField(max_length=50, unique=True)
    # An opaque operator/account identity, never an API key or credential.
    account_scope = fields.CharField(max_length=128)
    generation = fields.UUIDField(default=uuid4)
    state = fields.CharField(max_length=32, default="validating")
    explicitly_paused = fields.BooleanField(default=True)
    reason = fields.CharField(max_length=128, null=True)
    strategy_version = fields.ForeignKeyField(
        "models.StrategyVersion",
        related_name="accumulation_activations",
        on_delete=fields.RESTRICT,
        null=True,
    )
    holding = fields.OneToOneField(
        "models.OpenTrades",
        related_name="accumulation_activation",
        on_delete=fields.SET_NULL,
        null=True,
    )
    observation_epoch = fields.IntField(default=0)
    baseline_close_ms = fields.BigIntField(null=True)
    observations_initialized = fields.BooleanField(default=False)
    revision = fields.BigIntField(default=0)
    consumption_revision = fields.BigIntField(default=0)
    execution_guard_json = fields.TextField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "accumulation_activations"
        indexes = (("state", "symbol"),)


class AccumulationStrategyState(Model):
    """Store bounded observations separately from durable execution consumption."""

    id = fields.IntField(primary_key=True)
    activation = fields.ForeignKeyField(
        "models.AccumulationActivation",
        related_name="observations",
        on_delete=fields.RESTRICT,
    )
    strategy_version = fields.ForeignKeyField(
        "models.StrategyVersion",
        related_name="accumulation_observations",
        on_delete=fields.RESTRICT,
    )
    observation_epoch = fields.IntField()
    schema_version = fields.IntField(default=1)
    value_json = fields.TextField()
    last_processed_close_ms = fields.BigIntField()
    revision = fields.BigIntField(default=0)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "accumulation_strategy_states"
        unique_together = (("activation", "strategy_version", "observation_epoch"),)


class AccumulationOpportunity(Model):
    """Freeze a market event's identity independently of its placement attempts."""

    id = fields.UUIDField(primary_key=True, default=uuid4)
    activation = fields.ForeignKeyField(
        "models.AccumulationActivation",
        related_name="opportunities",
        on_delete=fields.RESTRICT,
    )
    generation = fields.UUIDField()
    strategy_version = fields.ForeignKeyField(
        "models.StrategyVersion",
        related_name="accumulation_opportunities",
        on_delete=fields.RESTRICT,
    )
    observation_epoch = fields.IntField()
    is_initial_entry = fields.BooleanField(default=False)
    signal_close_ms = fields.BigIntField()
    expires_at_ms = fields.BigIntField()
    signal_price = fields.TextField()
    signal_atr = fields.TextField()
    signal_peak = fields.TextField(null=True)
    status = fields.CharField(max_length=32, default="candidate")
    # Set to activation.id while unresolved, NULL only after reconciliation.
    # SQLite permits many NULLs but only one occupied slot per activation.
    unresolved_slot = fields.UUIDField(null=True, unique=True)
    consumed_at = fields.DatetimeField(null=True)
    consumption_revision = fields.BigIntField(null=True)
    retry_index = fields.IntField(default=0)
    next_retry_at = fields.DatetimeField(null=True)
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "accumulation_opportunities"
        unique_together = (("activation", "observation_epoch", "signal_close_ms"),)
        indexes = (
            ("activation", "status", "signal_close_ms"),
            ("activation", "consumption_revision"),
        )


class AccumulationAttempt(Model):
    """Link existing execution intents to one opportunity without a new queue."""

    id = fields.IntField(primary_key=True)
    opportunity = fields.ForeignKeyField(
        "models.AccumulationOpportunity",
        related_name="attempts",
        on_delete=fields.RESTRICT,
    )
    placement = fields.OneToOneField(
        "models.PlacementIntent",
        related_name="accumulation_attempt",
        on_delete=fields.RESTRICT,
    )
    created_at = fields.DatetimeField(auto_now_add=True)

    class Meta:
        table = "accumulation_attempts"


class AccumulationLifecycleOperation(Model):
    """Persist an operator command and its outcome before any exchange effect."""

    id = fields.IntField(primary_key=True)
    operation_id = fields.CharField(max_length=64, unique=True)
    activation = fields.ForeignKeyField(
        "models.AccumulationActivation",
        related_name="lifecycle_operations",
        on_delete=fields.RESTRICT,
    )
    action = fields.CharField(max_length=32)
    request_json = fields.TextField()
    status = fields.CharField(max_length=24, default="pending")
    previous_state = fields.CharField(max_length=32)
    previous_paused = fields.BooleanField()
    result_state = fields.CharField(max_length=32)
    result_revision = fields.BigIntField()
    reason = fields.CharField(max_length=128, null=True)
    target_version = fields.ForeignKeyField(
        "models.StrategyVersion",
        related_name="accumulation_lifecycle_operations",
        on_delete=fields.RESTRICT,
        null=True,
    )
    requested_quantity = fields.TextField(null=True)
    placement = fields.OneToOneField(
        "models.PlacementIntent",
        related_name="accumulation_lifecycle_operation",
        on_delete=fields.RESTRICT,
        null=True,
    )
    created_at = fields.DatetimeField(auto_now_add=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "accumulation_lifecycle_operations"
        indexes = (("activation", "status"),)


class AccumulationFillCheckpoint(Model):
    """Deduplicate cumulative exchange evidence inside the inventory transaction."""

    id = fields.IntField(primary_key=True)
    placement = fields.OneToOneField(
        "models.PlacementIntent",
        related_name="accumulation_checkpoint",
        on_delete=fields.RESTRICT,
    )
    activation = fields.ForeignKeyField(
        "models.AccumulationActivation",
        related_name="fill_checkpoints",
        on_delete=fields.RESTRICT,
    )
    deal_id = fields.CharField(max_length=36, null=True)
    filled = fields.TextField(default="0")
    quote_cost = fields.TextField(default="0")
    fees_json = fields.TextField(default="{}")
    fees_complete = fields.BooleanField(default=False)
    terminal = fields.BooleanField(default=False)
    evidence_json = fields.TextField()
    inventory_json = fields.TextField(null=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "accumulation_fill_checkpoints"


class AccumulationReturnTotals(Model):
    """Derived lifetime returns, updated atomically with the immutable fill ledger."""

    id = fields.IntField(primary_key=True)
    activation = fields.OneToOneField(
        "models.AccumulationActivation",
        related_name="return_totals",
        on_delete=fields.CASCADE,
    )
    realized_quote = fields.TextField(default="0")
    contributed_quote = fields.TextField(default="0", null=True)
    last_quantity = fields.TextField(default="0", null=True)
    last_cost = fields.TextField(default="0", null=True)
    provenance_complete = fields.BooleanField(default=True)
    history_complete = fields.BooleanField(default=True)

    class Meta:
        table = "accumulation_return_totals"


class AccumulationReturnDay(Model):
    """Derived UTC daily returns; backup restore rebuilds these from execution deltas."""

    id = fields.IntField(primary_key=True)
    activation = fields.ForeignKeyField(
        "models.AccumulationActivation",
        related_name="return_days",
        on_delete=fields.CASCADE,
    )
    date = fields.CharField(max_length=10)
    profit = fields.TextField(default="0")

    class Meta:
        table = "accumulation_return_days"
        unique_together = (("activation", "date"),)
        indexes = (("date",),)


class AccumulationCustody(Model):
    """Custody dimension: base assets the operator holds off the exchange.

    One row per activation. ``off_exchange_base`` accumulates final, unreturned
    withdrawal evidence minus returned deposits; ``ledger_json`` is the
    append-only per-move audit trail; ``custody_fee_base`` accumulates the
    transfer fees paid to move coins (an explicit realized cost at close). The
    sell latch keys off ``off_exchange_base`` versus ``dust_tolerance``, never
    off the presentation-only ``state``.
    """

    id = fields.IntField(primary_key=True)
    activation = fields.OneToOneField(
        "models.AccumulationActivation",
        related_name="custody",
        on_delete=fields.CASCADE,
    )
    venue = fields.CharField(max_length=32, default="")
    # Credential scope fingerprint the ledger was observed under; a change
    # resets the row, so a stale account's coins never latch a new account.
    scope = fields.CharField(max_length=128, default="")
    # Optimistic-concurrency counter for operator custody commands: every
    # custody mutation increments it, and a review-based command (reconcile,
    # tolerance, cross-check acknowledgment) must reference the revision it
    # reviewed, so a review outlived by another client or a poll cannot be
    # applied over the state the operator no longer sees.
    revision = fields.IntField(default=0)
    off_exchange_base = fields.TextField(default="0")
    custody_fee_base = fields.TextField(default="0")
    dust_tolerance = fields.TextField(default="0")
    last_seen_cursor = fields.BigIntField(default=0)
    state = fields.CharField(max_length=24, default="none")
    latched_since_ms = fields.BigIntField(null=True)
    ledger_json = fields.TextField(default="[]")
    # Durable quote-denominated custody transfer fees recognized at close or
    # archive: a list of {"date": ..., "quote": ...}. The derived totals are
    # rebuildable from execution evidence alone, so the fee charges live here
    # and the rebuild subtracts them; carrying them on the derived rows would
    # drift against the checkpoints.
    recognized_fees_json = fields.TextField(default="[]")
    # "derived" until the operator explicitly overrides the tolerance.
    dust_tolerance_source = fields.CharField(max_length=16, default="derived")
    # Standing cross-check mismatch, persisted so restarts do not re-alert
    # and the dashboard can surface it without a live poll.
    last_cross_check = fields.CharField(max_length=24, default="none")
    last_cross_check_ms = fields.BigIntField(default=0)
    # A re-anchored baseline forces the balance cross-check until the deficit
    # comparison actually completes; a failed or interrupted check keeps it
    # set so the next due check retries the comparison.
    cross_check_force = fields.BooleanField(default=False)
    # The operator's recorded acceptance of the standing cross-check mismatch
    # (for example a deliberate same-venue DCA position): it stops the
    # re-alert loop while that exact mismatch stands, and is cleared whenever
    # the mismatch kind changes or resolves, so a new or different mismatch
    # always alerts again. It never touches the total, the latch or the ledger.
    cross_check_acknowledged_at_ms = fields.BigIntField(null=True)
    # The operator's recorded statement that the configured exchange API key
    # carries no withdrawal permission; the read-only guarantee is by
    # construction plus this attestation. Resets with the row on a credential
    # or venue change.
    key_scope_attested = fields.BooleanField(default=False)
    attested_at_ms = fields.BigIntField(null=True)
    updated_at = fields.DatetimeField(auto_now=True)

    class Meta:
        table = "accumulation_custody"
