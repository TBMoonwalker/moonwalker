# How to diagnose missing or incomplete candle history

Your charts show gaps, a strategy skips a symbol for "insufficient history", or
`data.log` complains that history "remains incomplete". This guide explains
what Moonwalker's history model actually guarantees, how to read the sync log
messages, and when a partial history is a supported state rather than a bug.

For the architecture behind this see
[market data flow](explanation-market-data.md); for retention settings see
[configuration](configuration.md).

## Prerequisites

- Access to the instance's `logs/` directory (`data.log`, `watcher.log`).
- The symbol's configured `timeframe` and `history_lookback_time` values
  (Control Center → Configuration).

## Understand what "history" means here

Three different stores answer three different questions:

| Store | Contains | Question it answers |
| --- | --- | --- |
| `tickers` table | Closed candles seen live + backfilled, pruned by retention | "What does the engine and resampled chart see?" |
| In-memory watcher snapshot | The still-forming candle | "What does the live chart candle show?" |
| Replay archives (`tradereplaycandles`) | Bounded per-deal windows around closed trades | "Does this closed deal's chart survive retention pruning?" |

A candle missing from the `tickers` table is **not** necessarily missing data:
the newest candle lives in memory until it closes, and the housekeeper deletes
old rows **only for symbols without active trades** (daily cycle; retention age
= `history_lookback_time`).

## Read the sync log messages

When a symbol needs history (signal warmup, watcher warmup), the sync logs a
sequence you can interpret literally:

1. `History for <symbol> is still incomplete after boundary sync. Retrying
   full-window refill without deleting local candles.`
   — The boundary-first pass (fetching only the missing leading/trailing edges)
   could not complete the window. A full-window refill starts; existing rows
   are never deleted.
2. Either:
   - `Added history for <symbol>` — the window completed.
   - `Added history for <symbol> from first available exchange candle at <ts>`
     — the exchange itself has no older candles; the window is complete
     *from the first available candle*. This is a success, not a gap.
   - `History for <symbol> remains incomplete for the requested window, but
     strategy warmup is satisfied with <n>/<m> <timeframe> candle(s) after
     boundary sync.` (or `after refill.`) — **partial success**: the full
     window is short, but the strategy's minimum warmup is met, so entry
     evaluation may proceed. This is a supported state.
   - `History for <symbol> remains incomplete after refill attempt.
     missing_candles=<n>` — genuine failure: the window is short by `<n>`
     candles even for warmup. See below.

## When history stays incomplete

Work through these causes in order:

1. **The exchange genuinely has less history.** Compare `missing_candles`
   against the symbol's listing age. A window that requires more candles than
   the symbol has existed can never complete; the warmup-satisfied message is
   the expected terminal state.
2. **History fetch pacing or errors.** Batched history fetches page at 1000
   candles with a 0.5 s delay and stop after 5 *consecutive* errors
   ([exchange reference](reference-exchange.md#history-fetches-and-retry-budgets)).
   Sustained exchange errors produce repeated incomplete messages; check
   exchange connectivity and API health first.
3. **Timeframe mismatch.** Required-window math aligns to the configured
   `timeframe` and `history_lookback_time` (units `d/w/m/y`). A timeframe
   change rebuilds the required window; the old data is kept, and the new
   window syncs on the next evaluation.
4. **The completed-window cache makes retries look redundant.** Completed
   windows are cached for 60 s per source+symbol+timeframe+window, so
   concurrent waiters share one fetch. A retry inside that window may be
   served from cache; only *complete* windows are cached, so an incomplete
   window is always retried.
5. **Retention pruned an inactive symbol.** If the symbol has no active
   trades, the housekeeper may have deleted old rows after the lookback age.
   Backfill restores what the exchange still serves; the "first available
   candle" message is the expected outcome for old deletions.

## Empty replay charts

A closed trade's chart prefers its replay archive and falls back to bounded
ticker data. An empty or fallback chart usually means one of:

1. **No archive was captured.** Archives are written post-commit from the
   close path through a bounded repair queue (capacity 128, one worker). A
   close that predates the archive feature, or a deal whose window could not
   be resolved, has none; the frontend then uses bounded `/data/ohlcv/...`.
2. **Sparse archive with failed repair.** If the archive or its candidates look
   sparse, the system attempts an exchange-history repair; if the exchange
   cannot supply better evidence, the sparse archive is **kept** (it scores by
   completeness, density, recency, and is only replaced when strictly better).
3. **Coverage trust rule.** The frontend trusts a replay series only above a
   **0.8 coverage ratio** of the expected window; below that it falls back to
   ticker data. A chart showing fallback data is the rule working, not a
   rendering bug.
4. **Indicator overlay is empty by design.** Legacy deals without strategy
   metadata in their execution ledger get no indicator overlays; closed-deal
   charts never borrow the *current* `dca_strategy` (that fallback is
   open-deal only).

Verify with `GET /data/ohlcv/replay/{deal_id}/{timerange}/{offset}` — an empty
response confirms no archive; a populated one that the UI ignores points at the
coverage rule.

## Verification

- A resampled chart with continuous candles and no "Updating status" stalls
  means the engine's data path is healthy.
- `GET /data/ohlcv/{symbol}/{timerange}/{start}/{offset}` returns the stored +
  live-candle payload the charts consume; compare its span against
  `history_lookback_time`.
- After fixing a connectivity issue, the next signal admission or watcher
  warmup re-runs the sync; watch for `Added history for <symbol>`.

## Troubleshooting

| Symptom | Likely cause | Action |
| --- | --- | --- |
| `remains incomplete after refill attempt` for a young symbol | Exchange history shorter than the window | Accept the warmup-satisfied state or lower `history_lookback_time` if your strategies allow. |
| Charts gap only for old, inactive symbols | Housekeeper retention | Expected; backfill restores exchange-available rows. |
| Replay chart empty on an old closed deal | No archive captured | Fallback ticker data is the supported path; no action needed. |
| Replay chart shows fallback despite archive | Coverage below 0.8 | Inspect the archive window via the replay endpoint; repair re-runs from the bounded queue. |
| Strategy skips symbol: "check data.log" | Insufficient resampled candles | Follow the sync-message guide above. |

See [operations](operations.md) for log locations and the startup recovery
workflow, and [market data flow](explanation-market-data.md) for the full
pipeline.