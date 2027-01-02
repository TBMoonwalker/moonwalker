# How market data flows: tickers, candles, and the watcher

Every price-driven decision in Moonwalker — DCA safety orders, TP/SL exits,
signal entries, chart rendering — is fed by one pipeline: the **watcher**
maintains per-symbol exchange websocket streams, converts ticker events into
price-change events and closed candles, and writes them into the local
`tickers` table. This explanation covers what the watcher watches, the two
stream modes, the queue topology and its backpressure decisions, closed-candle
semantics, the stream watchdog, and how the data-sync and replay-archive layers
extend the same story.

For troubleshooting missing history see
[diagnose market data](howto-diagnose-market-data.md); for the exchange fetch
layer see [exchange reference](reference-exchange.md). Implementation:
[orchestration/engine.py](../backend/service/orchestration/engine.py),
[orchestration/history_warmup.py](../backend/service/orchestration/history_warmup.py),
[orchestration/stream_health.py](../backend/service/orchestration/stream_health.py),
[orchestration/symbol_targets.py](../backend/service/orchestration/symbol_targets.py),
[orchestration/runtime.py](../backend/service/orchestration/runtime.py),
[orchestration/candles.py](../backend/service/orchestration/candles.py),
[orchestration/queue.py](../backend/service/orchestration/queue.py),
[orchestration/workers.py](../backend/service/orchestration/workers.py),
[orchestration/tasks.py](../backend/service/orchestration/tasks.py),
[marketdata/data.py](../backend/service/marketdata/data.py) (data access,
history backfill planning and chart payloads/resampling, consolidated in
Phase 6e),
[marketdata/data_timeframes.py](../backend/service/marketdata/data_timeframes.py),
[marketdata/live_candles.py](../backend/service/marketdata/live_candles.py).

## The problem

A trading bot's data layer has to survive three failure classes without
losing correctness: a websocket that dies silently (no exception, just quiet),
a candle that is still forming (writing it would corrupt indicators that assume
completed candles), and a burst of config changes that would otherwise rebuild
the exchange client repeatedly. Each is answered with a structural rule:
collective-silence watchdogs, closed-candle-only persistence with an
in-memory live candle, and coalesced reloads.

## What the watcher watches

Watch targets are composed in `orchestration/symbol_targets.py`
(Phase 6o): one internal `SymbolTargets` per `Watcher` merges the three
sources, keeping ledger order first, then sorted signal symbols, then
sorted mandatory symbols, and keeping the first occurrence of each
symbol across sources. `WatcherRuntimeState` remains the single source
of mutable target state; startup refreshes without waking the refresh
loop, incoming lists replace signal state before the ledger read, and
config-only changes recompose from the current targets without a
database read.

1. **Persisted trade symbols** — `Trades.get_symbols()` reads
   `OpenTrades` and skips rows with both a positive unsellable amount
   and an unsellable reason (Tortoise `post_save` hooks on
   `Trades`/`ClosedTrades` recompute the set on creation only, via a
   fresh reader).
2. **Signal-plugin symbols** — plugins push their candidate lists into a queue
   consumed by `watch_incoming_symbols`. Lists are flattened one level,
   strings without `/` are dropped, and duplicates keep first-seen order;
   an omitted list leaves the current signal state untouched, while an
   empty list clears it.
3. **Mandatory symbols** — `BTC/<currency>` when `btc_pulse` is enabled,
   defaulting to `USDC`, trimmed and uppercased; a blank quote or
   disabled pulse adds nothing.

A closed symbol still supplied by a signal or by the BTC pulse remains
watched. With `watcher_ohlcv` on, the merged list additionally passes
through `utils.convert_symbols(merged, timeframe)`, yielding
`[symbol, timeframe]` pairs; in trade mode targets stay plain strings.

## Two stream modes

| Mode | Stream | Trade-off |
| --- | --- | --- |
| `watcher_ohlcv=true` | `exchange.watch_ohlcv(symbol, timeframe)` | Candle-native: each event is a candle update; the forming candle is handled explicitly. |
| `watcher_ohlcv=false` | `exchange.watch_trades(symbol)` + `build_ohlcvc()` synthesis | Trade-driven: events are individual trades; OHLCV is synthesized locally. An empty trade stream is normal for quiet pairs — a per-symbol stall is not evidence of failure here. |

Price-change gating happens at `push_event`: only a price that differs from
the previous one is queued for the DCA engine.

## Queue topology and backpressure

```text
stream reads -> event_queue -> process_events (single consumer)
                                  |
                 +----------------+----------------+
                 |                                 |
          dca_queue (maxsize 1000)        ohlcv_queue (maxsize 5000)
          one pending payload             batched candle writes
          per symbol, NEWEST WINS         200 rows or 1.0 s flush
                 |                                 |
          watcher:dca_worker              watcher:ohlcv_worker
          -> Dca.process_ticker_data      -> Tickers.bulk_create
```

The decisions encoded here:

- **Newest wins per symbol for DCA.** A stale price event for a symbol already
  queued is worthless to a decision engine; coalescing keeps the queue bounded
  and the decision fresh. On overflow the *new* payload is dropped with a
  warning naming worker liveness — the engine would rather see the last known
  price than an unbounded backlog.
- **Bounded candle writes.** The OHLCV worker batches 200 rows or flushes every
  1.0 s via `run_sqlite_write_with_retry`, keeping the SQLite write path off
  the hot stream path. The 1.0 s is an idle timeout, not a wall-clock
  schedule: each queue read waits at most 1.0 s, so continuous arrivals
  below the batch size reset the wait and a partial batch flushes only
  after 1.0 s with no new item. Both workers live in
  `orchestration/workers.py` (Phase 6p): `process_dca_queue` dispatches
  the newest pending payload per symbol to the existing DCA instance
  with status and config read at use time, and `process_ohlcv_queue` /
  `flush_ohlcv_buffer` own only the per-worker batch buffer, copying
  and clearing it before each bulk write. Queue construction,
  `process_events`, worker supervision and shutdown stay in `engine.py`;
  backpressure stays in `queue.py` and task management in `tasks.py`.
- **Named, restartable workers.** Crashed workers are restarted in place;
  symbol tasks are added/removed/restarted by `sync_symbol_tasks`, and the main
  loop is the single writer of `symbol_tasks`.

## Closed candles vs the live candle

`prepare_ohlcv_write` implements the rule that keeps indicators honest: the
newest candle is kept **in memory** (`WatcherRuntimeState.candles`) and only
the *previous* candle is written to the database, and only when a newer
timestamp arrives. Same-timestamp reads merge (`merge_candle`: max high, min
low, last close, monotonic volume). The database therefore contains completed
candles only; charts get the still-forming candle from the in-memory snapshot
(`get_live_candle_snapshot`) for unbounded requests. This is why a chart can
show a candle that is not in the `tickers` table yet — it is the live candle,
not missing data.

The live-candle operations live in `orchestration/candles.py` (Phase 6q):
`prepare_ohlcv_write` and `merge_candle` operate on the
`WatcherRuntimeState.candles` mapping directly, snapshot reads return an
independent copy, and dropped symbols are evicted before their last price is
cleared, so a re-added symbol starts fresh. State allocation and the
active-runtime lookup stay in `runtime`; `Watcher.get_live_candle_snapshot`
resolves the active state on every read through that lookup.

Both live-candle readers — chart data (`marketdata/data.py`) and replay
archives (`analytics/replay.py`) — go through the market-data snapshot seam in
[marketdata/live_candles.py](../backend/service/marketdata/live_candles.py),
not through the watcher directly. The composition root (`app.py`) binds
`Watcher.get_live_candle_snapshot` when the watcher is constructed, before
watcher initialization, and unbinds it on shutdown or failed startup. Only
the callback is stored, so the watcher remains the sole owner of live
candles, every read resolves the currently active runtime state (replacing
the active state takes effect without rebinding), and each read returns an
independent copy or `None` when no reader is bound or the symbol has no live
candle. Repair-only startup, which never constructs a watcher, therefore
sees `None` rather than a previous session's candles.

## The stream watchdog

A dead ccxt-pro websocket usually does not raise; it just goes quiet. The
watchdog answers that with two thresholds:

- **Collective silence**: no stream read from *any* watched symbol for 1800 s
  (`STREAM_SILENCE_TIMEOUT_SECONDS`) means the shared websocket died. With
  `watcher_ohlcv` off, one quiet pair is normal — only collective silence is
  treated as failure.
- **Per-symbol stale budget**: `max(1800 s, timeframe seconds)` — one candle
  interval, floored at the collective timeout and capped so a hung daily or
  weekly feed cannot open a multi-day blind window.

Reclaim rebuilds the ccxt-pro client, cancels the symbol's tasks, and respawns
them — running **only in the main loop**, the single writer of `symbol_tasks`.
Per-symbol reconnects back off from 5 s, doubling to a 60 s cap. Heartbeats are
stamped on every stream read (both modes) and reconciled on task sync. The
heartbeat clocks live in `orchestration/stream_health.py` (Phase 6m): one
internal `StreamHealth` per `Watcher` owns the per-symbol and collective
stamps and returns stall evidence, while the watchdog loop and reclaim in
`engine.py` act on it.

## Config reloads and warmups

Rapid config changes are coalesced through `_drain_exchange_reloads`, so a
burst of saves produces one client rebuild. At startup two warmups run as
background tasks, awaited up to 25 s each: BTC-pulse history (skipped when
≥120 rows exist) and active-trade strategy history. Both warmups live in
`orchestration/history_warmup.py` (Phase 6n): one internal `HistoryWarmup`
per `Watcher` owns the BTC deduplication key and both tasks, driven by
`engine` in the original order. Only the strategy wait uses
`asyncio.shield`: on timeout the BTC wait cancels its task, while strategy
warmup keeps running in the background. A warmup task cancelled by a
reload does not cancel watcher startup.

## Data sync: completing the history

The `tickers` table only accumulates what the watcher sees live.
[marketdata/data.py](../backend/service/marketdata/data.py) backfills the
rest with **boundary-first** planning: only the missing leading/trailing edges
of a required window are fetched; internal gaps trigger a full-window refill.
Success can be partial when a strategy's warmup requirement is satisfied
(`success_timeframe` / `success_minimum_candles`). Stored data is never
deleted by a sync. Completed windows are coalesced through a 60-second,
source-qualified cache so concurrent waiters share one fetch — and **only
complete windows are cached**; malformed evidence is never normalized into
market data.

Retention is handled by the [marketdata/housekeeper.py](../backend/service/marketdata/housekeeper.py):
a daily loop deletes `tickers` rows older than the configured history lookback
**only for symbols without active trades**, and prunes uPNL history per
`upnl_housekeeping_interval`, firing the timeline-cache invalidation hook.

## Trade replay archives

Closed deals get their own bounded candle archive so replay charts survive the
housekeeper's pruning: from the first buy to the last sell execution, rolled
±2 days before and ±4 days after (fallback to open/close dates). Archives are
captured post-commit from the order-persistence path through a bounded repair
queue (capacity 128, one worker), repaired from exchange history when sparse,
and scored by `(is_complete, density, recency)` — an existing archive is
replaced only when the new evidence is strictly better. The frontend trusts a
replay series only above a 0.8 coverage ratio and falls back to bounded ticker
data otherwise. See
[diagnose market data](howto-diagnose-market-data.md#empty-replay-charts) for
the operator view.

## Trade-offs

- **Closed-candle-only persistence delays indicators** by one candle interval
  versus intrabar signals — the deliberate cost of reproducible decisions.
- **Newest-wins coalescing drops price events.** A decision engine sees the
  freshest price, not every tick; analytics and charts use candles, not the
  event stream.
- **The watchdog tolerates up to 30 minutes of collective silence** before
  reclaiming; per-symbol detection is bounded by the timeframe budget.
- **Boundary-first sync can leave internal gaps acceptable** when strategy
  warmup is satisfied — a partial history is a supported state, surfaced in
  logs rather than hidden.

The six market-data modules now live as one `service/marketdata/`
package (Phase 5b) behind a lazy public surface: production code outside
the package imports them as `from service.marketdata import ...`, member
modules import siblings through deep `service.marketdata.<member>` paths,
and tests use deep paths. Phase 6e consolidated the history-sync and
OHLCV helpers into `marketdata/data.py`, retaining `data_timeframes.py`
as the standard-library-only leaf so a fresh process resolving
`timeframe_to_seconds` loads no pandas, models, exchange transport or
live-candle bindings. Phase 6f consolidated CoinMarketCap rank lookup,
all-time-high caching and external-volume parsing into
`marketdata/enrichment.py`, keeping the rank singleton, ATH caches and
separate `coin_market_cap.log`/`ath.log` destinations. The watcher
modules now live as one `service/orchestration/` package (Phase 5f)
behind a lazy public surface
exposing only `Watcher`: only the composition root (`app.py`) imports
it through that surface, member modules import siblings through deep
`service.orchestration.<member>` paths, and tests use deep paths. The
orchestration keeps sole ownership of live candles. The replay archive, repair queue and indicator overlays now live in the
single `analytics/replay.py` module (Phase 5h package, Phase 6g
consolidation) behind a lazy public surface: production code imports them
as `from service.analytics import ...`, while member modules import
siblings directly and tests use deep paths.

## Implementation map

| Boundary | Main implementation |
| --- | --- |
| Streams, watchdog, reclaim | [orchestration/engine.py](../backend/service/orchestration/engine.py) |
| History warmup (BTC pulse, active-trade strategy) | [orchestration/history_warmup.py](../backend/service/orchestration/history_warmup.py) |
| Heartbeat state, stall detection | [orchestration/stream_health.py](../backend/service/orchestration/stream_health.py) |
| Watch targets (mandatory symbols, composition, refresh) | [orchestration/symbol_targets.py](../backend/service/orchestration/symbol_targets.py) |
| Runtime state, active-runtime lookup | [orchestration/runtime.py](../backend/service/orchestration/runtime.py) |
| Live-candle merging, rollover, snapshots, eviction | [orchestration/candles.py](../backend/service/orchestration/candles.py) |
| Queue helpers | [orchestration/queue.py](../backend/service/orchestration/queue.py) |
| DCA dispatch, OHLCV batch writing | [orchestration/workers.py](../backend/service/orchestration/workers.py) |
| Worker/symbol task sync | [orchestration/tasks.py](../backend/service/orchestration/tasks.py) |
| History backfill planning, chart payloads, resampling | [marketdata/data.py](../backend/service/marketdata/data.py) |
| Window math | [marketdata/data_timeframes.py](../backend/service/marketdata/data_timeframes.py) |
| Live-candle snapshot seam | [marketdata/live_candles.py](../backend/service/marketdata/live_candles.py) |
| Rank lookup, ATH, external-volume parsing | [marketdata/enrichment.py](../backend/service/marketdata/enrichment.py) |
| Retention | [marketdata/housekeeper.py](../backend/service/marketdata/housekeeper.py) |
| Replay archives | [analytics/replay.py](../backend/service/analytics/replay.py) |