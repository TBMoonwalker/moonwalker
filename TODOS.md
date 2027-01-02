# TODOS

## Next up

### Backend refactor Phase 6q — Watcher live candles

**Implemented** on `codex/phase-6q-watcher-live-candles` from
`596023ee` (focused run: 512 tests passed — the 500-test baseline plus
12 added; full backend suite: 4,272 passed, 9 skipped; coverage
ratchet passed; `candles.py` at 37/37 lines and 10/10 branches,
`engine.py` at 77/92 branches, `runtime.py` at 26/28 lines and 1/2
branches; the `MOONWALKER_RUN_E2E=1 ./ci.sh` ship gate, PR and merge
record pending the ship step). This fifth PR of the
[Watcher split](docs/designs/backend-target-architecture.md#migration-phases)
groups live-candle updates, snapshot copying and eviction in internal
`backend/service/orchestration/candles.py`. Each active runtime keeps one
forming candle per symbol. Only a strictly newer timestamp produces a
closed-candle payload for the OHLCV queue.

Keep `marketdata/live_candles.py` as the public reader for charts and
replay. Leave price gating, trading decisions, worker supervision, queue
limits, database writes and exchange recovery unchanged. Defer trading
decision coordination and Watcher completion checks to later slices.

#### Phase 6q execution plan

1. [x] **Characterize the current paths.** Extend `test_watcher_ohlcv_merge.py`
   and `test_watcher_runtime.py` before moving code. Capture the live row,
   returned payload, queue order and snapshots across equal, older and
   newer timestamps. Exercise two symbols and replacement of the active
   runtime. Save the dependency matrix and branch reports.
2. [x] **Extract the candle operations.** Move `merge_candle` and
   `prepare_ohlcv_write` from `runtime.py` into `candles.py`. Add snapshot
   and discard helpers operating on the same `WatcherRuntimeState.candles`
   mapping. Keep state allocation and active-runtime lookup in `runtime.py`.
   Use no second store, cached active state, database access or engine
   import in the new module. Retarget tests that call the moved helpers.
3. [x] **Wire the engine.** Delegate from `Watcher.get_live_candle_snapshot`
   through the runtime accessor that resolves the active state on every
   read. Route candle preparation and dropped-symbol cleanup through the
   extracted operations. Keep last-price cleanup before exchange checks.
   Preserve `push_event` price filtering and accumulation notifications.
   In `process_events`, record the heartbeat and dispatch DCA before
   candle preparation. Enqueue only a returned closed payload.
4. [x] **Verify consumer isolation.** Re-run `test_app_startup.py` for
   binding before initialization and unbinding on failure and shutdown.
   Exercise chart and replay cases below through the market-data reader.
   Verify that a new runtime becomes visible without rebinding and that
   mutating one caller's list cannot affect the next read.
5. [x] **Guard the package.** Register `orchestration.candles` in
   `test_context_dependency_guards.py` and update member and fresh-process
   expectations in `test_orchestration_package_guards.py`. Probe both import
   orders and keep `Watcher` the sole public export. Preserve D5 with one
   incoming edge from `app.py`, no orchestration imports from market data
   or analytics, no new cycles and no exceptions.
6. [x] **Verify and document.** Compare coverage of moved branches and
   run the full ratchet. Neither engine nor runtime has a pinned floor.
   Update the target map, [current architecture](docs/explanation-backend-architecture.md),
   [live-candle guide](docs/explanation-market-data.md#closed-candles-vs-the-live-candle)
   and `AGENTS.md`. Run `cd scripts && MOONWALKER_RUN_E2E=1 ./ci.sh` before
   shipping. Record the PR, merge SHA and green main checks.

**Acceptance checks**

- [x] **Merge and rollover.** Use only the last row of a multi-row update.
  The first row for a symbol seeds memory. Older timestamps leave it intact.
  Equal timestamps keep the original open, maximum high, minimum low and
  latest close. Use incoming volume when equal or greater, otherwise add
  it to prior volume. A newer timestamp emits the previous merged row
  once with its original timestamp and symbol, then retains the new row.
- [x] **Lifecycle.** Missing symbols and an unbound reader return `None`.
  Drop a symbol with no exchange attached and verify both its candle and
  last price are cleared. Retain other symbols. Re-adding the dropped
  symbol must start fresh without emitting the stale candle.
- [x] **Charts and replay.** In `test_data_ohlcv_serialization.py` verify
  bounded chart requests exclude the live candle and a live timestamp
  equal to the start is excluded. In `test_trade_replay_archive.py` verify
  inclusive window endpoints and live-row precedence on duplicate timestamps.
  Re-run the Phase 6p worker tests for unchanged batching and overflow.

**Focused verification** — Run from the repository root in Bash or Zsh.
On `596023ee`, 500 tests passed, covering 65/92 engine branches and
8/10 runtime branches.

```bash
T=$(mktemp -d "${TMPDIR:-/tmp}/moonwalker-test.XXXXXX") &&
  env MOONWALKER_DB_URL="sqlite://$T/test.sqlite" COVERAGE_FILE="$T/.coverage" \
    PYTEST_ASYNCIO_MODE=auto PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
    ./.venvs/dev/bin/python scripts/run_pytest.py -p pytest_asyncio.plugin \
    -p pytest_cov.plugin --cov=backend/service/orchestration --cov-branch \
    --cov-report="json:$T/coverage.json" -q -rs backend/tests/test_watcher_*.py \
    backend/tests/test_{app_startup,orchestration_package_guards,context_dependency_guards}.py \
    backend/tests/test_{config_views,marketdata_package_guards,coverage_thresholds}.py \
    backend/tests/test_{signal_reload,signal_runtime,trade_replay_archive}.py \
    backend/tests/test_{dca_config_snapshot,database_init_regression}.py \
    backend/tests/test_{data_ohlcv_serialization,data_history_sync,trade_replay_indicators}.py
./.venvs/dev/bin/python backend/tests/test_context_dependency_guards.py
env MYPYPATH=backend ./.venvs/dev/bin/python -m mypy --config-file mypy.ini backend/
git diff --check
```

**Full backend coverage** — Run before and after the extraction with
localhost access for the shared Redis launcher test. On `596023ee`, 4,260
tests passed and 9 skipped. The suite covered 66/92 engine branches,
8/10 runtime branches and 15/16 worker branches. All 28 critical module
floors passed.

```bash
T=$(mktemp -d "${TMPDIR:-/tmp}/moonwalker-test.XXXXXX") &&
  env MOONWALKER_DB_URL="sqlite://$T/test.sqlite" COVERAGE_FILE="$T/.coverage" \
    PYTEST_ASYNCIO_MODE=auto PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
    ./.venvs/dev/bin/python scripts/run_pytest.py -p pytest_asyncio.plugin \
    -p pytest_cov.plugin --cov="$PWD/backend" --cov-branch \
    --cov-report="json:$T/coverage.json" -q backend/tests/ &&
  ./.venvs/dev/bin/python scripts/check_coverage_thresholds.py "$T/coverage.json"
```

### Backend refactor Phase 6p — Watcher queue workers

**Complete** — [PR #276](https://github.com/TBMoonwalker/moonwalker/pull/276)
merged at `596023ee`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/53158598518)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/53158598077)
passed on `main`.

DCA dispatch and OHLCV batch writing now live in `orchestration/workers.py`.
Watcher retains queue construction, event consumption, worker supervision
and shutdown.

### Backend refactor Phase 6o — Watcher symbol targets

**Complete** — [PR #275](https://github.com/TBMoonwalker/moonwalker/pull/275)
merged at `0377d469`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/53118182226)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/53118181899)
passed on `main`.

`orchestration/symbol_targets.py` now combines trade, signal and mandatory
symbols. `WatcherRuntimeState` remains the single owner of mutable target
state. Watcher retains the trade hooks and task reconciliation.

### Backend refactor Phase 6n — Watcher history warmup

**Complete** — [PR #274](https://github.com/TBMoonwalker/moonwalker/pull/274)
merged at `35a44bac`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/53101293149)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/53101293358)
passed on `main`.

`HistoryWarmup` owns BTC pulse and active-trade strategy history warmup.
Watcher coordinates scheduling, startup waits and shutdown. A timeout
cancels the BTC task while shielded strategy warmup continues.

### Backend refactor Phase 6m — Watcher stream health

**Complete** — [PR #273](https://github.com/TBMoonwalker/moonwalker/pull/273)
merged at `a4460d1c`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/53045730840)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/53045730802)
passed on `main`.

Each Watcher now owns a `StreamHealth` instance for heartbeat tracking
and stall detection. The engine retains the watchdog loop and performs
exchange recovery and symbol task restarts in the main loop.

### Backend refactor Phase 6l — recovery ATR timeframe

**Complete** — [PR #272](https://github.com/TBMoonwalker/moonwalker/pull/272)
merged at `a43808de`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/53014163836)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/53014163153)
passed on `main`.

The Config review is complete. `resolve_recovery_atr_timeframe` lives in
`trading/recovery_sizing.py`. Config now reads it through `service.trading`
and no longer imports DCA. The three DCA → config imports remain.

### Backend refactor Phase 6k — strategy and signal plugin discovery

**Complete** — [PR #271](https://github.com/TBMoonwalker/moonwalker/pull/271)
merged at `5d2be2e2`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52955618361)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52955617434)
passed on `main`.

Supported built-ins now come from `strategies/capability.py` and signal
plugins from `signals/discovery.py`. Config refreshes both lists together
on full and keyed loads. Generic JSON storage remains in Config.

### Backend refactor Phase 6j — signal settings serialization

**Complete** — [PR #270](https://github.com/TBMoonwalker/moonwalker/pull/270)
merged at `e6548516`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52917969600)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52917968880)
passed on `main`.

`serialize_typed_signal_settings` in `signals/settings.py` now checks
the storage type for persisted writes. Config still handles deletions,
and migrations retain the original one-argument serializer. The signals
settings module now has a 72% branch coverage floor.

### Backend refactor Phase 6i — trade mode validation

**Complete** — [PR #269](https://github.com/TBMoonwalker/moonwalker/pull/269)
merged at `aad42b28`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52811661010)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52811660534)
passed on `main`.

Entry-mode input checks now live alongside proposed-state validation in
`backend/service/accumulation/config.py`. Config reaches them through the
lazy `service.accumulation` API. Both settings and accumulation configuration
retain 72% branch coverage floors.

### Backend refactor Phase 6h — backup classification and restore

**Complete** — [PR #268](https://github.com/TBMoonwalker/moonwalker/pull/268)
merged at `51ecb06a`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52741571359)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52741570775)
passed on `main`.

Legacy waiting-state columns and campaign residue checks now live in
`backend/service/operations/backup.py`. The startup check retains its
independent SQL predicate in `infra/database.py`.

### Backend refactor Phase 6g — analytics replay

**Complete** — [PR #267](https://github.com/TBMoonwalker/moonwalker/pull/267)
merged at `02444e05`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52710009496)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52710009394)
passed on `main`.

Replay candle archives, the lifespan-owned repair queue and indicator
overlays now share `backend/service/analytics/replay.py`. Keep the initial
archive in the close transaction and repair after commit.

### Backend refactor Phase 6f — market data enrichment

**Complete** — [PR #266](https://github.com/TBMoonwalker/moonwalker/pull/266)
merged at `f56bc222`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52686973661)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52686973663)
passed on `main`.

Rank lookup, ATH caching and external volume parsing now share
`backend/service/marketdata/enrichment.py`. The 76% branch coverage floor
moved with them. The previous local Firefox launch failure was also
reproduced on the pre-merge base. GitHub's dry-run E2E job passed.

### Backend refactor Phase 6e — market data consolidation

**Complete** — [PR #265](https://github.com/TBMoonwalker/moonwalker/pull/265)
merged at `368823c4`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52533780682)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52533780081)
passed on `main`.

OHLCV processing and history synchronization now live in
`backend/service/marketdata/data.py`. The standard-library-only
`data_timeframes.py` remains separate so timeframe calculations can load
without pandas, models, exchange transport or live candle bindings.

### Backend refactor Phase 6d — order persistence contracts

**Complete** — [PR #264](https://github.com/TBMoonwalker/moonwalker/pull/264)
merged at `5d5bbe5d`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52483633434)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52483632464)
passed on `main`.

The record definitions and transactional writes now share
`backend/service/orders/contracts/persistence.py`. Flow imports record
types under `TYPE_CHECKING` and stays independent of the write module
at runtime.

### Backend refactor Phase 6c — order flow contracts

**Complete** — [PR #263](https://github.com/TBMoonwalker/moonwalker/pull/263)
merged at `0e4cb0ac`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52385268960)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52385268255)
passed on `main`.

Request parsing, manual intents, payloads and close helpers now share
`orders/contracts/flow.py`. The independent `orders/contracts/symbols.py`
owns symbol normalization so exchange evidence can load without flow.

### Backend refactor Phase 6b — order lifecycle contracts

**Complete** — [PR #262](https://github.com/TBMoonwalker/moonwalker/pull/262)
merged at `29f83103`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52356703828)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52356702317)
passed on `main`.

Mutation locking, snapshot identity and ownership routing now share
`backend/service/orders/contracts/lifecycle.py` with a 100% branch floor.
The process-wide coordinator remains shared by both modes.

### Backend refactor Phase 6a — exchange order managers

**Complete** — [PR #261](https://github.com/TBMoonwalker/moonwalker/pull/261)
merged at `09dcf57a`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52330627859)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52330627644)
passed on `main`.

The four manager classes now share `backend/service/orders/exchange/orders.py`.
Transport and the DCA subclasses use the consolidated module. See the
[exchange reference](docs/reference-exchange.md).

### Phase 5 closeout — DCA sell fallback

**Complete** — [PR #260](https://github.com/TBMoonwalker/moonwalker/pull/260)
merged at `27d5ac42`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52295052835)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52295052236)
passed on `main`.

#### Phase 5 completion checks

- [x] **Inventory.** Phases 5a–5j and the live candle prerequisite are
  complete. The fallback moved unchanged to `backend/service/dca/sell_fallback.py`.
  Only `__init__.py` and `runtime_services.py` remain at the service root.
- [x] **Dependencies.** The package and context guards pass with 62 DCA →
  orders module pairs, one entry → orchestration pair and no exceptions.
  Orders imports neither mode. Ledger → orders and analytics → entry remain
  absent. The guard rejects the old flat fallback module.
- [x] **Coverage.** All 26 pinned paths exist. The coverage ratchet passed
  with the migrated floors, including 85% for schema migrations and 73%
  for DCA order lifecycle.
- [x] **Shipment.** The merged commit passed both checks above. The focused
  verification for Phase 6a also covers the fallback, recovery, orders split
  and package guard suites on this commit.

### Backend refactor Phase 5j — infrastructure

**Complete** — [PR #259](https://github.com/TBMoonwalker/moonwalker/pull/259)
merged at `905005b1`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52262352039)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52262351018)
passed on `main`.

The eight infrastructure modules now live under `backend/service/infra/`
with a lazy public API. The 85% branch floor follows
`infra/schema_migrations.py`. See `test_infra_package_guards.py` and the
[migration guide](docs/howto-add-migrations.md).

### Backend refactor Phase 5i — operations

**Complete** — [PR #258](https://github.com/TBMoonwalker/moonwalker/pull/258)
merged at `ee57dae6`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52244230398)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52244230594)
passed on `main`.

Backup, vintage checks and log viewing now live under
`backend/service/operations/`. The run log uses `helper.logger.REPO_ROOT`
and service logs use `helper.logger.LOG_DIR`. Backup consolidation remains
scheduled for Phase 6.

### Backend refactor Phase 5h — analytics

**Complete** — [PR #257](https://github.com/TBMoonwalker/moonwalker/pull/257)
merged at `a7d9d096`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52167872367)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52167872088)
passed on `main`.

Six modules now live under `backend/service/analytics/`. Runtime services
bind a typed accumulation performance reader. The analytics → entry
dependency is gone. Replay and its repair queue remain separate until
Phase 6. See the [analytics reference](docs/reference-analytics.md).

### Backend refactor Phase 5g — autopilot and AI Trust

**Complete** — [PR #256](https://github.com/TBMoonwalker/moonwalker/pull/256)
merged at `a218d075`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52145754465)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52145754610)
passed on `main`.

The ten modules now live under `backend/service/autopilot/` with a lazy
public API. The 71%, 95% and 90% branch floors follow `trust/trust.py`,
`trust/analytics.py` and `trust/calibration.py` respectively. See
`test_autopilot_package_guards.py` and the [AI Trust guide](docs/ai-trust.md).

### Backend refactor Phase 5f — orchestration

**Complete** — [PR #255](https://github.com/TBMoonwalker/moonwalker/pull/255)
merged at `330b2eb1`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52127059784)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52127058795)
passed on `main`.

The four watcher modules now live under `backend/service/orchestration/`.
The app imports `Watcher` through the lazy public API. Chart and replay
readers still use market data snapshots. See `test_orchestration_package_guards.py`
and the [market data guide](docs/explanation-market-data.md).

### Backend refactor Phase 5e — trade ledger

**Complete** — [PR #254](https://github.com/TBMoonwalker/moonwalker/pull/254)
merged at `7f2b7baf`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52102284044)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52102284062)
passed on `main`.

Trade records and realized-profit queries now live in `ledger/trades.py`
and `ledger/realized.py` under `backend/service/`. Callers use the lazy
`service.ledger` API. Orders retains TP arming and cancellation writes.
See `test_ledger_package_guards.py` and the
[trade ledger reference](docs/reference-trade-ledger.md).

### Backend refactor Phase 5d — strategies

**Complete** — [PR #253](https://github.com/TBMoonwalker/moonwalker/pull/253)
merged at `d9a9c0ae`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52085727144)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52085726402)
passed on `main`.

The nine strategy sources now live in eight modules and a lazy public API
under `backend/service/strategies/`. The 76% and 67% branch floors follow
`strategies/ir.py` and `strategies/persistence.py` respectively. See
`test_strategy_package_guards.py` and the [Strategy Builder guide](docs/strategies.md).

### Backend refactor Phase 5c — signal intake

**Complete** — [PR #252](https://github.com/TBMoonwalker/moonwalker/pull/252)
merged at `f7bf071a`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52073307429)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52073307048)
passed on `main`.

The five intake modules now live under `backend/service/signals/` with
a lazy public API. The four plugins remain under `backend/signals/`.
The 77% branch floor follows `signals/admission.py`. See
`test_signal_package_guards.py` and the
[signal admission guide](docs/explanation-signal-admission.md).

### Backend refactor Phase 5b — market data package

**Complete** — [PR #251](https://github.com/TBMoonwalker/moonwalker/pull/251)
merged at `9df91517`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/52011534940)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/52011534676)
passed on `main`. CI passed on retry after the first run failed to observe
a queued mutation lock waiter in `test_manual_orders_cancel.py`.

The nine market data modules now live alongside `live_candles.py` in
`backend/service/marketdata/`. The lazy public API is covered by
`test_marketdata_package_guards.py`. The 76% branch floor follows
`marketdata/coin_market_cap.py`. Data and enrichment consolidation remains
scheduled for Phase 6.

### Phase 5 prerequisite — live candle snapshots

**Complete** — [PR #250](https://github.com/TBMoonwalker/moonwalker/pull/250)
merged at `dc67b50a`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51998156558)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51998155276)
passed on `main`.

Charts and replay now read through `service.marketdata.get_live_candle_snapshot`.
The app binds and clears the watcher reader. The dependency guards reject
direct and lazy imports of watcher runtime from either consumer. See the
[D5 decision](docs/designs/backend-target-architecture.md#serviceorchestration-phase-5-d5-answered-2026-12-19-option-a).

### Backend refactor Phase 5a — configuration package

**Complete** — [PR #249](https://github.com/TBMoonwalker/moonwalker/pull/249)
merged at `23d99c8e`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51983778637)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51983777956)
passed on `main`.

The seven configuration sources now live in six modules under
`backend/service/config/` with lazy public exports. The 72% branch coverage
threshold follows `config/settings.py`. See the
[module mapping](docs/designs/backend-target-architecture.md#module-mapping)
and `test_config_package_guards.py`. Mode validation and signal/strategy
serialization remain scheduled for Phase 6.

### Backend refactor Phase 4 — decouple orders from the trading modes and ledger

**Complete** — All seven dependency slices, three trading P1s, internal
orders guards and take-profit (TP) restart tests have merged.
[PR #248](https://github.com/TBMoonwalker/moonwalker/pull/248) landed
at `92a8dc2f`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51967415987)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51967415857)
passed on `main`.

#### TP arming and cancellation restart proof

**Verified** — The ten focused suites passed all 558 tests on the merged
tree. `backend/tests/test_placement_recovery_entry.py` covers rollback,
startup recovery with a fresh lifecycle and retry of the same operation.
Arming restores the original order once. Cancellation clears TP metadata
and accounts for zero or partial fills exactly once. Repeating startup
does not submit or cancel another order. Quarantined cancellations keep
readiness blocked until verified repair.

**Final architecture check** — The dependency matrix and
[guard requirements](docs/designs/backend-target-architecture.md#guard-tests-per-phase)
agree. Orders imports neither mode engine. The ledger has no orders
imports. Placement → exchange remains one-way and `EXCEPTIONS` is empty.
PR #250 subsequently moved both live-candle readers behind the market data API.

#### Phase 4 internal orders dependency guards

**Complete** — [PR #247](https://github.com/TBMoonwalker/moonwalker/pull/247)
merged at `66e6f487`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51939465948)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51939465342)
passed on `main`. The guards reject contracts → admission and
`capital_budget_logic` → `capital_budget` while allowing both reverse
directions. The exception set remains empty.

#### Phase 4 completion checks

- [x] Remove all ten dependency exceptions. The guard rejects orders →
  DCA/accumulation, ledger → orders and exchange → placement imports.
  The two live-candle readers were handled separately in Phase 5.
- [x] Verify production recovery wiring in `test_placement_reconciliation.py`
  and `test_manual_orders_proof.py`. These cover the real recovery entry
  and manual-order restart scenarios.
- [x] Verify TP accounting rollback and fresh-lifecycle operator repair
  in `test_order_persistence.py`, `test_orders_tp_limit_prearm.py` and
  `test_placement_repair.py`.
- [x] Verify acknowledged TP sells stay quarantined on lookup misses
  (`tp_limit_sell_guard_evidence` in `intents.py`, wired into
  `reconciliation.py` and `repair.py`; fresh-lifecycle proof in
  `test_placement_reconciliation.py` and miss-then-resolution proof in
  `test_placement_repair.py`).
- [x] Verify minimum-notional archival and retry after restart
  (`test_orders_tp_limit_prearm.py`,
  `test_orders_unsellable_archive.py`, `test_order_persistence.py`,
  `test_dca_finalization.py`).
- [x] Enforce both internal orders rules and verify both valid reverse imports.
- [x] Prove TP arming rollback, startup recovery and idempotent retry
  (`test_tp_arming_rollback_recovers_once_through_startup_after_restart`).
- [x] Prove TP cancellation rollback, startup recovery and idempotent retry
  (`test_tp_cancellation_rollback_recovers_once_through_startup_after_restart`,
  zero-fill and partial-fill; quarantine boundary in
  `test_quarantined_tp_cancel_stays_fail_closed_until_verified_repair`).
- [x] Review the final dependency graph and recovery evidence against the
  [migration plan](docs/designs/backend-target-architecture.md#migration-phases).

#### #7 follow-up — minimum-notional dust archival must not mark REJECTED persisted

**Status** — Merged in [PR #246](https://github.com/TBMoonwalker/moonwalker/pull/246)
at `2d32e409`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51920301897)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51920301809)
passed on `main`. The rejected intent remains terminal.

**CSV restart protection** — Durable `CsvImportIdentity` (symbol + CSV content hash)
records each import inside the import transaction and survives
`OpenTrades`/`Trades` deletion on close or dust archival; `_import_once`
and `import_from_csv` both consult it, so a restart cannot re-import the
same holdings as a fresh deal. Proof:
`test_csv_signal_restart_after_close_does_not_reimport`.

**Outcome (2026-12-24):** `_arm_tp_limit_order` now passes the rejected
intent as `audit_only_operation_ids` through `handle_partial_sell_status`
and `handle_unsellable_remainder` to `persist_unsellable_remainder`, which
validates it as a terminal `REJECTED` intent for the same symbol inside the
archive transaction and leaves it untouched; only executed-order ids are
marked `PERSISTED`. The archive also refuses to run without an open
trade, so a restart cannot re-archive the same remainder. Proof:
real-finalization arming in `test_orders_tp_limit_prearm.py`,
restart-is-noop archival in `test_orders_unsellable_archive.py`,
pre-commit failure + fresh-lifecycle retry in `test_order_persistence.py`,
and audit forwarding in `test_dca_finalization.py`. Behavior documented
in [docs/reference-placement-recovery.md](docs/reference-placement-recovery.md).


#### #7 follow-up — startup reconciliation must not retire acknowledged TP sells

**Status** — Merged in [PR #245](https://github.com/TBMoonwalker/moonwalker/pull/245)
at `40bc1085`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51558667682)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51558666552)
passed on `main`.

**Outcome (2026-12-24):** `tp_limit_sell_guard_evidence` in
`orders/placement/intents.py` distinguishes TP from ordinary limit sells
by the recorded `sell_reason`/`limit_price` from both `dca/order_lifecycle.py`
sell paths (`take_profit_prearm`, `take_profit` with a positive limit
price, and `trailing_take_profit` are TP; `stop_loss`, `autopilot_timeout`,
and `manual_sell` are ordinary; missing/unknown reasons (signal exits
persist `sell_reason=None`) and priceless `take_profit` are ambiguous and
fail closed). Startup reconciliation quarantines acknowledged TP/ambiguous
rows under `tp_limit_sell_unconfirmed` (acknowledged includes an
`ACCEPTED` `local_finalization_pending` row without an exchange id;
never-acknowledged rows keep the definitive miss release); operator repair
holds TP/ambiguous rows on a repeat miss
instead of `operator_repair_identity_not_found`, exiting only on verified
exchange evidence or explicit dismissal. Regression proof: fresh
`DcaOrderLifecycle` + `PlacementRecoveryEntry` double-restart in
`test_placement_reconciliation.py`, miss-then-open-resolution and
retry-once proof in `test_placement_repair.py`, and the predicate unit
test. Behavior documented in
[docs/reference-placement-recovery.md](docs/reference-placement-recovery.md).

#### #7 follow-up — TP failure-path accounting (both take-profit paths)

**Status** — Merged in [PR #244](https://github.com/TBMoonwalker/moonwalker/pull/244) at `7211b338`.
[CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51526408441) and
[CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51526407597) passed.

The cancellation restart test uses
`PlacementRecoveryEntry.build_placement_repair()`. It does not exercise
automatic startup reconciliation of both arming and cancellation.

**Outcome (2026-12-23):** `persist_tp_limit_cancellation` validates cancel
evidence before any write (missing/negative `filled`, and positive fills
without usable proceeds, raise `ValueError`); the cancel-confirm, pre-arm,
reconcile, and arming-failure-compensation sites check the persistence
result and quarantine the intent (or keep the TP metadata for retry)
instead of completing it on a false result. Reconcile partial fills book
and clear TP metadata in one `persist_partial_sell_execution`
transaction (`tp_order_id_to_clear`), and compensation books any
exchange-reported partial fill through `persist_tp_limit_cancellation`.
Regression proof: retryable-write-failure rollback and replay in
`test_order_persistence.py`, cancel-confirm/pre-arm/compensation failure
handling in `test_orders_tp_limit_prearm.py`, and the fresh-lifecycle
repair restart proof `test_failed_tp_cancel_replays_once_through_repair_after_restart`
in `test_placement_repair.py`.

### Separate follow-ups from Phase 4

These items remain open outside the Phase 4 completion criteria.

#### #7 follow-up — order_persistence.log visibility in the monitoring viewer

**What:** Add `order_persistence.log` to `DEFAULT_LOG_SOURCES` in
`backend/service/log_viewer.py`, or route the TP-write incident messages
through an allowlisted logger.

**Why:** Introduced by the #7 move: the TP arming/cancellation failure
messages previously logged via `Trades._log_db_error` into `trades.log`
(allowlisted at `log_viewer.py:76`) and now log into `order_persistence.log`
(`order_persistence.py:1008,1168`), which is absent from the allowlist
(`log_viewer.py:61-86`); `propagate=False` (`helper/logger.py:194`) also
keeps them out of `run.log`, so operators lose dashboard visibility of these
incidents. Purely additive fix.

**Effort:** S
**Priority:** P2
**Depends on:** None

#### #7 follow-up — single owner for resolve_mission_pause_fields

**What:** Have `orders/admission/trading_controls.py` import the shared
`resolve_mission_pause_fields` from `service.trading` and drop its identical
local copy; correct the design-doc claim and refresh the stale
module-mapping LOC rows.

**Why:** Introduced by the #7 move: the helper was copied, not moved.
`trading_controls.py:33-44` still defines it and `:176` consumes the local
copy while `trades.py` imports the `lifecycle_types.py:53-64` copy, but the
design doc (violation #7 decision) claims it was relocated with every
consumer on the public surface. Two sources of truth for pause
normalization can drift undetected — the import guards check imports, not
duplicated definitions. Orders → trading is a sanctioned arrow. Secondary:
module-mapping LOC for `order_persistence.py` (1,176 → now 1,273) and
`trades.py` (1,078 → now 977) is stale while the `trading/` row was
refreshed in the same PR.

**Effort:** S
**Priority:** P3
**Depends on:** None

### Phase 4 merged slices

The slice numbers follow the
[dependency findings](docs/designs/backend-target-architecture.md#current-coupling-violations-and-remediation).

#### #6 — Inject lifecycle controls

**Status:** Merged in PR #243. `TradingControlsService` requires the
orders-owned `TpLimitCancellationLifecycle` protocol. Runtime services
inject the shared lifecycle. Pause cancels an armed TP order under the
symbol lock before writing pause state. The lazy DCA import and final
exception are gone. Only DCA → orders remains between those contexts.

#### #5 — Share bounded decimal validation

**Status:** Merged in [PR #242](https://github.com/TBMoonwalker/moonwalker/pull/242)
at `9d6c91d4`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51353374465)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51353374259)
passed on `main`.

The exchange and accumulation wrappers use `service.trading.bounded_decimal`
and preserve their respective `ValueError` and chained `AccumulationStateError`
behavior. Capital budgeting reads the shared definitions from trading.
Orders no longer imports accumulation. Only the lazy DCA lifecycle import
remains in the Phase 4 exception set.

#### #4 — Share accumulation identity

**Status:** Merged in [PR #240](https://github.com/TBMoonwalker/moonwalker/pull/240)
at `8c3499cf`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51166140490)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51166140380)
passed on `main`.

`service.trading` now owns `AccumulationIdentity`, `AccumulationLifecycle`
and `AccumulationStateError`. Accumulation contracts re-export the same
types. Lifecycle snapshots use the trading API directly. Two exception
pairs remain after #4. Both `lifecycle_snapshot.py` and
`accumulation_identity.py` retain 100% branch coverage thresholds.

#### #3 — Share recovery sizing calculations

**Status:** Merged in [PR #239](https://github.com/TBMoonwalker/moonwalker/pull/239)
at `5f2f3dd8`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51137519614)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51137518086)
passed on `main`.

`orders/contracts/order_persistence.py` now reads the shared recovery sizing
policy from `service.trading`. DCA retains policy construction and sizing
calculations and re-exports the shared definitions. The guard rejects the
former orders → DCA sizing import. Three exception pairs remain after #3.

#### #2 — Inject balance notifications

**Status:** Merged in [PR #238](https://github.com/TBMoonwalker/moonwalker/pull/238)
at `3247569f`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51099829584)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51099828047)
passed on `main`.

`Exchange` forwards the injected `BalanceNotifier` to `ExchangeBalanceManager`.
Production callers supply the existing accumulation notifier outside orders.
History-only callers stay unwired. The guard rejects the old import and four
exception pairs remain after #2. Keep the cache and notification behavior
covered by `test_exchange_balance_manager.py` and
`test_accumulation_notifications.py`.

#### #1 — Give orders a recovery protocol

**Status:** Merged in [PR #237](https://github.com/TBMoonwalker/moonwalker/pull/237)
at `2dc050ea`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/51033789961)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/51033789487)
passed on `main`.

`DcaOrderLifecycle` implements the orders-owned `PlacementRecoveryLifecycle`
protocol in `placement/recovery_entry.py` structurally. The dependency
guard rejects the former DCA import. Five exception pairs remain after #1.
Keep the late binding of accumulation recovery, shared operator repair path
and exchange cleanup on failure covered by `test_placement_recovery_entry.py`
and `test_placement_reconciliation.py`.

#### #7 — Assign transaction ownership and remove four ledger → orders imports

**Status:** Merged in [PR #236](https://github.com/TBMoonwalker/moonwalker/pull/236) at `185924da`.
Orders owns both take-profit limit writes.
`persist_tp_limit_arming` and `persist_tp_limit_cancellation` now live in
`orders/contracts/order_persistence.py`. DCA calls them directly and injects
them into `PlacementRecoveryHandler`. The ledger uses the trading helpers
and no longer imports orders. The guard removed four exceptions and the
ledger ↔ orders cycle.

`test_order_persistence.py`, `test_orders_tp_limit_prearm.py` and
`test_placement_repair.py` cover transaction rollback, retries and repair.
The [Phase 4 completion checks](#phase-4-completion-checks) record the
verified failure and restart cases.

#### Phase 3 baseline

Phase 3 is complete. [Contracts and persistence (#232)](https://github.com/TBMoonwalker/moonwalker/pull/232),
[admission (#233)](https://github.com/TBMoonwalker/moonwalker/pull/233) and
[manual orders, maintenance and monitoring (#234)](https://github.com/TBMoonwalker/moonwalker/pull/234)
merged into `main`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/50664207167)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/50664206086)
passed at `6cd29822`. All 18 modules are in place and all ten orders coverage
thresholds resolve.

### Upgrade to Litestar 3.x and pandas 4.x after release

**Status:** Recorded 2026-11-07 as the follow-up of the completed "Prepare
request bodies and OHLCV helpers for future major upgrades" entry. Neither
major is released yet (litestar 2.25.0 and pandas 3.1.1 are current as of
2026-11-07); start each only once upstream releases it. Second prep step
landed 2026-11-07: all three custom ASGI middlewares
(`AccumulationRepairOnlyMiddleware` in `app.py`,
`TrustedLanHttpMiddleware`/`WebSocketOriginMiddleware` in
`service/origin_policy.py`) now subclass `litestar.middleware.ASGIMiddleware`
(the protocol litestar 3.0 requires: `handle(scope, receive, send, next_app)`,
no `app` in the constructor, registered as direct instances) and no
`DefineMiddleware` usage remains; verified working on 2.25.0 with full CI
green.

**What:** Upgrade the two held major-version Python dependencies in dedicated,
separately tested changesets:
- `litestar` 2.25.0 -> 3.x (implicit reserved-kwarg body inference is removed
  in 3.0; the prep wave already marks all ten body parameters with
  `JSONBody[...]` and the middlewares already use the 3.0 `ASGIMiddleware`
  protocol, so the bump is expected to be validation of both plus the
  `litestar[testing]` extra for the TestClient and full-suite re-verification
  under the new major).
- `pandas` 3.1.1 -> 4.x (PDEP-8 `inplace` keyword removal; the prep wave
  already replaces all seven `inplace=True` calls in
  `backend/service/data_ohlcv.py` with explicit reassignments).

**Why:** The prep wave is complete, but the upgrades themselves must not ride
along: each is a major with its own compatibility review, and neither appears
in `pip list --outdated` until it releases, so this entry is their backlog
home.

**Constraints:** No bundling into a lock refresh — each upgrade ships as its
own changeset with the full backend CI green. The no-warning guard tests
(app-creation Litestar guard, `Pandas4Warning` helper guard) must stay green;
if pandas 4.0 renames or splits `Pandas4Warning`, update the guard's category
match within the same changeset.

**Depends on:** Upstream releases of litestar 3.x and pandas 4.x. The prep
entry's plan of record carries the re-verification checklist.

**Priority:** P2

### Upgrade frontend major dependency: TypeScript 7

**Status:** jsdom 31.0.0 and @types/node 26.6.6 shipped 2026-11-08 (see
"Upgrade the vitest jsdom environment to 31" and "Move the frontend Node
types to the Node 26 line" in the [archive](TODOS-archive.md)). TypeScript 7
remains blocked on tooling (2026-11-08 compatibility review, owner decision
2026-11-08:
hold). Original 2026-11-06 hold list of the 2026-11-06 frontend dependency
hygiene pass (patch/minor wave applied the same day: axios 1.21.0, vite
8.3.6, vitest 5.1.0, vue 3.5.45, vue-tsc 3.3.14, @playwright/test 1.65.0,
knip 6.44.1).

**What:** Bump the remaining held major-version frontend dev dependency in
a dedicated, separately tested changeset:
- `typescript` 6.0.3 -> 7.0.2 (blocked until Volar supports 7: TypeScript
  7.0 ships no programmatic compiler API — the `typescript` package's main
  entry exports only `version`/`versionMajorMinor` — and `vue-tsc` 3.3.14
  crashes on it with `ERR_PACKAGE_PATH_NOT_EXPORTED: './lib/tsc'`; its
  `>=5.0.0` peer range formally admits 7.x, so the block is that runtime
  crash, and no newer vue-tsc release exists; the TypeScript 7.1 beta
  (announced 2026-10-20) ships a new programmatic API and makes Volar's
  model first-class, so revisit together with a TS 7.1 stable release
  plus a vue-tsc that accepts it; re-verified 2026-11-22 with the
  frontend safe batch: still blocked — TS 7.1 has no stable release yet
  (npm's latest tag is still 7.0.2; the newest publication is the
  7.1.0-dev.20261121.1 dev build; the beta announcement promised a
  release candidate about a month after the beta and the final release
  shortly after) and vue-tsc's latest is still 3.3.14).

**Why:** Recorded rather than bundled: major bumps need the compatibility
review the dependency hygiene policy requires, and the axios 1.21.0 wave
proved the test suite is the right gate for behavior changes (its
header-default recognition change passed clean). The jsdom 31 wave
confirmed it: the full frontend CI passed unmodified, and the typescript
7.0.2 blocker was found by the review rather than by a broken build.

**Priority:** P3

### Upgrade Python major dependency: multidict 7

**Status:** Recorded 2026-11-07 as the hold list of the 2026-11-07 Python dependency hygiene pass (patch/minor wave applied the same day: ccxt 4.5.92, cachetools 7.3.0, pandas 3.1.1, python-socketio 5.18.1, websockets 17.4, ta-lib 0.8.3, anyio 4.16.0, click 8.5.1, mypy 2.4.1, pip 26.3, pytest 9.2.0, pytest-asyncio 1.4.1.post1, ruff 0.17.4, filelock 4.2.9). The companion `python-dateutil` 4.0.0 changeset shipped 2026-11-08 (see "Upgrade python-dateutil to 4.0.0" in the [archive](TODOS-archive.md)); this entry is the remaining, still-blocked half.

**What:** Bump the held major-version Python dependency in a dedicated, separately tested changeset:
- `multidict` 6.9.1 -> 7.2.1 (transitive of aiohttp, hard-pinned to `6.9.1` by ccxt, so the resolver cannot move it until a future ccxt release relaxes the pin; revisit together with the next ccxt release that permits multidict 7).

**Why:** Recorded rather than bundled: major bumps need the compatibility review the dependency hygiene policy requires, and multidict is additionally unresolvable today because of ccxt's hard pin. As of 2026-11-08 the latest ccxt (4.5.92) still pins `multidict==6.9.1`, while aiohttp 3.14.5 already permits `multidict<8.0,>=4.5`, so ccxt's exact pin is the sole blocker and must not be forced through an override. Re-verified 2026-11-22 with the backend safe batch (ccxt 4.5.93): the hold is unchanged — 4.5.93 still hard-pins `multidict==6.9.1` plus `idna==3.18` and the full aiohttp stack, so nothing in the lock moved. Note: idna stays at 3.18 for the same reason (ccxt 4.5.90-4.5.93 all hard-pin `idna==3.18`), so the idna 3.20 "outdated" row is expected to persist.

**Priority:** P3

### Upgrade @playwright/test so the local E2E firefox project runs on macOS 27

**Status:** Recorded 2026-12-20 from the Phase 4 #7 `/gstack-ship` run. The
local Playwright firefox project cannot launch on this machine: the pinned
`firefox-1572` (Nightly) build fails on macOS 27.2.1 (Build 26B131) with
"Could not find profile folder" (exit 1) — reproduced by a bare
`firefox.launch()` with zero app code, and `npx playwright install firefox`
does not repair it. The same two `background-recovery` specs pass on
chromium, webkit, mobile-chromium and tablet-chromium (102/104 E2E tests
passed; the 2 failures are firefox browser-launch, not assertions), and the
Phase 4 #7 diff changes zero frontend files. GitHub CI runs the complete
dry-run E2E suite on ubuntu-24.04 (`MOONWALKER_RUN_E2E=1`), so the E2E gate
itself stays covered; the 2026-12-20 ship run waived the local firefox
result with the user's approval on that evidence.

**What:** In a dedicated dependency change, follow the full AGENTS.md
supply-chain research procedure (vulnerabilities, malicious releases,
provenance) for a `@playwright/test` upgrade to a release whose bundled
firefox build launches on macOS 27.x (current pin: 1.65.2 -> firefox-1572),
then re-run `cd scripts && MOONWALKER_RUN_E2E=1 ./ci.sh` locally and confirm
all five browser projects pass.

**Why:** Until then every local full-gate run fails the firefox E2E project
on this machine and needs a documented waiver; the upgrade restores local
parity with the CI E2E gate.

**Priority:** P1

### Pre-landing review 2026-12-09: noted follow-ups (pass 1)

**Status:** Recorded from the `/gstack-ship` pre-landing review pass 1
(2026-12-09, base origin/main 6778c75; reviewers: batched specialists,
red-team, adversarial-native, codex outside-voice). In-diff findings were
fixed on the ship lane (`7fef000`, `c624257`); the items below are noted
(out-of-diff or below the fix bar) and need durable tracking.

**What:**
1. **Server-side record-set verification for bulk delete** (from the fixed
   blocking finding): `/trades/unsellable/delete/all` deletes every record
   at execution time; the UI now gates on feed freshness, but the server
   should verify the exact record set the client confirmed. The final
   review also noted the confirmation dialog snapshots its count at open
   time: a good frame arriving while the dialog is open can grow the set,
   so the server would delete more than the dialog showed — verify the
   confirmed ids at execution time (or re-confirm on mismatch) rather
   than trusting any client-side snapshot.
2. **Custody `reverted` branch uses the event-scoped total**
   (`backend/service/accumulation/custody.py` ~1217): a same-poll revert +
   re-count can announce "custody released" while the persisted total keeps
   the latch — the same contradiction class ruling (b) fixes for
   returned/cleared. Pre-existing; outside the ship diff. Route `reverted`
   (and `reconciliation_absorbed`) through the persisted_total gate.
3. **Analytics cache invalidation is best-effort** (`backend/helper/
   async_cache.py`): an in-flight `get_overview` that started before the
   persist commit can store a stale result after
   `invalidate_analytics_overview_cache()` ran (codex confirmed a
   deterministic repro). Add a generation counter captured before compute
   and verified before store.
4. **Restore-service invalidation boundary** (`backend/service/
   backup_restore.py` ~336): the controller clears the analytics cache
   after the restore service also reloads config and refreshes exchange
   history; invalidate at the service's commit boundary instead.
5. **useTradeTableFeed malformed-array frames** (`[null]`): normalization
   can throw while rows stay retained and the store still certifies
   freshness, so action gates see retained rows as actionable. Certify
   freshness only after normalization succeeds.
6. **Huge pagination offsets** (`GET /trades/closed/{page}`): a nonnegative
   integer above SQLite's signed range (e.g. 9223372036854775808) still
   reaches the database and yields 500. Reject out-of-range offsets with
   the 400 envelope.
7. **Watcher deferral does not wake on readiness**
   (`backend/service/watcher.py` ~1062): the exchange-ready event shares
   the connection-failure backoff, so ticker processing can idle up to
   ~60s after the client becomes ready. Wake deferred symbol tasks when
   the client is published.
8. **audit_dependencies.sh dev-tools message** (~line 27): an executable
   non-Python binary passes the interpreter guard, then the import probe
   reports "missing the dev tools". Probe Python startup before imports.

**Why:** All are real but out-of-diff, pre-existing, or below the ship
fix bar; each is bounded and individually worth a focused change with its
own regression test.

**Priority:** P3

### Bind the confirmed venue and position to manual-order mutations (request-time verification)

**Status:** Recorded 2026-12-19 from the manual-orders review-fix run's
scoped re-verification #5 (base 5de39d9, head c249c144). Both findings were
verified against the code and classified PRE-EXISTING — identical behavior
exists on the branch base; the run's T37/T43 repairs narrowed the windows
they touched (the post-recovery proof await) but cannot close the
architectural class. The operator decided to ship with these documented as
residuals rather than extend the run into a backend contract cycle.

**What:** Client-side confirmations are point-in-time reads and are not
authoritative:
1. **Venue (P0-class):** the browser config snapshot refreshes on a 15s poll
   (+ focus/visibility events); there is no request-time venue binding. If
   another client activates live trading and this browser's snapshot has not
   refreshed, a demo-confirmed manual buy executes under the server's current
   (live) configuration — `config_service.snapshot()` at receipt
   (`backend/controller/orders.py` buy endpoints). Pre-batch identical: the
   entry venue check -> synchronous POST had the same property.
2. **Position (P1-class):** the manual-buy request carries no expected deal
   identity or position; the lifecycle builds its guard from whatever trade
   it loads at POST time (`backend/service/dca/order_lifecycle.py` market +
   limit entries), including a replacement deal for the same symbol. A
   position change between the client's proof (or dialog-open confirmation)
   and the server's POST-time read is not detected.

**Fix shape:** bind the confirmed venue (and the confirmed deal identity /
order-relevant position fingerprint) to the mutation request, and verify them
server-side under the placement guard before executing — the server rejects
with a typed mismatch when the confirmed intent no longer matches current
state. This touches every manual-order path (market/limit buy, cancel, stop)
and the mutation-result contract, so it belongs in its own feature cycle with
its own review, not as a repair-batch extension.

**Why:** The run's hard-stop rule gates on NEW P0/P1 findings; these are the
same pre-existing architectural class the batch did not introduce (and
narrowed where it touched). The client-side mitigations shipped in the run
(T37 authoritative-snapshot proof, T40 confirm lock, T43 venue recheck, T44
dismissal invalidation) close the windows the batch introduced; the residual
class needs the request-time binding above.

**Priority:** P2

### Log unhandled HTTP exceptions instead of silent 500s (ISSUE-003)

**Status:** Deferred from QA 2026-12-18 (feat/manual-orders). The Litestar app
is constructed without `logging_config` and registers no custom exception
handler, so `ExceptionHandlerMiddleware` skips exception logging and every
unhandled exception returns a generic 500 with no traceback in any log. This is
why the QA-run record-buy/market-buy 500s (ISSUE-001/002, fixed in 2e27c4d2)
were hard to diagnose. App-wide change; out of minimal QA scope.

**What:** Add `logging_config` (or an exception handler / after_exception hook)
so unhandled handler exceptions log a traceback, then confirm a deliberately
failing route leaves a log trace.

**Priority:** P2

### Manual buy increment for accumulation mode (deferred from plan)

**Status:** Deferred from plan: docs/designs/manual-order-both-modes.md. The
plan defers the accumulation increment to a later increment; the DCA side
shipped on feat/manual-orders. The plan claimed this entry tracked the
increment; it was added 2026-12-18 during the ship run to restore that claim.

**What:** AccumulationAction.MANUAL_BUY lifecycle command (lifecycle-owned
PlacementIntent, tagged manual, excluded from strategy observations /
performance / spacing), tagged accounting, analytics separation, accumulation
panel UI, and the attribution proof.

**Priority:** P2

### Test place_spot_limit_buy exchange-rejection -> typed-rejection branches

**Status:** Recorded from the 2026-12-18 ship coverage audit (weak gap).

**What:** backend/service/dca/exchange.py place_spot_limit_buy maps ccxt
InvalidOrder / BaseError to typed rejections; no branch-level test exists (a
regression would turn an exchange-side rejection into a 500). Convergent
no-arm / no-double-order safety is protected by tested lifecycle guards; add a
focused test when the file is next touched.

**Priority:** P3

### Test the TradesView openTradeSymbols notice-scope wiring

**Status:** Recorded from the 2026-12-18 ship coverage audit (weak gap).

**What:** The one-line derived wiring in frontend/src/views/TradesView.vue
(openTradeSymbols scopes ManualOrderNotices to open-trade symbols) has no
direct unit test; the component surface is tested and the opt-in Playwright E2E
covers the rendered surface. Add a unit test only if the wiring grows logic.

**Priority:** P3

### Scope the close-while-armed guard to manual-limit markings

**Status:** Disclosed from the 2026-12-18 ship targeted review (final head;
informational, confidence 7).

**What:** `_manual_limit_close_block` (backend/service/dca/order_lifecycle.py)
matches any potentially-live or quarantined buy/buy/limit placement row —
accumulation limit entries and price-capped automated safety buys share that
shape, so while such a row is non-terminal an operator stop/close is refused
with the misleading "manual limit order" message. Fail-closed (no money
loss), but over-blocking with a wrong-subject message. Sibling guards are
marking-scoped (placement_intents.prepare uses
manual_limit_guard_evidence(candidate).marked; the notice feed excludes
accumulation). Scope the query to manually marked rows or label the rejection
from the row's actual marking.

### Fail closed when a manual-limit fill evidence lacks cost and price

**Status:** Disclosed from the 2026-12-18 ship targeted review (final head;
informational, confidence 4).

**What:** `_book_manual_limit_fill` falls back to the full recorded requested
quote as the booked cost when the evidence carries neither cost nor
average/price (corner case — filled orders essentially always carry
price/cost). For a proven fill (filled > 0) without evidence figures, fail
closed (keep armed / quarantine with a reason code) instead of booking the
full requested quote, or clamp the fallback to evidence-only arithmetic.

### Resolve INDETERMINATE placement intents at runtime (authoritative lookup)

**Status:** Recorded 2026-12-19 from the TP-limit QA run (clock-skew incident:
two proactive TP limit sells went INDETERMINATE during a binance `-1021`
timestamp-rejection window and never landed; price then traded above TP for
~13h (NEAR/USDC) and ~6h (BCH/USDC) while the fail-closed dedupe guard
correctly blocked re-arming). Proposal — not shipped; behavior change in the
orders/placement domain, so it gets its own slice and review.

**Seam:** authoritative resolution of non-acknowledged placements runs only
at startup: `PlacementRecoveryEntry`/`PlacementReconciler` are driven by the
lifespan `_run_startup_step("exchange placement reconciliation", ...)` in
`backend/app.py`. The per-cycle DCA TP reconciliation
(`backend/service/dca/order_lifecycle.py`
`_reconcile_tp_limit_order_locked`) only handles acknowledged orders
(`tp_limit_order_id` on the trade row) and never looks up INDETERMINATE
placements by client id.

**Invariant:** never resubmit an indeterminate placement without authoritative
venue confirmation, and never let an unresolvable intent block a fresh arm
longer than the venue's absence can be proven. A runtime pass looks up each
INDETERMINATE intent by `client_order_id`: FOUND resumes the existing
reconciliation path for that intent; NOT_FOUND transitions it to the terminal
rejection the startup pass uses (`exchange_identity_not_found`), which
unblocks re-arming (terminal states are excluded from `prepare()`'s
NONTERMINAL dedupe filter); UNAVAILABLE leaves the intent untouched and
keeps waiting. The no-resend-on-uncertainty rule and the fail-closed dedupe
stay exactly as they are — only the timing of the authoritative confirmation
moves from startup-only to runtime.

**What:** add a runtime recovery pass (periodic, or hooked into the existing
placement-recovery wiring) that enumerates non-terminal INDETERMINATE intents
(`PlacementIntentService.list_nonterminal`) and runs the existing
lookup-by-client-id path for each, reusing `PlacementReconciler` /
`intents.transition` semantics rather than new state logic. In-slice
decision: which indeterminate actions are safe to resolve at runtime
(limit-sell TP placements are the proven case; buy/cancel rows may need to
keep the quarantine path).

**Verify:** extend `backend/tests/test_placement_recovery_entry.py` /
`test_process_crash_recovery.py` (or a focused new test) with: INDETERMINATE +
venue NOT_FOUND → rejected → the next `prepare()` creates a fresh intent (re-arm
unblocked); INDETERMINATE + lookup failure → state unchanged; the
acknowledged-order reconciliation path unchanged. Run the full shipment gate.

**Why:** in the 2026-12-19 incident the protective orders were missing for
hours while prices sat above TP, and recovery waited for a restart because
authoritative resolution is startup-only; FIL/TIA hit the same class (resolved
at the next restart, trades closed shortly after, no residual exposure). With
runtime resolution the window shrinks to one recovery cycle after venue
reachability returns.

**Constraints:** own slice — do not bundle into Wave 1 or a dependency
changeset. Must not introduce resubmission-on-uncertainty. Coverage floors of
touched placement modules fail closed until migrated.

**Priority:** P2

## Completed

Completed and closed entries live in the
[TODOS archive](TODOS-archive.md) (moved 2026-12-18).

## Design review follow-ups (2026-12-10, /design-review @ 192.168.6.5:8160)

Deferred findings from the design audit (full report:
`~/.gstack/projects/TBMoonwalker-moonwalker/designs/design-audit-20261210/design-audit-192.168.6.5.md`).
Fixed in that run: FINDING-001 (`588dbb0`), 002 (`d879893`), 005 (`61927a4`),
006 (`89ec1f0`) — verify rendered on next deploy.

- **FINDING-003 (high, interaction):** primary navigation is pointer-only —
  NMenu renders menu items as divs (no keyboard focus/activation); the desktop
  rail is an `aside` landmark, not `nav`. Replace with route links inside a
  named navigation landmark with `aria-current`.
- **FINDING-004 (medium, responsive):** touch targets under the project's 44px
  rule: theme toggle 30×30, performance range buttons 42×28, ledger row
  actions 36px above the 520px breakpoint.
- **FINDING-007 (medium, typography):** 10px nav captions, 13px sidebar labels,
  11px links/status copy sit outside the documented trade-ledger exception
  (DESIGN.md:119); raise to the 12/14px scale.
- **FINDING-008 (medium, content):** Performance/UpnlChart canvases have no
  data alternative (summary or table) for non-pointer users.
- **FINDING-009 (medium, consistency):** breakpoint fragmentation — ~15 distinct
  widths; `Charts.vue` matchMedia 768 vs the 767px CSS gate; `useViewport`
  desktop 1200 vs the 1280 shell gate.
- **FINDING-010 (medium, color):** scheme-blind charts/heatmap/ledger borders
  keep legacy hexes (`#2E7D5B`/`#B4443F` candle colors, `rgba(213,219,213,…)`
  borders); Heatmap.vue comment misattributes them to current tokens.
- **FINDING-011 (medium, spacing):** no `--mw-spacing-*` token layer; ~44% of
  spacing declarations off-scale; DESIGN.md's spacing section contradicts its
  own component specs (9px/10px/18px). Reconcile the spec, then tokenize.
- **FINDING-012 (medium, motion):** Naive UI default 300ms + layout-property
  transitions on hover/tabs; no authored entrance. Override motion tokens and
  gate hover motion behind `@media (hover: hover) and (pointer: fine)`.
- **FINDING-013/014/015 (polish):** ungated `:hover` rules; radius drift
  (8px row actions `!important`, 4/5/6/7/9px chips vs the 6/10/14 family);
  focus rules that change border-radius (TradesView.vue:501,
  RecoveryDcaStatus.vue:178).
- **FINDING-016 (polish, content):** Autopilot "Latest moves" log is dominated
  by identical "Autopilot memory is ready to assist." rows; group or dedupe.
- **FINDING-017 (polish, interaction):** "View statistics", the logo link, and
  "Monitoring ↗" have no hover state.
- **Residuals from the 2026-12-10 fix wave (ship review, Step 9):**
  - Amber cooling scores (`AutopilotMemoryView.vue` `#8a5e15`, ~2.4:1 on the
    tinted badge in dark) belong to the FINDING-010 scheme-blind color family;
    tokenize with the warning token when that sweep runs.
  - Card framing remains around individually bordered Statistics KPIs and the
    Autopilot Memory trust columns (FINDING-006 / hard-rejection #7 residual);
    flatten to heading-led groups with the FINDING-006 follow-up.

## Review-loop process follow-ups (from the PR #246 review loop, 2026-12-25)

- [ ] Future ships: run at most one red-team subagent at a time; treat
  the outside-voice (Codex, foreground) as the primary gate and the
  red-team as a spot check on the final head only.
- [ ] Scope follow-up review briefs to the incremental diff plus a
  compact prior-finding ledger instead of a full re-read of the
  branch diff; brief generation currently still uses the branch base.
- [ ] If no `background-result` arrives within a set budget,
  interrupt the subagent (`session.interrupt`) and restart narrower
  instead of waiting indefinitely; record start/finish timestamps
  per pass in the pass manifest.
- [ ] Do not ask reviewers to run test suites the parent already runs.
