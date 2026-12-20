import { expect, test, type Page } from '@playwright/test'

/**
 * Rendered accessibility verification (TODOS-archive.md "Verify remaining
 * rendered accessibility observations", planned 2026-11-10):
 *
 * - V2 pagination touch targets: 44x44px item boxes on phone width (the
 *   DESIGN.md "minimum 44px touch targets on mobile" rule), and the 28px Naive
 *   default at desktop and tablet width (the documented phone-width scope;
 *   the tablet outcome is a measured, recorded exception).
 * - V3 compact table typography: body 16px; statistics ledger at the
 *   documented 12px headers / 14px cells; trade ledger tables at the
 *   documented compact exception (12px headers / 13px cells, see the
 *   DESIGN.md typography section); control-center mission summary 16px.
 * - V1 rendered half of dark-mode contrast: the forced dark/light themes
 *   resolve the token map — the `--mw-*` custom properties on `:root` match
 *   `frontend/src/theme/tokens.ts` and real elements resolve to their token
 *   colors. The offline WCAG contrast ratios for these exact values live in
 *   the verification report (all pairs pass AA in both schemes).
 */

const PHONE_TOUCH_TARGET_PX = 44
const NAIVE_DEFAULT_PAGINATION_PX = 28

const completeDryRunConfig = {
  timezone: 'Europe/Vienna',
  signal: 'csv_signal',
  signal_settings: JSON.stringify({ csv_source: 'signals.csv' }),
  exchange: 'binance',
  timeframe: '1h',
  key: 'test-key',
  secret: 'test-secret',
  currency: 'USDC',
  max_bots: 2,
  bo: 10,
  tp: 1,
  capital_max_fund: 100,
  history_lookback_time: '180d',
  dca: false,
  dry_run: true,
  mstc: 4,
  trading_paused: false,
  trade_mode: 'dynamic_dca',
  config_revision: 0,
  config_updated_at: '2026-07-25T12:00:00Z',
}

// Readiness with every essential present except `tp` -> `attention_needed`
// (not first-run, not complete) -> the mission panel renders its
// `.mission-summary` line (hidden only for the `healthy` view state).
const attentionDryRunConfig = { ...completeDryRunConfig, tp: null }

function closedTradeRow(index: number) {
  return {
    id: index + 1,
    symbol: `SYM${String(index).padStart(2, '0')}/USDC`,
    deal_id: null,
    execution_history_complete: true,
    amount: 1 + index,
    cost: 10,
    tp_price: 12,
    avg_price: 10,
    profit: 0.5,
    profit_percent: 5,
    so_count: 1,
    open_date: '2026-01-01T00:00:00Z',
    duration: '1 day',
    close_date: '2026-01-02T00:00:00Z',
    close_reason: 'take_profit',
    precision: 2,
    key: index + 1,
  }
}

function analyticsOverviewFixture(perSymbolCount: number) {
  return {
    summary: {
      total_trades: perSymbolCount,
      profit_trades: 1,
      loss_trades: 0,
      win_rate: 100,
      total_profit: 1,
      avg_profit: 1,
      avg_profit_percent: 1,
      avg_duration_formatted: '1 day',
      total_cost: 10,
    },
    heatmap_daily: [],
    heatmap_weekly: [],
    per_symbol: Array.from({ length: perSymbolCount }, (_, i) => ({
      symbol: `SYM${String(i).padStart(2, '0')}/USDC`,
      trades: perSymbolCount - i,
      win_rate: 50,
      total_profit: 1.5 * (i + 1),
      avg_profit: 0.2,
      avg_duration_formatted: '1 day',
    })),
    duration_extremes: { longest: [], shortest: [] },
    drawdown: { max_drawdown: 0, max_drawdown_percent: 0 },
    distribution: { bins: [], median: 0, std_dev: 0, best: 0, worst: 0 },
    ai_trust: {
      enabled: false,
      enforce_warnings: false,
      configured: false,
      provider: '',
      model_name: null,
      status: 'disabled',
      coverage: { total: 0, scored: 0, unscored: 0, closed: 0, coverage_rate: 0 },
      quality: {
        warning_hit_rate: 0,
        warning_false_positive_rate: 0,
        recent_window_trades: 0,
      },
      recent_predictions: [],
      bad_entry_review: [],
    },
  }
}

interface MockBootOptions {
  closedRows?: number
  perSymbol?: number
  config?: Record<string, unknown>
  /** Open-trade rows fed over the openTrades websocket (default: none). */
  openRows?: unknown[]
  /** Records for the per-symbol manual-order notice feed (default: none). */
  manualOrderNotices?: unknown[]
  /** Payload persisted under the receipt-store storage key before boot. */
  seededReceipts?: unknown
}

async function mockDashboardBoot(page: Page, options: MockBootOptions = {}) {
  const closedRows = options.closedRows ?? 12
  const perSymbol = options.perSymbol ?? 11
  const config = options.config ?? completeDryRunConfig
  const profit = {
    funds_available: 100,
    profit_overall: 1,
    funds_locked: 100,
    profit_overall_timestamp: '2026-10-29 08:00:00',
    performance_complete: true,
  }

  if (options.seededReceipts !== undefined) {
    await page.addInitScript((payload: string) => {
      window.localStorage.setItem('moonwalker.manualOrder.receipts', payload)
    }, JSON.stringify(options.seededReceipts))
  }

  await page.routeWebSocket('**/trades/open*', (socket) =>
    socket.send(JSON.stringify(options.openRows ?? [])),
  )
  await page.routeWebSocket('**/trades/closed', (socket) => {
    socket.send(JSON.stringify(Array.from({ length: closedRows }, (_, i) => closedTradeRow(i))))
  })
  await page.routeWebSocket('**/trades/unsellable', (socket) => socket.send('[]'))
  await page.routeWebSocket('**/statistic/profit*', (socket) => socket.send(JSON.stringify(profit)))
  await page.route('**/config/all', (route) => route.fulfill({ json: config }))
  await page.route('**/config/freshness', (route) => route.fulfill({ json: { config_revision: 1 } }))
  await page.route('**/analytics/overview**', (route) => route.fulfill({ json: analyticsOverviewFixture(perSymbol) }))
  await page.route('**/statistic/profit-overall/timeline', (route) => route.fulfill({ json: [] }))
  // Specific routes must precede the broader trade-page catch-all.
  await page.route('**/trades/closed/length', (route) => route.fulfill({ json: { result: closedRows } }))
  await page.route('**/trades/closed/**', (route) => route.fulfill({ json: { result: [] } }))
  await page.route('**/accumulation/**', (route) => route.fulfill({ status: 503, json: {} }))
  if (options.openRows) {
    // The staged open-trade rows expand into execution history and a replay
    // chart; serve both deterministically so the new surfaces render clean.
    await page.route('**/trades/executions/**', (route) =>
      route.fulfill({ json: { result: [], declared_purchases: [], declaration_status: 'available' } }),
    )
    await page.route('**/trades/replay/indicators/**', (route) =>
      route.fulfill({ json: { result: { indicators: [] } } }),
    )
    await page.route('**/data/ohlcv/**', (route) => route.fulfill({ json: { result: [] } }))
  }
  await page.route('**/orders/**', (route) => route.fulfill({ json: {} }))
  // Playwright matches the LAST registered route first: the per-symbol
  // manual-order notice feed (path-encoded symbol) must be registered after
  // the broader orders catch-all to take precedence over it.
  await page.route('**/orders/manual-order-notices/**', (route) =>
    route.fulfill({ json: { notices: options.manualOrderNotices ?? [] } }),
  )
}

type Box = { width: number; height: number }

function itemBoxes(selector: string) {
  return (page: Page) =>
    page.locator(`${selector} .n-pagination-item`).evaluateAll((items) =>
      items.map((el) => {
        const rect = el.getBoundingClientRect()
        return { width: rect.width, height: rect.height }
      }),
    )
}

async function openClosedTradesTable(page: Page) {
  await page.goto('/')
  await page.getByRole('button', { name: /Closed trades/ }).click()
  await expect(page.locator('.ledger-panel .n-pagination').first()).toBeVisible()
}

test('closed-trades pagination items meet the 44px phone touch target', async ({ page, isMobile }, testInfo) => {
  test.skip(!isMobile, 'phone-width touch-target rule')
  await mockDashboardBoot(page, { closedRows: 12 })
  await openClosedTradesTable(page)
  const boxes = await itemBoxes('.ledger-panel .n-pagination')(page)
  expect(boxes.length).toBeGreaterThan(0)
  for (const box of boxes) {
    expect(box.width).toBeGreaterThanOrEqual(PHONE_TOUCH_TARGET_PX)
    expect(box.height).toBeGreaterThanOrEqual(PHONE_TOUCH_TARGET_PX)
  }
  await page.screenshot({ path: testInfo.outputPath('closed-trades-pagination-phone.png') })
})

test('statistics symbol-table pagination items meet the 44px phone touch target', async ({ page, isMobile }, testInfo) => {
  test.skip(!isMobile, 'phone-width touch-target rule')
  await mockDashboardBoot(page, { perSymbol: 11 })
  await page.goto('/stats')
  await expect(page.getByRole('heading', { name: 'Statistics', exact: true })).toBeVisible()
  const pagination = page.locator('.tab-content .n-pagination')
  await expect(pagination).toBeVisible()
  const boxes = await pagination.locator('.n-pagination-item').evaluateAll((items) =>
    items.map((el) => {
      const rect = el.getBoundingClientRect()
      return { width: rect.width, height: rect.height }
    }),
  )
  expect(boxes.length).toBeGreaterThan(0)
  for (const box of boxes) {
    expect(box.width).toBeGreaterThanOrEqual(PHONE_TOUCH_TARGET_PX)
    expect(box.height).toBeGreaterThanOrEqual(PHONE_TOUCH_TARGET_PX)
  }
  await page.screenshot({ path: testInfo.outputPath('statistics-pagination-phone.png') })
})

test('pagination items stay at the Naive default above phone width', async ({ page, isMobile }) => {
  test.skip(isMobile, 'phone projects apply the 44px rule instead')
  await mockDashboardBoot(page, { closedRows: 12, perSymbol: 11 })

  await openClosedTradesTable(page)
  let boxes = await itemBoxes('.ledger-panel .n-pagination')(page)
  expect(boxes.length).toBeGreaterThan(0)
  for (const box of boxes) {
    expect(box.height).toBe(NAIVE_DEFAULT_PAGINATION_PX)
    expect(box.width).toBe(NAIVE_DEFAULT_PAGINATION_PX)
  }

  await page.goto('/stats')
  await expect(page.getByRole('heading', { name: 'Statistics', exact: true })).toBeVisible()
  await expect(page.locator('.tab-content .n-pagination')).toBeVisible()
  boxes = await itemBoxes('.tab-content .n-pagination')(page)
  expect(boxes.length).toBeGreaterThan(0)
  for (const box of boxes) {
    expect(box.height).toBe(NAIVE_DEFAULT_PAGINATION_PX)
    expect(box.width).toBe(NAIVE_DEFAULT_PAGINATION_PX)
  }
})

test('document typography matches the rendered DESIGN.md scale in light', async ({ page, isMobile }) => {
  test.skip(isMobile, 'desktop scale check')
  await mockDashboardBoot(page, { closedRows: 12, perSymbol: 11 })
  await openClosedTradesTable(page)
  const tradeMetrics = await page.evaluate(() => {
    const table = document.querySelector('.ledger-panel .n-data-table')
    const th = table?.querySelector('.n-data-table-th')
    const td = table?.querySelector('.n-data-table-td')
    const rootStyle = getComputedStyle(document.documentElement)
    return {
      body: getComputedStyle(document.body).fontSize,
      bodyColor: getComputedStyle(document.body).color,
      th: th ? getComputedStyle(th).fontSize : null,
      thColor: th ? getComputedStyle(th).color : null,
      td: td ? getComputedStyle(td).fontSize : null,
      mutedToken: rootStyle.getPropertyValue('--mw-color-text-muted').trim(),
      primaryToken: rootStyle.getPropertyValue('--mw-color-primary').trim(),
    }
  })
  expect(tradeMetrics.body).toBe('16px')
  // Trade headers follow the 12px floor. Only the cells use the compact scale.
  expect(tradeMetrics.th).toBe('12px')
  expect(tradeMetrics.td).toBe('13px')
  expect(tradeMetrics.mutedToken).toBe('#65656f')
  expect(tradeMetrics.primaryToken).toBe('#276b47')
  expect(tradeMetrics.bodyColor).toBe('rgb(69, 69, 78)')
  expect(tradeMetrics.thColor).toBe('rgb(101, 101, 111)')

  // The statistics ledger has no scoped override, so it renders at the
  // documented scale: 12px headers, 14px cells.
  await page.goto('/stats')
  await expect(page.getByRole('heading', { name: 'Statistics', exact: true })).toBeVisible()
  const statsMetrics = await page.evaluate(() => {
    const table = document.querySelector('.tab-content .n-data-table')
    const th = table?.querySelector('.n-data-table-th')
    const td = table?.querySelector('.n-data-table-td')
    return {
      th: th ? getComputedStyle(th).fontSize : null,
      td: td ? getComputedStyle(td).fontSize : null,
    }
  })
  expect(statsMetrics.th).toBe('12px')
  expect(statsMetrics.td).toBe('14px')
})

test('forced dark theme renders the dark token set on real elements', async ({ page, isMobile }, testInfo) => {
  test.skip(isMobile, 'token check runs at desktop width')
  await page.addInitScript(() => {
    window.localStorage.setItem('mw-theme-mode', 'dark')
  })
  await mockDashboardBoot(page, { closedRows: 12 })
  await openClosedTradesTable(page)
  const metrics = await page.evaluate(() => {
    const root = document.documentElement
    const rootStyle = getComputedStyle(root)
    const table = root.querySelector('.ledger-panel .n-data-table')
    const th = table?.querySelector('.n-data-table-th')
    return {
      dataMwTheme: root.getAttribute('data-mw-theme'),
      primary: rootStyle.getPropertyValue('--mw-color-primary').trim(),
      panel: rootStyle.getPropertyValue('--mw-color-surface-panel').trim(),
      textPrimary: rootStyle.getPropertyValue('--mw-color-text-primary').trim(),
      textSecondary: rootStyle.getPropertyValue('--mw-color-text-secondary').trim(),
      muted: rootStyle.getPropertyValue('--mw-color-text-muted').trim(),
      bodyColor: getComputedStyle(document.body).color,
      thColor: th ? getComputedStyle(th).color : null,
    }
  })
  expect(metrics.dataMwTheme).toBe('dark')
  expect(metrics.primary).toBe('#9cdb73')
  expect(metrics.panel).toBe('#222227')
  expect(metrics.textPrimary).toBe('#f5f5f7')
  expect(metrics.textSecondary).toBe('#c7c7d0')
  expect(metrics.muted).toBe('#a4a4af')
  expect(metrics.bodyColor).toBe('rgb(199, 199, 208)')
  expect(metrics.thColor).toBe('rgb(164, 164, 175)')
  await page.screenshot({ path: testInfo.outputPath('dashboard-forced-dark.png') })
})

test('control-center mission summary renders at 16px', async ({ page, isMobile }) => {
  test.skip(isMobile, 'desktop control-center check')
  await mockDashboardBoot(page, { config: attentionDryRunConfig })
  await page.goto('/control-center')
  const missionSummary = page.locator('.mission-summary')
  await expect(missionSummary).toBeVisible()
  expect(await missionSummary.evaluate((el) => getComputedStyle(el).fontSize)).toBe('16px')
})

/**
 * Self-hosted font-face contract (2026-11-25 design review, DV-1..DV-6):
 * the 9 declared faces must resolve to the vendored woff2 files (a missing,
 * corrupted, or misnamed file degrades to the fallback stack), the unused
 * Zodiak faces carried by the old Fontshare CSS must not be vendored, and
 * the mono face must keep its exact metrics (IBM Plex Mono is a true
 * monospace: every glyph advances 600/1000em).
 *
 * The face-state gate is what makes this spec real: document.fonts.check()
 * returns true vacuously when no @font-face matches the requested family at
 * all (verified 2026-11-26), so a check()-only gate stays green when the
 * rules or files are missing entirely - the probe then silently renders in
 * the platform fallback, and only the metric assertion notices, and only if
 * the platform fallback differs from 0.6em (a coincidence that holds on
 * macOS, where `monospace` resolves to a 600-unit face; the ubuntu-24.04
 * CI runner's DejaVu Sans Mono measures 0.60205em). Every declared face
 * must therefore exist in the document as a FontFace that is loaded and
 * whose unicode-range covers the probe digits; with that in place the width
 * assertion pins the exact metrics of the loaded bytes.
 *
 * The probe measures with text-rendering: geometricPrecision: default
 * rendering quantizes glyph advances to the pixel grid in the headless
 * chromium on ubuntu-24.04 (the probe measured 80px, i.e. 0.625em per
 * glyph, against the font's true 0.6em - verified 2026-11-26 in CI), while
 * geometricPrecision reports the font's hmtx advances, which are identical
 * on macOS and linux (76.8125px for this probe).
 */
const MONO_PROBE_STRING = '1,234.56'
const MONO_PROBE_BASELINE_PX = 76.8 // 8 glyphs x 0.6em at 16px
const MONO_PROBE_TOLERANCE = 0.02 // subpixel/platform rounding guard

test('self-hosted font faces resolve to the vendored faces', async ({ page, isMobile }) => {
  test.skip(isMobile, 'desktop font-face check')
  await mockDashboardBoot(page, { closedRows: 12, perSymbol: 11 })
  await openClosedTradesTable(page)

  const fontState = await page.evaluate(async (probeString: string) => {
    const faces: Array<[string, number]> = [
      ['Inter', 400],
      ['Inter', 500],
      ['Inter', 600],
      ['Inter', 700],
      ['IBM Plex Mono', 400],
      ['IBM Plex Mono', 500],
      ['Source Sans 3', 400],
      ['Source Sans 3', 500],
      ['Source Sans 3', 600],
    ]
    // load() forces every declared face to fetch and parse; a face whose
    // @font-face src is missing or broken resolves in the error state, and
    // the face-state assertions below then fail for it.
    await Promise.all(faces.map(([family, weight]) => document.fonts.load(`${weight} 16px '${family}'`)))
    const coversCodePoint = (unicodeRange: string, code: number) =>
      unicodeRange
        .split(',')
        .map((part) => part.trim().replace(/^U\+?/i, ''))
        .some((part) => {
          const [lo, hi] = part.split('-').map((s) => parseInt(s, 16))
          return code >= lo && code <= (hi ?? lo)
        })
    const faceStates = faces.map(([family, weight]) => {
      const matching = [...document.fonts].filter(
        (face) => face.family === family && face.weight === String(weight),
      )
      return {
        family,
        weight: String(weight),
        present: matching.length > 0,
        loadedCovering: matching.some(
          (face) => face.status === 'loaded' && coversCodePoint(face.unicodeRange, 0x31),
        ),
      }
    })
    // geometricPrecision keeps the measurement on the font's hmtx advances:
    // default rendering quantizes advances to the pixel grid on headless
    // chromium (linux) and would drift the assertion by platform.
    const probe = document.createElement('span')
    probe.style.cssText =
      'position:absolute;visibility:hidden;white-space:pre;text-rendering:geometricPrecision;font-family:var(--mw-font-mono);font-size:16px;font-weight:400'
    probe.textContent = probeString
    document.body.appendChild(probe)
    const monoWidth = probe.getBoundingClientRect().width
    probe.remove()
    const brand = document.querySelector('.brand-title')
    const brandStyle = brand ? getComputedStyle(brand) : null
    // The old Fontshare CSS also declared unused 'Zodiak' faces. A system
    // font named Zodiak would make document.fonts.check() lie, so assert on
    // the declared @font-face rules instead: the vendored set must not
    // include them.
    let zodiakFaceDeclared = false
    for (const sheet of Array.from(document.styleSheets)) {
      let rules: CSSRuleList
      try {
        rules = sheet.cssRules
      } catch {
        continue // cross-origin sheet; ours are local
      }
      for (const rule of Array.from(rules)) {
        if (
          rule instanceof CSSFontFaceRule &&
          (rule.style.fontFamily || '').includes('Zodiak')
        ) {
          zodiakFaceDeclared = true
        }
      }
    }
    return {
      faceStates,
      zodiakFaceDeclared,
      monoWidth,
      brandFamily: brandStyle ? brandStyle.fontFamily : null,
      brandWeight: brandStyle ? brandStyle.fontWeight : null,
    }
  }, MONO_PROBE_STRING)

  // Face-state gate: every declared face must be a real, loaded @font-face
  // whose unicode-range covers the probe digits. check() alone cannot prove
  // this - with no matching rule at all it returns true (vacuously) and the
  // probe silently renders in the platform fallback.
  for (const faceState of fontState.faceStates) {
    expect(
      faceState.present,
      `${faceState.family} ${faceState.weight}: no @font-face in the document - the probe would render in the platform fallback`,
    ).toBe(true)
    expect(
      faceState.loadedCovering,
      `${faceState.family} ${faceState.weight}: no loaded face covering the probe digits - the probe would render in the platform fallback`,
    ).toBe(true)
  }
  expect(fontState.zodiakFaceDeclared).toBe(false)
  // With a loaded, probe-covering face guaranteed by the gate above, the
  // width must be that face's own metrics. A wrong, corrupted, or
  // mis-substituted file whose advances differ materially still parses and
  // loads and shows up here; a system monospace within this tolerance is
  // indistinguishable by metrics, but the face-state gate above already
  // rules out the missing-face fallback. Subpixel rounding stays inside the
  // tolerance.
  expect(Math.abs(fontState.monoWidth - MONO_PROBE_BASELINE_PX) / MONO_PROBE_BASELINE_PX).toBeLessThan(
    MONO_PROBE_TOLERANCE,
  )
  expect(fontState.brandFamily).toContain('Inter')
  expect(fontState.brandWeight).toBe('700')
})

test('mission alert title renders at the declared 600 emphasis', async ({ page, isMobile }) => {
  // 550 was never an importable weight: CSS matching already resolved it to
  // Inter 600 (static face set; search-up-first), so this change is a
  // declaration normalization and the rendered result is pinned here (DV-7,
  // 2026-11-25 design review; Inter replaced General Sans 2026-11-26 for
  // license compliance - see LICENSES/inter-OFL.txt).
  test.skip(isMobile, 'desktop control-center check')
  await mockDashboardBoot(page, { config: attentionDryRunConfig })
  await page.goto('/control-center')
  const title = page.locator('.mission-panel .n-alert-body__title').first()
  await expect(title).toBeVisible()
  const style = await title.evaluate((el) => {
    const s = getComputedStyle(el)
    return { family: s.fontFamily, weight: s.fontWeight }
  })
  expect(style.family).toContain('Inter')
  expect(style.weight).toBe('600')
})

// ---------------------------------------------------------------------------
// t8-a11y-mobile: the 375px rendered audit of the manual-order surfaces
// (plan DT6 contract, docs/designs/manual-order-both-modes.md):
//
// - Criterion 1: the confirm dialog renders as a full-width sheet; the
//   receipt stacks inside the row; every menu row / type toggle / Cancel
//   control measures >=44x44px (enumerated by name); long order ids wrap
//   instead of clipping.
// - Criterion 4: body and consequence copy render at 16px, menu labels
//   at >=12px, no sub-scale type (<12px) anywhere on the new surfaces, and
//   all new text meets 4.5:1 contrast in both light and dark schemes with
//   the washes re-theming through the scheme-aware tokens.
//
// Staging (documented for the run report): one open-trade row carries the
// durable manual_limit_* projection (the armed indicator renders on load);
// two receipts are seeded into the receipt-store storage key bound to that
// row's deal (an awaiting receipt with a long operation id + the guidance
// copy, a filled receipt with a long exchange order id); the per-symbol
// notice feed serves one engine-cancel banner; the config snapshot resolves
// the DEMO badge. Every audit runs at the mobile-chromium 375px viewport in
// BOTH themes (the theme mode is pinned through the mw-theme-mode storage
// key before first paint).
// ---------------------------------------------------------------------------

type Theme = 'light' | 'dark'

const MANUAL_ROW_DEAL_ID = 'deal-manual-a11y'
const LONG_OPERATION_ID = 'op-awaiting-9f3c1e7a4b8d2f60517c9a3e5b7d1f29'
const LONG_EXCHANGE_ORDER_ID = '87129030012749334278133728934759392893477593928934'

function armedManualLimitRow() {
  return {
    id: 77,
    symbol: 'BTC/USDC',
    deal_id: MANUAL_ROW_DEAL_ID,
    amount: 0.01,
    cost: 250,
    profit: 1,
    profit_percent: 0.4,
    display_profit_percent: 0.4,
    current_price: 25000,
    tp_price: 26000,
    avg_price: 24900,
    so_count: 0,
    open_date: '2026-12-10T00:00:00Z',
    precision: 2,
    // The durable armed-limit projection: the indicator renders on load.
    manual_limit_order_id: '9007199254740991',
    manual_limit_order_price: 24950.5,
    manual_limit_order_amount: 0.01,
    manual_limit_order_armed_at: '2026-12-16T09:00:00Z',
    manual_limit_order_filled: 0.004,
    baseorder: {
      id: 1,
      timestamp: '2026-12-10T00:00:00Z',
      ordersize: 250,
      amount: 0.01,
      symbol: 'BTC/USDC',
      price: 25000,
    },
    safetyorder: [],
  }
}

function engineCancelNoticeFixture() {
  return {
    id: 'cancel-manual-limit-a11y',
    symbol: 'BTC/USDC',
    kind: 'engine_cancel',
    engine_sell_context: 'TP',
    condition: null,
    unblock_label: null,
    exchange_order_id: null,
    created_at: '2026-12-16T09:30:00Z',
  }
}

function seededManualOrderReceipts() {
  return {
    receipts: {
      // The awaiting receipt: unknown outcome, guidance copy, long
      // operation id (the wrap-not-clip probe).
      [LONG_OPERATION_ID]: {
        operationId: LONG_OPERATION_ID,
        symbol: 'BTC/USDC',
        dealId: MANUAL_ROW_DEAL_ID,
        orderType: 'limit',
        state: 'awaiting',
        quote: 'USDC',
        base: 'BTC',
        requestedSpend: null,
        executedCost: null,
        filledQuantity: null,
        averagePrice: null,
        fee: null,
        exchangeOrderId: null,
        limitPrice: 24950.5,
        filledSoFar: 0.004,
        requestedAmount: 0.01,
        reservedQuote: 149.7,
        updatedAt: 1_800_000_000_000,
      },
      // The filled receipt: bound evidence + the long exchange order id
      // (the second wrap-not-clip probe).
      'op-filled-a11y': {
        operationId: 'op-filled-a11y',
        symbol: 'BTC/USDC',
        dealId: MANUAL_ROW_DEAL_ID,
        orderType: 'market',
        state: 'filled',
        quote: 'USDC',
        base: 'BTC',
        requestedSpend: 25,
        executedCost: 25.01,
        filledQuantity: 0.001,
        averagePrice: 25010,
        fee: 0.001,
        exchangeOrderId: LONG_EXCHANGE_ORDER_ID,
        limitPrice: null,
        filledSoFar: null,
        requestedAmount: null,
        reservedQuote: null,
        updatedAt: 1_800_000_000_001,
      },
    },
    dismissed: [],
  }
}

async function bootManualOrderSurfaces(page: Page, theme: Theme) {
  await page.addInitScript(
    (mode: string) => window.localStorage.setItem('mw-theme-mode', mode),
    theme,
  )
  await mockDashboardBoot(page, {
    openRows: [armedManualLimitRow()],
    manualOrderNotices: [engineCancelNoticeFixture()],
    seededReceipts: seededManualOrderReceipts(),
  })
  await page.goto('/')
  await expect(
    page
      .locator('.open-trades-table .n-data-table-tr')
      .filter({ hasText: 'BTC/USDC' })
      .first(),
  ).toBeVisible()
  // The staged notice feed renders its banner on the position surface.
  await expect(page.locator('.manual-order-notice').first()).toBeVisible()
}

async function openManualRowDetails(page: Page) {
  const row = page
    .locator('.open-trades-table .n-data-table-tr')
    .filter({ hasText: 'BTC/USDC' })
    .first()
  await row.locator('.trade-symbol-main').click()
  const modal = page.locator('.open-trade-mobile-details')
  await expect(modal).toBeVisible()
  await expect(modal.locator('.manual-limit-monitor')).toBeVisible()
  await expect(modal.locator('.manual-order-receipt')).toHaveCount(2)
  // Let the modal's open transition settle: bounding boxes measured mid-
  // animation carry the scale transform, not the layout geometry.
  await page.waitForTimeout(400)
  return modal
}

async function closeManualRowDetails(page: Page) {
  await page.locator('.open-trade-mobile-details .n-card-header__close').click()
  await expect(page.locator('.open-trade-mobile-details')).toBeHidden()
}

const MANUAL_BUY_LABEL = 'Manual buy (real order)'
const RECORD_BUY_LABEL = 'Record buy (ledger only)'

// The overflow menu must already be open (the callers measure the menu
// rows first); select the Manual buy row and wait for the confirm dialog.
async function openManualBuyDialog(page: Page) {
  const manualBuyOption = page
    .locator('.n-dropdown-option')
    .filter({ hasText: MANUAL_BUY_LABEL })
  await expect(manualBuyOption).toBeVisible()
  await manualBuyOption.click()
  const dialog = page
    .locator('.n-dialog')
    .filter({ hasText: 'Manual buy for BTC/USDC' })
  await expect(dialog).toBeVisible()
  // Let the dialog's open transition settle before any measurement.
  await page.waitForTimeout(400)
  return dialog
}

async function fontSizeOf(page: Page, locator: ReturnType<Page['getByText']>) {
  return locator.evaluate((el) => getComputedStyle(el).fontSize)
}

// The smallest rendered font size among the text nodes inside the given
// containers ('Infinity' when a container renders no text).
async function minimumFontOn(page: Page, selector: string) {
  return page.evaluate((sel: string) => {
    let min = Number.POSITIVE_INFINITY
    for (const container of Array.from(document.querySelectorAll(sel))) {
      const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT)
      let node = walker.nextNode()
      while (node) {
        const text = (node.textContent ?? '').trim()
        const el = node.parentElement
        node = walker.nextNode()
        if (!text || !el) continue
        const style = getComputedStyle(el)
        if (style.display === 'none' || style.visibility === 'hidden') continue
        const size = parseFloat(style.fontSize)
        if (Number.isFinite(size) && size < min) min = size
      }
    }
    // A surface that renders no text (or no matching container) fails the
    // floor scan rather than passing vacuously.
    return Number.isFinite(min) ? min : -1
  }, selector)
}

interface ContrastFailure {
  selector: string
  tag: string
  className: string
  text: string
  color: string
  background: string
  ratio: number
}

interface ContrastAudit {
  failures: ContrastFailure[]
  minRatio: number
  textCount: number
}

// The rendered WCAG contrast audit: every text node inside the given
// containers is measured against its resolved (composited) background,
// including element-level opacity; disabled controls are exempt (WCAG
// excludes them). Both themes must clear 4.5:1.
async function auditSurfaceContrast(page: Page, selectors: string[]): Promise<ContrastAudit> {
  return page.evaluate((containerSelectors: string[]) => {
    interface Rgb {
      r: number
      g: number
      b: number
      a: number
    }
    const parseColor = (value: string): Rgb | null => {
      const match = value.match(/rgba?\(([^)]+)\)/)
      if (!match) return null
      const parts = match[1].split(',').map((part) => parseFloat(part))
      if (parts.some((part) => Number.isNaN(part))) return null
      return { r: parts[0]!, g: parts[1]!, b: parts[2]!, a: parts.length > 3 ? parts[3]! : 1 }
    }
    const luminance = (color: Rgb) => {
      const channel = (value: number) => {
        const c = value / 255
        return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
      }
      return 0.2126 * channel(color.r) + 0.7152 * channel(color.g) + 0.0722 * channel(color.b)
    }
    const contrastRatio = (fg: Rgb, bg: Rgb) => {
      const l1 = luminance(fg)
      const l2 = luminance(bg)
      const hi = Math.max(l1, l2)
      const lo = Math.min(l1, l2)
      return (hi + 0.05) / (lo + 0.05)
    }
    const composite = (top: Rgb, bottom: Rgb): Rgb => ({
      r: top.r * top.a + bottom.r * (1 - top.a),
      g: top.g * top.a + bottom.g * (1 - top.a),
      b: top.b * top.a + bottom.b * (1 - top.a),
      a: 1,
    })
    const resolveBackground = (el: Element): Rgb => {
      const layers: Rgb[] = []
      let node: Element | null = el
      while (node && node !== document.documentElement) {
        const bg = parseColor(getComputedStyle(node).backgroundColor)
        if (bg && bg.a > 0) layers.push(bg)
        if (bg && bg.a >= 1) break
        node = node.parentElement
      }
      let base: Rgb = { r: 255, g: 255, b: 255, a: 1 }
      for (let i = layers.length - 1; i >= 0; i -= 1) {
        base = composite(layers[i]!, base)
      }
      return base
    }
    const effectiveOpacity = (el: Element): number => {
      let opacity = 1
      let node: Element | null = el
      while (node && node !== document.body) {
        const value = parseFloat(getComputedStyle(node).opacity)
        if (Number.isFinite(value)) opacity *= value
        node = node.parentElement
      }
      return opacity
    }
    const failures: ContrastFailure[] = []
    let minRatio = Number.POSITIVE_INFINITY
    let textCount = 0
    for (const selector of containerSelectors) {
      for (const container of Array.from(document.querySelectorAll(selector))) {
        const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT)
        let node = walker.nextNode()
        while (node) {
          const text = (node.textContent ?? '').trim()
          const el = node.parentElement
          node = walker.nextNode()
          if (!text || !el) continue
          const style = getComputedStyle(el)
          if (style.display === 'none' || style.visibility === 'hidden') continue
          // Disabled controls are exempt from the contrast requirement.
          if (el.closest('button:disabled, [disabled], [aria-disabled="true"]')) continue
          const fg = parseColor(style.color)
          if (!fg) continue
          textCount += 1
          const bg = resolveBackground(el)
          const opacity = effectiveOpacity(el)
          const effectiveFg =
            fg.a * opacity < 1 ? composite({ ...fg, a: fg.a * opacity }, bg) : fg
          const ratio = contrastRatio(effectiveFg, bg)
          if (ratio < minRatio) minRatio = ratio
          if (ratio < 4.5) {
            failures.push({
              selector,
              tag: el.tagName.toLowerCase(),
              className: String(el.className).slice(0, 80),
              text: text.slice(0, 60),
              color: style.color,
              background: `rgb(${Math.round(bg.r)}, ${Math.round(bg.g)}, ${Math.round(bg.b)})`,
              ratio: Math.round(ratio * 100) / 100,
            })
          }
        }
      }
    }
    return { failures, minRatio, textCount }
  }, selectors)
}

// The 44x44px enumeration the criterion demands: every menu row, type
// toggle and Cancel control, named and measured.
interface TargetMeasurement {
  name: string
  width: number
  height: number
}

// The layout box once the box stops moving: open/close transitions apply a
// scale transform, and a box measured mid-animation is not the geometry the
// criterion names. Poll until consecutive readings agree.
async function stableBox(locator: ReturnType<Page['locator']>) {
  let previous: { x: number; y: number; width: number; height: number } | null = null
  for (let attempt = 0; attempt < 20; attempt += 1) {
    const box = await locator.boundingBox()
    expect(box, 'the measured control must have a layout box').toBeTruthy()
    if (
      previous &&
      Math.abs(box!.width - previous.width) < 0.5 &&
      Math.abs(box!.height - previous.height) < 0.5 &&
      Math.abs(box!.x - previous.x) < 0.5 &&
      Math.abs(box!.y - previous.y) < 0.5
    ) {
      return box!
    }
    previous = box!
    await new Promise((resolve) => setTimeout(resolve, 100))
  }
  return previous!
}

async function measureTarget(page: Page, name: string, locator: ReturnType<Page['locator']>): Promise<TargetMeasurement> {
  await expect(locator, `the ${name} control must render`).toBeVisible()
  const box = await stableBox(locator)
  return { name, width: box.width, height: box.height }
}

const EXPECTED_TARGET_NAMES = [
  'menu row: Manual buy',
  'menu row: Record buy',
  'type toggle: Market',
  'type toggle: Limit',
  'dialog Cancel',
  'monitor Cancel remainder',
] as const

test('manual-order surfaces meet the 375px sheet, target, stacking and wrap contract in both themes', async ({
  page,
  isMobile,
  browser,
}, testInfo) => {
  test.skip(!isMobile, 'the 375px manual-order audit (phone-width scope)')
  const viewport = page.viewportSize()!
  expect(viewport.width, 'the audit runs at the 375px phone viewport').toBe(375)

  for (const theme of ['light', 'dark'] as const) {
    const themed = await browser.newContext({ viewport: { width: 375, height: 812 } })
    const themedPage = await themed.newPage()
    try {
      await bootManualOrderSurfaces(themedPage, theme)

      // -- The receipt stacks inside the row (mobile row detail panel). --
      const modal = await openManualRowDetails(themedPage)
      const container = modal.locator('.expanded-trade-container')
      const containerBox = await stableBox(container)
      // The row's available-width baseline: the armed indicator is a block
      // child of the row card's content, so its width IS the row's
      // full-width (the card padding sits outside it).
      const monitorBox = await stableBox(modal.locator('.manual-limit-monitor'))
      const receipts = modal.locator('.manual-order-receipt')
      const receiptBoxes = []
      for (let index = 0; index < 2; index += 1) {
        const box = await stableBox(receipts.nth(index))
        receiptBoxes.push(box)
        expect(
          box.width,
          `${theme}: receipt ${index} must stack across the row width (full-width inside the row, never side-by-side)`,
        ).toBeGreaterThanOrEqual(monitorBox.width - 2)
        expect(
          box.x,
          `${theme}: receipt ${index} must stay inside the row container`,
        ).toBeGreaterThanOrEqual(containerBox.x - 2)
        expect(
          box.x + box.width,
          `${theme}: receipt ${index} must stay inside the row container`,
        ).toBeLessThanOrEqual(containerBox.x + containerBox.width + 2)
      }
      expect(
        receiptBoxes[1]!.y,
        `${theme}: the receipts stack vertically inside the row`,
      ).toBeGreaterThanOrEqual(receiptBoxes[0]!.y + receiptBoxes[0]!.height - 2)

      // -- Long order ids wrap instead of clipping. --
      const wrapProbes = [
        modal.locator('.receipt-operation-id'),
        // The filled receipt's exchange-order figure: scoped by the long id
        // itself (the awaiting receipt renders the same label as Unavailable).
        modal
          .locator('.receipt-figure')
          .filter({ hasText: LONG_EXCHANGE_ORDER_ID })
          .locator('dd'),
      ]
      for (const [index, probe] of wrapProbes.entries()) {
        await expect(probe).toBeVisible()
        const metrics = await probe.evaluate((el) => ({
          scrollWidth: el.scrollWidth,
          clientWidth: el.clientWidth,
          height: el.getBoundingClientRect().height,
          lineHeight: parseFloat(getComputedStyle(el).lineHeight || '0'),
          overflowWrap: getComputedStyle(el).overflowWrap || getComputedStyle(el).wordWrap,
        }))
        expect(
          metrics.scrollWidth,
          `${theme}: long order id probe ${index} must not clip horizontally`,
        ).toBeLessThanOrEqual(metrics.clientWidth + 1)
        expect(
          metrics.height,
          `${theme}: long order id probe ${index} must wrap onto multiple lines`,
        ).toBeGreaterThan(metrics.lineHeight * 1.2)
        expect(
          metrics.overflowWrap,
          `${theme}: long order id probe ${index} must allow anywhere-wrapping`,
        ).toMatch(/anywhere|break-word/)
      }

      // -- The armed indicator's Cancel meets the phone target. --
      const monitorTargets = [
        await measureTarget(
          themedPage,
          'monitor Cancel remainder',
          modal
            .locator('.manual-limit-monitor button')
            .filter({ hasText: 'Cancel remainder' }),
        ),
      ]
      await closeManualRowDetails(themedPage)

      // Keep the consequence on the same line as the action, inside its hit area.
      await themedPage.getByRole('button', { name: 'More trade actions' }).click()
      const menuTargets = []
      for (const [action, label] of [
        ['Manual buy', MANUAL_BUY_LABEL],
        ['Record buy', RECORD_BUY_LABEL],
      ] as const) {
        const option = themedPage.locator('.n-dropdown-option').filter({ hasText: label })
        menuTargets.push(await measureTarget(themedPage, `menu row: ${action}`, option))
        const text = option.getByText(label, { exact: true })
        await expect(text).toBeVisible()
        const fits = await text.evaluate((el) => {
          const range = document.createRange()
          range.selectNodeContents(el)
          const lines = range.getClientRects()
          const row = el.closest('.n-dropdown-option')!.getBoundingClientRect()
          const line = lines[0]
          return (
            lines.length === 1 &&
            !!line &&
            line.left >= row.left &&
            line.right <= row.right &&
            line.top >= row.top &&
            line.bottom <= row.bottom
          )
        })
        expect(fits, `${theme}: ${label} must fit on one line inside the menu row`).toBe(true)
      }

      // -- The confirm dialog: full-width sheet, toggle and Cancel targets. --
      const dialog = await openManualBuyDialog(themedPage)
      const sheetBox = await stableBox(dialog)
      expect(
        sheetBox.width,
        `${theme}: the confirm dialog must render as a full-width sheet at 375px`,
      ).toBeGreaterThanOrEqual(viewport.width - 2)
      expect(
        sheetBox.x,
        `${theme}: the full-width sheet must span from the viewport edge`,
      ).toBeLessThanOrEqual(2)

      const radios = dialog.locator('.n-radio')
      await expect(radios).toHaveCount(2)
      const toggleTargets = [
        await measureTarget(themedPage, 'type toggle: Market', radios.nth(0)),
        await measureTarget(themedPage, 'type toggle: Limit', radios.nth(1)),
      ]

      const dialogCancel = dialog
        .getByRole('button', { name: 'Cancel', exact: true })
        .first()
      const cancelTargets = [
        await measureTarget(themedPage, 'dialog Cancel', dialogCancel),
      ]

      // -- Completeness: the enumerated set equals the expected controls. --
      const measured = [...menuTargets, ...toggleTargets, ...cancelTargets, ...monitorTargets]
      expect(
        measured.map((entry) => entry.name).sort(),
        `${theme}: the guard must enumerate every menu row / type toggle / Cancel control`,
      ).toEqual([...EXPECTED_TARGET_NAMES].sort())
      for (const entry of measured) {
        expect(
          entry.width,
          `${theme}: ${entry.name} must meet the 44px minimum target width`,
        ).toBeGreaterThanOrEqual(44)
        expect(
          entry.height,
          `${theme}: ${entry.name} must meet the 44px minimum target height`,
        ).toBeGreaterThanOrEqual(44)
      }

      await themedPage.screenshot({
        path: testInfo.outputPath(`manual-order-surfaces-phone-${theme}.png`),
        fullPage: true,
      })
    } finally {
      await themed.close()
    }
  }
})

test('manual-order surfaces render the 16px body scale, no sub-scale type and 4.5:1 contrast in both themes', async ({
  isMobile,
  browser,
}, testInfo) => {
  test.skip(!isMobile, 'the 375px manual-order audit (phone-width scope)')

  const consequenceColors: Record<Theme, { color: string; background: string } | null> = {
    light: null,
    dark: null,
  }

  for (const theme of ['light', 'dark'] as const) {
    const themed = await browser.newContext({ viewport: { width: 375, height: 812 } })
    const themedPage = await themed.newPage()
    try {
      await bootManualOrderSurfaces(themedPage, theme)

      // -- Body/consequence copy at 16px on every new surface. --
      const modal = await openManualRowDetails(themedPage)
      const noticeText = themedPage.locator('.manual-order-notice .notice-text').first()
      expect(
        await fontSizeOf(themedPage, noticeText),
        `${theme}: the banner body copy must render at 16px`,
      ).toBe('16px')
      const monitorLine = modal.locator('.monitor-line')
      expect(
        await fontSizeOf(themedPage, monitorLine),
        `${theme}: the armed-indicator body copy must render at 16px`,
      ).toBe('16px')
      const receiptGuidance = modal
        .locator('.receipt-guidance')
        .filter({ hasText: 'do not resend' })
        .first()
      expect(
        await fontSizeOf(themedPage, receiptGuidance),
        `${theme}: the receipt consequence copy must render at 16px`,
      ).toBe('16px')
      await closeManualRowDetails(themedPage)

      await themedPage.getByRole('button', { name: 'More trade actions' }).click()
      for (const label of [MANUAL_BUY_LABEL, RECORD_BUY_LABEL]) {
        const text = themedPage.locator('.n-dropdown-option').getByText(label, { exact: true })
        await expect(text).toBeVisible()
        expect(
          parseFloat(await fontSizeOf(themedPage, text)),
          `${theme}: '${label}' must render at >=12px`,
        ).toBeGreaterThanOrEqual(12)
      }

      // -- 4.5:1 contrast on the menu rows (measured while open). --
      const menuAudit = await auditSurfaceContrast(themedPage, ['.n-dropdown-option'])
      expect(
        menuAudit.textCount,
        `${theme}: the menu rows must render text to audit`,
      ).toBeGreaterThan(0)
      expect(
        menuAudit.failures,
        `${theme}: menu row text must meet 4.5:1 (failures: ${JSON.stringify(menuAudit.failures)})`,
      ).toEqual([])

      const dialog = await openManualBuyDialog(themedPage)
      const consequence = dialog
        .getByText('This places a real market order on')
        .first()
      await expect(consequence).toBeVisible()
      expect(
        await fontSizeOf(themedPage, consequence),
        `${theme}: the dialog consequence copy must render at 16px`,
      ).toBe('16px')

      // -- No sub-scale type anywhere on the new surfaces (<12px floor). --
      const surfaceSelectors = [
        '.n-dialog',
        '.manual-order-receipt',
        '.manual-limit-monitor',
        '.manual-order-notice',
      ]
      for (const selector of surfaceSelectors) {
        const min = await minimumFontOn(themedPage, selector)
        expect(
          min,
          `${theme}: no sub-scale type may appear on the ${selector} surface`,
        ).toBeGreaterThanOrEqual(12)
      }

      // -- 4.5:1 contrast on all new text in this scheme. --
      const surfaceAudit = await auditSurfaceContrast(themedPage, surfaceSelectors)
      expect(
        surfaceAudit.textCount,
        `${theme}: the audit must reach the new surfaces' text`,
      ).toBeGreaterThan(0)
      expect(
        surfaceAudit.failures,
        `${theme}: all new text must meet 4.5:1 contrast (failures: ${JSON.stringify(surfaceAudit.failures)})`,
      ).toEqual([])

      // -- Scheme-aware washes: the consequence wash re-themes between the
      // schemes (a hard-coded #995d14-on-#fff2dd pair cannot pass this). --
      consequenceColors[theme] = await consequence.evaluate((el) => {
        const style = getComputedStyle(el)
        return { color: style.color, background: style.backgroundColor }
      })

      await themedPage.screenshot({
        path: testInfo.outputPath(`manual-order-contrast-${theme}.png`),
      })
    } finally {
      await themed.close()
    }
  }

  expect(
    consequenceColors.light,
    'the light-theme consequence line must have been measured',
  ).toBeTruthy()
  expect(
    consequenceColors.dark,
    'the dark-theme consequence line must have been measured',
  ).toBeTruthy()
  expect(
    consequenceColors.dark!.background,
    'the consequence wash must re-theme through the scheme-aware tokens (the light wash must not persist in dark)',
  ).not.toBe(consequenceColors.light!.background)
})
