# Autopilot Memory: how symbol trust is learned

Autopilot Memory turns Moonwalker's own closed-trade history into a per-symbol
**trust score**, and uses it to adapt take-profit targets and suggest entry
sizes. This explanation covers what the score measures, how it decays, the
bands the dashboard shows, and — the part operators ask about most — why every
memory failure fails **open** to baseline behavior instead of blocking trading.

For the endpoint payload see [API reference](api.md#autopilot-memory); for the
cockpit UI see the Autopilot page (`/control-center/autopilot`). Implementation:
[autopilot_memory.py](../backend/service/autopilot_memory.py), consumed by
[autopilot.py](../backend/service/autopilot.py) and
[signals/admission.py](../backend/service/signals/admission.py).

## The problem

Trades are not independent: a symbol that has repeatedly paid small profits
quickly behaves differently from one that keeps closing at losses. Adapting
TP/SL per symbol could improve outcomes — but a learning system wired into a
money path is also a new failure mode. If the learner is wrong, stale, or
crashed, what should happen? Moonwalker's answer is structural: the learner
may *nudge* trading within bounded deltas, and any doubt resolves to the
configured baseline. Memory never blocks, never reorders into unpredictability,
and never trades on thin evidence.

## What the score measures

For each symbol with closed trades, a refresh computes three weighted signals
from the symbol's closed-trade history:

```text
raw = 0.45 * weighted_profit_signal     how much, weighted by recency
    + 0.30 * win_signal                 how often it wins
    + 0.25 * speed_signal               how quickly it exits
    - stability_penalty                 penalties for recent losses
                                        and repeated slow closes
```

Each component is normalized to `[-1, 1]` (profit percent is clamped at ±2%
per trade before weighting), combined, then scaled by a **confidence
progress** factor derived from sample size and anchored at a trust score of
**50** (neutral):

```text
trust_score = clamp(50 + raw * 30 * confidence_progress, 0, 100)
```

### Decay

Old evidence fades: each trade's weight is `exp(-age_days / 21)` — a
**21-day exponential decay**. A symbol's recent behavior dominates; a good
month from six months ago contributes little. This is why the cockpit shows
"cooling" for symbols that were once favored.

### Bands and application gates

| Band | Condition | Effect |
| --- | --- | --- |
| **Favored** | trust ≥ 55 | TP adapted upward within bounds; ranked first at admission. |
| **Neutral** | 45 < trust < 55 | Never applied; baseline TP. |
| **Cooling** | trust ≤ 45 | TP adapted downward within bounds; ranked last at admission. |

A symbol also needs **at least 3 closed trades** (`MIN_SYMBOL_CLOSES`) before
any direction is applied, and the whole memory must have seen **20 closed
trades** (`REQUIRED_CLOSES`) before its status leaves `warming_up`. Until
then the cockpit shows warm-up progress and baseline behavior is active.

### Adaptive TP delta

When applied, the TP delta is bounded two ways:

```text
delta_ratio      = clamp((trust_score - 50) / 20, -1, +1)
max_tp_delta_pct = clamp(|baseline_tp| * 0.15, 0.15, 0.5)
```

So a favored symbol's TP moves toward its ceiling by at most a quarter of the
baseline TP (between 0.15 and 0.5 percentage points depending on the baseline),
and a cooling symbol's TP shrinks within the same band. Memory nudges; it does
not rewrite the strategy.

### Entry sizing is advisory unless enabled

Memory can also suggest a base-order size:
`max(base_order_amount * 0.15, 5) * stretch_multiplier` (the multiplier applies
only when the profit stretch is enabled). This suggestion is **recorded but
not applied** unless `autopilot_symbol_entry_sizing_enabled` is on; otherwise
the cockpit shows `entry_sizing_disabled` and entry uses baseline sizing.

## Status, staleness, and fail-open

The service refreshes every **60 s** while enabled (15 s when idle) and
persists atomically: one state row, a full symbol-memory rebuild, and a bounded
event log (40 rows) inside a single retrying SQLite write. Three statuses:

| Status | When | Trading effect |
| --- | --- | --- |
| `warming_up` | Fewer than 20 total closed trades | Baseline active. |
| `fresh` | Refresh within the last 180 s | Adaptive TP/sizing may apply. |
| `stale` | Refresh older than 3× the interval, or a refresh failed | **Baseline fallback**; the last good snapshot is kept for inspection, never deleted. |

Every consumption point fails open:

- **Policy resolution** — any exception from the memory summary resolves to
  baseline values with reason `memory_unavailable` (logged with stack trace).
- **Signal admission** — an unavailable summary falls back to a neutral
  profile; candidates keep submission order (`admitted_fallback_order`).
- **Staleness** — a stale snapshot never applies adaptive TP, even for a
  favored symbol; a refresh failure marks the state stale without destroying
  the last good snapshot.

The reason codes the API exposes (`memory_warming_up`, `memory_empty`,
`memory_unavailable`, `snapshot_expired`, `snapshot_missing`,
`autopilot_disabled`, `neutral_trust`, `entry_sizing_disabled`,
`invalid_suggested_base_order`, plus trust reasons like `quick_profitable_closes`,
`strong_profit_quality`, `slow_exits`, `recent_losses`, `thin_history`) exist
so every "why is it on baseline?" question has one answerable code.

## Relationship to the rest of Autopilot

Autopilot Memory is one input to the wider Autopilot stack
([configuration](configuration.md) documents the mode thresholds and Green
Phase):

- **Mode engine** (`autopilot.py`) adjusts max bots / TP / SL by locked-funds
  thresholds against the *effective* capital limit.
- **Green Phase** temporarily raises max deals on a verified profitable burst,
  guarded by capital headroom.
- **Memory** adapts per-symbol TP and suggests entry sizing — the only layer
  that learns from individual symbols.

All three fail toward configured baselines; none can escalate capital exposure
beyond what the capital budget admits
([capital budget reference](reference-capital-budget.md)).

## Trade-offs

- **Bounded deltas mean slow adaptation.** A symbol that turns bad cools only
  as far as the clamp allows; memory cannot fully disable a TP.
- **21-day decay forgets regime changes.** A symbol that was excellent last
  quarter and terrible this week scores on the recent week — that is the
  intent, but it makes memory a short-term signal, not a reputation.
- **Fail-open means memory bugs are invisible to trading.** The cost of a
  memory failure is baseline behavior, not a stopped bot — but diagnosing "why
  didn't the favored TP apply?" requires reading the reason codes.

## Implementation map

| Boundary | Main implementation |
| --- | --- |
| Scoring, decay, bands | [autopilot_memory.py](../backend/service/autopilot_memory.py) |
| Persistence (state/symbols/events) | [model/autopilotmemorystate.py](../backend/model/autopilotmemorystate.py), [model/autopilotsymbolmemory.py](../backend/model/autopilotsymbolmemory.py), [model/autopilotmemoryevent.py](../backend/model/autopilotmemoryevent.py) |
| Policy consumption | [autopilot.py](../backend/service/autopilot.py) |
| Admission profiles | [signals/admission.py](../backend/service/signals/admission.py) |
| Read model endpoint | [controller/autopilot_memory.py](../backend/controller/autopilot_memory.py) |
| Cockpit UI | [AutopilotMemoryView.vue](../frontend/src/views/AutopilotMemoryView.vue) |