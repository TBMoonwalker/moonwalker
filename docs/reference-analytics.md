# Analytics and statistics reference

Moonwalker has two performance surfaces: the **analytics overview**
(`GET /analytics/overview`), an on-demand aggregation over closed trades, and
the **live statistics** (`/statistic/*` endpoints and the profit WebSocket),
which aggregate running position state and a 60-second uPNL snapshot history.
This reference documents the analytics payload field-by-field, the statistics
endpoints, and the completeness rules that decide when a number is certified
or withheld.

For the dashboard streams inventory and log locations see
[operations](operations.md); for AI Trust calibration see
[ai-trust](ai-trust.md). Implementation:
[analytics/overview.py](../backend/service/analytics/overview.py)
and [analytics/performance.py](../backend/service/analytics/performance.py)
(the `service.analytics` package, Phase 5h).

## Analytics overview

`GET /analytics/overview?mode=dynamic_dca|unknown` (no mode = all attributed
and unattributed rows). Unsupported mode values raise a validation error.
Results are cached per `(instance, mode)` for **60 seconds**
(`ANALYTICS_CACHE_TTL_SECONDS`). A committed close, a closed-trade deletion,
or a backup/restore replacement explicitly clears the cache, so those changes
appear immediately; any other cached response can otherwise lag up to 60 s
until expiry or an explicit `get_overview.cache_clear()`. The lookback window
is **2 years** (`ANALYTICS_LOOKBACK_YEARS = 2`).

### Exclusion and attribution rules

- **Unverified manual stops are excluded** from every section: rows with
  `close_reason == "manual_stop"` whose `valuation_quantity` or `profit` is
  missing. Their count is reported as `unverified_manual_stops` (these rows
  also disable the Autopilot profit stretch and cause the statistics 409s
  below).
- **Mode scoping**: `dynamic_dca` keeps rows whose `lifecycle_mode` is
  `classic_dca` (the stable persistence value for Dynamic DCA deals);
  `unknown` keeps rows whose mode is neither `classic_dca` nor `accumulation`
  (legacy rows). Rows of either mode never mix into the other's view.
- **`unattributed_trades`** counts rows (after exclusions, before mode
  filtering) whose `lifecycle_mode` is not a supported mode — the legacy
  population that predates mode attribution.

### Payload sections

| Section | Shape | Notes |
| --- | --- | --- |
| `summary` | `total_trades`, `profit_trades`, `loss_trades`, `win_rate` (%), `total_profit`, `avg_profit`, `avg_profit_percent`, `avg_duration_formatted` (`"Xd Yh Zm"`), `total_cost` | Profits ignore `NULL` rows; `loss_trades` counts non-positive profits. |
| `heatmap_daily` | `[{timestamp, value}]` | `timestamp` is epoch **milliseconds** of the bucket start (UTC midnight); `value` is the number of trades closed in the day. |
| `heatmap_weekly` | `[{timestamp, value}]` | ISO-week buckets (`YYYY-Www`); `timestamp` is epoch ms of the ISO week's Monday. |
| `per_symbol` | `[{symbol, ...aggregates}]` | Per-symbol counts, profits, win rate, averages, sorted by symbol. |
| `duration_extremes` | `{longest: [...], shortest: [...]}` | Up to 5 trades each, longest first; each entry carries `symbol`, `duration_hours`, `duration_formatted`, `profit`, `profit_percent`, `close_date`, `deal_id`. |
| `drawdown` | `{max_drawdown, max_drawdown_percent}` | Peak-to-trough on the **cumulative closed profit** curve, trades ordered by `close_date`: `max_drawdown` is the largest `peak - cumulative` gap in quote; the percent is relative to `abs(peak)` at that point. |
| `distribution` | `{bins, median, std_dev, best, worst}` | Histogram of `profit_percent` with **breakeven-respecting bins**: breakeven gets its own reserved bin when present, and loss/profit bins split the remainder proportionally to their counts — bins never cross breakeven. `std_dev` is 0.0 for fewer than 2 samples. |
| `ai_trust` | object | AI Trust analytics payload (see [ai-trust](ai-trust.md)). |
| `unattributed_trades` | int | Count described above. |
| `unverified_manual_stops` | int | Count of excluded unverified manual stops. |

The same pure aggregation (`compute_stats_from_trades`) powers the backtest
result `stats` block and the accumulation statistics, so backtest KPIs and
live KPIs share one shape — a backtest result can be compared field-for-field
with an analytics overview.

## Live statistics endpoints

| Endpoint | Behavior |
| --- | --- |
| `WS /statistic/profit` | Profit payload fanned out every 5 s while subscribers exist. `?recovery=true` subscribes to an uncached fresh producer; recovery subscribers only receive output produced after admission, so a stale cached snapshot can never overwrite refreshed data. |
| `GET /statistic/profit/{timestamp}/{period}` | Historical profit for `daily`, `monthly`, or `yearly`. Any other period returns `{"result": ""}`. Returns **409** when unverified manual-stop profits exist: "Profit history is incomplete because a manual stop has unverified proceeds or fees." |
| `GET /statistic/profit-overall/timeline` | The 12-month profit-overall timeline. Returns **409** when unverified manual-stop valuations fall inside the horizon. |

The profit payload carries the live position aggregates plus runtime state:
Autopilot mode, Green Phase state, capital budget telemetry (`capital_*`
fields), and Autopilot Memory status fields.

### Why a history endpoint can return 409

A manual stop records a **valuation**, not realized proceeds. If such a row
lacks trustworthy valuation fields, Moonwalker cannot certify the profit
history that contains it — it withholds the number (409) instead of
interpolating. This is the same exclusion the analytics overview applies via
`unverified_manual_stops`. Resolve the underlying stop's evidence or delete
the row through the operator endpoints; do not patch the database to silence
the 409.

### Timeline caching and invalidation

The 12-month timeline is built on demand with an **adaptive grid** (15-minute
buckets for a day view, 4-hour for a week, 1-day for a month, Monday-anchored
1-week for a year) resolved by index seeks over the `UpnlHistory` snapshot
rows rather than a full resample scan. A process-wide **generation counter**
invalidates every cached timeline whenever any `Statistic` instance stores a
new snapshot (the controller graph, the DCA engine, and signal plugins each
may write the 60-second uPNL snapshot). The housekeeper's retention prune
fires the same invalidation hook so a pruned timeline is never served stale.
See [delta-loading](designs/delta-loading.md) for the design history and
benchmarks.

### Performance completeness

The statistics payload reports `performance_complete` and
`performance_scope` (`all_trades`, `dynamic_dca_only`, or `incomplete`).
Accumulation valuation merges into the live statistics only when the native
history is complete and single-quote; unverified manual stops force the
`incomplete` scope and the 409s above. Read the scope before comparing
numbers across installs.

## Related

- [API reference](api.md) — endpoint contracts and WebSocket stream table.
- [Operations: dashboard streams](operations.md) — cadence, log files, panel fields.
- [Trade ledger reference](reference-trade-ledger.md) — the closed-trade rows these aggregate.
- [Run and interpret a Dynamic DCA backtest](howto-backtest-dca.md) — backtests reuse this aggregation.