# Capital budget: admission and reservation contract

The capital budget is a single-node hard limit on the quote currency committed
to open exposure. Every live buy path — signal entries, safety orders, manual
adds, accumulation purchases — passes through it fail-closed before touching
the exchange. This reference documents the committed-capital formula, the
requirement math, the lease/reservation protocol, and the failure reasons you
will see in logs and API responses.

The operator-facing settings and worked examples live in
[configuration](configuration.md#global-capital-budget); accumulation's use of
the shared budget is in the [accumulation reference](accumulation.md).
Implementation: [capital_budget.py](../backend/service/orders/admission/capital_budget.py),
[capital_budget_logic.py](../backend/service/orders/admission/capital_budget_logic.py).

## What counts as committed capital

```text
committed = funds_locked          open trade costs (accumulation uses
            + open_trade_reserve    accumulation_remaining_cost)
            + pending_quote         process leases + durable unresolved
                                    placement intents, deduped by operation id,
                                    minus accumulation fill-checkpoint spend
```

- `funds_locked` sums the open trades' costs. In accumulation mode the
  remaining managed cost is used; a foreign quote currency raises
  `AccumulationStateError`.
- `open_trade_reserve` estimates the remaining safety-order ladder of open
  trades when `capital_reserve_safety_orders` is enabled.
- `pending_quote` covers buys whose exchange outcome is not yet settled:
  process-local leases plus durable `PlacementIntent` rows (duplicates removed
  by operation id). Accumulation fill-checkpoint spend is subtracted because
  persisted fills already belong to holdings — they are not a second pending
  commitment.

## Effective limit and profit stretch

```text
effective_limit = capital_max_fund + profit_stretch
profit_stretch  = min(closed_profit * autopilot_profit_stretch_ratio,
                      autopilot_profit_stretch_max)
```

The stretch applies only when Autopilot and
`autopilot_profit_stretch_enabled` are on, and only from **realized positive**
profit: negative profit never reduces the principal. Profit from unverified
manual stops (valuation-only closes without trustworthy proceeds) zeroes the
closed-profit input, and incomplete fee evidence disables the stretch entirely
(see [trade ledger: fee provenance](reference-trade-ledger.md#fee-provenance)).
Autopilot mode thresholds also scale against the **effective** limit, not the
raw principal (see [configuration](configuration.md)).

## Requirement math

A candidate order is evaluated against the buffer-adjusted effective limit:

- A **base order** reserves its full ladder: `base_order + remaining safety
  orders × base_order`.
- A **stretched safety order** consumes only the delta above its baseline
  reserve slot — the ladder slot was already reserved by the base order.
- `capital_budget_buffer_pct` accepts both UI percent (`50`) and API ratio
  (`0.5`) forms; `normalize_buffer_pct` accepts both because older API payloads
  may send the ratio while the UI labels the field as a percentage. It falls
  back to `buy_fund_buffer_pct` when the dedicated key is absent.

The frontend mirrors this math exactly in
[capitalBudgetPreview.ts](../frontend/src/helpers/capitalBudgetPreview.ts);
shared test vectors pin parity between the two implementations.

## Fail-closed reasons

| Reason | When |
| --- | --- |
| `invalid_capital_max_fund` | `capital_max_fund` missing or ≤ 0. Autopilot also refuses mode escalation in this state. |
| `capital_budget_unavailable` | Budget usage could not be loaded (e.g. unreadable balances); the buy is rejected rather than admitted blind. |
| `invalid_required_quote` | The computed requirement is ≤ 0. |
| `capital_budget_warning` | Manual ledger buy over budget: **warns but persists** — ledger-only rows are not exchange exposure. Live buys hard-fail instead. |

## Lease and reservation protocol

Live buys do not check-then-act in two steps; they acquire a lease:

```text
acquire_order_lease(order, config)   atomic check + reserve under the class lock
        |
bind_operation(operation_id)         tie the lease to the durable placement
        |                            (prevents double counting in memory + SQLite)
        |
   ... exchange submission ...
        |
release()                            idempotent; also releases on failure
```

- The lease is an async context manager; `release()` is safe to call twice.
- An indeterminate buy reservation survives the process lease (the durable
  intent keeps it counted).
- `CapitalBudgetService.reservation_guard()` serializes ledger mutations:
  "lifecycle guard, capital guard, then DB; no network I/O inside" the guard,
  and callers must not reacquire it inside. Accumulation execution, config
  changes, and sales paths all run under it.
- `reservation_snapshot()` exposes the frozen, process-local reservations for
  introspection; a `CapitalReservation` is immutable and interpreted only by
  the capital owner.

## Where the budget is enforced

| Caller | Behavior |
| --- | --- |
| `dca/order_lifecycle.py` live buys | `acquire_order_lease` before submission. |
| Manual buy (`/orders/buy/manual`) | `check_order` for the warning-only path. |
| `accumulation/execution.py`, `lifecycle.py`, `budget.py`, `portfolio.py` | `reservation_guard` + shared budget checks. |
| `analytics/performance.py` | `get_runtime_state` feeds the `capital_*` telemetry fields on the statistics WebSocket. |

## Related

- [Configuration: global capital budget](configuration.md#global-capital-budget) — keys, defaults, worked examples.
- [Autopilot Memory trust model](explanation-autopilot-memory.md) — entry sizing that feeds the budget.
- [Trade ledger reference](reference-trade-ledger.md) — the rows the budget aggregates.
- [API reference](api.md) — `capital_*` statistics fields.