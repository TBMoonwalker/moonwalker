# Exchange service and placement guarantees

`Exchange` (backend/service/orders/exchange/transport.py) is the single
CCXT-async facade every part of Moonwalker uses for market data, balances, and
order placement. It
composes specialized managers (client, balance, buy, sell, limit-order,
limit-sell, order lookup, risk, capabilities, contexts, helpers) so that both
trading modes share one crash-safe execution surface. This reference documents
the client lifecycle, the fail-closed placement capability rule, the order
identity scheme, lookup semantics, price rules, and the retry/error budgets.

The organizational ownership map lives in
[development](development.md#shared-order-execution-ownership); exchange
recovery quirks (Bybit clock sync, EU price bands, IOC acknowledgements) are
in [operations](operations.md). For what happens after a submission, see the
[placement recovery reference](reference-placement-recovery.md).

## Client lifecycle and market cache

- `ExchangeClientManager` fingerprints the runtime connection config
  (exchange, market, credentials context, sandbox, demo) and rebuilds the CCXT
  client when any of it changes.
- Markets load with a **300-second TTL** cache. A missing symbol triggers one
  market refresh before giving up.
- **Bybit clock sync**: `load_time_difference` runs before authenticated
  metadata (CCXT fetches signed currency metadata before `fetch_markets`, where
  its automatic clock adjustment normally runs). A single `InvalidNonce`
  rejection resyncs the clock and retries metadata once. Non-Bybit nonce
  failures are not retried. A failed refresh never marks the cache fresh;
  concurrent expired refreshes share one clock sync.
- **Demo vs sandbox**: dry run uses the exchange's supported demo environment
  (`enableDemoTrading`); the `sandbox` flag applies only when not dry-run.
  Accumulation preflighted orders never fall back from demo to live.
  `exchange_hostname` overrides the API endpoint.

## Placement capabilities: fail closed

Only exchanges with **verified reconciliation guarantees** may place live
orders. `ExchangePlacementCapabilities` requires all five:

1. `stable_client_order_id` — the exchange honors a client-supplied order id.
2. `lookup_by_client_order_id` — orders can be found by that id.
3. `lookup_by_exchange_order_id` — orders can be found by exchange id.
4. `order_history` — terminal orders remain queryable.
5. `deterministic_cancellation` — cancellation behavior is predictable.

Currently verified: **binance, bybit, bybiteu** (spot; market and limit
order types). Bybit venues additionally match `orderLinkId` across the open,
closed, and cancelled order lists. Any other configured exchange raises
`UnsupportedExchangeCapability` at placement time — Moonwalker will not place
an order whose unknown acceptance it cannot resolve. A missing exchange id is
treated as no-client configuration (allowed); an unsupported one fails closed.

## Order identity

Every submission carries a client order id derived from the durable operation
id: `mw-<sha256(operation_id)[:28]>`. The operation id itself comes from the
client `X-Moonwalker-Operation-Id` header, a generated UUID, or a deterministic
derived id for compensations/fallbacks. Identity belongs to an execution
**scope** — a server-owned fingerprint of the client configuration — checked
before any lookup or replay (see
[placement recovery](reference-placement-recovery.md#actions-and-identity)).

## Three-state order lookup

`ExchangeOrderLookupStatus` deliberately separates two different facts:

| Status | Meaning | Recovery consequence |
| --- | --- | --- |
| `FOUND` | The order exists; evidence attached. | Resolve from evidence. |
| `NOT_FOUND` | The exchange positively proves the order is absent. | The submission never landed; safe to treat as rejected. |
| `UNAVAILABLE` | The exchange could not be reached or queried. | Quarantine; never assume absence. |

Any failed order-list query yields `UNAVAILABLE`. Bybit matches `orderLinkId`
in the raw `info` as well. A requested `amount` echoed in an acknowledgement is
not execution evidence, and duplicate execution identities are rejected.

## Evidence-based execution accounting

Submissions return an `ExchangeOrderReport` with exact `Decimal` filled
quantity, cost, and fees — never guessed values
(`canonical_decimal` / `decimal_evidence` contracts). Two failure classes are
typed apart:

- `ExchangeSubmissionIndeterminate` — transport was lost after submission was
  claimed; the order **may have been accepted**. Resolve by lookup only.
- `ExchangePostSubmissionFailure` — the exchange accepted the order but local
  finalization failed. The fill is real; complete the accounting.

The submit-once managers (`orders.py`: `ExchangeBuyManager`,
`ExchangeSellManager`) perform **no retry, cancellation, or accounting**:
callers journal uncertainty when transport fails after claiming submission.

## Price rules: executable side, never stale last

Executable-side fetches (ask for buys, bid for sells) **never fall back to the
last trade** — a stale last can mislead exactly the guards that protect against
unexecutable prices — and retry like a missing price instead
(`_get_price_for_symbol`, 10 attempts × 2 s). Default callers that only need
an indication may use last. `prefer_ask` / `prefer_bid` selects the side.

## Precision and minimum notional

- Amount and price precision are rounded to exchange step sizes; capped buys
  truncate rather than round up.
- Minimum notional resolves from CCXT `limits.cost.min` plus Binance-style
  `MIN_NOTIONAL` / `NOTIONAL` filters, honoring market-order flags. An amount
  whose precision lands below the minimum is rejected before submission.
- Bybit EU price-band ceiling is fetched with staleness validation
  (retCode 170193 detection); `get_spot_buy_ceiling` caps recovery buys.

## Balances

`ExchangeBalanceManager` caches balances with a **2-second TTL** by default
(the statistics stream exchange uses 5 s to match its fan-out interval). A
forced asset read bypasses the shared cache **without modifying it**, so a slow
recovery request does not hold up ordinary balance consumers. Transient fetch
failures retry 3 attempts. On a connected refresh, a change to the deep-copied
`free` or `used` snapshot publishes once through the injected
`BalanceNotifier` after the cache update; cache hits, unchanged balances and
disconnected refreshes stay silent. Callers outside orders inject the
accumulation input notifier, so the exchange package never imports a mode
engine.

## History fetches and retry budgets

- `get_history_for_symbol` / `get_history_for_symbol_batched` page OHLCV
  history (page size 1000, 0.5 s page delay, 20,000-candle cap) with a
  **consecutive-error budget of 5**: paging stops after 5 consecutive errors
  but recovers within budget. The `until` bound is respected and candles are
  filtered.
- Price/ticker/trade fetches retry 10 × 2 s; amount resolution retries
  10 × 1 s.
- Capped recovery buys use an IOC limit at the max price; an unfilled capped
  buy is never finalized, and a cancel failure on it stays pending
  (`ExchangeSubmissionIndeterminate`). Bybit IOC acknowledgements resolve by
  ≤3 reads in 5 s without resubmission.

## Limit-sell lifecycle

Limit sells follow their own durable path
(`orders/exchange/orders.py`, `dca/sell_fallback.py` — the
DCA-internal `DurableSellFallback`, used only by `dca/order_lifecycle.py`):

- An accepted-without-id limit order stays pending.
- A below-minimum-notional remainder either falls back to market (a durable
  child with a derived identity) or becomes unsellable dust.
- Cancel-timeout quantity consistency (`filled + remaining ≈ submitted` within
  a precision-derived tolerance) gates the market fallback.
- A fill during cancel is finalized without fallback; a missing-id limit sell
  never submits a market fallback; an indeterminate market fallback blocks the
  parent retry.

## Related

- [Placement recovery reference](reference-placement-recovery.md) — the journal above this layer.
- [Market data flow](explanation-market-data.md) — how the watcher consumes market data.
- [Diagnose market data](howto-diagnose-market-data.md) — history troubleshooting.
- [Operations: Bybit specifics](operations.md) — clock sync, EU price bands, IOC acks.
- [Development: shared order execution ownership](development.md#shared-order-execution-ownership).