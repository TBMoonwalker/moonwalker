# Frontend architecture: views, stores, and the live-data contract

The Moonwalker dashboard is a Vue 3 + Vite + Naive UI + Pinia single-page app
served by the Litestar backend from `backend/static` and `backend/templates`.
It is a **multi-client, single-instance** surface: many browser tabs connect to
one trading runtime, and the UI never mutates trading state directly — every
action goes through a revision-checked REST endpoint, and every live number
arrives over a shared WebSocket fan-out. This explanation maps the app
structure, the readiness flow, the data contracts, and the three enforced test
layers.

For endpoint contracts see [API reference](api.md); for visual constraints see
[DESIGN.md](../DESIGN.md); for the history-loading design record see
[delta-loading](designs/delta-loading.md). Implementation:
[frontend/src](../frontend/src).

## The problem

A trading dashboard has two opposite jobs: stay **live** (prices, order status,
and statistics change continuously) and stay **safe** (an action taken against
stale state can move real money). The frontend answers the first with
WebSocket fan-out and stale-while-revalidate caches, and the second with a
config-revision header on every write and a readiness guard on every route.

## App structure

```text
main.ts
  |
router/index.ts            routes + global readiness guard
  |
views/                     6 route-level screens
  |
stores/                    6 Pinia stores (setup or options API)
  |
helpers/                   27 pure/semi-pure modules (no Vue imports)
```

### Routes and views

| Route | View | Purpose |
| --- | --- | --- |
| `/` | `TradesView` | Main dashboard: open/closed/unsellable trade tables, performance strip, uPNL chart, placement recovery card, accumulation panel. |
| `/control-center` | `ControlCenterView` | Config editor, Strategy Builder workspace, mission panel, utilities. Composed of ~12 `useControlCenter*` composables. |
| `/control-center/autopilot` | `AutopilotMemoryView` | Autopilot trust board: warm-up progress, favored/cooling symbols, event feed, entry-sizing insights. Hidden for accumulation/unknown trade modes. |
| `/backtest` | `BacktestView` | Backtest form (Dynamic DCA + Accumulation), result chart, trades table, comparison. |
| `/monitoring` | `MonitoringView` | Thin shell: WebSocket status bar + log panel. |
| `/stats` | `StatisticsView` | Analytics deep-dive: heatmaps, per-symbol and duration tables, AI Trust panels, accumulation statistics, report-mode selector. `/statistics` redirects here. |

Legacy `/config` and `/settings` redirect to the Control Center; the catch-all
redirects to `/`. `createAppRouter(history)` accepts a memory history so tests
can drive the router without a DOM.

### The readiness guard

A global `beforeEach` runs before every navigation: it loads the config
snapshot once (`useSharedConfigSnapshot().ensureFresh()`), derives runtime
readiness, and routes through `resolveControlCenterNavigation` — so a user who
navigates directly to `/control-center/autopilot` on an unconfigured instance
lands where the instance can actually serve them. A special case drops the
removed `#accumulation-controls` deep link instead of 404-ing it.

### Stores

| Store | Pattern | Role |
| --- | --- | --- |
| `analytics.ts` | setup | `load(mode?)` fetches `/analytics/overview` with a request-id race guard; full TS interface for the payload. |
| `ohlcv.ts` | options | Trivial `Map` OHLCV cache for charts. |
| `profit.ts` | setup | Per-period profit history; 5-minute in-memory TTL **plus** a `mw_profit_history` web-storage warm cache (stale-while-revalidate), deduped in-flight loads. |
| `trades.ts` | options | Row normalizers for open/closed/unsellable rows: decimal-digit detection, precision-aware formatting, unverified manual-stop nulling, accumulation dust. |
| `upnl.ts` | setup | 12-month timeline with abortable forced loads, a generation counter, `mw_upnl_overall_timeline` persistent SWR cache, and `historyVerified` gating. |
| `websocket.ts` | **factory** | `useWebSocketDataStore(wsId)` — not a singleton: each stream (trades open/closed/unsellable, statistics) gets its own state instance (raw/parsed data, status, reconnect count, freshness, generation, and the `dataGeneration` stamp of the last certified server frame). Unparseable payloads degrade to `data=null` rather than breaking the view; `setLocalData` applies client-side post-action projections without certifying the feed. |

### Helpers

The 27 `helpers/` modules are deliberately Vue-free: config form
parse/serialize/validate/rules, capital-budget preview math (parity-pinned
against the backend), trade-table formatting, replay-coverage trust rules,
order-mutation status unions, timezone handling, and more. Pure helpers are
the cheapest unit-test surface in the repo and carry most of the Vitest suite.

## The live-data contract

- **WebSocket fan-out is shared.** The backend runs one producer per stream
  per interval (5 s for dashboard streams) and fans the latest payload out to
  all subscribers; clients do not poll. `?recovery=true` subscribers get an
  uncached fresh producer that only emits post-admission results, so a stale
  cached snapshot can never overwrite refreshed data.
- **Bad frames degrade, they do not wipe.** A non-array or unparseable
  trade-stream frame keeps the last good table rows and marks the feed stale
  (the store `generation` runs ahead of `dataGeneration`); server-wide bulk
  actions such as resolve-all unsellable stay gated until a certified server
  frame re-certifies the feed.
- **Stale-while-revalidate caches.** The two persistent caches
  (`mw_profit_history`, `mw_upnl_overall_timeline`) serve the last known good
  payload instantly and refresh in the background; the server-side timeline
  cache uses a process-wide generation counter for invalidation
  ([delta-loading](designs/delta-loading.md)).
- **Writes carry revisions.** Config writes send `X-Moonwalker-Config-Revision`
  (409 on stale), order mutations may send `X-Moonwalker-Operation-Id` for
  idempotent retries, and mutation responses use the typed status union
  (`applied/deduplicated/rejected/stale/indeterminate/quarantined`) that
  [orderMutations.ts](../frontend/src/helpers/orderMutations.ts) models.

## Backend serving

[controller/frontend.py](../backend/controller/frontend.py) serves the SPA
with an explicit cache policy: index `no-cache`, hashed assets
`immutable, max-age=1y`, other static 1 h. A staging guard
(`frontend_staging_warning`) detects missing or partial `run.sh` staging and
returns an actionable HTTP 500 JSON instead of raising — Litestar masks 5xx
detail bodies, so raising would hide the message. Repo `docs/` are served at
`/docs/`.

## Test layers

`package.json` and CI enforce three layers:

| Layer | Runner | Covers |
| --- | --- | --- |
| Legacy regressions | `node --test tests/*.test.cjs` | Template-binding and regression-style checks (e.g. `backtestView.regression-1.test.cjs`). |
| Unit/integration | Vitest (`tests-vitest/`) | Stores, helpers, components (coverage ratchet enforced). |
| E2E | Playwright (`tests-e2e/`, opt-in via `MOONWALKER_RUN_E2E=1`) | Dry-run flows: accumulation, backtest (desktop + mobile), background recovery, rendered accessibility. |

`npm test` runs legacy + unit; `type-check` runs three vue-tsc projects
(app/test/node); `build` gates on type-check; `knip` detects dead code. CI
([scripts/ci.sh](../scripts/ci.sh)) runs all of them plus the coverage ratchet.

## Trade-offs

- **Shared fan-out means every client sees the same payload.** Per-tab
  filtering happens client-side; the server does not build per-client views.
- **SWR caches can show a stale number briefly.** The UI marks verification
  state (`historyVerified`) rather than hiding data; operators decide how much
  a cached number is worth.
- **The websocket store factory adds indirection.** Each stream's state is
  created per consumer instead of one global store — more setup code, but
  streams never share freshness state by accident.

## Implementation map

| Boundary | Main implementation |
| --- | --- |
| Entry, plugins, telemetry | [main.ts](../frontend/src/main.ts) |
| Routes + guard | [router/index.ts](../frontend/src/router/index.ts) |
| Theme resolution | [theme/themeStore.ts](../frontend/src/theme/themeStore.ts) |
| WS stream factory | [stores/websocket.ts](../frontend/src/stores/websocket.ts) |
| Safe storage | [helpers/safeStorage.ts](../frontend/src/helpers/safeStorage.ts) |
| Serving + staging guard | [controller/frontend.py](../backend/controller/frontend.py) |