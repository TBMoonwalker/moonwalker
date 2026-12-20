# TODOS

## Next up

### Backend refactor Phase 3 — complete the orders package

Phase 2 merged in [PR #231](https://github.com/TBMoonwalker/moonwalker/pull/231).
[CI passed on main](https://github.com/TBMoonwalker/moonwalker/actions/runs/50614357215)
at `a8d96ede`. Follow the [migration plan](docs/designs/backend-target-architecture.md#migration-phases)
in three sequential PRs. Start each from updated, green `main`.

**For each PR** move each source module one-to-one from `backend/service/`.
Preserve behavior, persisted values and trading outcomes. Leave dependency
inversion and transaction ownership for Phase 4 and consolidation for Phase 6.

- Check path anchors before moving files. Update imports, test patches,
  lazy exports in `service.orders` and the [module mapping](docs/designs/backend-target-architecture.md#module-mapping)
  together. Keep the public API lazy and avoid new import cycles.
- Update `MEMBERS` and affected `EXCEPTIONS` paths in
  `backend/tests/test_context_dependency_guards.py`. Preserve the same ten
  approved source–target pairs and the placement → exchange direction.
- Run the focused tests below plus `test_context_dependency_guards.py`,
  `test_orders_package_guards.py` and `test_orders_split_guards.py` from
  `backend/tests/`. Check for stale paths and run
  `cd scripts && MOONWALKER_RUN_E2E=1 ./ci.sh` before shipping each PR.

#### Phase 3a — order contracts and persistence

**Status:** Complete. [PR #232](https://github.com/TBMoonwalker/moonwalker/pull/232)
merged into `main` at `d8e80742`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/50638289377)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/50638289212) passed.

**Scope:** Moved 11 modules into `service/orders/contracts/` and updated the
four coverage thresholds' paths, guard inventory and module mapping.

- `lifecycle_mutation.py`, `lifecycle_snapshot.py`, `lifecycle_routing.py`
- `order_mutation_result.py`, `order_routing.py`, `order_payloads.py`,
  `order_requests.py`, `order_intents.py`, `order_close_context.py`
- `order_persistence.py`, `persistence_records.py`

**Invariant:** Preserve lifecycle routing, payloads and transaction boundaries
between order persistence and the trade ledger. Migrate the path keys in
`scripts/check_coverage_thresholds.py` in this PR. Keep `lifecycle_mutation`,
`lifecycle_snapshot` and `order_mutation_result` at 100% branch coverage
and `order_routing` at 90%.

**Verify:** Run `test_lifecycle_mutation.py`, `test_lifecycle_snapshot.py`,
`test_lifecycle_routing.py`, `test_order_mutation_result.py`, `test_order_payloads.py`,
`test_order_requests.py`, `test_order_intents.py`, `test_order_close_context.py`
and `test_order_persistence.py`. Confirm all four floors resolve to the moved files.

#### Phase 3b — capital allocation, admission and risk controls

**Status:** Complete. [PR #233](https://github.com/TBMoonwalker/moonwalker/pull/233)
merged into `main` at `703225d1`. [CI](https://github.com/TBMoonwalker/moonwalker/actions/runs/50652488033)
and [CodeQL](https://github.com/TBMoonwalker/moonwalker/actions/runs/50652487889) passed.

**Scope:** Moved `capital_budget.py`, `capital_budget_logic.py`,
`trading_controls.py` and `delisting_protection.py` into `service/orders/admission/`.
Updated the guard inventory and module mapping. None of the four modules had
a pinned coverage threshold to migrate.

**Invariant:** Keep capital reservations, preview and execution decisions,
trading restrictions and delisting protection identical in both modes.
Keep budget calculations separate from budget state.

**Verify:** Run `test_capital_budget.py`, `test_capital_budget_preview_parity.py`,
`test_trading_controls.py` and `test_delisting_protection.py`.

#### Phase 3c — manual orders, maintenance and monitoring

**Status:** Implemented 2026-12-20 on `codex/phase-3c-orders`: the three
modules now live at the root of `service/orders/` — `manual_orders.py` and
`monitoring.py` keep their names, `trading_maintenance.py` moves to
`maintenance.py`. All three are byte-identical moves; none carries a pinned
coverage floor, so no floor keys migrate. The guard inventory (`MEMBERS`) and
the module mapping are updated with the move; the context-root lazy surface
is unchanged.
**Priority:** P2.

**Scope:** Move `manual_orders.py` and `monitoring.py` to the root of
`service/orders/`. Move `trading_maintenance.py` to `service/orders/maintenance.py`.

**Invariant:** Manual buy places an exchange order. Record buy remains
ledger-only. Preserve maintenance coordination with active orders and
monitoring notifications across both modes.

**Verify:** Run `test_manual_orders.py`, `test_manual_orders_proof.py`,
`test_manual_order_controller_regression.py`, `test_trading_maintenance.py`
and `test_monitoring.py`. Confirm all 18 Phase 3 files are accounted for
and all ten orders coverage floors resolve before starting Phase 4.

### Phase 5 prerequisite — live candle snapshots

**Status:** Deferred until Phase 5. Separate from Wave 1.

**Seam:** `data.py` and `replay_candles.py` both call
`watcher_runtime.get_live_candle_snapshot`. Resolve the reader interface
before moving market data. See the [D5 design](docs/designs/backend-target-architecture.md).

**Invariant:** Keep a single active watcher state. Both readers must see
the latest state, return independent copies or `None`, and avoid importing
orchestration. Remove the two snapshot exceptions and update the
bidirectional graph in the same change.

**Verify:** Exercise state replacement, absent candles and copy isolation
in `test_watcher_ohlcv_merge.py`, `test_data_ohlcv_serialization.py` and
`test_trade_replay_archive.py`. Run `test_context_dependency_guards.py`.

**Priority:** P2

### Enforce the contracts → admission layering in the dependency guards

**Status:** Recorded 2026-12-20 from the Phase 3b pre-landing review
(base `d8e80742`, head `4432094a`; codex outside-voice P2, reproduced
in-host). `_contexts()` in
`backend/tests/test_context_dependency_guards.py` collapses
`orders.admission` into `orders`, so `_check_boundaries()` has no rule
rejecting `orders.contracts.* → orders.admission.*`: injecting
`service.orders.contracts.order_requests →
service.orders.admission.trading_controls` and
`service.orders.admission.capital_budget_logic →
service.orders.admission.capital_budget` both pass the guard.
Pre-existing — the same gap existed for the flat pre-move modules, and
the Phase 3b move changes no enforcement. No such edge exists today
(the contracts → admission import list is empty), so the layering
currently holds by convention.

**What:** Add an explicit directional rule rejecting
`orders.contracts.* → orders.admission.*` imports (admission →
contracts stays allowed: `trading_controls` imports
`lifecycle_mutation`, `lifecycle_routing` and `order_requests`), plus
negative regression tests injecting both synthetic edges above. The
rule is a guard behavior change, so it must not ride inside a
mechanical move slice — it belongs with the Phase 4 zero-exception
guard work or the Phase 5 per-context arrow guards.

**Invariant:** Admission depends on contracts, never the reverse, and
`capital_budget_logic` (pure calculations) never imports
`capital_budget` (reservation state) — the Phase 3b budget-state
separation.

**Verify:** `test_context_dependency_guards.py` green with the new rule
and both negative tests; the current graph passes unchanged (no real
contracts → admission edges exist).

**Priority:** P3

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
