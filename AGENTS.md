# AGENTS.md

This file provides guidance to agentic coding agents (such as Claude Code,
Codex, and OpenCode) when working with code in this repository.

## Documentation Placement

- Keep user guides, configuration/API reference, and maintained architecture or
  design explanations in the repository. Link them from `docs/README.md`.
- Store temporary agent plans, session notes, review scorecards, local audit
  reports, and handoffs under `~/.gstack/projects/TBMoonwalker-moonwalker/`.
- Before archiving a repository document, preserve its original and retain
  durable decisions and unfinished work in maintained docs or `TODOS.md`.
- Describe shipped behavior as current and label proposals explicitly. Do not
  require machine-local agent artifacts to understand or maintain the project.
- See [documentation ownership](docs/development.md) for the full policy.

## Build, Lint, and Test Commands

### CI Check (Shipment Gate)

- The full CI suite is the shipment gate, not a per-change requirement: run it
  from the scripts directory directly (`cd scripts && ./ci.sh`) when the
  `/gstack-ship` skill is used to ship — the same command its pregate runner
  executes. For quick verification between changes, use the Health Stack
  per-dimension checks below.
- `ci.sh` and `run.sh` discover the pinned Node.js (26.x)/npm (11.x) runtime
  automatically, including Homebrew-installed Node on macOS. For direct `npm`
  invocations outside those scripts, put Homebrew `node` on PATH first when it
  is not the default: `PATH="/opt/homebrew/opt/node/bin:$PATH" npm ...`
- Lock regeneration (`scripts/compile_requirements.sh`) requires `uv` (its
  pip-compile runs via `uvx`, and the final lock policy gate runs through
  `uv run --no-project`). Never run `uv run` in project context in this repo:
  it treats the tooling-only `pyproject.toml` as the project, syncs `.venv`
  from it (destroying the locked venv), and writes a `uv.lock`. Always use
  `--no-project` (or plain `uvx`).
- The **Python dependency audit** step in `ci.sh` runs a strict vulnerability
  audit of the development lock. Investigate audit failures; do not dismiss
  them as outdated-package hygiene. Run the separate outdated checks and
  classify their results under Dependency Hygiene below.
- Documentation-only changes: verify relative links, source-backed claims, and
  `git diff --check` (see [docs/development.md](docs/development.md)).

### Dependency Hygiene (Mandatory)

- Run dependency outdated checks at least weekly and before each release
  candidate:
  - Backend: `./.venv/bin/python -m pip list --outdated --format=json`
  - Frontend: `cd frontend && npm outdated --json`
- Record every update found in the task summary and classify each as patch/
  minor (safe candidate), major (needs compatibility review), or
  unsafe/unresolved (hold).
- Before updating any direct or transitive dependency, research the web for
  known vulnerabilities, malicious releases, compromised repositories or
  registries, and maintainer account incidents affecting the package and exact
  proposed version. Check official maintainer statements, registry notices,
  and security advisories; follow credible incident reports to primary sources.
- A clean vulnerability audit, a patch/minor version number, or a valid
  registry signature alone does not establish that a release is trustworthy.
  When a compromise is reported, verify the actual release artifact against
  its expected source commit and signed build provenance where available,
  inspect lifecycle hooks and reported malicious indicators, and prefer a
  verified post-incident release. Keep package lifecycle scripts disabled
  during inspection and initial installation.
- Do not install or classify a release as updateable while its involvement in
  a reported compromise remains unresolved. Record the research links, exact
  target version, verification evidence, and update/hold decision in the task
  summary.
- Apply dependency updates (only if safe) only in dedicated dependency
  PRs/changesets unless the task explicitly asks for version upgrades.
- Full procedure: [docs/dependencies.md](docs/dependencies.md) and
  [docs/howto-update-dependencies.md](docs/howto-update-dependencies.md).

### Backend (Python)

Dev-tool commands run from the stable `.venvs/dev` environment (bootstrap:
Health Stack); `./run.sh start` repoints `.venv` at the runtime-only release
venv, so runtime commands use `.venv`.

- **Run application:** `cd backend && ../.venv/bin/python app.py`
  (or use `./run.sh start`)
- **Install runtime dependencies (from repository root):**
  `./scripts/install_python_dependencies.sh "$PWD/.venv/bin/python" "$PWD/backend/requirements.txt"`
- **Install development tools (from repository root):**
  `./scripts/install_python_dependencies.sh "$PWD/.venvs/dev/bin/python" "$PWD/backend/requirements-dev.txt"`
- **Format code:** `./.venvs/dev/bin/python -m ruff format backend/`
- **Check formatting:** `./.venvs/dev/bin/python -m ruff format --check backend/`
- **Lint code:** `./.venvs/dev/bin/python -m ruff check backend/`
- **Import sort:** `./.venvs/dev/bin/python -m isort backend/` (run before Ruff
  formatting)
- **Type check:**
  `env MYPYPATH=backend ./.venvs/dev/bin/python -m mypy --config-file mypy.ini backend/`
- **Run tests:** use the isolated pytest command in the Health Stack below;
  `ci.sh` runs the full suite with coverage.

### Frontend (Vue.js)

- **Install dependencies:** `cd frontend && npm install`
- **Build:** `cd frontend && npm run build`
- **Development server:** `cd frontend && npm run dev`
- **Type check:** `cd frontend && npm run type-check`
- **Run tests:** `cd frontend && npm test` (legacy `node --test` regressions +
  Vitest units; `npm run test:coverage` enforces the coverage ratchet;
  Playwright E2E is opt-in via `npm run test:e2e` / `MOONWALKER_RUN_E2E=1`)

### Build & Run the Full Project

`./run.sh start` builds and launches everything; stop with `./run.sh stop`.
Flags: `-d|--debug`, `-t|--trace`, `-p|--port PORT` (default port 8130).
run.sh always exports `MOONWALKER_PORT` to the app it starts, so set the port
with `-p`; a directly launched backend reads `MOONWALKER_PORT` (default 8130).
The script:

1. Installs frontend dependencies (`npm ci --ignore-scripts`) and builds the
   Vue app (with low-memory build fallbacks)
2. Copies built assets to `backend/static/` and `backend/templates/` and
   verifies the staging is complete
3. Creates a runtime-only Python venv in a `.venvs/slot-a`/`slot-b` slot and
   points `.venv` at it (the previous slot stays at `.venv.previous`)
4. Installs the runtime Python dependencies, verifies the app imports, and
   starts the Litestar application in the background (logs to `run.log`)

Runtime configuration is DB-persisted; there is no config file to copy.
Frontend configuration is committed at `frontend/src/config.ts`.

Manual alternative:

```bash
cd frontend && npm run build && cd ..
cp -R frontend/dist/assets backend/static/
cp frontend/dist/index.html backend/templates/
cd backend && ../.venv/bin/python app.py
```

## Health Stack

Per-dimension health checks for quick verification. These are the
day-to-day checks; the full `cd scripts && ./ci.sh` run is the shipment
gate (see CI Check above) and carries the coverage ratchet and the strict
dependency audit. `shellcheck` and `gbrain doctor` are additional local checks
that are not part of `ci.sh`.

The `- key: command` rows below are parsed by gstack (`gstack-checks`); see
**Skill routing → gstack integration points** before editing them.

Note: the Python rows target the stable `.venvs/dev` development environment
recommended in [docs/development.md](docs/development.md), because
`./run.sh start` repoints `.venv` at the runtime-only release venv. Create the
dev environment once per machine:

```bash
python3.14 -m venv .venvs/dev
./scripts/install_python_dependencies.sh "$PWD/.venvs/dev/bin/python" "$PWD/backend/requirements-dev.txt"
```

- lint: ./.venvs/dev/bin/python -m ruff check backend/
- typecheck: env MYPYPATH=backend ./.venvs/dev/bin/python -m mypy --config-file mypy.ini backend/
- typecheck: cd frontend && npm run type-check
- test: T=$(mktemp -d "${TMPDIR:-/tmp}/moonwalker-test.XXXXXX") && env MOONWALKER_DB_URL="sqlite://$T/test.sqlite" PYTEST_ASYNCIO_MODE=auto PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 ./.venvs/dev/bin/python scripts/run_pytest.py -p pytest_asyncio.plugin backend/tests/
- test: cd frontend && npm test
- deadcode: cd frontend && npm run knip
- shell: shellcheck run.sh scripts/*.sh
- gbrain: timeout 5s gbrain doctor --json

## Project Overview

Moonwalker is a cryptocurrency trading bot that connects to exchanges (like
Binance) and executes trades based on signals from various plugins. It
supports:

- Dynamic DCA (Dollar Cost Averaging) deals
- Accumulation with strategy-driven spot purchases and explicit operator sales
- Multiple signal plugins (ASAP, SymSignals, CSV Signal, WebSocket Signal)
- Strategy Builder graphs with built-in strategies; see `docs/strategies.md`
- Autopilot mode for automatic portfolio management
- REST API and WebSocket interface
- Web-based UI built with Vue.js

## Deployment Model

- Moonwalker is intentionally designed to run as a **single-node,
  single-instance** application.
- A running Moonwalker instance owns its own database, configuration,
  watcher/runtime state, and trading engine.
- It is normal for **multiple dashboard clients** to connect to the same
  instance concurrently (for example desktop, mobile phone, or multiple
  browser tabs).
- Separate Moonwalker installations are **intentionally isolated** from each
  other. Do not assume clustering, leader election, cross-instance
  coordination, or shared state between installations unless a task explicitly
  adds that.
- When reviewing architecture or proposing changes, optimize for
  **single-instance reliability and safe multi-client access**, not
  distributed-system scale by default.

## Review And Code Smell Analysis

- When the user asks for a **review**, **engineering analysis**, **project
  analysis**, or **code smell** check, treat the standards in this file as
  **review criteria**, not only as implementation guidance.
- Do not stop at architecture or correctness findings alone. Also inspect
  lower-severity hygiene categories that are explicitly covered by this file.
- If a review category is checked and no issues are found, say that explicitly
  instead of silently skipping the category.

### Code Smell Review Checklist

When performing a code smell analysis or engineering-style review, inspect and
report findings across all of these categories:

- Architecture and responsibility boundaries
- Hidden coupling and mutable shared state
- API design and unsafe behaviors
- Error handling and exception boundaries
- Async I/O discipline and event-loop safety
- Logging quality and logging safety
- Type safety and schema clarity
- Test coverage gaps and CI enforcement
- Documentation drift
- Performance hotspots that matter for Moonwalker's single-instance deployment
  model

Logging review must explicitly include:

- f-string logging or other eager string interpolation instead of
  parameterized logging
- inconsistent exception logging patterns
- use of `exc_info=True` where stack traces are needed
- possible logging of secrets, credentials, or sensitive payloads
- noisy logging that obscures operational signals

Async I/O review must explicitly include:

- blocking I/O on the event loop (`requests`, file I/O, subprocess waits,
  `time.sleep`, etc.)
- synchronous I/O hidden behind `asyncio.to_thread()` or executors when a
  native async library is already available
- repeated thread offloading in hot paths where async-native I/O would be
  clearer and cheaper
- any use of sync libraries in async services/plugins must be called out
  unless there is a documented compatibility reason

## Architecture

The service layer is packaged into bounded contexts, as defined by the
approved target architecture; the Phase 5 closeout leaves only
`__init__.py` and `runtime_services.py` at the `service/` root.
The target architecture — full module mapping, dependency rules, guard tests,
and the migration plan — lives in
[docs/designs/backend-target-architecture.md](docs/designs/backend-target-architecture.md);
the current-state map lives in
[docs/explanation-backend-architecture.md](docs/explanation-backend-architecture.md).
Do not duplicate them here. New code follows the principles below and the
target placement; refactor slices follow the migration plan.

### Architecture principles (govern all backend changes)

1. **Bounded contexts as packages under `service/`** — `trading`, `config`,
   `marketdata`, `orchestration`, `signals`, `strategies`, `orders`, `ledger`,
   `autopilot`, `analytics`, `operations`, `infra`, plus the mode engines
   `dca/` and `accumulation/`. Each context owns one domain language and one
   state boundary. `trading` owns shared lifecycle states, order intents,
   calculations and trade-mode configuration errors. `orders` owns execution
   and `ledger` owns trade records and persistence.
2. **Modules own responsibility nouns, not method fragments** — name a module
   for what it owns (`orders`, `capital`, `reconciliation`), never for a single
   operation (`buy_manager`, `close_context`).
3. **Explicit, guard-tested dependency arrows** — contexts import only along
   the allowed arrows in the design doc. `trading` imports no other first-party
   context. Within the service layer, `model` may import only `trading`.
   The mode engines never import each other. Keep these imports one-way
   (`orders/placement → orders/exchange`, `orders/admission → orders/contracts`,
   `orders/admission/capital_budget → orders/admission/capital_budget_logic`,
   and mode engines → `orders`). Cross-context
   imports go through the context's public surface. During migration, keep
   the exact exception paths and module ownership in
   `backend/tests/test_context_dependency_guards.py` aligned with each move.
   Run that file directly with the dev interpreter to inspect the matrix.
4. **Lazy curated public surface** — each context's `__init__.py` re-exports
   its public API lazily with a curated `__all__` (the
   `service/dca/__init__.py` pattern). Callers write
   `from service.orders import PlacementWorkflow`; deep paths serve internal
   arrows, tests, and guards.
5. **Behavior-preserving migration** — moves are mechanical (path +
   import-site changes + coverage-floor migration + guard tests); behavior
   change lands in separate slices with the production-composition acceptance
   bar for trading-path code. Each slice = 1 PR + a `TODOS.md` entry carrying
   a named seam, an invariant, and the tests that verify it.

### Current structure (high-level map)

- `backend/app.py` — Litestar entry point: lifespan, config/database init,
  signal plugins, watcher, housekeeper, background tasks, and route handlers
  from `controller/`.
- `backend/controller/` — REST API and WebSocket endpoints.
- `backend/service/` — application services; only two top-level files
  remain (`__init__.py` and `runtime_services.py`),
  plus the packaged `trading/` leaf (Phase 2: shared lifecycle states, order
  intents, calculations — including recovery ATR-interval resolution since
  Phase 6l — and trade-mode configuration errors, with a lazy
  public surface), the packaged `config/` context (Phase 5a: `settings`,
  `contract`, `views`, `persistence`, `redaction`, and `migrations`, with a
  lazy public surface; Phase 6i moved the entry-mode input checks into
  `accumulation/config.py`, reached through the lazy
  `service.accumulation` public surface; Phase 6j moved the
  `signal_settings` write-time type check into `signals/settings.py`,
  reached through the lazy `service.signals` public surface; Phase 6k
  moved runtime-metadata discovery out of `Config` — supported public
  built-in strategies into `strategies/capability.py` and signal-plugin
  file discovery into `signals/discovery.py` — reached through the
  lazy `service.strategies` and `service.signals` public surfaces; Phase 6l
  moved `resolve_recovery_atr_timeframe` into
  `trading/recovery_sizing.py`, so `config/views.py` reads it through the
  lazy `service.trading` surface and config no longer imports DCA), the packaged `marketdata/` context (Phase 5b;
  Phase 6e consolidated the history-sync and OHLCV helpers into `data`,
  retaining `data_timeframes` as the standard-library-only leaf, and
  Phase 6f consolidated rank lookup, ATH caching and external-volume
  parsing into `enrichment`:
  `data`, `data_timeframes`, `indicators`, `enrichment`, and
  `housekeeper`, plus `live_candles.py`, the
  live-candle snapshot seam bound by `app.py`, with a lazy public
  surface), the packaged
  `signals/` context (Phase 5c: `runner`, `admission`, `settings`,
  `csv_import`, and `filter`, with a lazy public surface; Phase 6j
  added the typed `signal_settings` write helper to `settings`; Phase 6k
  added the stdlib-only plugin-directory scan `discovery` (anchored to
  `backend/signals/`, independent of `runner`); the plugins
  stay in `backend/signals/`), the packaged `strategies/` context
  (Phase 5d: `catalog`, `capability`, `ir`, `conditions`, `runtime`,
  `persistence`, `charts`, and `presets`, with a lazy public surface;
  Phase 6k added the supported public built-in strategy selection to
  `capability`), the packaged `ledger/` context (Phase 5e: `trades` and `realized`, with a lazy public surface), the packaged `orchestration/` context (Phase 5f: `engine`, `queue`, `runtime`, and `tasks`, with a lazy public surface exposing only `Watcher`; only `app.py` imports it; Phase 6m added the internal `stream_health` heartbeat/stall-detection module — one `StreamHealth` per `Watcher`, while the watchdog and main-loop recovery stay in `engine`; Phase 6n added the internal `history_warmup` module — one `HistoryWarmup` per `Watcher` owning BTC pulse and active-trade strategy history warmup, while exchange reload, target selection, queue workers, live candles and trading decisions stay in `engine`; Phase 6o added the internal `symbol_targets` module — one `SymbolTargets` per `Watcher` owning mandatory-symbol, normalization and target composition/refresh rules, while `WatcherRuntimeState` remains the single source of mutable target state and exchange subscriptions, task reconciliation, stream health, warmup scheduling, queue workers and trading decisions stay in their current owners; Phase 6p added the internal `workers` module — `process_dca_queue` DCA dispatch and `process_ohlcv_queue`/`flush_ohlcv_buffer` OHLCV batch writing, reading status and config at use time while queue construction, `process_events`, `_create_worker_task` supervision and shutdown stay in `engine`; Phase 6q added the internal `candles` module — `merge_candle`/`prepare_ohlcv_write` live-candle merging, rollover, snapshot copying and dropped-symbol eviction on the same `WatcherRuntimeState.candles` mapping, while state allocation, active-runtime lookup, price gating and trading decisions stay in `engine`/`runtime`; only trading decision coordination and Watcher completion checks remain for separate Watcher slices),
  the packaged mode engines
  `dca/` (including internal `sell_fallback.py`, the durable limit-to-market
  fallback used only by `dca/order_lifecycle.py`) and
  `accumulation/` (Phase 6i: `config.py` owns the entry-mode input checks
  and proposed-state validation, exposed through a lazy public surface),
  and the packaged `orders/` context
  (Wave 1: `orders/placement/` durability + `orders/exchange/` transport;
  Phase 3a: `orders/contracts/` order contracts and persistence;
  Phase 3b: `orders/admission/` capital and risk gates; Phase 3c: root
  `manual_orders.py`, `maintenance.py` and `monitoring.py`;
  Phase 6a: `orders/exchange/orders.py` consolidated order managers;
   Phase 6b: `orders/contracts/lifecycle.py` consolidated lifecycle contracts;
   Phase 6c: `orders/contracts/flow.py` (+ `symbols.py` leaf) consolidated
   order flow contracts; Phase 6d: `orders/contracts/persistence.py`
   consolidated persistence records and transactional write helpers;
   with a lazy
  public surface), and the packaged `autopilot/` context (Phase 5g:
  `mode.py`, `mode_runtime.py`, `green_phase.py`,
  `green_phase_logic.py`, and `memory.py`, plus the internal
  `trust/` subpackage with `trust.py`, `analytics.py`,
  `calibration.py`, `provider.py`, and `work_queue.py`; with a lazy
  public surface through `service.autopilot`), and the packaged
  `analytics/` context (Phase 5h, Phase 6g consolidated replay:
  `overview.py`, `performance.py`, `backtest.py`, and `replay.py`
  (replay candle archives, the lifespan-owned `replay_repair_queue`,
  and indicator overlays), with a lazy public surface; the entry layer
  binds the typed accumulation-performance reader in `performance.py`),
  and the packaged `operations/` context (Phase 5i, Phase 6h
  consolidated `backup_vintage.py` into `backup.py`: `backup.py` and
  `logs.py`, with a lazy public surface exposing only `BackupService`
  and `LogViewerService`), and the packaged
  `infra/` context (Phase 5j: `database.py`, `schema_migrations.py`,
  `msv.py`, `sqlite_timestamps.py`, `redis.py`, `websocket_fanout.py`,
  `origin_policy.py`, and `work_queue.py` — formerly
  `background_work_queue.py` — with a lazy public surface exposing only
  the symbols production callers need; `database.py` imports its MSV
  and migration helpers through sibling imports).
  The target packaging is in the design doc above.
- `backend/signals/` — signal plugin implementations (ASAP, SymSignals, CSV,
  WebSocket); each implements `SignalPlugin` with `run()` and `shutdown()`.
- `backend/model/` — Tortoise ORM models (SQLite, configurable via
  `MOONWALKER_DB_URL`).
- `backend/helper/` — logging, caching, datetime, and async helpers.
- `frontend/src/` — Vue 3 + Vite dashboard (Naive UI, Pinia); built assets are
  served by the backend at `/static/`.

Where to read next:

- [docs/designs/backend-target-architecture.md](docs/designs/backend-target-architecture.md)
  — the approved target architecture and migration plan
- [docs/explanation-backend-architecture.md](docs/explanation-backend-architecture.md)
  — the current-state backend map
- [docs/development.md](docs/development.md) — runtime/data boundaries and
  shared order-execution ownership
- [docs/api.md](docs/api.md) — REST and WebSocket reference
- [docs/explanation-market-data.md](docs/explanation-market-data.md),
  [docs/explanation-dca-trading.md](docs/explanation-dca-trading.md),
  [docs/explanation-signal-admission.md](docs/explanation-signal-admission.md),
  [docs/explanation-accumulation-lifecycle.md](docs/explanation-accumulation-lifecycle.md)
  — how data and orders flow
- [docs/strategies.md](docs/strategies.md) — Strategy Builder graphs and
  built-in strategy slugs; [docs/signals.md](docs/signals.md) — signal plugin
  setup

## Design System

Always read DESIGN.md before making any visual or UI decisions.
All font choices, colors, spacing, and aesthetic direction are defined there.
Do not deviate without explicit user approval.
In QA mode, flag any code that doesn't match DESIGN.md.

## Development Setup

### Prerequisites

- Python 3.14.x (verified patch in `.python-version`)
- Node.js 26.x and npm 11.x (verified Node patch in `.nvmrc`; enforced by the
  `engines` field in `frontend/package.json`)
- TA-Lib: the Python wheel is pinned in the backend lock; the system TA-Lib
  library remains an OS prerequisite only where a compatible wheel is
  unavailable (see [docs/dependencies.md](docs/dependencies.md))

### Installation

1. **Backend:** install `backend/requirements.txt` (runtime) and/or
   `backend/requirements-dev.txt` (development tools) with the
   `install_python_dependencies.sh` commands under
   "Build, Lint, and Test Commands".
2. **Frontend:** `cd frontend && npm install`

### Running the Application

See "Build & Run the Full Project" under "Build, Lint, and Test Commands".

### Configuration

Runtime configuration is **DB-persisted** (`AppConfig` table) and managed via
the `Config` singleton in `backend/service/config/settings.py`, reached
through the lazy `service.config` public surface. Changes propagate
across processes via **Redis pub/sub**. The web UI provides a visual config
editor. The full, maintained key table is
[docs/configuration.md](docs/configuration.md) — consult it before changing
configuration behavior.

### Log File Location

- All service log files are anchored to one directory, independent of the
  process CWD: `<repo_root>/backend/logs` by default, overridable via the
  `MOONWALKER_LOG_DIR` environment variable.
- The anchor lives in `backend/helper/logger.py` (`LOG_DIR`); the monitoring
  viewer (`backend/service/operations/logs.py`) reads the same `LOG_DIR` for
  its 19 service log sources so the two can never drift apart. Its `run`
  source is anchored to `helper/logger.py`'s `REPO_ROOT` instead, so
  `MOONWALKER_LOG_DIR` never relocates `run.log`.
- Stray `logs/` dirs created by launching with a different CWD (for example
  the repo root or `scripts/`) are no longer produced; do not recreate them.

## Testing

- **Backend:** `backend/tests/` is tracked in the repository (`.gitignore`
  negations keep it) and covers config, market data, DCA, accumulation,
  exchange execution, filters, monitoring, orders, signal plugins, strategies,
  stats, trades, watcher runtime, and websocket fan-out. Run it via `ci.sh`
  (full suite + coverage ratchet) or the isolated pytest command in the Health
  Stack.
- **Frontend (three enforced layers):** legacy `node --test` regressions
  (`frontend/tests/`), Vitest unit/integration tests
  (`frontend/tests-vitest/`, coverage ratchet), and opt-in Playwright E2E
  (`frontend/tests-e2e/`). Run `cd frontend && npm test` (legacy + unit); see
  [docs/explanation-frontend-architecture.md](docs/explanation-frontend-architecture.md).

## Live-mode guard (opencode)

`impeccable live` requires a foreground poll loop to service steer/generate
events. opencode has no background-task primitive, so a live session cannot
stay alive across tool calls and every invocation becomes a dead session. Do
NOT chase "live mode" as functional in opencode; it is not the end-state of
the tool here.

To clean a live session, run `impeccable live-server stop` (idempotent; runs
`live-inject --remove`). The commit-time guard that previously scrubbed
`impeccable live` artifacts from the tracked Vite entrypoint
(`frontend/index.html`) was removed; do not re-add it.

## Skill routing

When gstack skills are installed, the **gstack router skill is the authority**
on which gstack skill to invoke: it owns the full routing table, the
per-harness skill names (OpenCode skill IDs like `gstack-qa`; Claude Code
slash commands like `/qa`), and the user's proactive-invoke setting. Route
through the router when the request matches a gstack skill's purpose, and only
to skills listed in the harness's available-skills list.

High-frequency mappings for this repo:

- Bugs/errors → /qa (diagnose and fix; report-only → /qa-only)
- Code review/diff check → /review (apply the "Review And Code Smell Analysis"
  criteria above)
- Run checks / make green → /build-check
- Ship/push/PR → /gstack-ship (merge + deploy + verify → /land-and-deploy;
  never merge or deploy by hand)
- Docs sync after shipping → /document-release (follow Documentation Placement
  and the docs/README.md index)

### gstack integration points

- **Health Stack contract:** the `## Health Stack` heading and its
  `- key: command` rows are parsed by gstack (`gstack-checks`); `/health`
  scores the rows and `/build-check` runs them as declared checks. Keep the
  row format and the stable `.venvs/dev` interpreter. The command set (Health
  Stack rows + the pregate runner) is trusted per repo: any edit requires
  re-consent on the next `/build-check`.
- **Ship config:** `/gstack-ship` reads `.gstack/ship-policy.json` (version
  bump policy) and `.gstack/pregate.json` (pregate runner + test-selection
  manifest). Both are tracked in git; the ship-policy shape is pinned by
  `backend/tests/test_ship_policy.py`.
- **Docs skills:** `/document-release` and `/document-generate` must follow
  the Documentation Placement policy and the Diataxis structure of `docs/`
  (index: `docs/README.md`).

## Python Development Standards

### Supported Python Versions

- Runtime: **Python 3.14** (`.python-version` pins the verified patch;
  `mypy.ini` targets 3.14).
- Syntax compatibility: **3.11+** — Ruff's `target-version = "py311"` in
  `pyproject.toml` is the compatibility floor for written code.
- Use standard-library features when available before adding dependencies.
  Avoid deprecated APIs and syntax.

### Code Style & Formatting

- Follow PEP 8. Ruff is the formatter and linter, configured in
  `pyproject.toml`: 88-character lines, four-space indentation, double quotes,
  LF line endings, magic trailing commas preserved. Preview formatting and
  docstring code rewriting are disabled; do not enable them.
- Order imports with isort (black profile), then format with Ruff. Never run
  Black; competing formatters produce repeated changes.
- `pyproject.toml` configures Ruff, isort, coverage, and vulture; mypy is
  configured in `mypy.ini`.
- Use the tool versions pinned in `backend/requirements-dev.txt` through
  `./.venv/bin/python -m <tool>`; desktop apps and shells do not necessarily
  inherit an activated virtual environment or PATH.
- After writing a Python file, run
  `./.venv/bin/python -m ruff format path/to/file.py` from the repository root
  if automatic formatting did not run, then run the relevant Health Stack
  checks (full CI is the shipment gate; see CI Check above).
- Keep imports ordered (standard library, third-party, local application), one
  per line; avoid wildcard imports.
- One logical statement per line. Avoid abbreviations unless widely understood.

### Naming Conventions

| Element | Convention |
|-------|------------|
| Modules | `snake_case.py` |
| Packages | `snake_case` |
| Classes | `PascalCase` |
| Functions | `snake_case` |
| Variables | `snake_case` |
| Constants | `UPPER_SNAKE_CASE` |
| Private Members | `_leading_underscore` |

### Type Hints & Static Typing

- Use type hints by default; prefer built-in generics (`list[str]`) over
  `typing.List`; use `T | None` explicitly.
- Type-check with mypy using the CI invocation above. `mypy.ini` disables
  several error codes for legacy code; keep new code typed so the checks can
  be tightened over time.

### Docstrings & Comments

- Follow PEP 257 with Google-style docstrings; they are required for public
  modules, classes, and functions (Args/Returns/Raises as appropriate).
- Comments explain *why*, not *what*; avoid redundant or obvious comments.

### Functions, Classes & Design

- Keep functions small and focused; prefer pure functions; avoid hidden side
  effects; explicit is better than clever.
- Follow the Single Responsibility Principle; prefer composition over
  inheritance; keep public APIs small and explicit.
- Use `@dataclass` (often `frozen=True`) when appropriate; use constants for
  fixed values and prefer immutable data structures.

### Error Handling

- Catch specific exceptions only; never use bare `except:`.
- Raise meaningful, domain-specific errors and chain them with `from exc`.

### Logging

- Use the `logging` module (factory in `backend/helper/logger.py`); never use
  `print` for production code.
- Do not log secrets, credentials, or personal data.
- Prefer parameterized logging over eager f-string interpolation; use
  `exc_info=True` only where a stack trace is needed (see the review
  checklist above for the full logging criteria).

### Asynchronous Code

- Use `async`/`await` for I/O-bound work; never block the event loop
  (`requests`, file I/O, subprocess waits, `time.sleep`, and similar).
- Prefer native async libraries (`asyncio`, `httpx`) over wrapping synchronous
  libraries in `asyncio.to_thread()`. `to_thread()` is acceptable for
  CPU-bound helpers or narrow compatibility bridges, but it is not the
  preferred end state for network or filesystem I/O when an async-native
  library already exists.

### Testing Standards

- Use pytest; tests must be deterministic and isolated. Write unit tests for
  all critical logic. Backend tests use a per-run temporary SQLite database
  (see `ci.sh` and `backend/tests/conftest.py`).

### Security Best Practices

- Treat all external input as untrusted.
- Use parameterized queries for databases.
- Store secrets in environment variables or the DB-backed, redacted
  configuration store; avoid hard-coding credentials.

### Performance Guidelines

- Prefer generators for large data sets; use built-in functions and libraries.
- Optimize for readability first; measure before optimizing.

### Tooling

| Tool | Purpose | Configuration |
|-----|--------|-------------|
| Ruff | Formatting and linting | `pyproject.toml` |
| isort | Import ordering | `pyproject.toml` |
| mypy | Type checking | `mypy.ini` |
| pytest | Testing | `backend/tests/`, `scripts/run_pytest.py` |
| pip-audit | Vulnerability audit (CI) | `ci.sh` |
| vulture | Python dead-code scan (on demand) | `pyproject.toml`, docs/development.md |
| knip | Frontend dead-code scan (on demand) | `frontend/knip.ts` |

### Dependency Management

- Python: edit `backend/requirements.in` / `backend/requirements-dev.in`,
  then regenerate the hash-locked `requirements.txt` / `requirements-dev.txt`
  with `./scripts/compile_requirements.sh` (uvx + pinned pip-tools). Never
  edit the generated locks by hand.
- Frontend: keep every direct version exact in `frontend/package.json`, then
  regenerate with `npm install --package-lock-only --ignore-scripts` and
  install with `npm ci --ignore-scripts`.
- Lock policy, supply-chain review, and the update workflow:
  [docs/dependencies.md](docs/dependencies.md).

### Version Control Practices

- Write clear, imperative commit messages. Keep commits small and focused.
  Use feature branches. Require code review before merging.
- VERSION/CHANGELOG bumps belong to the release flow (`/gstack-ship` reads
  `.gstack/ship-policy.json`); do not hand-bump the version outside it.

### Pre-Merge Gate

`cd scripts && ./ci.sh` is the pre-merge gate, executed by the
`/gstack-ship` pregate: format,
lint, import sort, type check, backend guardrails, dependency-lock policy,
backend tests with the coverage ratchet, frontend type check/tests/coverage/
build, and dependency audits. Documentation-only changes: link verification
and `git diff --check`.

---

**Guiding Principle:**

> *Code is read far more often than it is written. Optimize for the reader.*
