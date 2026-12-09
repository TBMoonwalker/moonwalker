# AGENTS.md

This file provides guidance to agentic coding agents (such as Claude Code) when working with code in this repository.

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

### Mandatory CI Check
- After every code change, run CI from the scripts directory directly: `cd scripts && ./ci.sh`
- Frontend CI on OSX runs against Homebrew `node` (26.x)/`npm`; if it is not on the default PATH, prefix the run with `PATH="/opt/homebrew/opt/node/bin:$PATH"` (binary at `/opt/homebrew/Cellar/node/*/bin`).
- Lock regeneration (`scripts/compile_requirements.sh`) requires `uv` (its pip-compile runs via `uvx`, and the final lock policy gate runs through `uv run --no-project`). Never run `uv run` in project context in this repo: it treats the tooling-only `pyproject.toml` as the project, syncs `.venv` from it (destroying the locked venv), and writes a `uv.lock`. Always use `--no-project` (or plain `uvx`).
- The **Python dependency audit** step in `ci.sh` runs a strict vulnerability audit of the development lock. Investigate audit failures; do not dismiss them as outdated-package hygiene. Run the separate outdated checks and classify their results under Dependency Hygiene below.

### Dependency Hygiene (Mandatory)
- Run dependency outdated checks at least weekly and before each release candidate.
- Backend outdated check: `./.venv/bin/python -m pip list --outdated --format=json`
- Frontend outdated check: `cd frontend && npm outdated --json`
- If updates are found, record them in the task summary and explicitly classify each as:
  - patch/minor (safe candidate)
  - major (needs compatibility review)
- Before updating any direct or transitive dependency, research the web for known vulnerabilities, malicious releases, compromised repositories or registries, and maintainer account incidents affecting the package and exact proposed version. Check official maintainer statements, registry notices, and security advisories; follow credible incident reports to primary sources.
- A clean vulnerability audit, a patch/minor version number, or a valid registry signature alone does not establish that a release is trustworthy. When a compromise is reported, verify the actual release artifact against its expected source commit and signed build provenance where available, inspect lifecycle hooks and reported malicious indicators, and prefer a verified post-incident release. Keep package lifecycle scripts disabled during inspection and initial installation.
- Do not install or classify a release as updateable while its involvement in a reported compromise remains unresolved. Record the research links, exact target version, verification evidence, and update/hold decision in the task summary.
- Apply dependency updates (only if safe) only in dedicated dependency PRs/changesets unless the task explicitly asks for version upgrades.

### Backend (Python)
- **Run application:** `cd backend && python app.py` or use the `./run.sh` script
- **Install dependencies (from repository root):** `./scripts/install_python_dependencies.sh "$PWD/.venv/bin/python" "$PWD/backend/requirements.txt"`
- **Install development tools (from repository root):** `./scripts/install_python_dependencies.sh "$PWD/.venv/bin/python" "$PWD/backend/requirements-dev.txt"`
- **Format code (from repository root):** `./.venv/bin/python -m ruff format backend/`
- **Check formatting:** `./.venv/bin/python -m ruff format --check backend/`
- **Lint code:** `./.venv/bin/python -m ruff check backend/`
- **Type check:** `mypy backend/`
- **Import sort:** `./.venv/bin/python -m isort backend/` (run before Ruff formatting)
- **Run tests:** `pytest` (when tests are added)

Note: Backend tests live in `backend/tests/` and are tracked in the repository
(`.gitignore` negations keep them). Use pytest for testing; `cd scripts && ./ci.sh`
runs the full suite with coverage.

### Formatter defaults for agents and OpenCode Desktop/CLI
- `pyproject.toml` is the source of truth for Python formatting: Ruff, Python 3.11-compatible syntax, 88-character lines, four-space indentation, double quotes, LF line endings, and magic trailing commas. Preview formatting and docstring code rewriting are disabled.
- Use the Ruff version pinned in `backend/requirements-dev.txt` through `./.venv/bin/python -m ruff`; desktop apps do not necessarily inherit an activated virtual environment or shell PATH.
- After writing a Python file, run `./.venv/bin/python -m ruff format path/to/file.py` from the repository root if automatic formatting did not run. Run the mandatory CI check after code changes.
- Use isort for import ordering, then Ruff for formatting. Do not run Black; competing formatters can produce repeated changes.

### Frontend (Vue.js)
- **Install dependencies:** `cd frontend && npm install`
- **Build:** `cd frontend && npm run build`
- **Development server:** `cd frontend && npm run dev`
- **Type check:** `cd frontend && npm run type-check`
- **Run tests:** `cd frontend && npm test` (legacy `node --test` regressions +
  Vitest units; `npm run test:coverage` enforces the coverage ratchet; Playwright
  E2E is opt-in via `npm run test:e2e` / `MOONWALKER_RUN_E2E=1`)

### Full Project Build
Use the run.sh script to build and run the entire project:
```bash
./run.sh
```

This script:
1. Copies config files to backend and frontend
2. Installs frontend dependencies and builds Vue app
3. Copies built assets to backend/static/
4. Creates Python virtual environment
5. Installs Python dependencies
6. Starts the Litestar application

## Health Stack

Per-dimension health checks for quick verification. This is a subset of the
mandatory gate: after every code change, `cd scripts && ./ci.sh` remains
required (it carries the coverage ratchet, the strict dependency audit, and
supersedes the commands below).

Note: after `./run.sh start`, `.venv` points at the runtime-only release
venv; reinstall the dev lock before running these dev commands.

- lint: ./.venv/bin/python -m ruff check backend/
- typecheck: env MYPYPATH=backend ./.venv/bin/python -m mypy --config-file mypy.ini backend/
- typecheck: cd frontend && npm run type-check
- test: T=$(mktemp -d "${TMPDIR:-/tmp}/moonwalker-test.XXXXXX") && env MOONWALKER_DB_URL="sqlite://$T/test.sqlite" PYTEST_ASYNCIO_MODE=auto PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 ./.venv/bin/python scripts/run_pytest.py -p pytest_asyncio.plugin backend/tests/
- test: cd frontend && npm test
- deadcode: cd frontend && npm run knip
- shell: shellcheck run.sh scripts/*.sh
- gbrain: timeout 5s gbrain doctor --json

## Project Overview

Moonwalker is a cryptocurrency trading bot that connects to exchanges (like Binance) and executes trades based on signals from various plugins. It supports:
- Dynamic DCA (Dollar Cost Averaging) deals
- Accumulation with strategy-driven spot purchases and explicit operator sales
- Multiple signal plugins (ASAP, SymSignals, CSV Signal, WebSocket Signal)
- Strategy Builder graphs with built-in strategies (EMA swings, Bollinger
  buy, regime accumulation); see `docs/strategies.md`
- Autopilot mode for automatic portfolio management
- REST API and WebSocket interface
- Web-based UI built with Vue.js

## Deployment Model

- Moonwalker is intentionally designed to run as a **single-node, single-instance** application.
- A running Moonwalker instance owns its own database, configuration, watcher/runtime state, and trading engine.
- It is normal for **multiple dashboard clients** to connect to the same instance concurrently (for example desktop, mobile phone, or multiple browser tabs).
- Separate Moonwalker installations are **intentionally isolated** from each other. Do not assume clustering, leader election, cross-instance coordination, or shared state between installations unless a task explicitly adds that.
- When reviewing architecture or proposing changes, optimize for **single-instance reliability and safe multi-client access**, not distributed-system scale by default.

## Review And Code Smell Analysis

- When the user asks for a **review**, **engineering analysis**, **project analysis**, or **code smell** check, treat the standards in this file as **review criteria**, not only as implementation guidance.
- Do not stop at architecture or correctness findings alone. Also inspect lower-severity hygiene categories that are explicitly covered by this file.
- If a review category is checked and no issues are found, say that explicitly instead of silently skipping the category.

### Code Smell Review Checklist

When performing a code smell analysis or engineering-style review, inspect and report findings across all of these categories:

- Architecture and responsibility boundaries
- Hidden coupling and mutable shared state
- API design and unsafe behaviors
- Error handling and exception boundaries
- Async I/O discipline and event-loop safety
- Logging quality and logging safety
- Type safety and schema clarity
- Test coverage gaps and CI enforcement
- Documentation drift
- Performance hotspots that matter for Moonwalker's single-instance deployment model

Logging review must explicitly include:

- f-string logging or other eager string interpolation instead of parameterized logging
- inconsistent exception logging patterns
- use of `exc_info=True` where stack traces are needed
- possible logging of secrets, credentials, or sensitive payloads
- noisy logging that obscures operational signals

Async I/O review must explicitly include:

- blocking I/O on the event loop (`requests`, file I/O, subprocess waits, `time.sleep`, etc.)
- synchronous I/O hidden behind `asyncio.to_thread()` or executors when a native async library is already available
- repeated thread offloading in hot paths where async-native I/O would be clearer and cheaper
- any use of sync libraries in async services/plugins must be called out unless there is a documented compatibility reason

## Architecture

### Backend (Python - Litestar/Async)
The backend is a Python application using Litestar with the following structure:

**Main Entry Point:** `backend/app.py`
- Initializes configuration, database, signal plugins, watcher, and housekeeper
- Sets up the Litestar app with route handlers from the controller package
- Starts background tasks for watching symbols/tickers and running signal plugins

**Key Components:**
1. **Controller** (`backend/controller/`)
   - REST API endpoints for frontend interaction
   - WebSocket endpoints for real-time updates
   - Handles orders, trades, statistics, and data endpoints

2. **Services** (`backend/service/`)
    - `config.py` - Singleton configuration manager backed by DB (`AppConfig`), hot-reload via Redis pub/sub
    - `exchange.py` - Async CCXT wrapper: buy/sell lifecycle, precision, balance, retry logic
    - `dca/engine.py` - Core DCA engine: processes tickers, evaluates TP/SO triggers, places orders
    - `accumulation/runtime.py` - Lifespan-owned accumulation orchestration, entry recovery, strategy evaluation and operator commands
    - `watcher.py` - Real-time OHLCV/trade streaming via CCXT Pro WebSockets with auto-reconnect
    - `trades.py` - Trade persistence layer: CRUD for open/closed trades, aggregation
    - `dca/order_lifecycle.py` - DCA order execution lifecycle: buy/sell receipt, TP limit arm/cancel/reconcile, stop signals, manual operations
    - `order_routing.py` - Mode-neutral lifecycle routing: ownership guard, snapshot validation, operator mutation-result contract
    - `placement_recovery_entry.py` - Startup placement-intent recovery entry, operator repair builder, and the `accumulation_recovery` seam
    - `database.py` - Tortoise ORM database connection and management
    - `housekeeper.py` - Periodic cleanup of old ticker data and uPNL history
    - `statistic.py` - Portfolio stats, uPNL tracking, profit calculations
    - `autopilot.py` - Dynamic trading parameter adjustment based on locked-fund thresholds
    - `monitoring.py` - Telegram notifications via Telethon for buy/sell events
    - `indicators.py` - TA-Lib wrappers for EMA, RSI, ATR regimes, BTC pulse, and volume calculations
    - `signal.py` - Signal plugin loader and lifecycle management
    - `data.py` - Data endpoints and helpers for the controller layer
    - `filter.py` - Symbol filtering (volume, market cap, pair age)
    - `ath.py` - All-Time-High lookups with caching for dynamic SO scaling
    - `redis.py` - Redis client setup and pub/sub helpers
    - `strategy_capability.py` - Strategy availability validation
    - `analytics.py` - On-demand closed-trade analytics: KPIs, heatmaps, drawdown, profit distribution
    - `feedback_accounting.py` - Normalize CCXT execution fees in order metadata
    - `backtest.py` - Candle-by-candle Dynamic DCA backtest engine (warmup, next-candle-open entries, TP>SL>SO collision rule)
    - `replay_candles.py` / `trade_replay_indicators.py` - Closed-trade replay candle archives and indicator overlays
    - `capital_budget.py` - Global capital budget admission with lease/reservation protocol
    - `autopilot_memory.py` - Per-symbol trust learning for adaptive TP and entry sizing
    - `delisting_protection.py` - Exchange-aware delisting/inactive-market buy gate
    - `trading_controls.py` / `trading_maintenance.py` - Pause and denylist admission gates; maintenance drain barrier
    - `schema_migrations.py` - Ordered, resumable schema/data migration ledger

3. **Signal Plugins** (`backend/signals/`)
   - `asap.py` - Signal plugin for ASAP signals
   - `csv_signal.py` - Signal plugin for importing open trades from CSV source
   - `sym_signals.py` - Signal plugin for 3CQS SymSignals
   - `websocket_signal.py` - Signal plugin for plain WebSocket JSON trade-decision feeds
   - Each plugin implements `SignalPlugin` class with `run()` and `shutdown()` methods

4. **Strategies** (`backend/service/strategy_*.py`)
   - Strategy Builder graph IR, catalog, conditions, and runtime evaluation
     (`strategy_ir.py`, `strategy_catalog.py`, `strategy_conditions.py`,
     `strategy_runtime.py`)
   - Built-in slugs: `regime_accumulation`, `ema_down`, `ema20_swing`,
     `ema20_swing_reverse`, `ema_low`, `ema_swing`, `bollinger_buy`
   - See `docs/strategies.md`

5. **Models** (`backend/model/`)
   - Tortoise ORM models include `AppConfig`, `AthCache`, `Autopilot`, `Trades`, `OpenTrades`, `ClosedTrades`, `Tickers`, `Listings`, `UpnlHistory`
   - `accumulation.py` adds activation, strategy observations, opportunities, attempts, lifecycle operations, fill checkpoints and derived return caches
   - Database: SQLite (configurable via `MOONWALKER_DB_URL`)

6. **Helper** (`backend/helper/`)
   - `logger.py` - Logging factory with different log levels
   - `utils.py` - Utility functions
   - `async_cache.py` - Async-compatible caching decorator

### Frontend (Vue.js)
The frontend is a Vue.js application built with Vite:
- Location: `frontend/`
- Built assets are served by the backend at `/static/`
- Uses Naive UI component library
- Includes Pinia for state management
- Provides trading dashboard, statistics, and configuration interface

## Design System
Always read DESIGN.md before making any visual or UI decisions.
All font choices, colors, spacing, and aesthetic direction are defined there.
Do not deviate without explicit user approval.
In QA mode, flag any code that doesn't match DESIGN.md.

## Development Setup

### Prerequisites
- Python 3.14.x (verified patch in `.python-version`)
- Node.js 26.x and npm 11.x (verified Node patch in `.nvmrc`)
- TA-Lib (install separately - see https://ta-lib.org/install/)

### Installation

1. **Backend dependencies:**
   ```bash
   ./scripts/install_python_dependencies.sh "$PWD/.venv/bin/python" "$PWD/backend/requirements.txt"
   ```

2. **Frontend dependencies:**
   ```bash
   cd frontend
   npm install
   ```

3. **TA-Lib** (required for technical indicators):
   - Follow OS-specific instructions at https://ta-lib.org/install/

### Running the Application

**Option 1: Using run.sh script**
```bash
./run.sh
```
This script:
1. Copies config files to backend and frontend
2. Installs frontend dependencies and builds Vue app
3. Copies built assets to backend/static/
4. Creates Python virtual environment
5. Installs Python dependencies
6. Starts the Litestar application

**Option 2: Manual setup**
```bash
# Runtime configuration is DB-persisted; there is no config file to copy.
# Frontend configuration is committed at frontend/src/config.ts.

# Build frontend
cd frontend
npm run build
cd ..

# Copy built assets to backend
cp -R frontend/dist/assets backend/static/
cp frontend/dist/index.html backend/templates/

# Run backend
cd backend
python app.py
```

The app runs on port 8130 (configurable via `MOONWALKER_PORT` env var or `./run.sh start -p <port>`) by default.

### Configuration

Runtime configuration is **DB-persisted** (`AppConfig` table) and managed via the `Config` singleton in `backend/service/config.py`. Changes propagate across processes via **Redis pub/sub**. The web UI provides a visual config editor; the full key table is documented in `docs/configuration.md`.

Key configuration sections:
- **general**: Timezone, debug mode, port
- **signal**: Signal plugin selection and settings
- **exchange**: Exchange API keys, currency, dry-run mode
- **dca**: DCA settings, max bots, base order size, take profit, stop loss
- **autopilot**: Autopilot mode configuration




### Log File Location
- All service log files are anchored to one directory, independent of the process
  CWD: ``<repo_root>/backend/logs`` by default, overridable via the
  ``MOONWALKER_LOG_DIR`` environment variable.
- The anchor lives in ``backend/helper/logger.py`` (``LOG_DIR``); the monitoring
  viewer (``backend/service/log_viewer.py``) reads the same ``LOG_DIR`` so the two
  can never drift apart.
- Stray ``logs/`` dirs created by launching with a different CWD (for example the
  repo root or ``scripts/``) are no longer produced; do not recreate them.

## Testing

The project uses standard Python and JavaScript testing approaches:

**Python testing:**
- `backend/tests/` contains regression coverage for config, data/history sync,
  DCA, exchange execution, filters, monitoring, orders, signal plugins, stats,
  strategies, trades, watcher runtime, websocket fan-out, and related services.
- Run tests: `cd scripts && ./ci.sh` (runs pytest with all checks) or
  `pytest backend/tests/` directly

**Frontend testing (three enforced layers):**
- Legacy regressions: `node --test tests/*.test.cjs`
- Unit/integration: Vitest (`tests-vitest/`), with a coverage ratchet
- E2E: Playwright (`tests-e2e/`), opt-in
- Run: `cd frontend && npm test` (legacy + unit); see
  `docs/explanation-frontend-architecture.md`

## Live-mode guard (opencode)

`impeccable live` requires a foreground poll loop to service steer/generate events.
opencode has no background-task primitive, so a live session cannot stay alive
across tool calls and every invocation becomes a dead session. Do NOT chase "live
mode" as functional in opencode; it is not the end-state of the tool here.

To clean a live session, run `impeccable live-server stop` (idempotent; runs
`live-inject --remove`). The commit-time guard that previously scrubbed
`impeccable live` artifacts from the tracked Vite entrypoint
(`frontend/index.html`) was removed; do not re-add it.

## Skill routing

When the user's request matches an available skill, invoke it via the Skill tool. When in doubt, invoke the skill.

Key routing rules:
- Product ideas/brainstorming → invoke /office-hours
- Strategy/scope → invoke /plan-ceo-review
- Architecture → invoke /plan-eng-review
- Design system/plan review → invoke /design-consultation or /plan-design-review
- Full review pipeline → invoke /autoplan
- Bugs/errors → invoke /investigate
- QA/testing site behavior → invoke /qa or /qa-only
- Code review/diff check → invoke /review
- Visual polish → invoke /design-review
- Ship/deploy/PR → invoke /ship or /land-and-deploy
- Save progress → invoke /context-save
- Resume context → invoke /context-restore

## Key Files

- `backend/app.py` - Main application entry point
- `backend/controller/` - API endpoints
- `backend/service/watcher.py` - Ticker and signal watching
- `backend/service/housekeeper.py` - Database maintenance
- `backend/signals/` - Signal plugin implementations
- `backend/service/strategy_*.py` - Strategy Builder IR, catalog, and runtime
- `frontend/src/` - Vue.js frontend source
- `docs/README.md` - Maintained documentation index
- `run.sh` - Build and run script

## Python Development Standards

### Supported Python Versions

- Target **Python 3.11+** unless stated otherwise.
- Use standard library features when available before adding dependencies.
- Avoid deprecated APIs and syntax.

### Code Style & Formatting

- Follow **PEP 8**.
- Use **Ruff formatter** with the repository's `pyproject.toml` settings.
- Target line length: **88 characters** (Ruff may retain longer strings or comments).
- Indentation: **4 spaces**, never tabs.
- Use **double quotes** and **LF** line endings; preserve magic trailing commas.
- One logical statement per line.

Example:
```python
def calculate_total(prices: list[float]) -> float:
    return sum(prices)
```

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

Avoid abbreviations unless they are widely understood.

---

### Type Hints & Static Typing

- Use **type hints by default**.
- Prefer built‑in generics (`list[str]`) over `typing.List`.
- Use `Optional[T]` or `T | None` explicitly.
- Validate types with **mypy** or **Pyright**.

Example:
```python
from typing import Iterable

def mean(values: Iterable[float]) -> float | None:
    values = list(values)
    if not values:
        return None
    return sum(values) / len(values)
```

---

### Docstrings & Comments

- Follow **PEP 257**.
- Use **Google‑style docstrings**.
- Docstrings are required for all public modules, classes, and functions.

Example:
```python
def normalize_username(username: str) -> str:
    """Normalize a username for consistent comparison.

    Args:
        username: Raw user‑provided name.

    Returns:
        A normalized, lowercase username.
    """
    return username.strip().lower()
```

**Comments**
- Explain *why*, not *what*.
- Avoid redundant or obvious comments.

---

### Functions & Methods

- Keep functions small and focused.
- Prefer pure functions when possible.
- Avoid hidden side effects.
- Explicit is better than clever.

Bad:
```python
def process(x): return x.strip().lower() if x else None
```

Good:
```python
def process(value: str | None) -> str | None:
    if value is None:
        return None
    return value.strip().lower()
```

---

### Classes & Design

- Follow **Single Responsibility Principle**.
- Prefer composition over inheritance.
- Keep public APIs small and explicit.
- Use `@dataclass` when appropriate.

Example:
```python
from dataclasses import dataclass

@dataclass(frozen=True)
class User:
    id: int
    email: str
```

---

### Error Handling

- Catch **specific exceptions only**.
- Never use bare `except:`.
- Raise meaningful, domain‑specific errors.

Example:
```python
class ConfigError(Exception):
    pass


def load_config(path: str) -> dict:
    try:
        with open(path) as file:
            return json.load(file)
    except FileNotFoundError as exc:
        raise ConfigError(f"Missing config: {path}") from exc
```

---

### Immutability & Constants

- Use constants for fixed values.
- Prefer immutable data structures.

```python
MAX_RETRIES = 3
SUPPORTED_FORMATS = ("json", "yaml")
```

---

### Imports & Modules

- Order imports:
  1. Standard library
  2. Third‑party
  3. Local application
- One import per line.
- Avoid wildcard imports.

Example:
```python
import json
from pathlib import Path

import requests

from app.settings import Settings
```

---

### Logging

- Use the `logging` module.
- Never use `print` for production code.
- Do not log secrets or personal data.

```python
import logging

logger = logging.getLogger(__name__)
logger.info("Job started")
```

---

### Asynchronous Code

- Use `async`/`await` for I/O‑bound work.
- Do not block the event loop.
- Prefer `asyncio`, `httpx`, and native async libraries.
- Prefer native async I/O over wrapping synchronous libraries in `asyncio.to_thread()`.
- `asyncio.to_thread()` is acceptable for CPU-bound helpers or narrow compatibility bridges, but it is not the preferred end state for network or filesystem I/O when an async-native library already exists.
- During code smell reviews, treat “non-blocking because it runs in a thread” and “async-native I/O” as different quality levels and call out the latter when it matters.

```python
async def fetch_data(client: httpx.AsyncClient, url: str) -> str:
    response = await client.get(url)
    response.raise_for_status()
    return response.text
```

---

### Testing

- Use **pytest**.
- Write unit tests for all critical logic.
- Tests should be deterministic and isolated.

Example:
```python
def test_mean_empty():
    assert mean([]) is None
```

---

### Security Best Practices

- Treat all external input as untrusted.
- Use parameterized queries for databases.
- Store secrets in environment variables or secret managers.
- Avoid hard‑coding credentials.

---

### Performance Guidelines

- Prefer generators for large data sets.
- Use built‑in functions and libraries.
- Optimize for readability first; measure before optimizing.

```python
squares = (x * x for x in range(10_000))
```

---

### Tooling & Automation

Use the following tools:

| Tool | Purpose |
|-----|--------|
| Ruff | Formatting and linting |
| mypy / Pyright | Type checking |
| pytest | Testing |
| isort | Import sorting |

All tools should be configured in `pyproject.toml`.

---

### Dependency Management

- Use virtual environments.
- Prefer **Poetry** or **pip‑tools**.
- Lock dependency versions.
- Avoid unused dependencies.

---

### Version Control Practices

- Write clear, imperative commit messages.
- Keep commits small and focused.
- Use feature branches.
- Require code review before merging.

---

### Pre‑Merge Checklist

Before merging any change:

- [ ] Code formatted (`./.venv/bin/python -m ruff format --check backend/`)
- [ ] Linting passes
- [ ] Type checks pass
- [ ] Tests added and passing
- [ ] No secrets or sensitive data committed
- [ ] Documentation updated

---

**Guiding Principle:**
> *Code is read far more often than it is written. Optimize for the reader.*
