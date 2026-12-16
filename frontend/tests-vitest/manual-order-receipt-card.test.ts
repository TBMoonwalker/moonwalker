// Frozen contract: t7-receipt-armed-ui — receipt card (criteria C1, C2,
// C9-receipt, C3-dismissal-control).
//
// Criterion map (run brief t7-receipt-armed-ui-spec.md):
//   C1 six figures in mono tabular style with currency, values from fill
//      evidence (never the requested amount), unavailable states never
//      invent a value
//      -> 'renders all six figures ...' + 'shows an unavailable state ...'
//   C2 awaiting: warning wash (#995d14 on #fff2dd tokens), operation id,
//      'Check order status', 'do not resend' guidance, no resend action;
//      null bound evidence downgrades a filled receipt to awaiting
//      -> 'takes the warning wash ...' + 'downgrades ...'
//   C3 dismissal control half (persistence/reload live in the store test):
//      one dismissal rule covering filled and failed receipts
//      -> 'offers the same dismiss rule for filled and failed receipts'
//   C9 receipt side: partial-fill line + remaining reserved quote, updating
//      in place as evidence arrives
//      -> 'shows the partial-fill line ... updating in place'
//
// Frozen surface (deliberate contract choices, see FIDELITY):
//   - ManualOrderReceipt.vue renders one receipt record (the helper
//     module's ManualOrderReceipt shape) and nothing else fetches.
//   - State-first headings: 'Manual buy filled' (filled with bound evidence)
//     and 'Awaiting reconciliation' (awaiting, and a filled claim whose
//     bound fill evidence is null — the owner's downgrade ruling).
//   - Exactly six figure elements carrying the class 'receipt-figure',
//     labelled Requested spend / Executed cost / Filled quantity /
//     Average price / Fee / Exchange order ID. The figure class is pinned
//     by source assertion to the mono tabular tokens
//     (var(--mw-font-mono) + font-variant-numeric: tabular-nums).
//   - The awaiting wash is a class 'is-warning' pinned by source assertion
//     to the warning tokens (--mw-color-warning / --mw-color-warning-soft,
//     the #995d14-on-#fff2dd pair).
//   - 'Check order status' emits 'checkStatus' (filled receipts carry the
//     same status check; awaiting routes it to the journal/recovery card).
//   - The awaiting card carries 'do not resend' guidance and renders no
//     resend action.
//   - Partial-fill evidence (filledSoFar/requestedAmount/reservedQuote)
//     renders 'Filled {filled} of {requested} {BASE}' plus the remaining
//     reserved quote, and re-renders in place as the record changes.
//   - A 'Dismiss' control emits 'dismiss' for filled and failed receipts
//     (one dismissal rule).
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import ManualOrderReceiptCard from '../src/components/ManualOrderReceipt.vue'
import type { ManualOrderReceipt } from '../src/helpers/manualOrderReceipts'

const componentSource = readFileSync(
    resolve(import.meta.dirname, '../src/components/ManualOrderReceipt.vue'),
    'utf8',
)
const baseCssSource = readFileSync(
    resolve(import.meta.dirname, '../src/assets/base.css'),
    'utf8',
)

function receiptRecord(overrides: Partial<ManualOrderReceipt> = {}): ManualOrderReceipt {
    return {
        operationId: 'op-receipt-1',
        symbol: 'BTC/USDC',
        dealId: 'deal-1',
        orderType: 'market',
        state: 'filled',
        quote: 'USDC',
        base: 'BTC',
        // Evidence-derived figures: the request planned 25.00 USDC, the
        // exchange returned 0.002 BTC at 25000 (cost 50.00, fee 0.0005).
        // A request-derived fill quantity would be 25/25000 = 0.001.
        requestedSpend: 25,
        executedCost: 50,
        filledQuantity: 0.002,
        averagePrice: 25000,
        fee: 0.0005,
        exchangeOrderId: 'exchange-receipt-1',
        limitPrice: null,
        filledSoFar: null,
        requestedAmount: null,
        reservedQuote: null,
        updatedAt: 1_800_000_000_000,
        ...overrides,
    }
}

function render(receipt: ManualOrderReceipt) {
    return mount(ManualOrderReceiptCard, { props: { receipt } })
}

const FIGURE_LABELS = [
    /Requested spend/i,
    /Executed cost/i,
    /Filled quantity/i,
    /Average price/i,
    /^Fee/i,
    /Exchange order ID/i,
] as const

function figureFor(wrapper: ReturnType<typeof render>, label: RegExp) {
    const figures = wrapper.findAll('.receipt-figure')
    const match = figures.find((figure) => label.test(figure.text()))
    expect(
        match,
        `the receipt card must render a figure for ${label}`,
    ).toBeTruthy()
    return match as NonNullable<typeof match>
}

describe('manual buy receipt card — filled receipt figures (C1)', () => {
    it('renders all six figures in the mono tabular style with their currency, from fill evidence', () => {
        const wrapper = render(
            receiptRecord({
                requestedSpend: 25,
                executedCost: 50,
                filledQuantity: 0.002,
                averagePrice: 25000,
                fee: 0.0005,
                exchangeOrderId: 'exchange-receipt-1',
            }),
        )

        // State-first heading.
        expect(wrapper.text()).toContain('Manual buy filled')

        // Completeness: all six figures render, each exactly once.
        const figures = wrapper.findAll('.receipt-figure')
        expect(
            figures,
            'the receipt card must render exactly the six contract figures',
        ).toHaveLength(6)

        // Each figure renders its evidence value with its currency/base.
        expect(figureFor(wrapper, /Requested spend/i).text()).toMatch(
            /25(\.0+)?\s*USDC/,
        )
        expect(figureFor(wrapper, /Executed cost/i).text()).toMatch(
            /50(\.0+)?\s*USDC/,
        )
        expect(figureFor(wrapper, /Filled quantity/i).text()).toMatch(
            /0\.002\s*BTC/,
        )
        expect(figureFor(wrapper, /Average price/i).text()).toMatch(
            /25[,.]?000(\.0+)?\s*USDC/,
        )
        expect(figureFor(wrapper, /^Fee/i).text()).toMatch(
            /0\.0005\s*USDC/,
        )
        expect(figureFor(wrapper, /Exchange order ID/i).text()).toContain(
            'exchange-receipt-1',
        )

        // The figures come from fill evidence, not the requested amount:
        // the request-derived quantity (25/25000 = 0.001) must never
        // appear, and the executed cost must not restate the request.
        expect(
            wrapper.text(),
            'a request-derived fill figure must never leak into the receipt',
        ).not.toContain('0.001')
    })

    it('pins the figure class to the mono tabular tokens (IBM Plex Mono, never a phantom weight)', () => {
        // The six figures share one class whose scoped CSS carries the mono
        // face and tabular figures (the PlacementRecoveryCard precedent).
        expect(componentSource).toContain('receipt-figure')
        expect(componentSource).toContain('var(--mw-font-mono)')
        expect(componentSource).toContain('tabular-nums')
        // IBM Plex Mono ships 400/500 only; a 450 declaration is a phantom
        // weight (fontManifest pins the vendored faces).
        expect(componentSource).not.toMatch(/font-weight:\s*450/)
        // The mono token resolves to the vendored IBM Plex Mono face.
        expect(baseCssSource).toContain("'IBM Plex Mono'")
    })

    it('shows an unavailable state for a figure whose feed is missing, never an invented value', () => {
        // Unknown outcome: no evidence bound, every figure unavailable.
        const wrapper = render(
            receiptRecord({
                state: 'awaiting',
                requestedSpend: null,
                executedCost: null,
                filledQuantity: null,
                averagePrice: null,
                fee: null,
                exchangeOrderId: null,
            }),
        )

        // The six figure slots still render — as unavailable states.
        const figures = wrapper.findAll('.receipt-figure')
        expect(figures).toHaveLength(6)
        for (const label of FIGURE_LABELS) {
            const figure = figureFor(wrapper, label)
            expect(
                figure.text(),
                `the ${label} figure must never invent a numeric value`,
            ).not.toMatch(/[0-9]/)
        }
    })
})

describe('manual buy receipt card — awaiting reconciliation (C2)', () => {
    it('takes the warning wash, shows the operation id, offers Check order status and do-not-resend guidance with no resend action', () => {
        const wrapper = render(
            receiptRecord({
                state: 'awaiting',
                operationId: 'op-awaiting-1',
                requestedSpend: null,
                executedCost: null,
                filledQuantity: null,
                averagePrice: null,
                fee: null,
                exchangeOrderId: null,
            }),
        )

        // State-first heading for the unknown outcome.
        expect(wrapper.text()).toContain('Awaiting reconciliation')

        // The warning wash: #995d14 on #fff2dd via the warning tokens.
        expect(
            wrapper.find('.is-warning').exists(),
            'the unknown-outcome card must take the warning wash',
        ).toBe(true)
        expect(componentSource).toContain('is-warning')
        expect(componentSource).toContain('var(--mw-color-warning)')
        expect(
            componentSource.includes('var(--mw-color-warning-soft)') ||
                componentSource.includes('var(--mw-surface-card-warning)'),
        ).toBe(true)
        expect(baseCssSource).toContain('--mw-color-warning: #995d14')
        expect(
            baseCssSource.includes('--mw-color-warning-soft: #fff2dd') ||
                baseCssSource.includes('--mw-surface-card-warning: #fff2dd'),
        ).toBe(true)

        // The operation id stays visible for the journal lookup.
        expect(wrapper.text()).toContain('op-awaiting-1')

        // 'Check order status' routes to the placement journal/recovery card.
        const checkStatus = wrapper
            .findAll('button')
            .find((button) => /Check order status/i.test(button.text()))
        expect(
            checkStatus,
            'the awaiting card must offer a Check order status action',
        ).toBeTruthy()
        checkStatus?.trigger('click')
        expect(wrapper.emitted('checkStatus')).toBeTruthy()

        // 'do not resend' guidance — and never a resend action.
        expect(wrapper.text()).toMatch(/do not resend/i)
        const resendActions = wrapper
            .findAll('button, a')
            .filter((control) => /resend/i.test(control.text()))
        expect(
            resendActions,
            'the awaiting card must never offer a resend action',
        ).toHaveLength(0)
    })

    it('carries the same status check on a filled receipt', () => {
        const wrapper = render(receiptRecord())
        const checkStatus = wrapper
            .findAll('button')
            .find((button) => /Check order status/i.test(button.text()))
        expect(
            checkStatus,
            'a filled receipt carries the same status check action',
        ).toBeTruthy()
        checkStatus?.trigger('click')
        expect(wrapper.emitted('checkStatus')).toBeTruthy()
        // The filled card does not take the awaiting wash.
        expect(wrapper.find('.is-warning').exists()).toBe(false)
    })

    it('downgrades a filled receipt to awaiting when the bound fill evidence is null', () => {
        // The owner's ruling: a filled claim without bound fill evidence
        // must not claim filled — it renders the awaiting treatment.
        const wrapper = render(
            receiptRecord({
                state: 'filled',
                filledQuantity: null,
                averagePrice: null,
                executedCost: null,
            }),
        )
        expect(wrapper.text()).toContain('Awaiting reconciliation')
        expect(wrapper.text()).not.toContain('Manual buy filled')
        expect(wrapper.find('.is-warning').exists()).toBe(true)

        // The average price missing alone still downgrades: the fill proof
        // is the bound quantity AND its price.
        const halfBound = render(
            receiptRecord({
                state: 'filled',
                filledQuantity: 0.002,
                averagePrice: null,
            }),
        )
        expect(halfBound.text()).toContain('Awaiting reconciliation')
        expect(halfBound.text()).not.toContain('Manual buy filled')
    })
})

describe('manual buy receipt card — partial fill (C9, receipt side)', () => {
    it('shows the partial-fill line plus the remaining reserved quote, updating in place as evidence arrives', async () => {
        const partial = receiptRecord({
            state: 'awaiting',
            requestedSpend: null,
            executedCost: null,
            filledQuantity: null,
            averagePrice: null,
            fee: null,
            exchangeOrderId: null,
            filledSoFar: 0.4,
            requestedAmount: 1,
            reservedQuote: 59259.25926,
        })
        const wrapper = render(partial)

        expect(wrapper.text()).toMatch(/Filled\s+0\.40?\s+of\s+1(\.0+)?\s*BTC/)
        expect(wrapper.text()).toMatch(/59259(\.25926)?\s*USDC/)
        expect(wrapper.text()).toMatch(/reserved/i)

        // Successive evidence states re-render in place (no remount).
        await wrapper.setProps({
            receipt: {
                ...partial,
                filledSoFar: 0.2,
                reservedQuote: 79012.34568,
                updatedAt: partial.updatedAt + 1,
            },
        })
        expect(wrapper.text()).toMatch(/Filled\s+0\.2\s+of\s+1(\.0+)?\s*BTC/)
        expect(wrapper.text()).toMatch(/79012(\.34568)?\s*USDC/)
        expect(wrapper.text()).not.toMatch(/Filled\s+0\.4/)

        await wrapper.setProps({
            receipt: {
                ...partial,
                filledSoFar: 0.6,
                reservedQuote: 39506.17296,
                updatedAt: partial.updatedAt + 2,
            },
        })
        expect(wrapper.text()).toMatch(/Filled\s+0\.6\s+of\s+1(\.0+)?\s*BTC/)
        expect(wrapper.text()).toMatch(/39506(\.17296)?\s*USDC/)
    })
})

describe('manual buy receipt card — dismissal (C3 control half)', () => {
    it('offers the same dismiss rule for filled and failed receipts', () => {
        // One dismissal rule covers filled and failed receipts: the same
        // control, the same emit, on both terminal states.
        for (const state of ['filled', 'failed'] as const) {
            const wrapper = render(
                receiptRecord({
                    state,
                    ...(state === 'failed'
                        ? {
                              requestedSpend: null,
                              executedCost: null,
                              filledQuantity: null,
                              averagePrice: null,
                              fee: null,
                              exchangeOrderId: null,
                          }
                        : {}),
                }),
            )
            const dismiss = wrapper
                .findAll('button')
                .find((button) => /dismiss/i.test(button.text()))
            expect(
                dismiss,
                `a ${state} receipt must offer an explicit dismiss control`,
            ).toBeTruthy()
            dismiss?.trigger('click')
            expect(
                wrapper.emitted('dismiss'),
                `the ${state} receipt dismiss must emit the dismissal`,
            ).toBeTruthy()
        }
    })
})
