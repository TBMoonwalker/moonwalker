# Durable placement intents and recovery

Every exchange effect Moonwalker submits — signal buys, safety orders, manual
sells, stops, proactive TP limits, and their cancellations — is first recorded
as a durable **placement intent** in the `PlacementIntent` table. The intent is
the submission journal: it makes an unknown order outcome resolvable by exchange
lookup, never by resubmission, and it survives restarts. This reference
describes the intent state machine, the identity scheme, the operator recovery
endpoints, and the reason codes you will see in logs and the dashboard.

For the endpoint request/response contracts see the [API reference](api.md)
and the [operations guide](operations.md#startup-recovery). For what happens
to a deal's ledger rows after an order fills, see the [trade ledger
reference](reference-trade-ledger.md). For day-to-day actions, see
[operating a Dynamic DCA trade](howto-operate-dca.md).

## Why the journal exists

A buy submission can fail in three different ways, and they demand different
responses:

1. The exchange **rejected** the order — safe to stop; nothing was bought.
2. The exchange **accepted** the order but Moonwalker lost the response
   (transport error, crash) — the order may exist on the exchange. Resubmitting
   would duplicate the purchase.
3. The exchange accepted and the **local finalization** failed (database write
   error after a known fill) — the fill is real; accounting must be completed,
   not repeated.

The intent records case 2 and 3 as `indeterminate` or `accepted`/`filled`
states and resolves them by looking the order up on the exchange using the
operation's identity. `PlacementWorkflow` enforces the rule directly:
transport uncertainty never grants permission to resend.

## Intent states

`PlacementIntentState` (backend/service/orders/placement/intents.py):

| State | Meaning |
| --- | --- |
| `prepared` | Intent journaled before submission; not yet claimed. |
| `submitting` | Submission claimed; the exchange call is in flight. |
| `rejected` | The exchange definitively rejected the order. Terminal for the intent. |
| `indeterminate` | Submission outcome unknown (transport lost). Awaiting lookup. |
| `reconciling` | A recovery path is actively resolving the intent by lookup. |
| `accepted` | The exchange acknowledged the order; fill not yet proven. |
| `filled` | Fill evidence confirmed (exact quantity and cost). |
| `persisted` | Business ledger rows for the effect are committed; the intent is flipped inside the same SQLite transaction as the ledger write. |
| `completed` | Recovery fully finished. Terminal. |
| `quarantined` | Recovery could not resolve the intent automatically; an operator must repair or dismiss it. |
| `restored_quarantined` | A backup restore carried a quarantined intent into this installation; it stays blocked. |

### Valid transitions

```text
prepared      -> submitting | rejected | quarantined
submitting    -> rejected | indeterminate | accepted | filled | quarantined
indeterminate -> reconciling | quarantined
reconciling   -> rejected | accepted | filled | quarantined
accepted      -> reconciling | filled | persisted | quarantined
filled        -> persisted | quarantined
persisted     -> completed | quarantined
```

Invalid transitions raise; the runner refuses to guess. `rejected` and
`completed` have no outgoing transitions. **Quarantine has no automatic
outgoing transition either**: restarts and startup reconciliation never move a
quarantined row, so only the audited operator repair/dismiss path can return
the installation to trading readiness.

## Actions and identity

Each intent carries one action: `buy`, `sell`, `limit_sell`, or `cancel`.

- **`operation_id`** — the durable identity. It comes from the client-supplied
  `X-Moonwalker-Operation-Id` header (pattern `^[A-Za-z0-9._:-]{1,64}$`), a
  generated UUID, or a deterministic derived id for compensations and fallbacks
  (for example a limit-sell market fallback derives its child identity from the
  parent). Reusing an operation id with a changed economic payload fails
  closed.
- **`client_order_id`** — derived as `mw-<sha256(operation_id)[:28]>` and sent
  to the exchange, so the order can be found by lookup even when the response
  was lost.
- **Execution scope** — a server-owned fingerprint of the client configuration
  (exchange, environment, credentials context). It is checked before any
  lookup or replay of a saved result: an intent whose scope belongs to another
  account or environment is never resolved against the current one
  ("Placement identity belongs to another account/environment").

Pending exposure for the same symbol/action group deduplicates new operations;
a filled limit-sell parent is excluded so its market-fallback child can
proceed.

## Persistence binding

Business writes do not merely happen next to the intent — they mark it. When
ledger rows for an accepted or filled effect are committed, the intent is
flipped `ACCEPTED/FILLED -> PERSISTED` **inside the same SQLite transaction**
(`mark_placements_persisted_in_transaction`). A crash between the two would
otherwise double-count the effect on recovery. Recovery validation
(`validate_repair_target_in_transaction`) blocks a repair from mutating a
different deal or TP order.

### TP arming and cancellation across a restart

`persist_tp_limit_arming` and `persist_tp_limit_cancellation` commit the
trade-row update (arming metadata, or clearing it with any partial-fill
booking) and the `PERSISTED` marking in one transaction. An interruption
after the persisted marker runs but before commit rolls both back, leaving
the intent `ACCEPTED` and the trade unchanged. Startup reconciliation with
a fresh lifecycle then applies verified exchange evidence exactly once to
the original deal: an open `LIMIT_SELL` re-arms the TP (exact order id,
price and amount, armed timestamp set, no sell execution or proceeds), and
a confirmed `CANCEL` clears the TP metadata — a zero fill leaves totals and
executions unchanged, while a partial fill books one sell execution and
increases sold quantity and proceeds by the filled amount and cost. A
second startup inspects nothing, and replaying the identical request
through `PlacementWorkflow.begin` returns the completed intent unclaimed:
no new intent, no second completion, and no further create or cancel call.
An already `QUARANTINED` cancellation is never auto-resolved at startup —
the summary reports `ready=False` with the operation in `action_required` —
and only verified operator repair may apply its fill.

### Minimum-notional TP pre-arm rejections

A proactive TP limit sell that the exchange would reject for
`minimum_notional` never executes. `_arm_tp_limit_order` records the intent
as terminal `REJECTED` with reason `minimum_notional` and archives the
unsellable remainder through the normal finalization path, passing the
intent as an *audit-only* placement id (`audit_only_operation_ids`) rather
than as an executed placement. The archive transaction validates that the
audit-only id is a `REJECTED` intent for the same symbol and leaves it
untouched; only ids representing executed orders are marked `PERSISTED`.
The archive, any real partial-fill accounting, and removal of the open
trade still commit together. A zero-fill rejection books no sell
execution and no proceeds. The archive refuses to run without an open
trade, so a restart cannot re-archive the same remainder; a failure
before the archive commits leaves the open trade intact for a retry.
It also refuses when the remainder does not account for the whole
sellable inventory (ledger-derived bought amount, falling back to the
open amount, minus prior sold — the larger of the open trade's booked
sold amount and booked sell executions — minus this partial): a
free-balance-capped attempt reports only the available fraction, and
archiving that fraction must not drop the locked remainder. Prior
partial sells stay in the cost accounting and produce a closed-trade
summary, and the dust read fails closed on a transient open-trade
lookup error instead of archiving a zero-cost payload. When the guard
refuses an archival that follows a confirmed partial fill, the partial
is booked separately and the remainder stays open for a later retry
instead of stranding the confirmed sale.

## Recovery paths

Two paths drive the same resume handler, so recovered orders finalize through
the exact same `finalize_buy_order` / `finalize_completed_sell` code as live
execution:

1. **Startup reconciliation** (`PlacementReconciler.reconcile`) runs before any
   trading producer starts. It inspects every non-terminal intent, resolves
   what lookup can resolve, quarantines the rest, and reports a summary
   (`inspected/completed/rejected/quarantined/ready/action_required/remaining`).
   If any intent still requires operator action, startup refuses to begin
   trading and serves the placement-recovery endpoints in recovery-only mode
   (see [operations](operations.md#startup-recovery)).
2. **Operator repair/dismiss** (`PlacementRepairService`) is lookup-only: it
   never submits, cancels, or otherwise changes exchange state beyond reading.

### Acknowledged TP limit sells on a lookup miss

A typed `NOT_FOUND` lookup does **not** retire every acknowledged row. An
acknowledged manual-limit buy and an acknowledged take-profit (TP) limit
sell may still be live on the exchange, so both stay quarantined until
verified exchange evidence or an explicit operator dismissal — releasing
them would let a fresh placement duplicate the still-live order.

TP limit sells and ordinary limit sells share the `limit_sell`/sell/limit
shape, so the guard (`tp_limit_sell_guard_evidence` in
`orders/placement/intents.py`) distinguishes them from the recorded
request:

- **Proactive pre-arm** (`DcaOrderLifecycle._arm_tp_limit_order`) records
  `sell_reason="take_profit_prearm"` with a positive `limit_price`.
- **Engine limit sell** (`DcaOrderLifecycle._receive_sell_order`) records
  the exit reason and sets `limit_price` only for `take_profit`. A
  `take_profit` row with a positive finite `limit_price`, and
  `trailing_take_profit` rows, are TP evidence; `stop_loss`,
  `autopilot_timeout`, and `manual_sell` prove an ordinary sell, which
  keeps the `NOT_FOUND` → `REJECTED` release.
- **Ambiguous evidence** — a missing, non-string, empty, or unknown
  `sell_reason`, or `take_profit` without a positive finite `limit_price`
  — cannot prove a row is ordinary, so an acknowledged ambiguous row
  fails closed and stays quarantined under `tp_limit_sell_unconfirmed`.

Startup reconciliation requires durable acknowledgment before quarantining
a TP or ambiguous row: an exchange order id, or an `ACCEPTED` or
`RECONCILING` row recorded as `local_finalization_pending` (the exchange
accepted the submission but returned no order id; `mark_reconciling`
persists `RECONCILING` before the lookup so an interrupted startup does
not lose the acknowledgment). A never-acknowledged submission (e.g. `SUBMITTING`
with neither) keeps the definitive-miss release, because a client-ID lookup
on a capability-verified exchange proves it never reached the exchange.
Operator repair holds on
TP or ambiguous evidence alone — the row is already quarantined and an
acknowledgment may have been lost before the quarantine. A quarantined
`limit_sell` also blocks new exposure placements for the symbol, so the
protective order cannot be re-armed while it is unresolved.

### Endpoints

| Method | Path | Behavior |
| --- | --- | --- |
| `GET` | `/orders/placement-recovery` | Lists non-terminal/action-required intents plus `recovery_mode` (`placement`, `accumulation`, or `null`). |
| `POST` | `/orders/placement-recovery/{operation_id}/repair` | Resolves one intent by exchange lookup. Result status: `completed`, `rejected`, or `unchanged`. Errors: 404 `not_found`, 409 `conflict` (for example an accumulation-routed intent, which must use accumulation recovery), 400 `invalid_request`. |
| `POST` | `/orders/placement-recovery/{operation_id}/dismiss` | Explicitly abandons an intent. Requires a JSON body `{"note": "..."}` (≤2000 characters) stored on the row as the audit trail. |

The dashboard's placement recovery card (Trading Overview) lists the same
intents and offers repair or dismissal per row.

## Reason codes

Reason codes appear on intent rows, in logs, and in repair responses. They
state *why* an intent reached its current state, so you can tell a benign
resolution from one that needs exchange-side investigation.

### Startup reconciliation

| Code | Meaning |
| --- | --- |
| `startup_confirmed_never_submitted` | A `prepared` intent was proven never to have been submitted; rejected without lookup. |
| `exchange_identity_not_found` | Lookup positively proved the order absent (`NOT_FOUND`). Acknowledged TP limit sells and ambiguous acknowledged limit sells are quarantined instead (see above). |
| `tp_limit_sell_unconfirmed` | Lookup found no order for an acknowledged TP limit sell (or an ambiguous acknowledged limit sell); the order may still be live, so the intent stays quarantined until verified or dismissed. |
| `manual_limit_arming_unconfirmed` | Lookup found no order for an acknowledged manual-limit buy; the order may still be live, so the intent stays quarantined until verified or dismissed. |
| `reconciliation_account_scope_unverified` | The stored execution scope cannot be verified against the current account; unresolved without inventing a binding. |
| `reconciliation_exchange_unavailable` | The exchange could not be reached (`UNAVAILABLE`); quarantined. |
| `reconciliation_capability_unavailable` | The configured exchange lacks the lookup guarantees needed to resolve this action. |
| `buy_fill_unconfirmed` / `sell_fill_unconfirmed` / `cancel_fill_unconfirmed` | Lookup found the order but fill evidence is incomplete. |
| `exchange_identity_mismatch` | The found order does not match the intent's identity or economics. |
| `unsupported_reconciliation_state` | The intent is in a state the reconciler will not guess about. |
| `local_recovery_failed` | Resolution itself failed; inspect the row (see [operations](operations.md#startup-recovery)). |
| `accumulation_recovery_required` | The intent belongs to an accumulation holding; use the accumulation repair path instead. |
| `startup_found_submitting` | A `submitting` intent was found at startup; resolved only after a typed `not_found`. |

### Operator repair and dismissal

| Code | Meaning |
| --- | --- |
| `operator_repair_fill_resumed` | Repair confirmed a fill and resumed finalization through the normal code path. |
| `operator_repair_cancel_confirmed` | Repair confirmed the cancellation of an open order. |
| `operator_repair_open_limit_reattached` | An open limit order was re-attached to the intent so its lifecycle can continue. |
| `operator_repair_identity_not_found` | Lookup proved absence; the intent can be completed as never-submitted. TP and ambiguous limit sells keep their quarantine on a repeat miss instead. |
| `operator_dismissed` | An operator explicitly dismissed the intent with a note. |

### Submission-time and restore codes

| Code | Meaning |
| --- | --- |
| `exchange_response_lost` | The transport failed after submission was claimed; the intent goes to `indeterminate`. |
| `minimum_notional` | A TP pre-arm limit sell was rejected as below the exchange minimum notional; the remainder is archived unsellable and the intent stays terminal `rejected` (see above). |
| `portable_restore_quarantine` | A backup restore carried a quarantined intent in; it stays blocked until repaired or dismissed. |

## What operators should and should not do

- **Do not resend** an `indeterminate` operation. The journal resolves it by
  lookup; resubmitting risks a duplicate position.
- **Do not delete** quarantined rows to unblock startup. Quarantine is the
  fail-closed gate; repair or dismiss through the audited endpoints.
- **Do not migrate** historical unscoped financial data to make recovery pass;
  unscoped records are unresolved evidence, not permission to bind the current
  account (see [development](development.md)).
- A `quarantined` row keeps the startup gate red until it is resolved. If the
  exchange cannot supply complete evidence, the intent waits for you.

## Related

- [API reference](api.md) — endpoint contracts, mutation statuses, operation-id header.
- [Operations: startup recovery](operations.md#startup-recovery) — the operator workflow and recovery-only mode.
- [Trade ledger reference](reference-trade-ledger.md) — the ledger tables the journal protects.
- [How a ticker becomes a DCA order](explanation-dca-trading.md) — where these submissions originate.
- [Implementation: placement modules](../backend/service/orders/placement/intents.py), [workflow.py](../backend/service/orders/placement/workflow.py), [reconciliation.py](../backend/service/orders/placement/reconciliation.py), [repair.py](../backend/service/orders/placement/repair.py).