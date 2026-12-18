# How to operate a Dynamic DCA trade manually

Sell inventory, stop a deal without selling, record a buy you made outside
Moonwalker, place a manual market or limit buy, pause one mission, and react
correctly when an order action comes back `indeterminate`, `quarantined`, or
`stale`. These are the day-to-day operator actions for classic-DCA deals; the
automatic behavior behind them is explained in
[how a ticker becomes a DCA order](explanation-dca-trading.md).

## Prerequisites

- A running Moonwalker instance with an open Dynamic DCA deal (or one you are
  about to create via a signal plugin — see [signal plugins](signals.md)).
- The Trading Overview dashboard (`/`) open on the deal's symbol row, or API
  access to the order endpoints below.
- For API actions: the optional `X-Moonwalker-Operation-Id` header
  (`^[A-Za-z0-9._:-]{1,64}$`) if you want durable idempotent retries.

## Sell vs stop: the decision that matters

**Sell sells coins. Stop does not.**

| Action | What happens on the exchange | Ledger result |
| --- | --- | --- |
| **Sell** (`POST /orders/sell/{symbol}` or the row's Sell action) | A market sell of the sellable amount is submitted. | Deal closes with reason `manual_sell`; proceeds are realized. |
| **Stop** (`POST /orders/stop/{symbol}` or the row's Stop action) | **Nothing is sold.** The deal closes at the tracked market mark. | Deal closes with reason `manual_stop`; `profit` is withheld and `valuation_quantity`/`valuation_price` record the mark. Unverified stops make profit history uncertified (HTTP 409 on the history endpoints). |

Use **sell** when you want the position closed for real. Use **stop** when you
want the deal out of Moonwalker's management but intend to handle the coins
yourself — its profit numbers are valuations, not realized proceeds.

A stop also cancels any armed proactive TP limit first and reloads partial-fill
totals under the lifecycle lock, so a concurrent partial sell cannot corrupt
the valuation. If the TP-limit cancellation fails, the stop is refused and the
trade stays open (the `tp_cancel_failed` status is the mission-pause variant;
see below).

## Record buy (ledger only)

The row's More menu → **Record buy** ("ledger only, no order") opens the
record dialog, whose confirm button reads **Record buy**. The name keeps the
ledger-only action distinct from the real-order **Manual buy** below.

`POST /orders/buy/manual` with JSON `{"symbol", "date", "price", "amount"}`
appends a ledger-only buy — **no exchange order is placed**. Use it to record
a purchase you made outside Moonwalker so the deal's average and P&L reflect
it.

- Requires an existing open trade for the symbol; older dates than the deal's
  open are rejected; a paused mission rejects it.
- Over-budget manual buys **warn but persist** (`capital_budget_warning`):
  ledger rows are not exchange exposure, so the capital budget does not
  hard-fail them the way it does live buys.
- The row appears in the deal's execution history as a `manual_buy` role,
  rendered **Recorded buy**.

## Manual buy (real order: market or limit)

The row's More menu → **Manual buy** ("places a real order") opens the manual
buy confirm dialog. It starts with a blank spend field under a persistent
label, shows the spendable funds figure, a three-state environment badge, and
the Market|Limit toggle. The confirm button is amount-bearing — "Place
{amount} {quote} market buy" — so the confirmed spend is always visible.

- **Market** places a market buy immediately (the API default: an absent
  `type` keeps the historical market behavior).
- **Limit** arms a resting manual limit buy at your limit price; the price
  input must conform to exchange precision. A limit price deviating more than
  20% from the current mark shows the amber deviation warning and requires
  the "Acknowledge the deviation" checkbox before you can confirm.

The API equivalent is `POST /orders/buy/{symbol}/{ordersize}` (`ordersize` in
quote currency) with `type=market` or `type=limit` plus the `price`; it adds
the manual safety-order-sized buy to the open deal and passes the same
capital lease, delisting gate, and placement journal as engine-placed SOs.
Typed rejections (global/mission pause, denylist, venue mismatch,
`manual_limit_armed`) render inline in the dialog with their unblock action;
see the [API reference](api.md) for the full contract.

## Monitor an armed manual limit

A limit manual buy arms the deal's manual limit: the row shows the armed
monitor — "Monitoring {filled}/{requested}" with the limit price, and the
note that the remaining quote stays reserved until the order fills or you
cancel it. Cancel it explicitly with the **Cancel remainder** button (the
`POST /orders/cancel-manual-limit/{symbol}` endpoint); a confirmed cancel
clears the armed slot and releases the reserved quote.

**Close-while-armed block.** While a manual limit is armed — or a
manual-limit placement is potentially live or quarantined — operator exits
are refused: the Sell control carries the blocked label "Sell blocked:
cancel armed manual limit first", and sell/stop come back `rejected` with
reason `manual_limit_armed` (or `manual_limit_unresolved` while the placement
outcome is unresolved). Cancel the remainder first — or resolve the
unresolved placement through the placement recovery card — before selling or
stopping the deal.

**Engine cancel-before-sell.** Engine-driven sells (take-profit, stop-loss,
autopilot timeout) are never blocked by an armed manual limit: the engine
cancels the armed limit first through the confirmed-cancel path, and a failed
cancel aborts the sell (fail-closed). A successful engine cancel is always
announced — never silent — through the monitoring notification
`manual_limit_engine_cancel_before_sell`, and the row's notice banner surfaces
it as an `engine_cancel` record naming the `TP`, `SL`, or `autopilot` sell
context (`GET /orders/manual-order-notices/{symbol}`; `failure` records cover
fail-closed manual-limit placements and cancels).

## Pause one mission

- **Pause**: `POST /trades/mission/pause/{symbol}` (or the row's More → pause
  action). Blocks new buys for that symbol; existing exit management continues.
  If a proactive TP limit is armed, pause cancels it first — a failed cancel
  returns 409 `tp_cancel_failed` and leaves the mission unpaused. Idempotent:
  pausing twice reports `already_paused`.
- **Resume**: `POST /trades/mission/resume/{symbol}`. Idempotent
  (`already_resumed`).
- Mission pause is classic-DCA-only: accumulation symbols are rejected with
  `lifecycle_required` — use the revisioned accumulation controls instead.
- Global pause (`POST /config/trading/pause`, top-bar toggle) blocks new buys
  instance-wide; both gates are checked on every buy-like path.

## React to mutation responses

Sell, buy, and stop return a typed mutation result
(`{"result": ..., "mutation": {"status": ...}}`). The status decides your next
action:

| Status | Meaning | What to do |
| --- | --- | --- |
| `applied` | The action took effect. | None. |
| `deduplicated` | Your operation id already ran this action. | None — do not resend. |
| `rejected` | A guard refused (pause, delisting, capital, snapshot drift). | Read the reason; fix the cause; retry only if the reason is actionable. |
| `stale` | The deal state changed since the UI rendered (snapshot drift). | Refresh the row and re-decide; never blind-retry. |
| `indeterminate` | The exchange outcome is unknown. | **Do not resend.** Note the `operation_id`; the placement journal resolves it by lookup. Check the placement recovery card. |
| `quarantined` | Recovery could not resolve automatically. | Resolve via the placement recovery card: repair or dismiss (see below). |

## A manual buy that comes back unknown

When a manual buy returns `indeterminate`/`quarantined` (or the request
returns no result), the deal shows an **Awaiting reconciliation** receipt
card: it names the operation id, warns that the exchange outcome is not
confirmed yet, and tells you not to resend. **Do not resend.** Use the
card's **Check order status** button — it routes you to the placement recovery
panel and refreshes the row's order history so the journal's newest state is
readable — and let the placement journal resolve the operation.

Once the exchange evidence arrives the receipt re-renders in place: a filled
claim shows **Manual buy filled** with the evidence-bound figures (requested
spend, executed cost, filled quantity, average price, fee, exchange order
id); figures the evidence does not establish read "Unavailable". A failed
receipt shows **Manual buy failed**. Terminal receipts carry an explicit
Dismiss control; an awaiting receipt persists until the journal resolves it.

## Resolve a quarantined intent

1. Open **Trading Overview → placement recovery card** (or
   `GET /orders/placement-recovery`) to list blocked intents.
2. Use **Repair** (`POST /orders/placement-recovery/{operation_id}/repair`)
   to resolve by exchange lookup: results are `completed`, `rejected`, or
   `unchanged` (with guidance when the exchange evidence does not match).
3. If the exchange evidence can never resolve it, use **Dismiss**
   (`POST /orders/placement-recovery/{operation_id}/dismiss`) with a
   `{"note": "..."}` (≤2000 chars) — the note is stored as the audit trail.
4. A quarantined intent keeps the startup gate red until resolved; do not
   delete rows or resubmit the original operation. Full semantics:
   [placement recovery reference](reference-placement-recovery.md).

## Verification

- After a sell: the deal disappears from Open trades and appears in Closed
  trades with `close_reason=manual_sell`.
- After a stop: Closed trades shows `close_reason=manual_stop` with valuation
  fields and no profit.
- After a pause: the row shows the paused state; new signal admissions for the
  symbol report `skipped` reasons in `signal.log`.
- After any `indeterminate`: the placement recovery card shows the intent and
  its resolution path.
- After a manual limit: the armed monitor shows the filled/requested progress
  and the reserved quote; after **Cancel remainder** the row returns to its
  unguarded state and Sell/Stop become available again.

## Troubleshooting

| Symptom | Action |
| --- | --- |
| Stop closed with no profit number | Expected: stops are valuation-only. Read `valuation_quantity`/`valuation_price`; see [analytics reference](reference-analytics.md) for the 409 consequences. |
| Buy rejected after pause | Check both global pause and the mission's `automation_paused`; resume explicitly. |
| Sell or stop refused while a manual limit is armed | Expected: the close-while-armed guard ("Sell blocked: cancel armed manual limit first"). Cancel the remainder — or resolve the unresolved placement — then retry. |
| `stale` on every attempt | The deal's execution state is changing (engine activity or another client). Refresh, then retry once. |
| Repair returns `unchanged` | The exchange evidence does not match the intent; follow the guidance, and escalate to exchange-side investigation before dismissing. |
| Action button does nothing after disconnect | WebSocket streams are stale when disconnected; reconnect or refresh before acting. |

See the [API reference](api.md) for full request/response contracts and the
[trade ledger reference](reference-trade-ledger.md) for what each action
writes.