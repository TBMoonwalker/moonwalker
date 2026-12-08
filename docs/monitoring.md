# Monitoring Documentation

## Overview
Moonwalker monitoring sends Telegram messages for executed trades and risk
events:
- `trade.buy`
- `trade.sell`
- `trade.unsellable_notional` (a remainder was verified unsellable and
  archived; sent once per event)
- `risk.delisting` (an open trade's symbol has a delisting/inactive-market
  event; sent once per event)
- `risk.delisting_unavailable` (the delisting evidence source is unavailable
  beyond its stale window; sent once per event)

Both classic DCA trade finalization and accumulation fill settlement emit these
events through the shared `MonitoringService`; there is one send path for both
trading modes. Accumulation custody ledger flips emit through the same service,
gate and message format as `accumulation.custody.latched` (detection),
`.returned` (deposit return), `.reverted` (reverted or cancelled move),
`.cleared` (fee-residual clearing), `.reconciliation_absorbed` (venue evidence
reproduced the declared total) and `.cross_check` (balance backstop mismatch).

The implementation uses [Telethon](https://docs.telethon.dev/en/stable/).

## Configuration Keys
Configure these keys in Configuration's `Operator alerts` section or via
API:

| Key | Type | Required | Description |
| --- | --- | --- | --- |
| `monitoring_enabled` | `bool` | yes | Enables trade notifications for buy/sell executions. |
| `monitoring_telegram_api_id` | `int` | yes | Telegram API ID from [my.telegram.org](https://my.telegram.org). |
| `monitoring_telegram_api_hash` | `string` | yes | Telegram API hash from [my.telegram.org](https://my.telegram.org). |
| `monitoring_telegram_bot_token` | `string` | yes | Bot token from BotFather. |
| `monitoring_telegram_chat_id` | `string` | yes | Target chat/channel/user id (e.g. `123456789`, `-100...`, `@channel_name`). |
| `monitoring_timeout_sec` | `int` | no | Send timeout per attempt. Default: `5`. |
| `monitoring_retry_count` | `int` | no | Retry attempts after a failed send. Default: `1`. |

Notes:
- `monitoring_timeout_sec` is clamped to a minimum of `1`.
- `monitoring_retry_count` is clamped to a minimum of `0`.

## How Notifications Are Triggered
1. A buy or sell order is executed, or an accumulation custody ledger flip
   commits.
2. Moonwalker calls the monitoring service with the event payload.
3. If `monitoring_enabled` is `true`, a Telegram message is sent.

No extra filters are applied for notional size or dry-run mode.

## Telegram Message Format
Messages are sent in HTML parse mode for readability and include:
- Event title (the event type, e.g. `Moonwalker trade.buy` or
  `Moonwalker accumulation.custody.latched`)
- Exchange
- Symbol
- Side
- Dry-run status
- Full payload in a formatted `<pre>` block

All dynamic values are escaped before sending.

## Test Telegram From UI
Use **Utilities -> Test Telegram**.

Behavior:
- Endpoint: `POST /monitoring/test`
- Sends a test Telegram message immediately.
- Works even when `monitoring_enabled` is `false`.
- Returns HTTP `200` on success, `400` on validation/send failure.

## Valid `monitoring_telegram_chat_id` Inputs
Moonwalker normalizes several Telethon-compatible target formats:
- Numeric IDs (`123456789`, `-1001234567890`)
- Username (`@my_channel`)
- Telegram URL (`https://t.me/my_channel`)

## Failure and Retry Behavior
- Missing required Telegram credentials causes the send attempt to fail.
- On send errors, Moonwalker retries based on `monitoring_retry_count`.
- Monitoring errors are logged to `logs/monitoring.log`.

## Minimum Supported Version Baseline
The dashboard reports the installation's minimum-supported-version (MSV)
baseline:

- Endpoint: `GET /monitoring/msv`
- The response carries the minimum supported version, the floor config
  migration marker, the baseline status, and an operator-facing summary.
- Baseline status is one of:
  - `supported` — the floor config migration marker is present. Earlier
    software could write that marker automatically, so it does not prove that
    legacy data was converted.
  - `unsupported` — the floor marker is missing and schema history or legacy
    trade-mode keys are present; the response includes upgrade guidance.
  - `fresh` — no schema history or legacy trade-mode keys; treated as supported.
  - `unknown` — the startup preflight has not established a baseline yet.
- The startup preflight is report-only: it never blocks startup and never
  mutates a ledger. See [operations](operations.md#minimum-supported-version)
  for the floor rationale and the pre-floor upgrade path.

## Monitoring Page Logs
The Monitoring page also exposes a read-only live log viewer for selected
allowlisted backend log files.

Behavior:
- Endpoint list: `GET /monitoring/logs`
- Endpoint batches: `GET /monitoring/logs/{source}`
- Transport: polling over HTTP, not WebSocket
- The UI polls for newer complete lines and can request older lines when you
  scroll to the top of the log panel.
- Polling runs only while the panel is active and unpaused: it stops when you
  pause the panel or navigate to another page, and resumes when the panel
  becomes active again.

Supported query parameters for `GET /monitoring/logs/{source}`:
- `limit`: max lines to return per request, capped server-side
- `cursor`: fetch newer complete lines after the previous cursor
- `before`: fetch older lines before the current oldest cursor

Notes:
- Only allowlisted sources are exposed to the frontend.
- Missing log files return an empty payload with `available: false`.
- If a log file rotates or truncates while the page is open, the response sets
  `rotated: true` so the UI can reset to the latest available lines.
- The selected current log file can be downloaded from the Monitoring page
  through `GET /monitoring/logs/{source}/download`.

## Example API Payload (Test)
```json
{
  "monitoring_telegram_api_id": 1234567,
  "monitoring_telegram_api_hash": "0123456789abcdef0123456789abcdef",
  "monitoring_telegram_bot_token": "123456:ABCDEF...",
  "monitoring_telegram_chat_id": "-1001234567890",
  "monitoring_timeout_sec": 5,
  "monitoring_retry_count": 1
}
```
