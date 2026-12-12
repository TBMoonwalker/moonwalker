const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')

// Value: protects=the scheme-aware color contract from the 2026-12-10 design
// review fixes (FINDING-001/002/005/006): ledger and table P&L text colors via
// --mw-color-success/--mw-color-error, on-primary text via
// --mw-color-surface-panel, the open-trade action error via the error token,
// the AI calibration panel as a flat divider sub-section, and the autopilot
// trust board wrapping instead of squeezing copy.
// fails_when=any touched surface re-hardcodes a legacy palette hex
// (#2E7D5B/#B4443F/#f7f8f6) or reverts a changed rule to a literal color, so
// dark-mode contrast regresses silently; why_new=themeDrift.test.ts only
// guards tokens.ts <-> base.css parity and no consumer-side guard existed for
// these surfaces — the sole legacy color assertion pinned the OLD hexes and
// went the wrong way after the fix; seam=source-text scan of the eight files
// the design fixes touched (the deferred chart/expanded-row hexes, FINDING-010,
// are intentionally out of scope and not scanned here);
// no_claim=no rendered-contrast verification in either scheme, no coverage of
// charts/heatmap/expanded rows, and no E2E behavior claim.

const rootDir = path.resolve(__dirname, '..')

const read = (...segments) =>
    fs.readFileSync(path.join(rootDir, 'src', ...segments), 'utf8')

const openTradesSource = read('components', 'OpenTrades.vue')
const closedTradesSource = read('components', 'ClosedTrades.vue')
const backtestViewSource = read('views', 'BacktestView.vue')
const statisticsSource = read('views', 'StatisticsView.vue')
const openTradeColumnsSource = read('composables', 'useOpenTradeColumns.ts')
const missionPanelSource = read('components', 'control-center', 'ControlCenterMissionPanel.vue')
const strategyBuilderSource = read(
    'components',
    'control-center',
    'StrategyBuilderWorkspace.vue',
)
const autopilotMemorySource = read('views', 'AutopilotMemoryView.vue')

const SUCCESS_TOKEN = "var(--mw-color-success)"
const ERROR_TOKEN = "var(--mw-color-error)"
const PANEL_TOKEN = "var(--mw-color-surface-panel)"

// Escape regex metacharacters so token strings can be embedded in patterns.
const re = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")

test('ledger profit cells color through scheme-aware tokens', () => {
    assert.match(
        openTradesSource,
        new RegExp(`\\.green \\.profit\\) \\{\\s*color: ${re(SUCCESS_TOKEN)} !important;`),
        'OpenTrades .green .profit must use the success token (FINDING-001)',
    )
    assert.match(
        closedTradesSource,
        new RegExp(`\\.red \\.profit\\) \\{\\s*color: ${re(ERROR_TOKEN)} !important;`),
        'ClosedTrades .red .profit must use the error token (FINDING-001)',
    )
    assert.match(
        closedTradesSource,
        new RegExp(`\\.green \\.profit\\) \\{\\s*color: ${re(SUCCESS_TOKEN)} !important;`),
        'ClosedTrades .green .profit must use the success token (FINDING-001)',
    )
})

test('backtest trade table profit columns color through scheme-aware tokens', () => {
    assert.match(
        backtestViewSource,
        new RegExp(
            `row\\.profit >= 0\\s*\\?\\s*'${re(SUCCESS_TOKEN)}'\\s*:\\s*'${re(ERROR_TOKEN)}'`,
        ),
        'the backtest profit column must pick the success/error token by sign',
    )
    assert.match(
        backtestViewSource,
        new RegExp(
            `row\\.profit_percent >= 0\\s*\\?\\s*'${re(SUCCESS_TOKEN)}'\\s*:\\s*'${re(ERROR_TOKEN)}'`,
        ),
        'the backtest profit_percent column must pick the success/error token by sign',
    )
})

test('statistics profit columns color through scheme-aware tokens', () => {
    assert.match(
        statisticsSource,
        new RegExp(
            `row\\.total_profit >= 0\\s*\\?\\s*'${re(SUCCESS_TOKEN)}'\\s*:\\s*'${re(ERROR_TOKEN)}'`,
        ),
        'the per-symbol total_profit column must use the token ternary',
    )
    assert.match(
        statisticsSource,
        new RegExp(
            `row\\.profit >= 0\\s*\\?\\s*'${re(SUCCESS_TOKEN)}'\\s*:\\s*'${re(ERROR_TOKEN)}'`,
        ),
        'the duration profit column must use the token ternary',
    )
    assert.match(
        statisticsSource,
        new RegExp(
            `row\\.profit_percent >= 0\\s*\\?\\s*'${re(SUCCESS_TOKEN)}'\\s*:\\s*'${re(ERROR_TOKEN)}'`,
        ),
        'the duration profit_percent column must use the token ternary',
    )
})

test('statistics AI calibration panel stays a flat divider sub-section', () => {
    // FINDING-006: the panel is a divider inside the cockpit card, not a
    // nested card — no border box, no background, no radius.
    assert.match(
        statisticsSource,
        /\.ai-calibration-panel \{[^}]*border-top: 1px solid var\(--mw-color-border\);[^}]*background: none;/,
        'expected .ai-calibration-panel to render as a top-divider flat section',
    )
})

test('open trade row action error colors through the error token', () => {
    assert.match(
        openTradeColumnsSource,
        /color:var\(--mw-color-error\); text-wrap:pretty/,
        'the row action error copy must use the error token (FINDING-001)',
    )
})

test('control center and strategy builder on-primary text flips with the scheme', () => {
    // FINDING-002: on-primary text was hardcoded #f7f8f6; the panel surface
    // token carries scheme-aware contrast in both themes.
    assert.match(
        missionPanelSource,
        new RegExp(
            `\\.n-tag--success-type \\.n-tag__content\\) \\{[^}]*color: ${re(PANEL_TOKEN)};`,
        ),
        'the mission success tag text must use the panel surface token',
    )
    assert.match(
        missionPanelSource,
        new RegExp(
            `\\.n-button--primary-type:not\\(\\.n-button--secondary\\) \\.n-button__content\\) \\{\\s*color: ${re(PANEL_TOKEN)};`,
        ),
        'the mission filled primary button text must use the panel surface token',
    )
    assert.match(
        missionPanelSource,
        /\.n-button--primary-type\.n-button--secondary:not\(\.n-button--disabled\) \.n-button__content\)/,
        'the mission secondary primary button content must be scoped',
    )
    assert.match(
        missionPanelSource,
        /color: var\(--mw-color-primary-strong\);/,
        'the mission secondary primary button must use primary-strong on its wash',
    )
    assert.match(
        strategyBuilderSource,
        new RegExp(
            `\\.n-button--primary-type:not\\(\\.n-button--disabled\\) \\.n-button__content\\) \\{\\s*color: ${re(PANEL_TOKEN)};`,
        ),
        'the strategy builder primary button text must use the panel surface token',
    )
})

test('autopilot memory trust board wraps instead of squeezing copy', () => {
    // FINDING-005: narrow board columns wrap the score badge below the copy
    // instead of collapsing symbol/reason text to one word per line.
    assert.match(
        autopilotMemorySource,
        /\.trust-row \{[^}]*flex-wrap: wrap;/,
        'expected .trust-row to allow wrapping at narrow widths',
    )
    assert.match(
        autopilotMemorySource,
        /\.trust-row-copy \{\s*flex: 1 1 200px;/,
        'expected .trust-row-copy to keep a 200px flex basis so it wraps predictably',
    )
})

test('fixed surfaces carry no legacy palette hexes (FINDING-001 completeness)', () => {
    // Scope is deliberately the eight files the design fixes touched. The
    // chart/expanded-row hexes deferred under FINDING-010 live in other files
    // and are intentionally NOT scanned here.
    //
    // NOTE: this guard was red at the audit HEAD because the FINDING-001 fix
    // missed the per-symbol "Avg Profit" column in StatisticsView.vue; that
    // column is tokenized like its three siblings, so the scan is green.
    const legacyHexPatterns = [/2E7D5B/i, /B4443F/i, /f7f8f6/i]
    const touchedFiles = {
        'components/OpenTrades.vue': openTradesSource,
        'components/ClosedTrades.vue': closedTradesSource,
        'components/control-center/ControlCenterMissionPanel.vue': missionPanelSource,
        'components/control-center/StrategyBuilderWorkspace.vue': strategyBuilderSource,
        'composables/useOpenTradeColumns.ts': openTradeColumnsSource,
        'views/BacktestView.vue': backtestViewSource,
        'views/StatisticsView.vue': statisticsSource,
        'views/AutopilotMemoryView.vue': autopilotMemorySource,
    }
    const violations = []
    for (const [name, source] of Object.entries(touchedFiles)) {
        source.split('\n').forEach((line, index) => {
            for (const hex of legacyHexPatterns) {
                if (hex.test(line)) {
                    violations.push(`${name}:${index + 1}: ${line.trim()}`)
                }
            }
        })
    }
    assert.deepEqual(
        violations,
        [],
        'a scheme-aware surface re-hardcoded a legacy palette hex; use ' +
            'var(--mw-color-success)/var(--mw-color-error)/var(--mw-color-surface-panel) ' +
            'so P&L and on-primary text keep scheme-aware contrast',
    )
})