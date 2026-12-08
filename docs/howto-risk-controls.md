# How to control trading risk: pause, denylist, delisting, and going live

Block new exposure safely, stop entries into a delisting symbol, and flip the
instance from dry run to live without bypassing the server's readiness checks.
These are the admission controls that sit between your signals and the exchange;
the capital side is covered by the
[capital budget reference](reference-capital-budget.md).

## Prerequisites

- Dashboard access (top-bar controls, Trading Overview row actions) or REST
  access with the config-revision header rules from
  [API reference](api.md#configuration).
- For going live: real exchange credentials for the production environment and
  funds in the account.

## Pause new exposure

| Level | Action | Scope |
| --- | --- | --- |
| **Global** | Top-bar pause, or `POST /config/trading/pause` (`{"confirm": true}`) | All new buys instance-wide (`trading_paused`). Exit management continues. |
| **Per mission** | Trading Overview row → More → pause, or `POST /trades/mission/pause/{symbol}` | One classic-DCA symbol. Cancels an armed proactive TP limit first; a failed cancel refuses the pause (409 `tp_cancel_failed`). |
| **Accumulation** | Revisioned accumulation controls | Mission pause rejects accumulation symbols (`lifecycle_required`); use the accumulation lifecycle. |

Resume with the matching `resume` endpoint or action. Both levels are
idempotent (`already_paused` / `already_resumed`). Every buy-like path —
signal entries, safety orders, manual buys — is gated by both flags.

## Deny a symbol from future entries

`POST /config/denylist/deny` with `{"symbol": "FOO/USDT"}` atomically appends
the base token to `pair_denylist`:

- **Entry-only semantics**: the symbol's existing deals continue their normal
  DCA, safety-order, TP, and exit handling. Only future signal entries are
  blocked.
- The append is de-duplicated and revision-checked; whole-list saves require
  the matching `X-Moonwalker-Config-Revision`.
- There is no re-enable endpoint: to undo, edit `pair_denylist` in the
  configuration editor.

Full design rationale: [denylist design record](designs/denylist-symbol-from-open-trade.md).

## React to delisting protection

When `delisting_protection_enabled` is on, every new buy — **including safety
orders** — passes the delisting gate before submission. Exits are never
blocked. What you will see:

| Evidence | Binance spot | Bybit / BybitEU spot |
| --- | --- | --- |
| Source | Authenticated delisting schedule | Public announcement feed (advisory) |
| Failure posture | **Fail closed**: schedule unavailable blocks buys (`blocked_delisting_check_unavailable`) | **Fail open**: feed failure warns but does not block; CCXT market status remains the backstop |
| Scheduled event | `blocked_scheduled_delisting` | `blocked_scheduled_delisting` (announcement-parsed date) |
| Market metadata | `blocked_market_inactive` / `blocked_market_missing` | Same |

Evidence freshness windows: market metadata refreshes every 300 s (max stale
600 s); schedules refresh every 1800 s (max stale 3600 s). Within the max-stale
window a degraded cache is still trusted; beyond it, fail-closed providers
block.

Affected open trades get a `delisting_warning` badge (and a Telegram
notification, once per event). Futures markets have no dedicated provider.
Schedule credentials can be your trading keys or dedicated read-only keys
(`delisting_schedule_use_trading_credentials`,
`delisting_schedule_api_key/secret`); dry-run uses the production schedule
through an isolated client. Configuration keys:
[configuration reference](configuration.md).

## Go live

The `dry_run` flag **cannot be flipped by a generic config save** — the server
rejects it with a 409 and the message that live activation must go through the
dedicated endpoint. To go live:

1. Complete the configuration in dry run and watch it trade the demo
   environment.
2. Call `POST /config/live/activate` with `{"confirm": true}` (strict JSON
   boolean). The server re-runs every readiness check and returns the blocker
   list if anything is missing:
   - Always required: timezone, signal source, exchange, timeframe, API key,
     API secret, quote currency, max bots, base order amount (`bo`), take
     profit (`tp`), history lookback.
   - Always: a positive `capital_max_fund`.
   - Dynamic DCA enabled: `mstc` (max safety orders) and `sos` (first SO
     deviation); recovery-target mode additionally requires positive `ss` and
     `dynamic_so_max_deal_quote`.
   - Accumulation mode: `bo`/`tp` are relaxed, but an exact compatible
     `accumulation_strategy_version_id` is required.
   - Per-plugin: ASAP needs `symbol_list`; SymSignals needs its URL/api keys;
     invalid `signal_settings` blocks.
3. Fix every blocker, then activate again. Activation is explicit and
   audited; there is no "remember my choice" path.

## Pause and resume during maintenance

Backup restore takes the **maintenance barrier**: it force-pauses trading,
drains in-flight order work, and restores into paused dry-run mode. Sells are
rejected while the restore owns the barrier; buys are rejected while a
lifecycle operation owns a symbol. After a restore, review the restored state,
then explicitly resume trading and re-activate live if intended — the restore
never re-activates trading for you.

## Verification

- Global pause: a new signal candidate logs `skipped_global_pause` in
  `signal.log`.
- Mission pause: the row shows the paused state; buys for that symbol are
  refused with the mission-pause reason.
- Denylist: `pair_denylist` contains the token; future admissions for it are
  filtered.
- Delisting: an affected open trade shows the warning badge; new buys for the
  symbol are refused with a `blocked_*` reason in the order path.
- Live activation: the config snapshot shows `dry_run=false` only after a
  successful confirmed activation.

## Troubleshooting

| Symptom | Action |
| --- | --- |
| Generic save flips nothing when you toggle dry run | Expected: use `POST /config/live/activate` with `{"confirm": true}`. |
| Pause returns 409 `tp_cancel_failed` | The armed TP limit could not be cancelled; the mission stays unpaused. Retry after the exchange responds, or resolve the limit order first. |
| Buys blocked with `blocked_delisting_check_unavailable` | Binance schedule is unreachable beyond the stale window; fail-closed by design. Restore connectivity or consciously adjust the delisting settings. |
| Denylist entry does not close an open trade | Correct behavior: entry-only. Sell or stop the deal explicitly if you want it gone. |

See [operations](operations.md) for the runtime model and backup workflow, and
[operating a Dynamic DCA trade](howto-operate-dca.md) for per-deal actions.