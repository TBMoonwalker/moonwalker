# Trade ledger data model

Moonwalker records every deal across five SQLite tables plus the placement
journal. This reference documents the tables, the `deal_id` lifecycle, the
execution roles, close reasons, partial-sell bookkeeping, manual-stop
valuation, and fee provenance — the vocabulary you need to interpret P&L,
recoveries, the executions endpoint, and replay charts.

For the submission journal that protects these rows see the
[placement recovery reference](reference-placement-recovery.md). For endpoint
contracts see the [API reference](api.md). For why stop-loss waits for safety
orders and how exits are decided, see
[how a ticker becomes a DCA order](explanation-dca-trading.md).

## The five tables

| Table | Model | Grain | Role |
| --- | --- | --- | --- |
| `trades` | [Trades](../backend/model/trades.py) | One row per execution event | Raw execution rows: timestamp, ordersize, fee, amount, price, order id, `deal_id`, `baseorder`/`safetyorder` flags, `so_percentage`. |
| `tradeexecutions` | [TradeExecutions](../backend/model/tradeexecutions.py) | One append-only row per execution, role-tagged | The durable execution ledger that feeds replay markers and analytics. |
| `opentrades` | [OpenTrades](../backend/model/opentrades.py) | One row per symbol/deal | Live position state: cost, average price, TP price, sold totals, unsellable remnants, TP-limit metadata, manual-limit single slot, DCA policy snapshot, diagnostics. |
| `closedtrades` | [ClosedTrades](../backend/model/closedtrades.py) | One terminal summary row per closed deal | Final P&L summary with `close_reason`, duration, and valuation fields. |
| `unsellabletrades` | [UnsellableTrades](../backend/model/unsellabletrades.py) | One archive row per dust remainder | Verified-unsellable remnants removed from managed exposure. |

A deal closes by **deleting** its `trades` and `opentrades` rows in the same
transaction that writes its `closedtrades` summary. The execution ledger
(`tradeexecutions`) and any replay archive survive the close; the summary rows
are the audit trail.

### deal_id lifecycle

`deal_id` is a UUID that ties every row of one deal together:

1. The base-order fill creates the deal: a `trades` row and an `opentrades`
   row carry the new `deal_id`.
2. Safety orders, manual buys, and partial sells append `trades` rows and
   `tradeexecutions` rows with the same `deal_id`, updating the `opentrades`
   aggregates.
3. At close, a `final_sell` execution row is appended, `closedtrades` is
   written, and the `trades`/`opentrades` rows are deleted.

`OpenTrades.symbol` is unique: one live deal per symbol at a time.

## Execution roles

`TradeExecutions.role` tags every ledger row:

| Role | Meaning |
| --- | --- |
| `base_order` | The deal's initial purchase. |
| `safety_order` | A dynamic-DCA safety order (SO). Strategy-driven buys only: real manual market/limit buys carry the `manual_order_type` marking and resolve to `manual_order` instead. |
| `manual_order` | A real operator manual buy. The execution history renders it as **Manual buy (market)** or **Manual buy (limit)** from the row's order type — the "Manual buy (market/limit)" suffix notation that distinguishes it from the ledger record and from strategy safety orders. |
| `manual_buy` | An operator's ledger-only Record buy add (the "Record buy" action); rendered **Recorded buy**. |
| `partial_sell` | A partial sell that leaves inventory open. |
| `final_sell` | The terminal sell leg that closes the deal. |

Each role-tagged row also carries the strategy identity captured at execution
time (`signal_name`, `strategy_name`, `strategy_slug`, `strategy_version`,
`timeframe`, `metadata_json`). Replay charts source their indicator overlays
from these rows — see [trade replay](#trade-replay-and-indicator-source).
Declared CSV purchases appear in the executions history as CSV entries
(`GET /trades/executions/{deal_id}`).

## Close reasons

`ClosedTrades.close_reason` uses the stable values of
[TradeCloseReason](../backend/service/trading/lifecycle_types.py):

| Value | Meaning |
| --- | --- |
| `take_profit` | TP exit (the terminal default; unrecognized values normalize to it). |
| `trailing_take_profit` | Trailing TP exit after a recorded P&L peak. |
| `stop_loss` | Stop-loss exit — only possible after all safety orders are placed. |
| `autopilot_timeout` | Age-based exit within the Autopilot timeout window. |
| `manual_sell` | Operator sold the inventory. |
| `manual_stop` | Operator stopped the deal **without selling** (valuation-only close). |

`lifecycle_mode` distinguishes `classic_dca` from `accumulation` rows;
unknown explicit modes are rejected on read.

## Partial-sell bookkeeping

Partial sells accumulate on the open trade rather than closing it:

- `OpenTrades.sold_amount` / `sold_proceeds` accumulate across partial sells.
- Sellable inventory is `amount - sold_amount`; the remaining coins carry the
  updated average.
- When the remainder falls below the exchange minimum, the open trade switches
  to an authoritative remaining amount/cost and the remainder is archived in
  `unsellabletrades` with `unsellable_reason`, `unsellable_min_notional`, and
  `unsellable_estimated_notional`.

Read paths that must trust these totals can fail closed:
`get_partial_sell_execution(fail_on_error=True)` raises
`TradeStateUnavailableError` instead of returning zeros, so a transient read
error aborts a stop instead of committing wrong P&L on silently swallowed
zero totals.

## Manual-stop valuation-only accounting

A manual stop closes the ledger at the tracked market mark **without selling
the coins**. Because the proceeds are a valuation, not a realized sale:

- `profit` / `profit_percent` are withheld (`NULL`).
- `valuation_quantity` / `valuation_price` record the mark instead.
- [`ledger/realized.py`](../backend/service/ledger/realized.py) excludes such
  rows from realized profit and from Autopilot Memory outcome learning.
- Legacy stops without valuation fields mark profit snapshots unverified;
  dependent endpoints return HTTP 409 rather than certify the history (see
  [the analytics reference](reference-analytics.md)).

## Fee provenance

`Trades.cost_includes_fees` decides how a row's cost is interpreted:

- `true` — the recorded cost already includes fees (e.g. CSV-imported costs
  with declared fees, exchange reports with fee-inclusive cost).
- `false` — cost excludes fees; the legacy fee estimate applies.
- `NULL` — rows predating the column; they retain the legacy fee estimation.
  The order-id inference fallback was removed in MSV 6.3.0.0.

`entry_cost` combines both forms when aggregating a deal's total cost.
[feedback_accounting.py](../backend/service/orders/exchange/feedback_accounting.py) normalizes
CCXT execution fees into order metadata at execution time; incomplete fee
evidence (`complete=False`) is what disables the Autopilot profit stretch.

## Open-trade DCA policy snapshot

`OpenTrades` also carries the deal's frozen safety-order policy
(`dca_sizing_mode`, `dca_policy_json`, `dca_reference_price`,
`dca_reference_atr_percent`, `dca_next_trigger_price`) captured when the deal
opens. Configuration changes affect new deals only — existing deals keep their
snapshot. `dca_last_decision_json` is a bounded diagnostics heartbeat
(rewritten at most every 30 seconds unless a stable key changed) that lets the
dashboard distinguish waiting from stale. See
[safety-order sizing](dynamic-so.md) for the policy semantics.

## Trade replay and indicator source

Closed-deal charts prefer the archived candle window
(`GET /data/ohlcv/replay/{deal_id}/...`); indicator overlays come from
`GET /trades/replay/indicators/{deal_id}/...`, which sources strategies from
the deal's execution ledger rows. A legacy deal without strategy metadata
receives an empty overlay payload rather than a guess. The archive lifecycle
(post-commit capture, bounded repair queue, coverage scoring) is documented in
[market data flow](explanation-market-data.md#trade-replay-archives).

## Unsellable trades

`unsellabletrades` archives dust that exchange minimums make untradeable. The
archive transfers the exact remainder out of managed exposure at its basis
without inventing a sale or a realized loss. Rows carry
`execution_history_complete` so consumers can tell a complete archive from a
partial one. Deletion endpoints exist for operator cleanup
(`POST /trades/unsellable/delete/{trade_id}`, `.../delete/all`).

## Related

- [Placement recovery reference](reference-placement-recovery.md) — the journal protecting these rows.
- [Operating a Dynamic DCA trade](howto-operate-dca.md) — operator actions that write these rows.
- [API reference](api.md) — executions, closed-trade pagination, deletion endpoints.
- [Analytics reference](reference-analytics.md) — how closed trades aggregate into KPIs.