# How a ticker becomes a DCA order

Dynamic DCA is Moonwalker's primary trading mode: a signal opens a base order,
declining prices add safety orders that lower the average entry, and a stack of
exit rules decides when the deal closes. This explanation follows one ticker
event from the watcher to a committed order, then explains how the exit rules
compose — including the two behaviors most often misunderstood: why the
stop-loss waits for safety orders, and why a triggered exit can still be
cancelled by the exit price guard.

For the operator actions that write to deals see
[operating a Dynamic DCA trade](howto-operate-dca.md); for the safety-order
sizing policies see [safety-order sizing](dynamic-so.md); for the journal that
makes submissions crash-safe see [placement recovery](reference-placement-recovery.md).

## The problem

A trading engine that reacts to every tick in real time faces three hazards at
once: acting on stale state (a decision made against data that changed while
the order was being placed), acting twice (a retry after a lost response
duplicating a position), and acting on an unexecutable price (a trigger that
fired on a quote the market has since moved past). Moonwalker answers each
hazard with a structural rule rather than a tuning parameter: decisions are
pure, execution is locked and journaled, and every market sell re-verifies the
live price before submission.

## The approach

```text
watcher ticker event
        |
lifecycle route guard            classic DCA only; accumulation owned elsewhere
        |
maintenance barrier              no new mutations during backup restore
        |
pause gates                      global trading_paused, per-mission automation_paused
        |
+-------+----------------+------------------+
|                             |              |
SO evaluation              TP evaluation     TP-limit pre-arm / reconcile
(sizing policies)          (exit rule stack)
|                             |              |
+-------------+---------------+--------------+
              |
     exit price guard         fresh executable bid, per-reason bounds, fail closed
              |
     locked execution         lifecycle mutation lock + snapshot revalidation
              |
     durable placement intent journal -> exchange -> fill evidence -> ledger
```

### Ticker intake

`Dca.process_ticker_data(ticker, config)` is the only runtime entry point; the
watcher feeds it from its DCA queue (one pending payload per symbol, newest
wins). Each call sets a per-task config snapshot via a `ContextVar` so
concurrent tickers never share a mutating config view. The call then enters the
`trading_maintenance_barrier` — destructive operations like backup restore drain
in-flight evaluations before taking the barrier — and resolves the deal's
lifecycle route. Only `LifecycleRoute.CLASSIC_DCA` proceeds; accumulation
symbols are owned by the accumulation runtime, and the engine "never runs DCA
history aggregation, sizing, Autopilot or exit rules here."

### The deal lifecycle

A deal opens with a base order (from a signal admission or a manual buy) and
progresses through three phases:

1. **Base order** — the initial purchase. Its fill anchors the deal's average
   entry and (for recovery policies) the first ATR reference.
2. **Safety-order ladder** — while the position is underwater, the engine
   evaluates safety orders (SOs) on each qualifying drop. Three sizing policies
   exist, snapshotted per deal at open (`dca_sizing_mode`): `legacy_factors`
   (factor multipliers), `recovery_shadow` (diagnostic comparison only), and
   `recovery_target` (ATR spacing plus an algebraic solve for a target TP
   rebound, bounded by the deal budget). [Safety-order sizing](dynamic-so.md)
   documents the formulas; here it matters only that the count is persisted
   (`safetyorders_count`) because the stop-loss reads it.
3. **Exit** — TP, trailing TP, stop-loss, or autopilot timeout closes the deal
   through the rules below.

Dynamic DCA safety orders must progress **deeper** than the most recently
persisted SO percentage "to avoid rebound buys": a price recovery that has not
broken below the last SO threshold does not trigger another buy, even if the
strategy signal repeats.

### The exit rule stack

Exit evaluation runs per ticker in a fixed order (backend/service/dca/engine.py):

1. **Take profit.** TP price is derived from the current average entry and the
   resolved TP percentage. When price reaches TP:
   - With **TP spike confirmation** enabled (and trailing TP off), a single
     touch does not sell: the trigger must persist for the configured seconds
     and tick count. A single-tick wick is skipped; confirmation restarts after
     the price fades below TP. Spike confirmation never delays a stop-loss.
   - Otherwise the deal sells with reason `take_profit`.
2. **Stop-loss — only after every safety order is placed.** The SL block fires
   when price is at or below the SL price **and**
   `max_safety_orders == safetyorders_count`. The pure check in
   [math.py](../backend/service/dca/math.py) states the rationale: *"Stop loss
   only triggers after all safety orders are placed to give the position a
   chance to recover."* Until the ladder is complete, an underwater position
   keeps receiving SOs instead of being closed at the worst price. This is why
   an operator reading `sl` must also read `sos`: with `sos=3`, the stop-loss
   is inert until three safety orders have filled.
3. **TP strategy veto.** When a TP strategy is configured, a pending sell is
   re-evaluated against the strategy graph; the strategy can hold the sell.
4. **Trailing TP.** With trailing enabled, the engine tracks an in-memory PnL
   peak per symbol and sells when the position gives back the configured
   distance from its peak (`trailing_take_profit`). Peaks are instance-local
   and survive a guard abort — if a triggered exit cannot reach submission, the
   prior peak is retained rather than reset. Trailing TP is mutually exclusive
   with spike confirmation and with proactive TP-limit pre-arm.
5. **Autopilot timeout.** When the resolved policy carries a
   `stop_loss_timeout` (days) and the deal is older than that window while
   still within `-|sl|` P&L, the deal sells with reason `autopilot_timeout`.
   It exits small losses that refuse to resolve, not deep ones (those belong
   to the stop-loss path).

### Proactive TP-limit pre-arm

For static TP exits only (no trailing, no TP strategy, no spike confirmation),
the engine can arm a standing limit sell at the exact TP price when price comes
within `tp_limit_prearm_margin_percent` of TP. Arming is snapshot-validated and
mutually exclusive with a market sell already in flight: if a market sell
triggers while a limit is armed, the limit is cancelled first (a failed cancel
blocks the sell). A stale or outdated limit is reconciled or cancelled on the
next tick. [Configuration](configuration.md) documents the arming rules; the
placement journal covers the cancel child identity.

### The exit price guard

Whatever triggers a sell, before submission the engine fetches the live price
**once** and verifies it against per-reason bounds
(`evaluate_exit_price_guard` in [decision.py](../backend/service/dca/decision.py)):

- `take_profit` / `trailing_take_profit` / `autopilot_timeout` need a fresh bid
  at or above a derived bound; `stop_loss` needs a fresh bid at or below its
  bound.
- Fetch failures, empty/unusable/non-finite prices, and out-of-bounds prices
  **fail closed**: the position stays open for the next event. *"A stale trigger
  price cannot execute a sell into a moved market."*

The guard exists because tickers are snapshots: a trigger computed on a tick
seconds old can be unexecutable by submission time. An unknown reason, missing
bounds, or a missing fresh price are reported as unavailable so callers fail
closed instead of selling on stale data.

### Locked execution

A triggered exit does not submit directly. The lifecycle captures a
`LifecycleSnapshotIdentity` (symbol, deal id, execution count, config revision
hash, pause flag, TP order id, policy revision hash) at decision time, then
submits under the per-symbol mutation lock, revalidating the snapshot against
authoritative state. Drift is rejected as `stale_snapshot` rather than acting
on old data. The submission itself goes through the durable placement journal:
unknown acceptance is resolved by lookup, never by resubmission
([placement recovery reference](reference-placement-recovery.md)).

## Trade-offs

- **Stop-loss gating means deeper drawdowns before an exit.** The SL is inert
  until the ladder completes; a one-way decline can carry the position past
  the SL price while SOs are still pending. That is the deliberate cost of
  giving the ladder room to work.
- **Spike confirmation trades speed for false-positive immunity.** A genuine
  TP spike that lasts less than the confirmation window is missed by design.
- **The exit price guard can hold a valid exit.** A fail-closed guard keeps a
  position open when the market moved; the next tick re-evaluates. This delays
  exits in fast markets but never sells into a moved market.
- **Trailing peaks are in-memory.** A restart forgets peaks; a deal that peaked
  pre-restart re-trails from the next observed P&L.
- **Per-symbol locking serializes mutations.** Concurrent orders for the same
  symbol queue behind the lock; different symbols are unaffected.

## Implementation map

| Boundary | Main implementation |
| --- | --- |
| Ticker intake and exit stack | [dca/engine.py](../backend/service/dca/engine.py) |
| Pure exit/SO calculations | [dca/decision.py](../backend/service/dca/decision.py), [dca/math.py](../backend/service/dca/math.py) |
| Recovery sizing | [trading/recovery_sizing.py](../backend/service/trading/recovery_sizing.py) (shared policy definitions and ATR-interval resolution), [dca/recovery_sizing.py](../backend/service/dca/recovery_sizing.py) (config-to-policy building and sizing calculations) |
| Trailing TP state | [dca/tp_state.py](../backend/service/dca/tp_state.py) |
| Locked execution and TP limits | [dca/order_lifecycle.py](../backend/service/dca/order_lifecycle.py) |
| Snapshot identity, mutation lock and ownership routing | [orders/contracts/lifecycle.py](../backend/service/orders/contracts/lifecycle.py) |
| Durable journal | [workflow.py](../backend/service/orders/placement/workflow.py), [intents.py](../backend/service/orders/placement/intents.py) |

Signal admission (how a symbol becomes a base order in the first place) is
covered in [signal admission and entry sizing](explanation-signal-admission.md);
market data delivery is covered in [market data flow](explanation-market-data.md).