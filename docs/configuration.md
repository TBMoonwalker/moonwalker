# Configuration

1. Start the app with `./run.sh start`.
2. Open Configuration at `http://<host>:<port>/control-center`.
3. Save your settings (they are persisted in the DB).

Configuration opens on Setup. Select a section to edit it, or use Advanced for
expert tuning. A ready dry-run instance offers a guarded live activation review
at the end of Setup. Autopilot on/off lives in Advanced → Autopilot. The
persistent top bar provides Pause/Resume Moonwalker from every page; it blocks
new entries while existing exits continue.

Runtime configuration is stored in the `AppConfig` table and served to the UI
through `/config/all`, with persisted credential values replaced by redaction
markers. Dashboard clients can also poll `/config/freshness` to detect whether
another browser or tab has changed the saved configuration.
`/config/schema` exposes the versioned frontend-safe contract for high-risk
settings, including defaults, bounds, enums, sensitivity, and readiness
metadata.
`/config/all` now includes a snapshot-native `config_updated_at` field so the
Control Center can tell whether the snapshot it just loaded is older than the
latest persisted config timestamp.
Most settings are updated via `PUT /config/single/{key}` or
`POST /config/multiple`, but switching `dry_run` from `true` to `false` must go
through `POST /config/live/activate` so the backend can enforce readiness
checks.

Configuration API clients must send the `config_revision` returned by
`/config/all` in the `X-Moonwalker-Config-Revision` header with each generic
configuration write. A stale or missing revision is rejected with HTTP 409;
reload and reconcile the pending edits before retrying. Update older scripts
and clients to use this contract when upgrading the server.

Configuration also fans out browser-local invalidation after save, restore,
live activation, and trading pause changes. Clean tabs can refresh quietly, while tabs with unsaved
drafts keep the draft and show an explicit stale-config warning instead of
silently trusting outdated state.

Use `/control-center` as the supported dashboard configuration entry path.

For signal-plugin-specific payloads and examples, see [signals.md](signals.md).
For backup/restore and related config endpoints, see [api.md](api.md).
For the Expert safeguards sizing modes, examples, budgets, and existing-deal
behavior, see [Safety-order sizing](dynamic-so.md).
For interpreting the Statistics calibration diagnostics, see
[AI Trust local calibration](ai-trust.md).

## Trade Modes
`trade_mode` is the canonical operator-facing lifecycle control:

- `dynamic_dca`: Standard DCA lifecycle with dynamic safety-order behavior.
- `accumulation`: Strategy-driven accumulation with manual exits. The server
  reports availability through read-only `accumulation_available`.

Accumulation uses an exact positive integer
`accumulation_strategy_version_id`, selected from compatible saved versions.
Create variants in Strategy Builder. This initial pin applies to new registrations;
existing registrations require an explicit reviewed change under
**Configuration → Trade modes → Change strategy for an existing registration**.
A draft may omit the pin, but demo and live execution require it. Accumulation
dry run uses the exchange's CCXT demo trading environment and demo credentials;
unsupported venues fail closed without falling back to live trading. Demo and
live account ownership and recovery records remain separate. Management must remain enabled,
with spot markets, fixed ASAP symbols or CSV imports, and Autopilot disabled.

Changing trade modes drains active order work and requires no open holdings,
non-stopped accumulation registrations or unresolved placements. A live instance
must first be globally paused. These conditions are checked again when saving.
Pending accumulation commands and reserved opportunities must also settle. After
switching to Dynamic DCA, stopped, empty registrations retain their history while
allowing new DCA trades for those symbols.
Follow the [accumulation operating guide](howto-operate-accumulation.md) for setup
and manual exits, or the [accumulation reference](accumulation.md) for exact rules.

Moonwalker now exposes and accepts `trade_mode` as the only supported
operator-facing lifecycle field. Older stored rows and backup payloads that
used the since-removed `sidestep` mode carry the pre-4.9 bridge keys
(`trade_lifecycle_mode`, `dynamic_dca`, `sidestep_campaign_enabled`), which
the runtime no longer reads and backup restore now rejects with the canonical
`trade_mode` replacement; `/config/all` and supported config writes do not
use them.

## Configuration Reference
All supported configuration keys are listed below. Keys marked "(advanced)"
are not exposed in the UI and must be set via the API.

| Key | Type | Meaning | Example |
| --- | --- | --- | --- |
| `timezone` | `string` | Timezone used for logging. | `Europe/London` |
| `trading_paused` | `bool` | Persisted runtime pause state. When true, Moonwalker blocks new exposure while continuing to manage exits for existing positions. Prefer the pause/resume API actions instead of editing this key directly. | `false` |
| `signal` | `string` | Signal plugin to use (e.g. `sym_signals`, `asap`, `csv_signal`, `websocket_signal`). | `sym_signals` |
| `signal_settings` | `string (json)` | Plugin settings per selected signal plugin. | `{"api_url":"https://stream.3cqs.com","api_key":"xxx","api_version":"v1","allowed_signals":[66]}` |
| `symbol_list` | `string` | CSV list or URL for ASAP symbol list. | `BTC/USDT,ETH/USDT` |
| `signal_strategy` | `string` | Strategy name for signal entry filter. | `ema20_swing` |
| `pair_allowlist` | `string` | Comma-separated allowed symbols. | `BTC,ETH` |
| `pair_denylist` | `string` | Comma-separated denied symbols. | `SCAM,XYZ` |
| `volume` | `string (json)` | Minimum 24h volume filter. | `{"size":5,"range":"M"}` |
| `topcoin_limit` | `int` | Max CoinMarketCap rank allowed. Rank-dependent admission fails closed when no usable provider snapshot exists. | `200` |
| `marketcap_cmc_api_key` | `string` | CoinMarketCap API key for market cap filtering. Moonwalker shares one daily rank snapshot, serves it stale for at most seven days during provider failure, and never logs the key. | `cmc_...` |
| `rsi_max` | `float` | Max RSI allowed for entry. | `70` |
| `btc_pulse` | `bool` | Enable BTC pulse filter. | `true` |
| `exchange` | `string` | Exchange name (CCXT id). Safe live spot placement and reconciliation are verified for `binance`, `bybit`, and `bybiteu` (Bybit EU). | `binance` |
| `key` | `string` | Exchange API key. | `your-key` |
| `secret` | `string` | Exchange API secret. | `your-secret` |
| `exchange_hostname` | `string` | Optional ccxt hostname override for exchange domains (advanced). | `bybit.eu` |
| `market` | `string` | Market type. | `spot` |
| `timeframe` | `string` | Watcher interval and accumulation base candle interval for live evaluation, warmup, ranking and Backtest. Changes rebuild accumulation observations before further strategy buys. | `1m` |
| `currency` | `string` | Quote currency for pairs. | `USDT` |
| `dry_run` | `bool` | Enable CCXT demo trading mode (if supported by exchange). | `true` |
| `watcher_ohlcv` | `bool` | Use OHLCV watcher mode. | `false` |
| `delisting_protection_enabled` | `bool` | Configured in Exchange settings and shown only for exchanges with a supported delisting schedule source. Binance is fail-closed: when its verified production schedule cannot be confirmed, new buys are blocked. Bybit and Bybit EU use a public, unauthenticated announcement feed that is advisory, so a failed check degrades to CCXT market status instead of blocking. Exits for existing positions always remain enabled. | `false` |
| `delisting_schedule_use_trading_credentials` | `bool` | Binance only — ignored for Bybit and Bybit EU. Reuse the configured trading key and secret for the isolated production delisting schedule request instead of dedicated read-only credentials. | `false` |
| `delisting_schedule_api_key` | `str` | Binance only — ignored for Bybit and Bybit EU. Dedicated production read-only API key used solely for delisting schedule checks when trading credential reuse is disabled. | empty |
| `delisting_schedule_api_secret` | `str` | Binance only — ignored for Bybit and Bybit EU. Secret for the production read-only schedule key. Stored and returned through the same redaction boundary as exchange credentials. | empty |
| `fee_deduction` | `bool` | Use exchange fee token (e.g., BNB). | `false` |
| `sandbox` | `bool` | Enable exchange sandbox mode (advanced). | `false` |
| `order_check_range` | `int` | Seconds for post-order trade lookup (advanced). Missing or invalid values fall back to `300` at runtime. | `300` |
| `dca` | `bool` | Enable DCA. | `true` |
| `trade_mode` | `string` | Entry lifecycle: `dynamic_dca`, or `accumulation`. | `dynamic_dca` |
| `accumulation_strategy_version_id` | `int` or `null` | Exact compatible initial strategy version; required for demo and live accumulation execution. | `17` |
| `accumulation_available` | `bool` | Read-only source release capability, returned by `/config/all`. | `false` |
| `dca_strategy` | `string` | Strategy for dynamic DCA. | `ema_swing` |
| `tp_strategy` | `string` | Strategy for take-profit checks (advanced). | `ema_down` |
| `trailing_tp` | `float` | Trailing TP deviation (percent). | `0.5` |
| `max_bots` | `int` | Max concurrent bots. | `3` |
| `max_bots_log_interval_sec` | `int` | Minimum seconds between repeated "max bots reached" log batches (clamped to at least 1). | `60` |
| `bo` | `float` | Base order size. Dynamic DCA uses it as the base order amount that Legacy factors safety-order sizing multiplies; ASAP accumulation uses it as the immediate initial buy amount (subsequent accumulation buys use strategy sizing). | `10` |
| `sell_order_type` | `string` | Sell execution type for TP/exit orders. Supported values are `market` and `limit`. | `market` |
| `limit_sell_timeout_sec` | `int` | Timeout in seconds before an unfilled limit sell is treated as timed out. | `60` |
| `limit_sell_fallback_to_market` | `bool` | Allow a timed-out limit sell to fall back to a market sell when guards still permit it. | `true` |
| `tp_floor_live_price_fallback` | `bool` | When a TP-driven limit sell times out, allow the market fallback while the live price still meets the TP floor. Off, the position is kept open instead; a market order cannot guarantee the floor (advanced). | `false` |
| `tp_limit_prearm_enabled` | `bool` | For static limit TP exits, place a standing limit sell before TP is reached. | `false` |
| `tp_limit_prearm_margin_percent` | `float` | Distance below TP where proactive limit sell arming begins. `0.25` means arm within 0.25% of TP. | `0.25` |
| `tp_spike_confirm_enabled` | `bool` | Enable TP spike confirmation so a single wick above TP does not immediately trigger a sell. | `false` |
| `tp_spike_confirm_seconds` | `float` | Required time the price must continue to qualify above TP before the sell is confirmed. | `3` |
| `tp_spike_confirm_ticks` | `int` | Minimum number of qualifying ticker updates above TP required before the sell is confirmed. `0` disables the tick requirement. | `0` |
| `so` | `float` | Safety order size. | `20` |
| `sos` | `float` | Price deviation for first safety order (percent). | `1.5` |
| `ss` | `float` | Safety order step scale. Recovery DCA defaults to a materially expanding ladder instead of leaving the value unset. | `1.6` |
| `os` | `float` | Safety order volume scale. | `1.2` |
| `mstc` | `int` | Max safety order count. | `5` |
| `trade_safety_order_budget_ratio` | `float` | Dynamic-DCA budget cap for a single safety order as a fraction of currently free quote balance. | `0.95` |
| `dynamic_so_sizing_mode` | `string` | Dynamic-DCA SO policy: `legacy_factors`, diagnostic-only `recovery_shadow`, or live `recovery_target`. The policy is snapshotted when a new deal opens; existing deals are not migrated. | `legacy_factors` |
| `dynamic_so_atr_timeframe` | `string` | Candle timeframe used to measure ATR for recovery spacing and rebound targets. `trading` inherits the deal/backtest trading candle timeframe; an explicit higher timeframe remains available for deliberate smoothing. | `trading` |
| `dynamic_so_atr_length` | `int` | Wilder ATR lookback used by recovery sizing. | `14` |
| `dynamic_so_spacing_atr_multiplier` | `float` | Multiplies ATR% to determine the minimum gap below the preceding filled buy. The actual gap is the larger of this result and `sos`, then grows by `ss` for later SOs. | `3.0` |
| `dynamic_so_recovery_atr_multiplier` | `float` | Multiplies current ATR% to set the desired distance from the candidate fill to projected TP. | `5.5` |
| `dynamic_so_recovery_min_pct` | `float` | Lower clamp for the desired post-SO recovery move to TP. | `12.0` |
| `dynamic_so_recovery_max_pct` | `float` | Upper clamp for the desired post-SO recovery move to TP. | `30.0` |
| `dynamic_so_max_deal_quote` | `float` | Hard quote-currency cap for total cost of a recovery-target deal. Recovery-target saves and live activation require a positive value. Existing deal snapshots are not changed when this setting changes. | `250.0` |
| `dynamic_so_min_tp_improvement_pct` | `float` | Minimum percentage-point improvement to the projected TP distance when balance or deal caps prevent reaching the full target. | `5.0` |
| `dynamic_so_execution_guard_enabled` | `bool` | Protect recovery-target SOs from transient wicks. The exchange ask is checked immediately before execution and the buy uses an immediate-or-cancel limit capped at the calculated ceiling. Missing fields in older recovery policy snapshots inherit the enabled default. | `true` |
| `dynamic_so_execution_drift_atr_fraction` | `float` | Fraction of ATR% allowed between the recovery trigger and the executable buy price before the SO is rejected. | `0.25` |
| `dynamic_so_execution_drift_min_pct` | `float` | Minimum execution-price allowance used when the ATR-derived allowance is very small. | `0.15` |
| `dynamic_so_execution_drift_max_pct` | `float` | Hard maximum execution-price allowance. The effective allowance is clamped between the configured minimum and maximum. | `0.5` |
| `dynamic_dca_ath_timeframe` | `string` | Exchange candle timeframe for Legacy factors ATH lookups: `4h`, `1d`, or `1w`. The lookback uses `history_lookback_time`. | `4h` |
| `dynamic_dca_ath_cache_ttl` | `int` | Freshness of the Legacy factors ATH cache in seconds (minimum effective TTL: 5 seconds). | `60` |
| `dynamic_so_atr_regime_low_k` | `float` | Legacy factors amount multiplier for the low ATR regime. | `2.2` |
| `dynamic_so_atr_regime_mid_k` | `float` | Legacy factors amount multiplier for the middle ATR regime. | `1.8` |
| `dynamic_so_atr_regime_high_k` | `float` | Legacy factors amount multiplier for the high ATR regime. | `1.4` |
| `tp` | `float` | Take profit (percent). | `1.0` |
| `sl` | `float` | Stop loss (percent). | `2.0` |
| `ordersize` | `float` | ASAP base order size (advanced). | `12` |
| `history_lookback_time` | `string` | Canonical indicator history lookback using `d/w/m/y` suffixes such as `30d`, `12w`, `6m`, or `1y`. | `90d` |
| `upnl_housekeeping_interval` | `int` | uPNL history retention in days; `0` keeps all history forever. | `0` |
| `pair_age` | `int` | Minimum pair age in days (advanced). | `30` |
| `capital_max_fund` | `float` | Global hard capital limit for all live buy paths. New buys fail closed when this is missing or `<= 0` in the runtime config. | `0` |
| `capital_reserve_safety_orders` | `bool` | Reserve estimated future safety-order budget when admitting base orders and checking the hard limit. | `false` |
| `capital_budget_buffer_pct` | `float` | Optional extra capital-budget buffer for dynamic safety-order requirements. Whole-percent UI values such as `50` and API ratio values such as `0.5` both mean 50%. | `0` |
| `autopilot` | `bool` | Enable autopilot mode. | `false` |
| `autopilot_symbol_entry_sizing_enabled` | `bool` | Allow fresh non-neutral Autopilot memory to override new-entry base order size per symbol. When disabled, suggested base orders remain advisory only. | `false` |
| `autopilot_profit_stretch_enabled` | `bool` | Allow Autopilot to stretch the effective capital limit above `capital_max_fund` using realized closed profit. | `false` |
| `autopilot_profit_stretch_ratio` | `float` | Fraction of positive realized `ClosedTrades.profit` that can be added above the hard principal limit. Negative profit never reduces principal. | `0` |
| `autopilot_profit_stretch_max` | `float` | Absolute cap for Autopilot profit stretch. `0` disables added stretch even when the ratio is positive. | `0` |
| `autopilot_base_order_stretch_max_multiplier` | `float` | Multiplier for Autopilot memory's base-order adjustment range when profit stretch is enabled. | `1` |
| `autopilot_high_mad` | `int` | Max active deals (high setting). | `5` |
| `autopilot_high_tp` | `float` | TP percent (high setting). | `1.2` |
| `autopilot_high_sl` | `float` | SL percent (high setting). | `2.5` |
| `autopilot_high_sl_timeout` | `int` | SL timeout in days (high setting). | `7` |
| `autopilot_high_threshold` | `int` | Max fund threshold percent (high setting), measured against the **effective** capital limit (principal plus any active profit stretch), not the raw `capital_max_fund`. | `80` |
| `autopilot_medium_mad` | `int` | Max active deals (medium setting). | `3` |
| `autopilot_medium_tp` | `float` | TP percent (medium setting). | `1.0` |
| `autopilot_medium_sl` | `float` | SL percent (medium setting). | `2.0` |
| `autopilot_medium_sl_timeout` | `int` | SL timeout in days (medium setting). | `10` |
| `autopilot_medium_threshold` | `int` | Max fund threshold percent (medium setting), measured against the **effective** capital limit as above. | `60` |
| `autopilot_green_phase_enabled` | `bool` | Enable Green Phase deal expansion. When active, Autopilot can temporarily raise effective max deals during strong profitable-close bursts. | `false` |
| `autopilot_green_phase_ramp_days` | `int` | Ramp-up history window in days used to build the profitable-close speed baseline from `ClosedTrades`. | `30` |
| `autopilot_green_phase_eval_interval_sec` | `int` | How often the Green Phase service re-runs its analysis. Each run counts as one evaluation cycle for `confirm_cycles` and `release_cycles`. | `60` |
| `autopilot_green_phase_window_minutes` | `int` | Rolling lookback window used on each evaluation to measure recent profitable-close speed. It does not define the cycle length. | `60` |
| `autopilot_green_phase_min_profitable_close_ratio` | `float` | Minimum ratio of profitable closes required inside the recent window before Green Phase may activate. | `0.8` |
| `autopilot_green_phase_speed_multiplier` | `float` | Minimum multiple of baseline profitable-close speed required to enter Green Phase. | `1.5` |
| `autopilot_green_phase_exit_multiplier` | `float` | Lower speed threshold used to leave Green Phase again, providing hysteresis and avoiding flapping. | `1.15` |
| `autopilot_green_phase_max_extra_deals` | `int` | Maximum number of additional deals Green Phase may add on top of the current effective `max_bots`. | `2` |
| `autopilot_green_phase_confirm_cycles` | `int` | Number of consecutive evaluation runs that must satisfy the enter condition before Green Phase activates. The timing of those runs is controlled by `autopilot_green_phase_eval_interval_sec`. | `2` |
| `autopilot_green_phase_release_cycles` | `int` | Number of consecutive evaluation runs below the exit condition before Green Phase deactivates. The timing of those runs is controlled by `autopilot_green_phase_eval_interval_sec`. | `4` |
| `autopilot_green_phase_max_locked_fund_percent` | `float` | Hard ceiling for locked funds, in percent of `capital_max_fund`, above which Green Phase may not add extra deals. | `85` |
| `ai_trust_enabled` | `bool` | Enable local AI Trust entry observations and the Statistics cockpit. | `false` |
| `ai_trust_enforce_warnings` | `bool` | Block new entries when AI Trust returns a warning or its configured provider is unavailable. Requires AI Trust to be enabled. | `false` |
| `ai_trust_ollama_base_url` | `string` | Base URL for the local Ollama provider used by AI Trust. | `http://localhost:11434` |
| `ai_trust_ollama_model` | `string` | Ollama model name used for AI Trust entry evaluation. Live warning enforcement requires a configured model. | empty |
| `ai_trust_timeout_ms` | `int` | Provider timeout in milliseconds, from `250` through `120000`. | `10000` |
| `ai_trust_max_retries` | `int` | Retry budget for safe transient provider failures, from `0` through `2`. | `0` |
| `ai_trust_runtime_status` | `string` | Read-only provider state: `ok`, `provider_unavailable`, or `warning_blocked`. | `ok` |
| `monitoring_enabled` | `bool` | Enable outbound monitoring notifications for executed buys/sells. | `false` |
| `monitoring_telegram_api_id` | `int` | Telegram API ID used by Telethon client. | `1234567` |
| `monitoring_telegram_api_hash` | `string` | Telegram API hash used by Telethon client. | `0123456789abcdef...` |
| `monitoring_telegram_bot_token` | `string` | Telegram bot token used by Telethon client start. | `123456:ABC-DEF...` |
| `monitoring_telegram_chat_id` | `string` | Telegram chat ID (user/group/channel) receiving notifications. | `-1001234567890` |
| `monitoring_timeout_sec` | `int` | Telegram send timeout in seconds. | `5` |
| `monitoring_retry_count` | `int` | Number of retries after a failed Telegram send. | `1` |
| `strategies` | `array[string]` | Available strategies (read-only). | `["regime_accumulation","ema_down","ema20_swing","ema20_swing_reverse","ema_low","ema_swing","bollinger_buy"]` |
| `signal_plugins` | `array[string]` | Available signal plugins (read-only). | `["asap","csv_signal","sym_signals","websocket_signal"]` |

Read-only metadata keys such as `strategies` and `signal_plugins` are returned
in config snapshots for the dashboard and should not be treated as persisted
user-entered values.

## Global Capital Budget

`capital_max_fund` is the global hard limit for live buy execution. It applies
whether Autopilot is enabled or disabled, so manual buy signals, signal entries,
and safety orders all pass through the same capital preflight before the
exchange order is placed.

`capital_reserve_safety_orders` defaults to disabled. When enabled, Moonwalker
also reserves the estimated remaining safety-order budget for open deals. That
keeps a new base order from consuming capital that existing deals may still need
for their DCA plan. When disabled, only actual locked funds and in-flight buy
reservations reduce the capital headroom. The reserve uses the baseline
configured DCA ladder; Autopilot stretch does not multiply every hypothetical
future safety order up front. If a later stretched safety order is larger than
the baseline reserve for that slot, only the extra amount must fit the
then-current global budget.

`capital_budget_buffer_pct` is only available for dynamic DCA. It adds extra
headroom to dynamic safety-order budget checks where future safety-order sizes
can vary.

The capital settings show a live estimate using the draft base order amount,
maximum safety-order count, and remaining safety orders in the open-deals feed.
For example, 30 deals with five remaining safety orders at 12 USDC each reserve
1,800 USDC. A 30% buffer is not 30% of the global capital limit: for a new deal
with a 12 USDC base order and 60 USDC safety-order reserve, the admission check
requires `(12 + 60) × 1.30 = 93.60 USDC`. Pending buys are separate from the
open-deal reserve estimate, and actual dynamic order sizes may vary.

Autopilot can optionally stretch the effective limit above the global principal
limit using realized closed profit:

- Breaking change in `v1.4.0.0`: `autopilot_max_fund` was removed.
  `capital_max_fund` is the only supported key: live config writes of
  `autopilot_max_fund` persist as inert rows the runtime never reads, backup
  exports omit it, and backup restore rejects it.
- Stretch uses `ClosedTrades.profit` only, not uPNL.
- Negative realized profit never reduces `capital_max_fund`.
- `autopilot_profit_stretch_max = 0` means no stretch is added.
- Unverified legacy manual stops or partial-sale stops with incomplete fee
  evidence disable profit-based stretch until that uncertainty is resolved.

Example:

| Setting | Value |
| --- | ---: |
| `capital_max_fund` | `1000` |
| `autopilot` | `true` |
| `autopilot_profit_stretch_enabled` | `true` |
| `autopilot_profit_stretch_ratio` | `0.5` |
| `autopilot_profit_stretch_max` | `200` |

With those settings, Autopilot may add 50% of realized positive closed-trade
profit above the global principal limit, but never more than 200.

| Realized closed profit | Added stretch | Effective buy budget |
| ---: | ---: | ---: |
| `0` | `0` | `1000` |
| `120` | `60` | `1060` |
| `600` | `200` | `1200` |

The last row is capped: 50% of 600 would be 300, but
`autopilot_profit_stretch_max` limits the extra headroom to 200. This does not
increase exchange balance and it does not lower the principal cap after a loss;
it only lets Autopilot reinvest a bounded part of realized profit while every buy
still passes the global capital-budget check.

The base order stretch multiplier widens the range Autopilot memory may use for
per-symbol base-order suggestions. It only matters when profit stretch is enabled.
It affects actual new buys only when `autopilot_symbol_entry_sizing_enabled` is
also enabled; otherwise Moonwalker still records the suggestion but uses the
configured `bo`.

Example:

| Setting | Value |
| --- | ---: |
| `bo` | `12` |
| `autopilot_profit_stretch_enabled` | `true` |
| `autopilot_base_order_stretch_max_multiplier` | `2` |

Autopilot's normal base-order adjustment range is `max(15% of bo, 5)`. With a
base order of 12, that normal range is 5. The multiplier stretches that range:

| Base order stretch multiplier | Suggestion range |
| ---: | ---: |
| `1` | `7` to `17` |
| `2` | `2` to `22` |

The final order still has to pass the global capital-budget check. Safety-order
reserve math stays based on the configured DCA ladder, not this multiplier.

## Autopilot Green Phase

Green Phase is an Autopilot extension that watches the speed of profitable closed
trades. If recent profitable closes rise clearly above the historical baseline,
the bot treats that as a broader "green market phase" and can temporarily raise
the effective maximum number of concurrent deals.

In simple terms:

- Moonwalker watches how quickly profitable trades are closing.
- If profitable trades are closing faster than usual, it treats that as a
  stronger market phase.
- During that phase, it can temporarily allow a few more deals than normal.
- It only does that when enough capital is still available for safety orders.

Simple example:

```json
{
  "autopilot": true,
  "autopilot_green_phase_enabled": true,
  "autopilot_green_phase_ramp_days": 30,
  "autopilot_green_phase_window_minutes": 60,
  "autopilot_green_phase_min_profitable_close_ratio": 0.8,
  "autopilot_green_phase_speed_multiplier": 1.5,
  "autopilot_green_phase_confirm_cycles": 2,
  "autopilot_green_phase_max_extra_deals": 2
}
```

What that means in practice:

- Moonwalker first looks at the last 30 days of closed trades and builds a
  baseline for how many profitable trades normally close per hour.
- Then it keeps looking at the last 60 minutes and compares recent profitable
  closes to that baseline.
- It repeats that analysis every configured evaluation interval. By default,
  this means every `60` seconds.
- To activate Green Phase, the recent profitable-close speed must be at least
  `1.5x` the baseline.
- At least `80%` of the closes in that recent window must be profitable.
- The condition must stay true for 2 consecutive evaluation runs before Green
  Phase actually activates.

How the timing works:

- `autopilot_green_phase_window_minutes` is the size of the lookback window.
  In this example, every check looks back over the last `60` minutes.
- `autopilot_green_phase_eval_interval_sec` is how often that check runs. In
  the default setup, it runs every `60` seconds.
- `autopilot_green_phase_confirm_cycles = 2` means the enter condition must be
  true on `2` checks in a row. With a `60` second evaluation interval, that is
  roughly `2` minutes of confirmation.
- `autopilot_green_phase_release_cycles` works the same way for switching Green
  Phase off again.

Illustrative activation example:

- Assume the 30-day baseline is `1` profitable closed trade per hour.
- With `autopilot_green_phase_speed_multiplier = 1.5`, the recent window must
  reach at least `1.5` profitable closes per hour.
- Because the window is 60 minutes in this example, that means Moonwalker needs
  about `2` profitable closed trades within the last hour.
- With `autopilot_green_phase_min_profitable_close_ratio = 0.8`, those recent
  closes must also be mostly positive. For example:
  `2` profitable and `0` losing closes works, and `4` profitable with `1`
  losing close also works.
- If those conditions remain true for 2 checks in a row, and the checks happen
  every `60` seconds, Green Phase can turn on after roughly `2` minutes and
  temporarily add up to 2 extra deals, as long as the capital guardrails still
  allow it.

This example is illustrative. The real trigger always depends on your own
historical baseline from `ClosedTrades`, so the exact number of profitable
closes needed can be higher or lower in your setup.

The baseline is built from `ClosedTrades`, not from raw incoming signals. This
keeps the feature tied to realized trade flow instead of noisy signal bursts.

Green Phase only adjusts entry capacity in the current implementation:

- It can increase effective `max_bots`.
- It does not change TP, SL, or SL timeout.
- It does not replace normal Autopilot `low` / `medium` / `high` mode logic.

Before any extra deals are allowed, the service applies capital guardrails:

- It blocks expansion when locked funds are already above
  `autopilot_green_phase_max_locked_fund_percent`.
- It estimates remaining safety-order reserve for existing open trades.
- It requires enough free quote balance to cover that reserve plus the proposed
  additional deals.

This means Green Phase is intentionally conservative: market momentum alone is
not enough to open more deals unless capital protection still looks safe.

## TP Spike Confirmation

TP spike confirmation adds a debounce layer to normal take-profit exits. When
enabled, a trade is not sold immediately on the first price print above TP.
Instead, Moonwalker waits until the move remains valid for the configured time
window and, optionally, for a minimum number of ticker updates.

- `tp_spike_confirm_seconds` is the primary time-based filter.
- `tp_spike_confirm_ticks` is an optional extra filter.
- Stop-loss exits are not delayed by this feature.

This helps avoid selling into wick spikes that revert before the actual sell
order is placed.

## Proactive TP Limit Arming

When `sell_order_type` is `limit` and `tp_limit_prearm_enabled` is true,
Moonwalker can place a standing limit sell at the exact TP price before the
ticker reaches TP. The arming threshold is controlled by
`tp_limit_prearm_margin_percent`.

This path is intentionally limited to static TP exits:

- `trailing_tp` must be disabled.
- `tp_strategy` must be disabled.
- `tp_spike_confirm_enabled` must be disabled.

The config UI warns when TP limit pre-arm is enabled while trailing TP or TP
spike confirmation is already active.

Those modes need the bot to decide at trigger time. A resting exchange order
would bypass that decision and could fill on a wick.

Moonwalker persists the armed order id on the open trade, reconciles fills on
later ticker updates, cancels the order before safety/manual buys that change
the position, and cancels/replaces it when the TP price or amount changes.
If the remaining position cannot meet the exchange minimum order value when a
proactive order is armed, Moonwalker moves that remainder to Unsellable instead
of retrying the same automatic exit on later ticker updates.

## Limit Sell Timeout And Fallback

When `sell_order_type` is set to `limit`, Moonwalker places a limit sell and
waits for up to `limit_sell_timeout_sec` seconds.

If the order is not filled in time and `limit_sell_fallback_to_market` is
enabled, the bot may fall back to a market sell. That fallback is guarded:

- if TP was the reason for the sell and `tp_floor_live_price_fallback` is
  disabled (default), the fallback is skipped and the trade remains open: a
  market order cannot guarantee the TP floor, so Moonwalker waits for a later
  ticker update instead of risking an exit below it
- if `tp_floor_live_price_fallback` is enabled, Moonwalker checks that the
  live price is still at or above the allowed fallback floor before sending
  the market order
- if the price has already dropped back below that floor (or cannot be
  determined), the market fallback is skipped and the trade remains open

This protection is meant to reduce exits at a loss after short-lived spikes.
On thin order books (for example demo/testnet mode) a TP limit sell may never
fill while the price hovers around the floor; enabling
`tp_floor_live_price_fallback` lets such exits complete at market while the
live price still respects the floor.

If an active limit sell leaves a remainder below the exchange minimum order
value, Moonwalker records that remainder as Unsellable instead of retrying the
same TP exit. This also applies when the TP market-fallback price guard would
otherwise keep the remainder open; no market order is sent below that guard.

Non-TP engine exits (stop loss, trailing take profit, autopilot timeout) that
time out or fail to place on the limit leg are additionally checked by the
[Exit Price Guard](#exit-price-guard) right before the market fallback is sent.

## Exit Price Guard

Exit decisions are evaluated on the trigger price from the ticker stream,
which can be stale when the stream has been silent. The exit price guard
prevents a stale trigger from executing a losing market sell. It fetches one
live exchange price (the best bid — the price an immediate market sell would
realize) at two moments only, and compares it against the price bounds that
keep the selected exit justified:

- **Before an automatic market sell** (any sell reason, `sell_order_type` is
  `market`). If the fresh bid still justifies the exit, the sell proceeds and
  the fresh price replaces the trigger price in the sell payload and in the
  displayed trade price. Otherwise the sell is aborted and the trade remains
  open for the next ticker event.
- **Before a market fallback after a limit sell timeout or placement failure**
  (stop loss, trailing take profit, autopilot timeout). If the fresh bid no
  longer justifies the exit, the fallback is skipped and the remaining
  position stays open. TP exits keep the existing
  [`tp_floor_live_price_fallback`](#limit-sell-timeout-and-fallback) behavior
  unchanged, and manual operator sells are never gated.

The per-reason bounds are computed by the engine at decision time:

| Sell reason           | Fresh bid must satisfy                          |
|-----------------------|-------------------------------------------------|
| `take_profit`         | be at or above the TP price                      |
| `trailing_take_profit`| be at or above the price where PnL equals `take_profit - trailing_tp` |
| `autopilot_timeout`   | be at or above the price where PnL equals `-abs(stop_loss)` |
| `stop_loss`           | be at or below the stop-loss price               |

The guard is always on and has no configuration keys. When the price fetch
fails or returns an unusable value, the guard fails closed: the market sell or
fallback is skipped and the trade remains open.

Known limitations:

- On a silent stream with a real market move, the frozen stream view never
  triggers a new exit (for example a stop loss that only the fresh price
  would show). The guard prevents selling into the move but cannot discover
  new breaches; stream reconnection by the watcher watchdog is the recovery
  path.
- Time-based exits (autopilot timeout) on a quiet or flat stream fire on the
  next ticker event, not on a calendar schedule.
- The guard verifies the bid at decision time; slippage after the order is
  sent is not bounded by it.

In `watcher_ohlcv` mode the same guard applies: an exit decision derived from
a candle close is verified against the live bid before a market order is sent.

Exchange API load stays event-correlated: zero calls in steady state, one
`fetch_ticker` per automatic market sell and per non-TP limit-timeout market
fallback (bounded by the standard ticker-fetch retry behavior).
