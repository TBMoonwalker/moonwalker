# Backend architecture: the map of Moonwalker's Python side

This is the top-down map of the backend: the layers, the packages that own
each concern, where the weight and the coupling actually sit, and the seams a
change should move through. It is deliberately a **map, not a manual** — each
subsystem links to its maintained explanation or reference instead of repeating
it. Start here to find the owner of a change, then follow the link for the
behavior you must preserve.

Numbers in this doc are a baseline measured at commit
`ce126ad9f2d697f5b04bf2f8186da1faa8d47648` (branch `feature/prepare-refactoring`)
by an AST scan of `backend/` (no application import): 223 source modules /
73,393 LOC, 179 test modules / 84,302 LOC, 352 classes, 970 top-level
functions, and 108 top-level `service/*.py` files. Source counts exclude
`backend/tests/`; the test counts are measured from it. Re-measure before
trusting a specific count after large changes; the method is recorded under
[Reproducing the baseline](#reproducing-the-baseline).

## The layered map

```
          operator (REST/WS clients)                signals/ (ASAP, SymSignals,
                        |                            CSV, WebSocket plugins)
                        |                                  |
              controller/  (REST + WebSocket         signal admission: plugins
               endpoints, 14 modules;                call service-layer
               resolves services via                admission directly —
               runtime proxies)                     no controller hop
                        |                                  |
                        +----------------+-----------------+
                                         |
                    service/runtime_services.py  +  app.py lifespan
                    (startup order, task supervision, shutdown;
                     placement recovery reconciles intents and the
                     accumulation runtime recovers here at startup,
                     before controllers serve)
                                         |
        +--------------------------------+--------------------------------+
        |                                |                                |
  service/dca/                   service/accumulation/               service/orders/
  (Dynamic DCA engine,           (accumulation holdings               (placement durability +
   17 modules, 10.3k)             lifecycle, 48 mods, 17k)            exchange transport;
        |                                |                             Wave 1 packages)
        |                                |                       + 2 flat
        |                                |                       service/*.py
        |                                |                       (...)
        |                                |                       + service/trading/
        |                                |                         (stdlib-only leaf,
        |                                |                          lazy public surface)
        |                                |                       + service/config/
        |                                |                         (Phase 5a package,
        |                                |                          lazy public surface)
        |                                |                       + service/marketdata/
        |                                |                         (Phase 5b package,
        |                                |                          lazy public surface)
        |                                |                       + service/signals/
        |                                |                         (Phase 5c package,
        |                                |                          lazy public surface)
        |                                |                       + service/strategies/
        |                                |                         (Phase 5d package,
        |                                |                          lazy public surface)
        |                                |                       + service/ledger/
        |                                |                         (Phase 5e package,
        |                                |                          lazy public surface)
        |                                |                       + service/orchestration/
        |                                |                         (Phase 5f package,
        |                                |                          lazy public surface)
        |                                |                       + service/autopilot/
        |                                |                         (Phase 5g package,
        |                                |                          lazy public surface)
        |                                |                       + service/analytics/
        |                                |                         (Phase 5h package,
        |                                |                          lazy public surface)
        |                                |                       + service/operations/
        |                                |                         (Phase 5i package,
        |                                |                          lazy public surface)
        |                                |                       + service/infra/
        |                                |                         (Phase 5j package,
        |                                |                          lazy public surface)
        +-------- PlacementWorkflow + shared orders/exchange transport --------+
                                         |
                                  model/  (Tortoise ORM, 24 modules)
                                         |
                                     SQLite
   cross-cutting: helper/ (logging, cache, datetime, async)
```

Read it top-down: operator traffic feeds the **controller** layer, which
resolves business services through runtime proxies; signal plugins bypass the
controllers and push trade signals straight into service-layer admission. The
**service** layer is where the two trade-mode engines and the shared execution
machinery live; everything persists through **model/** (Tortoise ORM over
SQLite). Startup recovery is a lifespan step, not a request path: `app.py`
reconciles placement intents and recovers the accumulation runtime before
controllers serve. `helper/` is cross-cutting (logging, caching, datetime,
async).

## The layers

### Entry: `app.py` + `runtime_services.py`

`app.py` (776 LOC) is the Litestar entrypoint: it builds the app, owns the
lifespan (startup order, supervised background tasks, shutdown), and wires the
signal plugins, watcher, and housekeeper. `service/runtime_services.py`
constructs the service graph and hands controllers runtime proxies, so
controllers depend on service *seams*, not concrete wiring. This is the
**runtime ownership** that the static import graph cannot show — startup order,
cancellation, and construction-time shared state (for example `Watcher`
publishing shared state at construction) determine which seams can move safely.

### `controller/` — 14 modules, 3,097 LOC

REST and WebSocket endpoints. Each module is a thin adapter over services:
`orders`, `trades`, `accumulation`, `config`, `strategies`, `statistics`,
`analytics`, `backtest`, `data`, `monitoring`, `autopilot_memory`,
`responses` (shared response shapes), and `frontend` (static/SPA delivery and
the staging check). Controllers resolve services through the runtime proxies;
they do not own business logic.

### `service/` — the business-logic layer

This is where the weight is, and it is split fourteen ways:

- **`service/dca/`** (17 modules, 10,292 LOC) — the Dynamic DCA engine:
  `engine.py` (decision engine), `order_lifecycle.py` (execution lifecycle),
  `finalization.py` (persistence + closed-trade stats), and the limit /
  fallback / sell-policy / dust modules, including `sell_fallback.py` (the
  durable limit-to-market fallback, internal to DCA and used only by
  `order_lifecycle.py`; moved here in Phase 5 closeout). See
  [How a ticker becomes a DCA order](explanation-dca-trading.md).
- **`service/accumulation/`** (48 modules, 16,991 LOC) — the accumulation
  holdings lifecycle: `runtime.py` (orchestration), `custody.py`, `entry.py`,
  `execution.py`, `accounting.py`, `performance.py`, `dust.py`, `exchange.py`
  (the mode's exchange adapter). See
  [Why accumulation has its own lifecycle](explanation-accumulation-lifecycle.md)
  and the [accumulation reference](accumulation.md).
- **`service/orders/`** — the shared order machinery, packaged by backend
  refactor Wave 1 (2026-12-19), Phase 3a (2026-12-20), Phase 3b
  (2026-12-20) and Phase 3c (2026-12-20), with the four exchange order
  managers consolidated into `exchange/orders.py` in Phase 6a, the three
  lifecycle contract modules consolidated into `contracts/lifecycle.py` in
  Phase 6b, the order flow helpers consolidated into
  `contracts/flow.py` (with the dependency-free symbol normalizer in
  `contracts/symbols.py`) in Phase 6c, and the persistence records and
  transactional write helpers consolidated into `contracts/persistence.py`
  in Phase 6d:
  `placement/` (the durable intent journal, workflow, reconciliation,
  recovery, and repair), `exchange/` (`transport.py` — the `Exchange`
  facade — plus `orders.py`, holding `ExchangeBuyManager`,
  `ExchangeSellManager`, `ExchangeLimitOrderManager` and
  `ExchangeLimitSellManager`, and the evidence types), `contracts/`
   (the mode-neutral lifecycle
  mutation/snapshot/routing vocabulary, the order flow helpers in `flow.py`
  (requests, intents, payloads and close context) and the symbol normalizer
  in `symbols.py`, mutation results, and `persistence.py` (the persistence
  records and transactional write helpers binding order writes to the
  trade ledger)), `admission/` (the global capital budget
  and its pure calculation logic, the shared trading-pause controls, and the
  delisting protection gate), and the package root (the shared manual-order
  service, the maintenance barrier that drains order work for destructive
  maintenance, and the Telegram trade-monitoring service). The package
  carries a lazy public surface
  (`from service.orders import PlacementWorkflow`); deep paths serve
  internal arrows, tests, and guards, and the one-way placement → exchange,
  admission → contracts, and capital_budget → capital_budget_logic arrows
  are guard-tested. See the
  [backend target architecture](designs/backend-target-architecture.md).
- **`service/trading/`** — the shared trading vocabulary, packaged by backend
  refactor Phase 2 (2026-12-20): lifecycle states, order intents, calculations
  (including recovery-sizing policy and ATR-interval resolution), and
  trade-mode configuration errors in a stdlib-only leaf with a lazy public
  surface (`from service.trading import ...`). It imports no other
  first-party context, and it is the only service context `model/` may import.
  See the [backend target architecture](designs/backend-target-architecture.md).
- **`service/config/`** — the DB-persisted configuration context, packaged by
  backend refactor Phase 5a: `settings` (`Config` singleton, helpers), `contract` (high-risk field contract),
  `views` (typed runtime views), `persistence` (persist decisions and the
  runtime store, consolidated from two flat modules), `redaction` (secret
  masking and restoration), and `migrations` (versioned config migrations),
  with a lazy public surface (`from service.config import ...`). Members
  import siblings directly; production code outside the context uses only the
  public surface. Phase 6i moved the entry-mode input checks (read-only
  `accumulation_available`, the strategy-pin and `trade_mode` type tags)
  into `service/accumulation/config.py`, exposed through a lazy
  `service.accumulation` surface; `Config` retains generic parsing,
  storage, revisions, cache and notifications. Phase 6j moved the
  `signal_settings` write-time type check into
  `service/signals/settings.py` (`serialize_typed_signal_settings`,
  exposed through the lazy `service.signals` surface), keeping the
  exact-key dispatch after the persistence decision so clearing values
  bypass the tag check; `Config` keeps generic serialization for all
  other keys. Phase 6k moved runtime-metadata discovery out of `Config`:
  the supported public built-in strategy list now comes from
  `service.strategies.get_supported_public_builtin_strategies` and the
  signal-plugin file list from
  `service.signals.discover_signal_plugins`, both called through their
  lazy public surfaces before one metadata write on full and keyed
  loads (no separate strategy serializer was found — string-typed
  dictionaries and lists keep using generic JSON storage). Phase 6l moved
  the pure `resolve_recovery_atr_timeframe` helper into
  `service/trading/recovery_sizing.py`, so `config/views.py` resolves the
  ATR interval through the lazy `service.trading` surface and no longer
  imports DCA (DCA re-exports the same function object; the three
  DCA → `config` reads remain). See the
  [backend target architecture](designs/backend-target-architecture.md).
- **`service/marketdata/`** — the market-data context, packaged by backend
  refactor Phase 5b and consolidated in Phases 6e and 6f: `data` (OHLCV and
  listings access, chart payloads and resampling, and history backfill
  planning with the completed-window cache), `data_timeframes` (window
  math, retained as the standard-library-only leaf so resolving
  `timeframe_to_seconds` loads no pandas, models or exchange transport),
  `indicators` (shared indicator values), `enrichment` (CoinMarketCap rank
  cache, all-time-high caching, and external-volume parsing), and
  `housekeeper` (ticker retention).
  `live_candles.py`, seeded by the Phase 5 prerequisite, is the live-candle
  snapshot seam (`get_live_candle_snapshot`, `bind_live_candle_reader`,
  `unbind_live_candle_reader`), bound by `app.py` to
  `Watcher.get_live_candle_snapshot` so chart data (`marketdata/data.py`)
  and replay archives (`analytics/replay.py`) read the watcher's live candle
  without importing orchestration. The package carries a lazy public
  surface (`from service.marketdata import ...`); production code outside
  the context uses only the public surface, while member modules import
  siblings through deep paths and tests use deep paths. See the
  [backend target architecture](designs/backend-target-architecture.md).
- **`service/signals/`** — the signal-intake context, packaged by
  backend refactor Phase 5c: `runner` (plugin loading/supervision),
  `admission` (capacity, pause, trust ranking, entry sizing, and the
  shared `pending_admission_boundary()` lock for accumulation entry),
  `settings` (the versioned `signal_settings` contract, including the
  typed write helper `Config` calls for persisted updates), `discovery`
  (the standard-library-only `backend/signals/` plugin-file scan,
  independent of `runner`), `csv_import`
  (CSV trade import), and `filter` (allow/deny and volume checks, also
  used by manual orders). The package carries a lazy public surface
  (`from service.signals import ...`); production code outside the
  context uses only the public surface, while member modules import
  siblings directly and tests use deep paths. The four plugins stay
  under `backend/signals/` and load dynamically via
  `signals.<signal_name>`. See the
  [backend target architecture](designs/backend-target-architecture.md).
- **`service/strategies/`** — the Strategy Builder context, packaged by
  backend refactor Phase 5d: `catalog` (built-in specs, node palette,
  schema version), `capability` (supported strategies and required
  indicators, including the public built-in selection `Config` reads
  for runtime metadata), `ir` (pure graph validation), `conditions` (shared causal
  condition graphs), `runtime` (version selection and evaluation),
  `persistence` (versioned storage, seeding, promotion), `charts`
  (chart indicator series), and `presets` (the accumulation preset
  bridge to `accumulation.strategy`). The package carries a lazy public
  surface (`from service.strategies import ...`); production code
  outside the context uses only the public surface, while member
  modules import siblings directly and tests use deep paths. See the
  [backend target architecture](designs/backend-target-architecture.md)
  and the [Strategy Builder guide](strategies.md).
- **`service/ledger/`** — the trade-ledger context, packaged by backend
  refactor Phase 5e: `trades` (trade queries/pagination, SQLite retry and
  cache invalidation) and `realized` (realized-profit selection for closed
  trades, including manual-stop valuation handling). The package carries a
  lazy public surface (`from service.ledger import ...`); production code
  outside the context uses only the public surface, while tests use deep
  paths. See the
  [backend target architecture](designs/backend-target-architecture.md)
  and the [trade ledger data model](reference-trade-ledger.md).
- **`service/orchestration/`** — the market-event → trade-action loop,
  packaged by backend refactor Phase 5f: `engine` (`Watcher` lifecycle,
  stream recovery, event consumption and accumulation notifications),
  `queue` (latest DCA payload per symbol, bounded queues and overflow
  cleanup), `runtime` (active runtime state and the active-runtime
  lookup), `candles` (live-candle merging, rollover, snapshot copying
  and dropped-symbol eviction, extracted in Phase 6q: the helpers take
  the `WatcherRuntimeState.candles` mapping, so state allocation stays
  in `runtime` and `Watcher.get_live_candle_snapshot` resolves the
  active state on every read), `history_warmup` (per-instance BTC pulse
  and active-trade
  strategy history warmup, extracted in Phase 6n: one `HistoryWarmup`
  per `Watcher` owns the BTC deduplication key and both warmup tasks,
  while scheduling order, exchange reload and startup waits stay
  driven by `engine`), `stream_health` (per-instance heartbeat state
  and stall detection, extracted in Phase 6m: one `StreamHealth` per
  `Watcher` owns the per-symbol and collective clocks, while the
  watchdog and main-loop recovery stay in `engine`), `symbol_targets`
  (per-instance target selection, extracted in Phase 6o: one
  `SymbolTargets` per `Watcher` owns the mandatory-symbol,
  normalization and composition/refresh rules, while
  `WatcherRuntimeState` remains the single source of mutable target
  state), `workers` (queue consumers, extracted in Phase 6p:
  `process_dca_queue` dispatches the newest pending payload per
  symbol to the existing DCA instance with status and config read at
  use time, and `process_ohlcv_queue`/`flush_ohlcv_buffer` batch
  closed candles into `model.Tickers` bulk writes through the SQLite
  retry helper, while queue construction, `process_events` and
  `_create_worker_task` supervision stay in `engine`), and `tasks`
  (named workers,
  restart of finished workers and per-symbol task reconciliation). The
  package carries a lazy public surface (`from service.orchestration
  import Watcher`); only the composition root (`backend/app.py`)
  imports it, while queue helpers, mutable runtime state, heartbeat
  state, history warmup, target selection, queue workers and live
  candles stay
  internal. See the
  [backend target architecture](designs/backend-target-architecture.md).
- **`service/autopilot/`** — trading-mode decisions and AI Trust,
  packaged by backend refactor Phase 5g: `mode` (mode transitions,
  thresholds and entry sizing), `mode_runtime` (shared runtime state),
  `green_phase` and `green_phase_logic` (guarded deal expansion), and
  `memory` (symbol profiles and adaptive TP), plus the internal
  `trust/` subpackage (`trust` entry enforcement and attribution,
  `analytics`, `calibration`, `provider` and `work_queue`). The
  package carries a lazy public surface (`from service.autopilot
  import ...`); production code outside the context uses only the
  public surface, while tests use deep paths. See the
  [backend target architecture](designs/backend-target-architecture.md),
  [Autopilot Memory](explanation-autopilot-memory.md) and
  [AI Trust](ai-trust.md).
- **`service/analytics/`** — reporting, backtests, and trade replay,
  packaged by backend refactor Phase 5h and consolidated by Phase 6g:
  `overview` (closed-trade analytics overview and shared trade
  aggregation), `performance` (`Statistic`: profit/uPNL aggregates and
  the uPNL timeline, plus the typed accumulation-performance reader seam
  bound by the entry layer), `backtest` (candle-by-candle DCA
  simulation), and `replay` (replay candle archives, the lifespan-owned
  `replay_repair_queue` repair queue, and replay chart indicator
  overlays). The package carries a lazy public surface
  (`from service.analytics import ...`); production code outside the
  context uses only the public surface, while member modules import
  siblings directly and tests use deep paths. `replay` keeps its
  module-level surface light — resolving the queue loads neither pandas
  nor ccxt — by importing heavy collaborators (model, config, exchange
  transport, chart helpers, strategies, ledger) inside the functions
  that use them. See the
  [backend target architecture](designs/backend-target-architecture.md)
  and the [analytics reference](reference-analytics.md).
- **`service/operations/`** — backup, restore, and log viewing,
  packaged by backend refactor Phase 5i: `backup` (export,
  read-only classification, validation and restore, including the
  legacy campaign-residue and waiting-state checks consolidated from
  `backup_vintage` in Phase 6h), and `logs` (allowlisted log
  discovery, cursor reads and downloads). The package carries a lazy
  public surface exposing only `BackupService` and `LogViewerService`
  (`from service.operations import ...`); production code outside the
  context uses only the public surface, while member modules import
  siblings directly and tests use deep paths. `logs` anchors the
  `run.log` source to `helper/logger.py`'s `REPO_ROOT`; the other 19
  sources stay under `helper.logger.LOG_DIR`. See the
  [backend target architecture](designs/backend-target-architecture.md).
- **`service/infra/`** — shared infrastructure, packaged by backend
  refactor Phase 5j: `database` (`Database` lifecycle, SQLite retries
  and transaction boundaries), `schema_migrations` (the ordered
  migration ledger runner), `msv` (minimum-supported-version
  preflight and floor marker), `sqlite_timestamps` (mixed timestamp
  normalization), `redis` (shared server lifetime and the scoped
  config channel), `websocket_fanout` (multi-client delivery and
  current-state projection), `origin_policy` (HTTP and WebSocket
  origin decisions), and `work_queue` (bounded background work, formerly
  `background_work_queue`). The package carries a lazy public surface
  (`from service.infra import ...`) exposing only the symbols
  production callers need; production code outside the context uses
  only the public surface, while member modules import siblings
  directly and tests use deep paths. `database` keeps the replay
  backfill edge into analytics; the `Database` split and backfill
  ownership review remain Phase 6. See the
  [backend target architecture](designs/backend-target-architecture.md).
- **Two flat `service/*.py` modules** — `__init__.py` and
  `runtime_services.py` (the composition root). Every other module is
  packaged: the `ai_*` prefix group moved into
  `service/autopilot/trust/` in Phase 5g, the analytics/replay
  modules into `service/analytics/` in Phase 5h, the backup and
  log-viewing modules into `service/operations/` in Phase 5i, the
  infrastructure modules into `service/infra/` in Phase 5j, and the
  durable sell fallback into `service/dca/sell_fallback.py` in Phase 5
  closeout. This flat namespace was the backend's main structural pressure
  point (see
  [Coupling and the flat namespace](#coupling-and-the-flat-namespace)); the
  orders cluster was its first packaged slice.

### `model/` — 24 modules, 1,076 LOC

Tortoise ORM models over SQLite: `opentrades`, `closedtrades`, `trades`,
`tradeexecutions`, `placementintent`, `appconfig`, `upnlhistory`, `tickers`,
`strategybuilder`, the autopilot-memory models, and the migration ledgers
(`schemamigration`, `configmigration`). The ORM layer is a widely-imported
leaf — and, notably, not a one-way leaf (see below).

### Cross-cutting: `helper/` and `signals/`

`helper/` (6 modules, 560 LOC) holds the shared foundations: `logger` (the
single log-directory anchor), `async_cache`, `async_completion`, `datetimes`,
`utils`. `signals/` (5 modules, 1,913 LOC) holds the signal plugins — `asap`,
`sym_signals`, `csv_signal`, `websocket_signal` — each implementing the
`SignalPlugin` contract (`run()` / `shutdown()`). See
[Signal admission and entry sizing](explanation-signal-admission.md) and
[signals reference](signals.md).

## The two trade modes and the shared execution boundary

Moonwalker supports two trade modes with **mode-owned accounting** over a
**shared execution substrate**. The boundary is the single most important thing
to understand before changing order behavior:

```text
signals / operator / recovery
             |
     mode authorization and accounting
       /                          \
 dca/exchange                 accumulation/exchange
       \                          /
       PlacementWorkflow + shared exchange transport
              exact execution/fee evidence
       /                          \
 DCA deal persistence         accumulation inventory
 dca/dust -> atomic archive   accumulation/dust -> exact lifecycle archive
```

- `PlacementWorkflow.begin` prepares and claims classic orders; accumulation
  retains its transactional activation/capital checks when claiming its orders.
  Once claimed, both modes use `PlacementWorkflow.submit` to journal accepted
  evidence or uncertain outcomes.
- The shared `orders/exchange/` managers own CCXT submission, precision,
  balance, fee evidence, and bounded order lookup. `ExchangeOrderReport` (in
  `orders/exchange/evidence_types.py`) owns exact cumulative fill facts.
- The common workflow does **not** choose strategies, acquire capital, or
  authorize sales. The shared layer never substitutes DCA deal accounting for
  accumulation inventory accounting.

The full ownership table and the durability/recovery contract live in
[development.md § Shared order execution ownership](development.md#shared-order-execution-ownership),
[reference-placement-recovery.md](reference-placement-recovery.md), and
[reference-exchange.md](reference-exchange.md).

## Where the weight is: key classes and hotspots

These are the largest classes by method count — the natural first candidates
when a refactor needs a seam, and the places where a change is most likely to
have blast radius:

| Class | Module | Methods | LOC | Note |
|---|---|---:|---:|---|
| `Watcher` | `service/orchestration/engine.py` | 59 | 1,248 | Most methods; publishes shared state at construction |
| `DcaOrderLifecycle` | `service/dca/order_lifecycle.py` | 57 | 4,092 | Largest module; DCA execution lifecycle |
| `Exchange` | `service/orders/exchange/transport.py` | 47 | 1,317 | Already delegates client/order work to the exchange managers |
| `Database` | `service/infra/database.py` | 46 | 2,113 | Init + schema migration + residue gates |
| `Trades` | `service/ledger/trades.py` | 41 | 1,029 | Trade queries/pagination |
| `Dca` | `service/dca/engine.py` | 37 | 1,707 | DCA decision engine |
| `Config` | `service/config/settings.py` | 29 | 770 | DB-persisted config singleton |
| `Statistic` | `service/analytics/performance.py` | 31 | 957 | Analytics/timeline |

Market data flows through the watcher into candles and tickers — see
[How market data flows](explanation-market-data.md).

## Coupling and the flat namespace

Counting, per source module, each distinct first-party import target — every
distinct (source module → imported module) pair counted once (relative imports
excluded; targets aggregated at the top-level package) — the **`service/` layer
is the coupling hub**:

| From → To | Import edges | Intra-package | → flat `service/*.py` | → other subpackages | Source modules importing |
|---|---:|---:|---:|---:|---:|
| `service/accumulation` → `service` | 298 | 193 | 104 | 0 | 45 of 48 |
| `service/dca` → `service` | 102 | 29 | 73 | 0 | 13 |
| `controller` → `service` | 52 | 0 | 39 | 12 | 11 |
| `signals` → `service` | 35 | 0 | 30 | 5 | 4 |
| `app` → `service` | 19 | 0 | 17 | 2 | 1 |

Two `from service import …` statements (one in
`service/accumulation/entry.py`, one in `controller/orders.py`) count as bare
`service` package edges — included in the edge totals but not split into the
target columns.

Split by target, the table is honest about where the pressure sits. Accumulation
and dca have no cross-subpackage edges at all; their totals are dominated by
*intra-package* imports (193 of 298 and 29 of 102) — cohesion inside the
packaged engines, not pressure on the flat namespace. The flat-target edges —
104 from accumulation and 73 from dca — are still the heaviest cross-package
coupling in the backend, and that is the quantified case for the flat namespace
being the main structural pressure point: only `dca/` and `accumulation/` are
packaged, while ~108 modules share one flat directory and are organized by name
prefix alone.

**Baseline note (2026-12-19):** backend refactor Wave 1 moved the orders
cluster (the twelve `exchange_*` modules, base `exchange.py`,
`feedback_accounting.py`, and the six `placement_*` modules) into
`service/orders/placement/` and `service/orders/exchange/` after this table
was measured. The flat-target columns predate that move: an edge like
accumulation → `placement_intents` is now accumulation →
`service.orders.placement.intents`, and the flat `service/*.py` count is ~88.
Phase 2 (2026-12-20) then moved the four shared trading modules into
`service/trading/`, bringing the flat count to 84. Phase 3a (2026-12-20)
moved the eleven order-contract and persistence modules into
`service/orders/contracts/`, bringing the flat count to 73. Phase 3b
(2026-12-20) moved the four capital/admission modules (`capital_budget`,
`capital_budget_logic`, `trading_controls`, `delisting_protection`) into
`service/orders/admission/`, bringing the flat count to 69. Phase 3c
(2026-12-20) moved the manual-order service, the maintenance barrier
(`trading_maintenance` → `maintenance`) and the monitoring service into the
`service/orders/` root, bringing the flat count to 66. Phase 5a
(2026-12-26) moved the seven flat configuration modules into
`service/config/` (six modules + lazy surface), bringing the flat count
to 59. Phase 5b (2026-12-26) moved the nine flat market-data modules into
`service/marketdata/` (10 modules + lazy surface, including the pre-existing
`live_candles.py`), bringing the flat count to 50. Phase 5c moved the five
flat signal-intake modules into `service/signals/` (5 modules + lazy
surface), bringing the flat count to 45. Phase 6k added `discovery.py`
to the package, making 6 modules. Phase 5d moved the nine flat
strategy modules into `service/strategies/` (8 modules + lazy
surface), bringing the flat count to 36. Phase 5e moved the two flat
ledger modules into `service/ledger/` (2 modules + lazy surface),
bringing the flat count to 34. Phase 5f moved the four flat watcher
modules into `service/orchestration/` (4 modules + lazy surface),
bringing the flat count to 30. Phase 6m added the internal
`stream_health.py` heartbeat module to the package, making 5 modules,
and Phase 6n added the internal `history_warmup.py` module, making 6
modules, and Phase 6o added the internal `symbol_targets.py` module,
making 7 modules, and Phase 6p added the internal `workers.py`
module, making 8 modules, and Phase 6q added the internal
`candles.py` module, making 9 modules. Phase 5g moved the ten flat
autopilot and AI Trust modules into `service/autopilot/` (5 modules
+ the internal `trust/` subpackage with 5 modules + lazy surface),
bringing the flat count to 20. Phase 5h moved the six flat analytics
and replay modules into `service/analytics/` (6 modules + lazy
surface), bringing the flat count to 14. Phase 5i moved the three flat
backup and log-viewing modules into `service/operations/` (3 modules +
lazy surface), bringing the flat count to 11. Phase 5j moved the eight
flat infrastructure modules into `service/infra/` (8 modules + lazy
surface), bringing the flat count to 3 (`__init__.py`,
`runtime_services.py`, and `sell_fallback_workflow.py`). Phase 5 closeout
moved the sell fallback into `service/dca/sell_fallback.py`, bringing the
flat count to 2 (`__init__.py` and `runtime_services.py`). Re-run the scan
before citing current coupling counts.

Two more coupling facts worth knowing before repackaging:

- **`model/` is a widely-imported leaf, not the top target.** 33 accumulation
  modules import it (mostly bare `import model`, ~one target per module);
  `controller` → `model` reaches only 2 modules.
- **The ORM dependency ran bidirectionally; Phase 2 resolved the edge.**
  `backend/model/opentrades.py` imports the `service.trading` public API
  (lifecycle vocabulary) for persisted defaults. `trading` is a stdlib-only
  leaf context and the only service context `model` may import
  (guard-tested), so the remaining repackaging cannot tighten this edge
  into a real import cycle.

## Runtime ownership (what imports do not show)

The import graph is necessary but not sufficient. Three things that decide
whether a seam is safe to move are invisible to it:

1. **Startup order and supervision** — owned by the `app.py` lifespan and
   `runtime_services.py`; controllers get services through runtime proxies.
2. **Construction-time shared state** — for example `Watcher` publishes shared
   state when it is constructed, so moving `Watcher` changes who sees that state.
3. **Transaction boundaries** — the durability/recovery contract (placement
   intents, execution journaling, reservation release) is defined by
   [reference-placement-recovery.md](reference-placement-recovery.md), and the
   crash-recovery tests (`backend/tests/test_process_crash_recovery.py`) prove
   it: after a kill between exchange acceptance and fill recording, recovery
   yields exactly one submission, one execution row, a completed intent, and a
   released reservation.

## The safety net

A change here is only as safe as the net that catches it. The backend carries
179 test modules (~84k LOC, more than 1:1 against source), a file-path-pinned
coverage ratchet (`scripts/check_coverage_thresholds.py`, 28 critical module
paths), structural guard tests (for example
`backend/tests/test_context_dependency_guards.py` and
`backend/tests/test_orders_package_guards.py`), and `cd scripts && ./ci.sh` as
the shipment gate. Behavior-preserving change is the expectation for most
backend work; the CI policy is in [AGENTS.md](../AGENTS.md).

## Where to go deeper

- [Backend target architecture: bounded contexts and the migration plan](designs/backend-target-architecture.md)
  — the approved target structure this map is migrating toward
- [How a ticker becomes a DCA order](explanation-dca-trading.md)
- [How market data flows: tickers, candles, and the watcher](explanation-market-data.md)
- [Signal admission and entry sizing](explanation-signal-admission.md)
- [Why accumulation has its own lifecycle](explanation-accumulation-lifecycle.md)
- [Autopilot Memory: how symbol trust is learned](explanation-autopilot-memory.md)
- [Developer documentation, ownership, and shared execution ownership](development.md)
- [Durable placement intents and recovery](reference-placement-recovery.md)
- [Exchange service and placement guarantees](reference-exchange.md)
- [Capital budget: admission and reservation contract](reference-capital-budget.md)
- [Trade ledger data model](reference-trade-ledger.md)
- [Accumulation mode reference](accumulation.md) · [Strategies](strategies.md) · [Signals](signals.md) · [Configuration](configuration.md)

## Reproducing the baseline

The counts above come from a one-off AST scan of `backend/` at commit
`ce126ad9`. Method: parse every `backend/**/*.py` with Python's `ast` (no
application import); LOC = physical lines; classes/methods = `ClassDef` and
function bodies. Import edges count each **distinct (source module → imported
first-party module) pair** once per source module (relative imports excluded);
a `from service import X` statement counts as one bare `service` package edge
(not resolved to submodules); edges aggregate by (source package → target
top-level package), where the source side distinguishes `service/` subpackages;
the coupling table additionally splits those edges into intra-package,
flat-target and other-subpackage groups. Source counts exclude
`backend/tests/`; the test counts are measured from it. The rule was
re-verified on 2026-12-19 by re-scan: it reproduces every recorded coupling
figure exactly (298/102/52/35/19 and the accumulation→model 33).
Re-run an equivalent scan against the commit you care about before citing a
specific number.