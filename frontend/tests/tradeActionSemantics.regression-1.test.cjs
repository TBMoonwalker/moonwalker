const assert = require('node:assert')
const fs = require('node:fs')
const path = require('node:path')
const test = require('node:test')

const rootDir = path.resolve(__dirname, '..')
const columnsSource = fs.readFileSync(
    path.join(rootDir, 'src/composables/useOpenTradeColumns.ts'),
    'utf8',
)
const openTradesSource = fs.readFileSync(
    path.join(rootDir, 'src/components/OpenTrades.vue'),
    'utf8',
)
const helpersSource = fs.readFileSync(
    path.join(rootDir, 'src/helpers/openTrades.ts'),
    'utf8',
)
const actionsSource = fs.readFileSync(
    path.join(rootDir, 'src/composables/useOpenTradeActions.ts'),
    'utf8',
)
const openRowSource = fs.readFileSync(
    path.join(rootDir, 'src/components/OpenTradeExpandedRow.vue'),
    'utf8',
)
const closedRowSource = fs.readFileSync(
    path.join(rootDir, 'src/components/ClosedTradeExpandedRow.vue'),
    'utf8',
)

test('open trade row actions prioritize sell and avoid duplicate buy controls', () => {
    assert.ok(
        columnsSource.includes("onClick: () => options.onDealSell(rowData)") &&
            columnsSource.includes("'aria-label': `Sell ${rowData.symbol}`") &&
            columnsSource.includes("'Sell'"),
        'the primary open-trade row action should sell the trade',
    )
    assert.ok(
        !columnsSource.includes("{ default: () => 'Buy' }"),
        'the row action strip should not duplicate the buy action',
    )
    assert.ok(
        !columnsSource.includes('onDealBuy') &&
            !openTradesSource.includes('onDealBuy'),
        'open-trade columns should not expose the old direct buy row action',
    )
})

test('open trade overflow actions keep secondary actions and move stop on mobile only', () => {
    assert.ok(
        columnsSource.includes("key: 'manual-buy'") &&
            columnsSource.includes("renderMenuRow('Record buy', 'ledger only, no order')") &&
            columnsSource.includes('disabled: isBuyBlocked(rowData)'),
        'the ledger-only Record buy should remain in the overflow menu and respect buy blocking',
    )
    assert.ok(
        columnsSource.includes("key: 'manual-order'") &&
            columnsSource.includes("renderMenuRow('Manual buy', 'places a real order')") &&
            columnsSource.includes('options.onManualOrderBuy(rowData)'),
        'the real-order Manual buy should live in the overflow menu above Record buy',
    )
    assert.ok(
        columnsSource.includes("'Stop'"),
        'the row action strip should keep the visible stop action',
    )
    assert.ok(
        columnsSource.includes('if (options.isMobile.value)') &&
            columnsSource.includes("key: 'stop'") &&
            columnsSource.includes("key === 'stop'"),
        'mobile overflow should carry stop after the visible mobile strip is compacted',
    )
    assert.ok(
        columnsSource.includes(
            '? [sellAction, renderOverflowActions(rowData)]',
        ) &&
            columnsSource.includes('stopAction,') &&
            columnsSource.includes('renderOverflowActions(rowData),'),
        'desktop and tablet should keep the visible stop action out of overflow',
    )
    assert.ok(
        !columnsSource.includes('Stop and close') &&
            !helpersSource.includes('Stop and close'),
        'user-facing stop copy should not imply a missing close action',
    )
})

test('manual-order vocabulary is unified across menus, dialogs, and history', () => {
    assert.ok(
        !columnsSource.includes('Add manual buy') &&
            !actionsSource.includes('Add manual buy') &&
            !actionsSource.includes('Add order manually'),
        'the old "Add manual buy" label must not survive anywhere in user-facing code',
    )
    assert.ok(
        actionsSource.includes("title: `Record buy — ${symbol}`") &&
            actionsSource.includes(
                'No order is placed. This records an outside purchase against this deal.',
            ),
        'the ledger-only dialog is titled Record buy with an additions-only consequence line',
    )
    assert.ok(
        actionsSource.includes("title: `Manual buy — ${data.symbol}`") &&
            actionsSource.includes('This places a real'),
        'the real-order dialog is titled Manual buy with a real-order consequence line',
    )
    assert.ok(
        openRowSource.includes("'Recorded buy'") &&
            openRowSource.includes("'Manual buy (limit)'") &&
            openRowSource.includes("'Manual buy (market)'") &&
            closedRowSource.includes("'Recorded buy'") &&
            closedRowSource.includes("'Manual buy (limit)'") &&
            closedRowSource.includes("'Manual buy (market)'"),
        'history rows must distinguish Recorded buy from Manual buy (market/limit)',
    )
    const panelSource = fs.readFileSync(
        path.join(rootDir, 'src/components/AccumulationPanel.vue'),
        'utf8',
    )
    assert.ok(
        panelSource.includes('Inventory correction') &&
            !panelSource.includes('Record buy'),
        'the accumulation inventory-correction control keeps its own label and is not renamed',
    )
})

test('armed manual limits block operator sell and stop with a cancel path', () => {
    assert.ok(
        columnsSource.includes('hasArmedManualLimit') &&
            columnsSource.includes('manualLimitArmed') &&
            columnsSource.includes('Cancel armed manual limit first'),
        'operator sell/stop are blocked while a manual limit is armed',
    )
    assert.ok(
        columnsSource.includes("key: 'manual-limit-cancel'") &&
            actionsSource.includes('handleManualLimitCancel') &&
            actionsSource.includes('/cancel'),
        'the armed state offers an explicit cancel-remainder command',
    )
})

test('open trade automation controls live in the overflow menu only', () => {
    assert.ok(
        columnsSource.includes("label: rowData.automation_paused") &&
            columnsSource.includes("'Resume automation'") &&
            columnsSource.includes("'Pause automation'"),
        'pause and resume automation should be exposed through the overflow menu',
    )
    assert.ok(
        columnsSource.includes("key === 'resume'") &&
            columnsSource.includes('void options.onResumeMission(rowData)') &&
            columnsSource.includes("key === 'pause'") &&
            columnsSource.includes('void options.onPauseMission(rowData)'),
        'overflow automation actions should call the mission pause/resume handlers',
    )
    assert.ok(
        !columnsSource.includes('renderAutomationButton') &&
            !columnsSource.includes("{ default: () => 'Pause' }") &&
            !columnsSource.includes("{ default: () => 'Resume' }"),
        'pause and resume should not render as visible row buttons',
    )
})
