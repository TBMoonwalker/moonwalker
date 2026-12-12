# How to operate a Dynamic DCA trade manually

Sell inventory, stop a deal without selling, record an outside purchase, place
a real manual buy (market or limit), pause one mission, and react correctly
when an order action comes back `indeterminate`, `quarantined`, or `stale`.
These are the day-to-day operator actions for classic-DCA deals; the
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

## Record a buy (ledger only)

**Record buy** — `POST /orders/buy/manual` with JSON
`{"symbol", "date", "price", "amount"}` — appends a ledger-only buy: **no
exchange order is placed**. Use it to record a purchase you made outside
Moonwalker so the deal's average and P&L reflect it. The shared label is
"Record buy" in both trading modes; it is additions-only (the accumulation
inventory-correction control keeps its own separate label and confirmation).

- Requires an existing open trade for the symbol; older dates than the deal's
  open are rejected; a paused mission rejects it.
- Over-budget manual buys **warn but persist** (`capital_budget_warning`):
  ledger rows are not exchange exposure, so the capital budget does not
  hard-fail them the way it does live buys.
- The row appears in the deal's execution history as a `manual_buy` role,
  rendered as **Recorded buy**.

## Place a manual buy (real order)

**Manual buy** — `POST /orders/buy/{symbol}/{ordersize}` with optional query
parameters `type=market|limit` (default `market`) and `price` (required for
`limit`) places a real exchange order through the same capital lease,
delisting gate, denylist gate, and placement journal as engine-placed
safety orders. The row records as a `manual_order` role with the order type,
rendered as **Manual buy (market)** or **Manual buy (limit)**.

- **Market**: fills immediately and records with the safety-order math
  (actual-PnL SO percentage).
- **Limit**: the order rests on the exchange and Moonwalker monitors it until
  it fills or you cancel it. Arming a manual limit cancels the deal's armed
  proactive TP first (announced), so exactly one resting order exists per
  deal. Partial fills stay armed. The reserved quote stays owned by the
  unresolved placement intent until the order reaches a terminal state —
  this survives restart.
- **One armed manual limit per deal**: a second limit while one is armed is
  rejected with `manual_limit_armed`.
- **Blocked exits**: while a manual limit is armed, the operator Sell and Stop
  actions are refused (`manual_limit_armed` — cancel the armed limit first).
  Engine-driven TP/SL/autopilot sells are never blocked: the engine cancels
  the armed manual limit first through the confirmed-cancel path, aborts the
  sell if that cancel fails, and always announces the cancel.
- **Cancel**: `POST /orders/manual-limit/{symbol}/cancel` cancels the armed
  limit explicitly; any cumulative fill is booked exactly once and the unused
  reservation is released. There is no timeout expiry.
- **Armed state**: `GET /orders/manual-limit/{symbol}/status` returns the
  derived armed indicator (order id, price, amount, reserved quote,
  environment badge, last engine cancel), derived from persisted state so it
  survives reload and restart.
- The dialog shows a three-state venue badge (LIVE / SANDBOX / DEMO —
  `dry_run` enables CCXT demo trading, so demo orders are labelled DEMO, not
  read-only) and starts blank; the confirm button restates amount and type.
  A limit price deviating more than 20% from the mark requires an explicit
  acknowledgment.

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

## Troubleshooting

| Symptom | Action |
| --- | --- |
| Stop closed with no profit number | Expected: stops are valuation-only. Read `valuation_quantity`/`valuation_price`; see [analytics reference](reference-analytics.md) for the 409 consequences. |
| Buy rejected after pause | Check both global pause and the mission's `automation_paused`; resume explicitly. |
| `stale` on every attempt | The deal's execution state is changing (engine activity or another client). Refresh, then retry once. |
| Repair returns `unchanged` | The exchange evidence does not match the intent; follow the guidance, and escalate to exchange-side investigation before dismissing. |
| Action button does nothing after disconnect | WebSocket streams are stale when disconnected; reconnect or refresh before acting. |

See the [API reference](api.md) for full request/response contracts and the
[trade ledger reference](reference-trade-ledger.md) for what each action
writes.