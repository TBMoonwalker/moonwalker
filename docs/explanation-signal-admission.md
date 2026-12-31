# Signal admission and entry sizing

A signal plugin answers "what might be worth buying." It does not decide
whether Moonwalker buys. Between a candidate symbol and a submitted buy order
runs one shared pipeline — **admission, history preparation, sizing, and
submission** — that every plugin (ASAP, SymSignals, WebSocket Signal, CSV
import) passes through identically. This explanation covers that pipeline, the
reason codes that appear in `signal.log`, and why memory failures fail open.

For plugin setup see [signal plugins](signals.md); for the sizing inputs see
[Autopilot Memory trust model](explanation-autopilot-memory.md) and
[capital budget](reference-capital-budget.md). Implementation:
[signals/admission.py](../backend/service/signals/admission.py),
[signals/runner.py](../backend/service/signals/runner.py),
[signals/settings.py](../backend/service/signals/settings.py).
Production code reaches these through the lazy `service.signals`
public surface.

## The problem

Four plugins with different transports (HTTP polling, socket.io, websockets,
CSV file) all feed the same trading engine. If each plugin implemented its own
capacity checks, pause handling, and sizing, the behavior would diverge per
transport and every debugging question ("why didn't it trade?") would have a
different answer per plugin. The pipeline exists so that admission semantics
are one implementation, and plugins differ only in how they produce candidates.

## The pipeline

```text
plugin candidates
        |
admission resolver            capacity, pause, denylist, trust ranking
        |                     (SignalAdmissionLease reserves the slot)
per-symbol prepare            history warmup + resampled-candle sufficiency
        |                     prepared symbols pushed to the watcher queue
entry-order resolver          Autopilot policy: TP/SL overrides, entry size
        |
build_signal_buy_intent       the one canonical BuyIntent:
        |                     market buy, baseorder=True, strategy identity,
        |                     metadata_json
orders.receive_buy_order      capital lease + durable placement journal
        |
lease released in finally     "without leaking slots"
```

### Admission

Capacity is computed as the **effective max bots** (Autopilot-adjusted, not
the raw `max_bots` key) minus the symbols with active open trades — unsellable
remnants are excluded because they are not live exposure — minus process-local
reserved symbols. Reservations are real: `SignalAdmissionLease` adds the symbol
to `_PENDING_ADMISSION_SYMBOLS` so a second batch cannot admit the same symbol
while the first is still submitting, and the lease is released in a `finally`
block even when submission fails.

Ranking prefers **favored** symbols (Autopilot Memory trust ≥ favored band,
ordered by trust score descending), then neutral, then **cooling**. A global
pause (`trading_paused`) skips everything before any of this runs. The
mission-level pause and the denylist are applied by the order path and the
admission filter respectively — a denied symbol's existing deal runs to its
natural end; only future entries are gated
([denylist design](designs/denylist-symbol-from-open-trade.md)).

**Fail open on memory.** When the Autopilot Memory summary cannot be resolved
(stale snapshot, refresh failure, any exception), admission falls back to a
neutral profile and candidates keep their submission order. Memory adapts
sizing; it never blocks or reorders trading into an unpredictable state. The
fallback is logged with stack trace and recorded as
`admitted_fallback_order`.

### History preparation

Before a symbol can be admitted for entry, its candle history is prepared:
`Data.add_history_data_for_symbol` backfills missing history and the
resampled-candle count is checked against the strategy's minimum. Symbols with
insufficient history are skipped (ASAP logs a pointer to `data.log`); no
historical signals are backfilled as buys. Prepared symbols are pushed to the
watcher queue so the DCA engine starts seeing them immediately.

### Sizing and the canonical intent

The entry-order resolver applies the per-symbol `ResolvedTradingPolicy`:
baseline TP/SL (possibly memory-adaptive), and the entry order size (possibly
Autopilot entry-sizing, only when `autopilot_symbol_entry_sizing_enabled` —
otherwise the suggestion is advisory). Sizing failure retried at baseline size
is a supported path, not an error.

Everything then collapses into **one canonical `BuyIntent`** — a market buy,
`baseorder=True`, carrying the strategy identity and metadata — submitted
through `orders.receive_buy_order`. There is no plugin-specific order shape:
the capital lease, durable placement journal, and ownership guards downstream
see the same contract regardless of transport.

## Reason codes

The admission batch logs a deterministic reason per candidate
(`signal.log`):

| Code | Meaning |
| --- | --- |
| `admitted_trust_priority` | Admitted under trust ranking (favored band). |
| `admitted_cooling_capacity` | Admitted into remaining capacity despite a cooling band. |
| `admitted_capacity_available` | Admitted with plain capacity available (neutral). |
| `admitted_fallback_order` | Admitted via the neutral fallback because memory was unavailable. |
| `skipped_capacity_full` | No free slot under the effective max bots. |
| `skipped_slot_reserved` | Another in-flight batch already reserved the symbol. |
| `skipped_already_active` | The symbol already has an active open trade. |
| `skipped_global_pause` | `trading_paused` is set; nothing is admitted. |
| `skipped_ranked_out` | Capacity ran out before this candidate's rank turn. |

## Plugin supervision

`Signal` supervises exactly one configured plugin at a time: load failures
raise `SignalPluginLoadError`; an unexpected task exit is logged and restarted
after a fixed delay; config reloads are coalesced under a lock, and an
identical config does not cancel the active plugin. Trade-mode gating is
strict: accumulation mode requires an ASAP or CSV plugin **and** an enabled
accumulation entry service; unknown modes block signal entry entirely.

`signal_settings` is validated against a fixed known-field contract
(schema version 1): unknown fields are rejected, retired `feedback_*` keys are
dropped silently, and Python-literal fallbacks are no longer accepted.

## Trade-offs

- **One pipeline means one set of failure modes.** A capacity bug affects all
  plugins equally — but so does every fix, and logs are uniform.
- **Trust ranking is advisory ordering, not filtering.** Cooling symbols can
  still be admitted into spare capacity; favored status never guarantees a
  slot.
- **Reservations are process-local.** Within one instance they prevent double
  admission; they say nothing across restarts (the durable journal covers the
  exchange side instead).

## Implementation map

| Boundary | Main implementation |
| --- | --- |
| Pipeline orchestration | [signals/admission.py](../backend/service/signals/admission.py) |
| Plugin loading/supervision | [signals/runner.py](../backend/service/signals/runner.py) |
| Settings contract | [signals/settings.py](../backend/service/signals/settings.py) |
| CSV import | [signals/csv_import.py](../backend/service/signals/csv_import.py) |
| Market filters | [signals/filter.py](../backend/service/signals/filter.py) |
| Plugin-file discovery | [signals/discovery.py](../backend/service/signals/discovery.py) |
| Trust profiles | [memory.py](../backend/service/autopilot/memory.py) |
| Entry policy | [mode.py](../backend/service/autopilot/mode.py) |
| Order submission | [dca/order_lifecycle.py](../backend/service/dca/order_lifecycle.py) |