# Developer documentation and ownership

Moonwalker runs as one application instance with multiple dashboard clients.
Durable architecture explanations belong in this repository so contributors can
understand and maintain the system without access to an individual machine.

## Runtime and data boundaries

| Concern | Owner and responsibility |
|---|---|
| Application lifecycle | [app.py](../backend/app.py) and [runtime_services.py](../backend/service/runtime_services.py) own startup, supervised tasks, and shutdown. |
| Configuration | [config/settings.py](../backend/service/config/settings.py) persists settings through the lazy `service.config` public surface; runtime-metadata discovery lives in [strategies/capability.py](../backend/service/strategies/capability.py) and [signals/discovery.py](../backend/service/signals/discovery.py), reached through their lazy public surfaces; [config/contract.py](../backend/service/config/contract.py) defines the shared high-risk configuration contract; [config/migrations.py](../backend/service/config/migrations.py) applies versioned config migrations (the signal-settings migration). `config/views.py` derives typed runtime views, `config/persistence.py` owns persistence decisions and the runtime store, and `config/redaction.py` redacts secrets at public boundaries. |
| MSV baseline | [infra/msv.py](../backend/service/infra/msv.py) owns the minimum-supported-version preflight and the floor marker, reached through the lazy `service.infra` public surface; [infra/database.py](../backend/service/infra/database.py) records the floor marker for a fresh install during init, before schema history, and runs the gated ledger-hygiene prune (retention policy: [operations](operations.md), "Migration ledger retention"). |
| Signal entry | [signals/admission.py](../backend/service/signals/admission.py) coordinates admission through the lazy `service.signals` public surface; the order service remains the central execution boundary. Accumulation entry shares the admission lock through `pending_admission_boundary()`. |
| Strategy Builder | [strategies/catalog.py](../backend/service/strategies/catalog.py), [strategies/capability.py](../backend/service/strategies/capability.py), [strategies/ir.py](../backend/service/strategies/ir.py), [strategies/conditions.py](../backend/service/strategies/conditions.py), [strategies/runtime.py](../backend/service/strategies/runtime.py), [strategies/persistence.py](../backend/service/strategies/persistence.py), [strategies/charts.py](../backend/service/strategies/charts.py), and [strategies/presets.py](../backend/service/strategies/presets.py) own Strategy Builder graphs through the lazy `service.strategies` public surface; production code outside the context uses only that surface. See [the Strategy Builder guide](strategies.md). |
| Trading data | [trading/trading_contracts.py](../backend/service/trading/trading_contracts.py), [orders/exchange/evidence_types.py](../backend/service/orders/exchange/evidence_types.py), and [orders/contracts/persistence.py](../backend/service/orders/contracts/persistence.py) define intent, execution, and persistence contracts (the records and the transactional write helpers share one module since Phase 6d). |
| AI work | [work_queue.py](../backend/service/autopilot/trust/work_queue.py) bounds background work; provider transport, analytics, and calibration have separate modules behind the AI Trust facade in the `service.autopilot` package. |
| Accumulation | [accumulation/runtime.py](../backend/service/accumulation/runtime.py) owns orchestration; shared Strategy Builder graphs feed pure calculations while the execution journal, capital checks and fill accounting enforce purchases. See [lifecycle boundaries](explanation-accumulation-lifecycle.md). |
| Recovery sizing | [trading/recovery_sizing.py](../backend/service/trading/recovery_sizing.py) owns the shared sizing-policy definitions (`RecoverySizingPolicy`, `normalize_recovery_sizing_mode`, `resolve_recovery_atr_timeframe`, sizing-mode constants) through the lazy `service.trading` surface; [dca/recovery_sizing.py](../backend/service/dca/recovery_sizing.py) keeps the config-to-policy building and sizing calculations and re-exports the policy and resolver; [dca/engine.py](../backend/service/dca/engine.py) integrates strategy signals, balances, diagnostics, and order execution. |
| Accumulation identity | [trading/accumulation_identity.py](../backend/service/trading/accumulation_identity.py) owns the shared accumulation decision identity (`AccumulationIdentity`, `AccumulationLifecycle`, `AccumulationStateError`) through the lazy `service.trading` surface; [accumulation/contracts.py](../backend/service/accumulation/contracts.py) keeps the custody/observation contracts and re-exports the identity types; [orders/contracts/lifecycle.py](../backend/service/orders/contracts/lifecycle.py) imports `AccumulationIdentity` from `service.trading` instead of `accumulation.contracts`. |
| Bounded decimal validation | [trading/bounded_decimal.py](../backend/service/trading/bounded_decimal.py) owns the shared bounded-decimal validator (`canonical_decimal`) through the lazy `service.trading` surface; [orders/exchange/evidence_types.py](../backend/service/orders/exchange/evidence_types.py) and [accumulation/contracts.py](../backend/service/accumulation/contracts.py) keep thin delegating wrappers (plain `ValueError` vs `AccumulationStateError` with chaining), and [orders/admission/capital_budget.py](../backend/service/orders/admission/capital_budget.py) reads the validator and `AccumulationStateError` from `service.trading`, so malformed reservation checkpoints still block admission. |
| Browser access policy | [infra/origin_policy.py](../backend/service/infra/origin_policy.py) owns origin checks, reached through the lazy `service.infra` public surface. Origin checks are not an authentication system. |

For the operator-facing behavior, see [safety-order sizing](dynamic-so.md),
[AI Trust calibration](ai-trust.md), [configuration](configuration.md), and
[operations](operations.md).

## Maintained design notes

- [Dashboard history loading](designs/delta-loading.md): browser caching,
  the implemented server-side timeline cache with its evaluation, the
  decision against the proposed incremental fetch, and the remaining
  proposal for a configurable snapshot cadence.
- [Denying future entries](designs/denylist-symbol-from-open-trade.md):
  entry-only semantics, server-side append, and full-form replacement limits.
- [Product record](../PRODUCT.md) and [design system](../DESIGN.md):
  durable product and visual constraints.
- [Project backlog](../TODOS.md): unfinished work; completed items live in
  the [TODOS archive](../TODOS-archive.md).

Dynamic DCA and accumulation are supported trade modes. Accumulation retains
managed inventory until an explicit sale and does not use DCA's automatic exits.
Valid accumulation configuration survives reload and backup normalization;
backup restore rejects removed Sidestep config keys and identifies their
`trade_mode` replacement. Historical Sidestep plans do not describe a
supported runtime capability. See the [accumulation reference](accumulation.md)
and [recovery guide](howto-recover-accumulation.md).

The old Control Center audit's proposed theme unification has since been
implemented: [themeStore.ts](../frontend/src/theme/themeStore.ts) owns the
resolved scheme used by CSS and Naive UI. Historical audit scores are not
current verification results.

Browser preference access is guarded by
[safeStorage.ts](../frontend/src/helpers/safeStorage.ts). Use its text helpers
for literal preference values and its JSON helpers for structured caches.
Storage is resolved inside the exception boundary, including when callers
provide an injected window. Missing or blocked storage returns no saved value
and leaves the current in-memory preference usable.

Historical profit and uPNL chart frame styles share the `.performance-chart`
rules in [main.css](../frontend/src/assets/main.css). Each component retains its
own placeholder background; `.chart-wrap` remains available to dashboard layout
overrides.

Frontend builds use Vite's automatic chunk splitting to preserve the router's
lazy view boundaries, plus one deliberate manual group: a stable `vendor`
chunk for the Vue runtime and Pinia, which dominate the startup bundle and
rarely change between deploys. Package-wide manual groups can pull chart and
form code into startup through shared dependencies, so naive-ui and the charts
stay on automatic splitting. The production-build regression test checks that
startup contains no chart modules, stays below 250 KB gzip, and keeps the
vendor chunk boundary stable (vue/@vue/pinia in, naive-ui out).

## Where documentation belongs

- Keep user instructions, configuration reference, API contracts, operations,
  and maintained architecture/design explanations in the repository.
- Keep reusable project requirements and unresolved work in maintained design
  notes or `TODOS.md`, with proposed behavior clearly labeled.
- Keep agent session transcripts, review scorecards, local database observations,
  screenshots, temporary implementation plans, and handoff notes in local
  project storage under `~/.gstack/projects/<project-slug>/`.
- Before removing an agent artifact, preserve its original and extract any
  still-relevant decisions or unfinished work into repository documentation.
- Do not link user documentation to machine-specific archive paths or require
  local agent state to understand the project.

For this repository, the gstack project slug is `TBMoonwalker-moonwalker`.
The 2026-09-26 cleanup preserved original plans and audit reports in the local
`docs-archive/2026-09-26/` directory under that project home, with a SHA-256
manifest. The archive is historical context; it is not part of the application
or required for builds.

## Verification

### Python dead code

Vulture is pinned in `backend/requirements-dev.in` and its generated hash lock.
Install development tools into the dedicated development environment:

```bash
./scripts/install_python_dependencies.sh \
  "$PWD/.venvs/dev/bin/python" "$PWD/backend/requirements-dev.txt"
```

From the repository root, run either scan:

```bash
# Conservative scan: settings come from pyproject.toml.
./.venvs/dev/bin/python -m vulture

# Broader review, ordered by the size of each candidate.
./.venvs/dev/bin/python -m vulture --min-confidence 60 --sort-by-size
```

Both scans include `backend/` (including its tests) and `scripts/`. Vulture
parses source without importing or running the application. It exits with code
3 when it finds candidates; configuration or parsing errors are separate
failures. The default confidence threshold is 100; the broader scan also
reports unused function, class, attribute, and variable candidates.

Confidence values are tool heuristics, not proof that an API can be removed.
Unused callback parameters can be required by a protocol, and pytest fixture
arguments can perform setup without being referenced in a test body. Dynamic
controller discovery, signal plugin methods, indicator lookup, and Tortoise ORM
fields can also produce false positives. Review call sites, framework contracts,
and tests before changing code. Keep any future allowlist limited to confirmed
framework uses and document the owning contract; do not generate and accept an
allowlist from every reported candidate.

Both scans remain on-demand checks rather than CI gates while existing
candidates are reviewed. `./run.sh start` switches `.venv` between release slots
and installs runtime dependencies only; use `.venvs/dev` for a stable development
tool environment, or reinstall the development lock into the current `.venv`.

### Frontend dead code

Run `npm --prefix frontend run knip` from the repository root to report unused
files, exports, types, and dependencies. Knip is pinned in the frontend lockfile;
`npm ci --ignore-scripts` installs it alongside the other development tools.
[knip.ts](../frontend/knip.ts) includes the legacy Node tests and source
files. Knip's Vue, Vite, Vitest, and Playwright plugins discover the application
and configured test entrypoints.

The command returns a nonzero exit code when it finds issues. The Knip-only
compiler turns literal `loadFrontendModule()` calls in legacy tests into ordinary
module references, including namespace property access. It parses test source
without executing the loader or changing how tests run. Dynamic path expressions
still require manual review. No blanket exclusions suppress candidates. Knip
remains an on-demand check rather than a CI gate.

Follow [AGENTS.md](../AGENTS.md), [dependency policy](dependencies.md), and the
[pre-update supply-chain review workflow](howto-update-dependencies.md).
The full CI run (`./ci.sh` from `scripts/`) is the shipment gate, executed by
`/gstack-ship`; use the Health Stack checks in AGENTS.md for quick
verification between changes. On macOS, put Homebrew
`node` (26.x) on PATH as documented in AGENTS.md. Documentation-only changes should
verify relative links, source-backed claims, and `git diff --check`.


### Shared order execution ownership

`PlacementWorkflow.begin` prepares and claims classic orders; accumulation retains
its transactional activation/capital checks when claiming its orders. Once claimed,
both modes use `PlacementWorkflow.submit` to journal accepted evidence or uncertain
outcomes. The shared `service/orders/exchange/` managers own CCXT submission,
precision, balance, fee evidence and bounded order lookup. `ExchangeOrderReport`
in `evidence_types.py` owns exact cumulative fill facts. The common workflow does
not choose strategies, acquire capital or authorize sales.

Mode-owned services live in `service/dca/` and `service/accumulation/`:

- `dca/engine.py` is the Dynamic DCA engine; `from service.dca import Dca` remains
  the public export. Importing a calculation or exchange adapter does not load
  that engine.
- `dca/exchange.py` provides `DcaExchange`, a specialization of the shared
  `Exchange` transport with the same client owner. It applies DCA fee deduction
  and legacy buy payload adaptation, sale metrics and close-result shaping.
  Normal execution and recovered orders use the same finalizers. DCA limit and
  fallback policy lives in its `limit_orders.py`, `limit_fills.py`,
  `limit_sell.py`, `sell_execution.py` and `sell_status.py` modules; these reuse
  shared submission, lookup and cancellation mechanics.
- `dca/dust.py` owns DCA remainder orchestration. `DcaOrderLifecycle`
  delegates its existing dependencies; `orders/contracts/persistence.py`
  retains atomic execution/history/archive writes. Cache invalidation and
  notifications occur after persistence.
- `dca/finalization.py` owns classic-DCA trade finalization: persistence,
  closed-trade statistics, TP limit sell payload building, entry-size retry,
  unsellable-state reset, order-status predicates, and the two
  `MonitoringService.notify_trade` seams (`trade.buy` / `trade.sell`).
  Functions take an explicit `DcaFinalizationContext` built from the current
  collaborators at call time; the caller guarantees exclusivity (runtime
  lifecycle lock or startup ordering).
- `dca/order_lifecycle.py` owns the DCA execution lifecycle
  (`DcaOrderLifecycle`): buy/sell receipt, TP limit arm/cancel/reconcile,
  stop signals, manual operations, and the durable placement-intent
  transitions behind them. It calls `dca/finalization.py` for persistence
  and `orders/contracts/order_routing.py` for ownership, snapshot and
  operator-result decisions.
- `orders/contracts/order_routing.py` owns the mode-neutral lifecycle routing
  (`OrderLifecycleRouting`): the legacy-mutation ownership guard for
  accumulation symbols, snapshot-currency validation, trade-state loading,
  and the operator mutation-result contract. It is shared by
  `PlacementRecoveryEntry` and `DcaOrderLifecycle`.
- `orders/placement/recovery_entry.py` is the mode-neutral startup recovery entry
  (`PlacementRecoveryEntry`): it receives a caller-constructed recovery
  lifecycle through the orders-owned `PlacementRecoveryLifecycle` protocol
  (implemented by `DcaOrderLifecycle`; the application owns both
  constructions), owns the `accumulation_recovery` seam and the startup
  reconciliation entry point `reconcile_placement_intents`, which reads the
  seam when it builds the reconciler, and builds the operator
  placement-repair service over the shared recovery resume handler. The
  DCA recovery-handler callback wiring is owned once, on
  `DcaOrderLifecycle.build_recovery_handler()`.
- `accumulation/exchange.py` composes the shared transport for its exact,
  preflighted orders. `runtime.py`, `accounting.py` and `dust.py` retain its
  activation, inventory/basis and archive lifecycle. Its fee adapters reuse the
  shared order report and authenticated hydration, preserving domain errors and
  checkpoint formats.

Both modes reuse the existing minimum-notional parser. Unknown limits, precision
errors, owned inventory and dust authorization retain their mode-specific rules.
The shared layer never substitutes DCA deal accounting for accumulation inventory
accounting. Clients, caches, locks, retry limits and database identities keep their
existing owners. Buy finalizer logs contain selected facts rather than arbitrary
order metadata.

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

Demo mode uses exchange demo accounts and therefore journals orders like live mode.
Recovery must validate the persisted account/environment scope before private
lookup or saved-result replay. Preserve historical identities and payload shapes;
an unscoped legacy record is unresolved evidence, not permission to bind the current
account. Do not migrate historical financial data to make recovery pass.

`GET /trades/executions/{deal_id}` projects adopted CSV purchases separately from
native fills. Keep CSV rows out of the execution ledger and routine WebSocket
status snapshots. Validate their receipt's exact deal identity on every read.


### Frontend type checking

`cd frontend && npm run type-check` explicitly checks the application, test and
Node tooling projects with `--noEmit`. The root references file alone does not
check those projects. Test configuration includes the application sources it
imports, and path aliases resolve without the deprecated `baseUrl` option.
The mandatory CI type-check step uses this same command; builds also run it.
