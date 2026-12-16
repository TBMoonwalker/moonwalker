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
const openTradeExpandedRowSource = fs.readFileSync(
    path.join(rootDir, 'src/components/OpenTradeExpandedRow.vue'),
    'utf8',
)
const closedTradeExpandedRowSource = fs.readFileSync(
    path.join(rootDir, 'src/components/ClosedTradeExpandedRow.vue'),
    'utf8',
)
const openTradeActionsSource = fs.readFileSync(
    path.join(rootDir, 'src/composables/useOpenTradeActions.ts'),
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
        /['"`]Record buy['"`]/.test(columnsSource) &&
            columnsSource.includes('ledger only, no order') &&
            columnsSource.includes("key: 'manual-buy'") &&
            columnsSource.includes('disabled: isBuyBlocked(rowData)'),
        'the record-buy ledger action should remain in the overflow menu with its ledger-only hint and respect buy blocking',
    )
    assert.ok(
        !columnsSource.includes('Add manual buy'),
        'the Add manual buy label must not remain in the open-trade columns',
    )
    assert.ok(
        columnsSource.includes("'aria-label': `Stop ${rowData.symbol}`") &&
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

test('open trade expanded history renders the manual_buy ledger role as Recorded buy', () => {
    const manualBuyTitle = openTradeExpandedRowSource.match(
        /execution\.role === 'manual_buy'\s*\)\s*\{\s*return\s+'([^']+)'/,
    )
    assert.ok(
        manualBuyTitle,
        'OpenTradeExpandedRow.vue must keep a dedicated manual_buy timeline title branch',
    )
    assert.equal(
        manualBuyTitle[1],
        'Recorded buy',
        'the manual_buy ledger execution role must render as Recorded buy in open-trade history',
    )
    assert.ok(
        !openTradeExpandedRowSource.includes("'Manual buy'"),
        'the old Manual buy history label must not remain in OpenTradeExpandedRow.vue',
    )
})

test('closed trade expanded history renders the manual_buy ledger role as Recorded buy', () => {
    const manualBuyTitle = closedTradeExpandedRowSource.match(
        /execution\.role === 'manual_buy'\s*\)\s*\{\s*return\s+'([^']+)'/,
    )
    assert.ok(
        manualBuyTitle,
        'ClosedTradeExpandedRow.vue must keep a dedicated manual_buy timeline title branch',
    )
    assert.equal(
        manualBuyTitle[1],
        'Recorded buy',
        'the manual_buy ledger execution role must render as Recorded buy in closed-trade history',
    )
    assert.ok(
        !closedTradeExpandedRowSource.includes("'Manual buy'"),
        'the old Manual buy history label must not remain in ClosedTradeExpandedRow.vue',
    )
})

test('record buy ledger dialog and expanded-row entry button use additions-only vocabulary', () => {
    assert.ok(
        openTradeExpandedRowSource.includes('Record buy'),
        'the expanded-row ledger entry button must use Record buy vocabulary',
    )
    assert.ok(
        !openTradeExpandedRowSource.includes('Add order manually'),
        'the expanded-row ledger entry button must not keep the old Add order manually label',
    )

    assert.ok(
        openTradeActionsSource.includes('Record buy'),
        'the ledger dialog must use Record buy vocabulary',
    )
    assert.ok(
        !openTradeActionsSource.includes('Add order manually'),
        'the ledger dialog must not keep the old Add order manually copy',
    )
    assert.ok(
        openTradeActionsSource.includes(
            'No order is placed. This records an outside purchase against this deal.',
        ),
        'the ledger dialog must state the additions-only consequence',
    )

    const endpointIndex = openTradeActionsSource.indexOf('/orders/buy/manual')
    assert.ok(
        endpointIndex !== -1,
        'the ledger dialog must keep posting to the manual ledger endpoint',
    )
    const confirmLabels = [
        ...openTradeActionsSource
            .slice(0, endpointIndex)
            .matchAll(/positiveText:\s*(['"`])([^'"`]*)\1/g),
    ].map((match) => match[2])
    assert.ok(
        confirmLabels.length > 0,
        'the ledger dialog must expose a confirm button',
    )
    const confirmLabel = confirmLabels[confirmLabels.length - 1]
    assert.ok(
        !/order/i.test(confirmLabel) && !/place/i.test(confirmLabel),
        `the ledger confirm button must not carry order language (found '${confirmLabel}')`,
    )
    assert.ok(
        !confirmLabel.includes('${'),
        'the ledger confirm button must not interpolate amounts into its label',
    )
})
