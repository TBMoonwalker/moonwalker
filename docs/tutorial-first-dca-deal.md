# Your first DCA deal: from signal to lifecycle

You will build a working Dynamic DCA deal in dry run: configure a minimal
instance, push a trade signal from your own local feed, watch the base order
fill, and read the deal's safety-order ladder — then see the complete
lifecycle including exits in seconds via a backtest. By the end you will know
where to look when "why didn't it trade?" happens.

## What you'll need

- A checkout of Moonwalker with [setup completed](../README.md) (Python 3.14,
  Node 26, TA-Lib).
- Exchange **demo** credentials and demo funds (dry run trades the exchange's
  supported demo environment; unsupported demo venues cannot trade and do not
  fall back to live funds).
- About 15 minutes.

## Step 1: Start the instance

```bash
./run.sh
```

Open `http://localhost:8130`. You should see the Trading Overview dashboard
with empty trade tables — the instance is running in dry run by default.

If the dashboard shows a staging error instead, `run.sh` did not stage the
frontend; follow the message and restart.

## Step 2: Configure a minimal dry-run DCA setup

Open **Control Center → Configuration** and set (key names in parentheses):

1. **Trade mode**: Dynamic DCA (`trade_mode: dynamic_dca`).
2. **Exchange**: your venue with demo credentials (`exchange`, `key`,
   `secret`, `dry_run: true`). The examples below assume Binance spot with
   quote currency USDT (`currency: USDT`).
3. **Signal**: `websocket_signal`, with `signal_settings`:

   ```json
   {
     "websocket_url": "ws://127.0.0.1:8765"
   }
   ```

   No `accepted_exchanges` means payloads must match your configured
   exchange; no `min_confidence` means the default applies.
4. **DCA**: enable (`dca: true`) and set the deal parameters:
   `base_order_size`-equivalent `bo` (e.g. `10`), `tp` (e.g. `3`), `sl`
   (e.g. `-5`), `sos` (first safety-order deviation, e.g. `2`),
   `mstc` (max safety orders, e.g. `3`), and `max_bots` (e.g. `5`).
5. **Capital**: a positive `capital_max_fund` (e.g. `1000`). Without it,
   admission fails closed.
6. Save the configuration.

The Control Center validates the high-risk fields against the shared config
contract; a red field means the value will be rejected, so fix it before
saving.

## Step 3: Run your own signal feed

Save this as `signal_feed.py` and run it with the project virtualenv
(`.venv/bin/python signal_feed.py`):

```python
"""Minimal websocket signal feed for the tutorial."""

import asyncio
import json

import websockets


async def main() -> None:
    async def handler(websocket) -> None:
        signal = {
            "signal_id": "tutorial-001",
            # Match your configured quote currency (here: USDT).
            "symbol": "BTC/USDT",
            # Must match your configured exchange id.
            "exchange": "binance",
            "decision": "take_trade",
            "confidence": 90,
        }
        await websocket.send(json.dumps(signal))
        print("Sent tutorial signal")
        # Keep the connection open; the plugin may send keepalives.
        async for _ in websocket:
            pass

    async with websockets.serve(handler, "127.0.0.1", 8765):
        print("Signal feed listening on ws://127.0.0.1:8765")
        await asyncio.Future()


asyncio.run(main())
```

Within seconds the plugin connects, the signal passes admission
(capacity, pause, denylist, history warmup), and the base order is submitted
to the demo environment. **In Trading Overview → Open trades, the deal
appears and fills.** That is your first result: signal in, position out.

If no trade appears, open `signal.log` and read the admission reason for the
symbol — every candidate gets a deterministic code (`skipped_capacity_full`,
`skipped_already_active`, `skipped_global_pause`, ...). The usual first-run
causes: a paused instance, `capital_max_fund` missing, or the symbol's quote
not matching `currency`.

## Step 4: Read the deal's lifecycle

Expand the open trade row:

- **The base order** appears in the execution history with its strategy
  identity.
- **Diagnostics** show the current price, the next safety-order trigger, and
  the required gap. Safety orders only fire when price drops below that gap
  *and* the deal's DCA strategy provides a qualifying fresh signal — reaching
  the trigger alone is not enough.
- **TP/SL prices** derive from the average entry. Note the stop-loss rule: it
  only triggers once **all** safety orders (`mstc`) are placed, so an
  underwater deal keeps receiving safety orders instead of closing at the
  worst price.

Watch over the next candles: each safety-order fill lowers the average entry
and recomputes TP. The exit stack (take profit, trailing, stop-loss, autopilot
timeout) is explained in [how a ticker becomes a DCA order](explanation-dca-trading.md).

## Step 5: See the full lifecycle in seconds

Dry-run exits depend on demo market movement, which you cannot schedule. To
watch a complete deal — entry, safety orders, and a take-profit exit — run a
backtest instead:

1. Open `/backtest`, choose the same symbol, timeframe, and strategy, and a
   window with enough candles.
2. Run it. The simulator replays candles, executes entries at the next
   candle's open, resolves intra-candle collisions TP-first, and charts every
   base order, safety order, and exit.

The backtest `stats` block uses the same KPI shape as the live analytics
overview, so what you learn here reads directly on the Statistics page. Full
guide: [run and interpret a Dynamic DCA backtest](howto-backtest-dca.md).

## What you built

A dry-run instance that admits signals from your own feed, opens DCA deals
with safety-order ladders, and enforces capital, pause, and denylist gates —
plus the habit of reading admission reason codes and deal diagnostics when
behavior surprises you.

Next steps:

- [Operating a Dynamic DCA trade](howto-operate-dca.md) — sell vs stop,
  mission pause, mutation statuses.
- [Signal admission and entry sizing](explanation-signal-admission.md) — the
  pipeline your feed just exercised.
- [Configuration reference](configuration.md) — every key you touched.
- [Safety-order sizing](dynamic-so.md) — what happens between the base order
  and the exit.