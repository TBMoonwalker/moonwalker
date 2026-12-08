# How to run and interpret a Dynamic DCA backtest

Replay a strategy against historical candles, simulate the full Dynamic DCA
lifecycle (base order → safety orders → TP/SL exits), and read the result in
the same KPI vocabulary as live analytics. The dashboard flow is at
`/backtest`; this guide covers the mechanics that change how you read results.
For accumulation backtests see the
[accumulation backtest tutorial](tutorial-accumulation-backtest.md).

## Prerequisites

- A running instance (backtests fetch history through your configured exchange
  connection; dry run uses the demo environment for orders but history fetches
  use the configured venue).
- A strategy available to backtesting — a built-in slug or a saved Strategy
  Builder version. The engine accepts `strategy_slug` for Dynamic DCA mode.
- Enough history: the engine fetches the strategy's warmup candles before your
  visible window and caps the replay at **20,000 candles** (paged at 1000 per
  request, 0.5 s between pages). Over-large ranges are rejected with
  `invalid_backtest_request`.

## Run a backtest

From the dashboard (`/backtest`): pick symbol, strategy, timeframe, and the
start/end dates, then run. From the API:

```bash
curl -s http://localhost:8130/backtest/run -H 'content-type: application/json' -d '{
  "symbol": "BTC/USDT",
  "strategy_slug": "ema20_swing",
  "timeframe": "4h",
  "start_date": "2026-01-01",
  "end_date": "2026-06-01",
  "base_order_size": 10,
  "take_profit_pct": 3,
  "max_safety_orders": 3,
  "safety_order_step_pct": 10,
  "fee": 0.001
}'
```

Defaults: `base_order_size=10`, `take_profit_pct=3`, `max_safety_orders=3`,
`safety_order_step_pct=10`, `fee=0.001`, `trade_mode="dynamic_dca"`.
`stop_loss_pct` is optional; when omitted the stop path is disabled. Dates
accept ISO strings, epoch seconds, or epoch milliseconds.

Errors: 400 `invalid_backtest_request` (bad dates, over-large range, unknown
strategy), 409 `conflict` (accumulation state conflicts), 500 `backtest_failed`
(safe envelope — check server logs).

## What the simulation actually does

Five behaviors shape every result; knowing them prevents misreading charts:

1. **Entries execute at the next candle's open.** A signal on candle N buys at
   candle N+1's open — the simulator never fills at the signal candle's own
   price.
2. **Warmup is invisible but real.** The fetch start is pulled back by the
   strategy's minimum history requirement, and stateful strategy memory is
   advanced before the visible window. Your chart starts where you asked; the
   indicators already have history.
3. **Intra-candle collisions resolve TP > SL > SafetyOrder.** If one candle
   touches both the TP high and the SL low, taking profit wins: "a spike above
   TP is a genuine exit in real markets." Safety orders are evaluated last.
4. **Two sizing paths.** With `dynamic_so_sizing_mode` from your config, the
   simulator uses either legacy factor sizing or recovery-target sizing
   (ATR-based causal spacing/sizing, optionally from a higher timeframe). The
   result's `dca_sizing_mode` and `dca_atr_timeframe` fields record which ran.
5. **A trade still open at the end is excluded from stats.** It remains on the
   chart with a still-open marker, but KPIs cover completed trades only; the
   engine logs the exclusion.

## Read the result

The response is `{trades, chart, stats}`:

- **`chart.candles`** — the visible window (not the warmup).
- **`chart.markers`** — base-order and safety-order entry markers, exits, and
  the still-open marker.
- **`chart.indicators`** — the strategy's audit indicator series.
- **`stats`** — exactly the [analytics overview](reference-analytics.md)
  shape (`summary`, heatmaps, `per_symbol`, `duration_extremes`, `drawdown`,
  `distribution`) plus replay metadata: `candles_fetched`, `candles_evaluated`,
  `warmup_candles`, `timeframe`, `symbol`, `strategy`, `trade_mode`,
  `dca_sizing_mode`, `dca_atr_timeframe`, `still_open_at_end`.

Because `stats` shares the analytics aggregation, you can compare a backtest
KPI field-for-field with a live analytics overview — same win rate, same
drawdown algorithm, same breakeven-respecting distribution bins.

## Interpretation cautions

- **Fees and slippage are simplified.** `fee` applies per execution; there is
  no slippage model in Dynamic DCA mode (accumulation mode has its own
  `slippage_bps`). Treat profits as fee-adjusted, not fill-accurate.
- **Collision priority is optimistic for TP.** Real markets may not give you
  the spike; the rule exists because tick-level TP is the common case.
- **One path, one policy.** The run uses your instance's configured sizing
  mode snapshot semantics at replay time; compare like with like when testing
  a sizing change (see [safety-order sizing](dynamic-so.md)).
- **Warmup length varies by strategy.** A longer `warmup_candles` means the
  strategy needs more history; the visible window is unaffected.

## Verification

- `candles_fetched ≥ warmup_candles + visible window candles` confirms the
  warmup was actually fetched.
- `still_open_at_end: false` means every simulated trade completed; `true`
  means the final position is charted but excluded from `stats`.
- Compare `stats.summary.total_trades` against the chart's completed trades —
  they must agree (still-open excluded).

## Troubleshooting

| Symptom | Action |
| --- | --- |
| 400 `invalid_backtest_request` on dates | Use ISO 8601, epoch seconds, or epoch milliseconds; `end_date` must be after `start_date`. |
| 400 on a wide range | The 20,000-candle cap includes warmup; narrow the window or use a larger timeframe. |
| No trades in the result | The strategy's conditions never fired in the window, or warmup consumed it; try a wider window or a more active strategy. |
| Result differs from live trading | Backtest simulates at candle granularity with the collision rule above; live reacts per tick with real order book behavior. Differences at TP boundaries are expected. |
| `backtest_failed` 500 | Check server logs; the response envelope is deliberately generic. |

See the [API reference](api.md) for the full request/response contract and
[analytics reference](reference-analytics.md) for the stats shape.