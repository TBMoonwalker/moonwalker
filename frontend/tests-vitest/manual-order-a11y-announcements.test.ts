// Frozen contract: t8-a11y-mobile — aria-live announcements and accessible
// state labels on the manual-order surfaces (criterion 3 of the run brief
// t8-a11y-mobile-spec.md):
//
//   "WHEN receipt, armed-indicator or banner state changes THEN the change
//    is announced through an aria-live region without moving focus, and
//    armed/blocked states carry accessible labels ('Sell blocked: cancel
//    armed manual limit first') (vitest asserts the aria-live wiring on the
//    new surfaces)."
//
// Frozen surface (deliberate contract choices, see FIDELITY):
//   - Every new surface announces through a live region: the receipt card,
//     the armed indicator and the notice banner each render a region
//     carrying an explicit aria-live attribute (role=status alone is not
//     pinned — the criterion names the aria-live region).
//   - 'Without moving focus': a state change (evidence arriving, heading
//     flipping awaiting -> filled) re-renders inside the SAME live-region
//     node (no remount — a remounted region is not announced) and focus
//     stays on the control the operator had.
//   - The armed/blocked accessible label: the open-trade Action cell for a
//     row carrying the durable manual_limit_* projection exposes an
//     accessible name matching 'Sell blocked: cancel armed manual limit
//     first' (on the Sell control or an adjacent status element in the
//     cell), so the blocked sell state is announced, not merely drawn.
import { flushPromises, mount } from '@vue/test-utils'
import { ref } from 'vue'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import ManualOrderNoticeBanner from '../src/components/ManualOrderNoticeBanner.vue'
import ManualOrderReceipt from '../src/components/ManualOrderReceipt.vue'
import ManualLimitMonitor from '../src/components/ManualLimitMonitor.vue'
import { useOpenTradeColumns } from '../src/composables/useOpenTradeColumns'
import type { OpenTradeRow } from '../src/helpers/openTrades'
import type {
    ManualLimitArmedState,
    ManualOrderNotice,
    ManualOrderReceipt as ManualOrderReceiptRecord,
} from '../src/helpers/manualOrderReceipts'

const fetchJsonMock = vi.hoisted(() => vi.fn())

vi.mock('../src/api/client', () => ({
    fetchJson: fetchJsonMock,
    MOONWALKER_OPERATION_HEADER: 'X-Moonwalker-Operation-Id',
}))

const ARMED: ManualLimitArmedState = {
    symbol: 'BTC/USDC',
    limitPrice: 24950.5,
    requestedAmount: 0.01,
    filledAmount: 0.004,
    armedAt: '2026-12-16T09:00:00Z',
    reservedQuote: 149.7,
}

function awaitingReceipt(overrides: Partial<ManualOrderReceiptRecord> = {}): ManualOrderReceiptRecord {
    return {
        operationId: 'op-awaiting-a11y',
        symbol: 'BTC/USDC',
        dealId: 'deal-a11y-live',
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
        ...overrides,
    }
}

function notice(overrides: Partial<ManualOrderNotice> = {}): ManualOrderNotice {
    return {
        id: 'cancel-manual-limit-a11y',
        symbol: 'BTC/USDC',
        kind: 'engine_cancel',
        engineSellContext: 'TP',
        condition: null,
        unblockLabel: null,
        exchangeOrderId: null,
        createdAt: '2026-12-16T09:30:00Z',
        ...overrides,
    }
}

function assertLiveRegion(element: Element, surface: string): void {
    expect(
        element.getAttribute('aria-live'),
        `the ${surface} must announce through an explicit aria-live region`,
    ).toMatch(/polite|assertive/)
}

describe('receipt card — aria-live announcement without moving focus', () => {
    it('announces the awaiting -> filled state change in the same live region without moving focus', async () => {
        const wrapper = mount(ManualOrderReceipt, {
            props: { receipt: awaitingReceipt() },
            attachTo: document.body,
        })
        assertLiveRegion(wrapper.element, 'receipt card')
        const regionBefore = wrapper.element

        // The operator is on the status check when the evidence arrives.
        const checkStatus = wrapper
            .findAll('button')
            .find((button) => /Check order status/i.test(button.text()))
        expect(checkStatus).toBeTruthy()
        checkStatus!.element.focus()
        expect(document.activeElement).toBe(checkStatus!.element)

        // Fill evidence arrives: the state change re-renders IN PLACE.
        await wrapper.setProps({
            receipt: awaitingReceipt({
                state: 'filled',
                executedCost: 99.8,
                filledQuantity: 0.004,
                averagePrice: 24950.5,
                fee: 0.001,
                exchangeOrderId: 'exchange-a11y-1',
                updatedAt: 1_800_000_000_001,
            }),
        })
        await flushPromises()

        // The same live-region node carries the new state (a remounted
        // region is a new node — not the announced change).
        expect(
            wrapper.element,
            'the receipt state change must re-render inside the same live region (no remount)',
        ).toBe(regionBefore)
        expect(wrapper.text()).toContain('Manual buy filled')
        expect(wrapper.element.getAttribute('aria-live')).toMatch(/polite|assertive/)

        // ... and focus never moved.
        expect(
            document.activeElement,
            'the receipt announcement must not move focus',
        ).toBe(checkStatus!.element)
    })
})

describe('armed indicator — aria-live announcement without moving focus', () => {
    it('announces updated fill evidence in the same live region without moving focus', async () => {
        const wrapper = mount(ManualLimitMonitor, {
            props: { armed: ARMED },
            attachTo: document.body,
        })
        assertLiveRegion(wrapper.element, 'armed indicator')
        const regionBefore = wrapper.element

        const cancel = wrapper
            .findAll('button')
            .find((button) => /Cancel remainder/i.test(button.text()))
        expect(cancel).toBeTruthy()
        cancel!.element.focus()
        expect(document.activeElement).toBe(cancel!.element)

        // New partial-fill evidence arrives for the resting limit.
        await wrapper.setProps({
            armed: { ...ARMED, filledAmount: 0.008, reservedQuote: 49.9 },
        })
        await flushPromises()

        const text = wrapper.text()
        expect(text).toMatch(/Monitoring\s+0\.008\/0\.01\s*BTC/)
        expect(text).toMatch(/49\.9/)
        // The same live region carries the update (no remount).
        expect(
            wrapper.element,
            'the armed-indicator update must stay inside the same live region (no remount)',
        ).toBe(regionBefore)
        expect(wrapper.element.getAttribute('aria-live')).toMatch(/polite|assertive/)
        // Focus never moved.
        expect(
            document.activeElement,
            'the armed-indicator announcement must not move focus',
        ).toBe(cancel!.element)
    })
})

describe('notice banner — aria-live wiring on the position surface', () => {
    it('renders the engine-cancel announcement inside an aria-live region', () => {
        const wrapper = mount(ManualOrderNoticeBanner, {
            props: { notice: notice() },
            attachTo: document.body,
        })
        assertLiveRegion(wrapper.element, 'notice banner')
        expect(wrapper.text()).toMatch(/Armed manual limit cancelled to allow the TP sell/)
    })

    it('wraps every rendered banner of the position-surface strip in a live region', async () => {
        fetchJsonMock.mockResolvedValue({
            notices: [
                {
                    id: 'cancel-manual-limit-a11y',
                    symbol: 'BTC/USDC',
                    kind: 'engine_cancel',
                    engine_sell_context: 'SL',
                    condition: null,
                    unblock_label: null,
                    exchange_order_id: null,
                    created_at: '2026-12-16T09:30:00Z',
                },
            ],
        })
        const { default: ManualOrderNotices } = await import(
            '../src/components/ManualOrderNotices.vue'
        )
        const wrapper = mount(ManualOrderNotices, {
            props: { symbols: ['BTC/USDC'] },
            attachTo: document.body,
        })
        await flushPromises()

        const banners = wrapper.findAll('.manual-order-notice')
        expect(
            banners.length,
            'the position-surface feed must render the staged banner',
        ).toBe(1)
        for (const banner of banners) {
            assertLiveRegion(banner.element, 'position-surface banner')
        }
    })
})

describe('armed/blocked accessible label on the trade action cell', () => {
    function armedRow(): OpenTradeRow {
        return {
            id: 3,
            symbol: 'BTC/USDC',
            deal_id: 'deal-armed-label',
            amount: 0.01,
            cost: 250,
            profit: 0,
            profit_percent: 0,
            current_price: 25000,
            tp_price: 26000,
            avg_price: 24900,
            so_count: 0,
            open_date: '2026-12-16T00:00:00Z',
            baseorder: {
                id: 1,
                timestamp: '2026-12-16T00:00:00Z',
                ordersize: 250,
                amount: 0.01,
                symbol: 'BTC/USDC',
                price: 25000,
            },
            safetyorder: [],
            precision: 2,
            // The durable armed-limit projection rides the row payload.
            manual_limit_order_id: 'exchange-armed-label',
            manual_limit_order_price: 24950.5,
            manual_limit_order_amount: 0.01,
            manual_limit_order_armed_at: '2026-12-16T09:00:00Z',
            manual_limit_order_filled: 0.004,
        } as OpenTradeRow
    }

    type VNodeLike = {
        type?: unknown
        props?: Record<string, any>
        children?: unknown
    }

    function isVNodeLike(node: unknown): node is VNodeLike {
        return (
            typeof node === 'object' &&
            node !== null &&
            'type' in (node as Record<string, unknown>) &&
            'children' in (node as Record<string, unknown>)
        )
    }

    function walkVNodes(
        node: unknown,
        visit: (vnode: VNodeLike) => void,
        depth = 0,
    ): void {
        if (node == null || depth > 60) return
        if (Array.isArray(node)) {
            for (const child of node) walkVNodes(child, visit, depth + 1)
            return
        }
        if (!isVNodeLike(node)) return
        visit(node)
        const children = node.children
        if (children == null || typeof children !== 'object') return
        for (const value of Object.values(children as Record<string, unknown>)) {
            if (typeof value === 'function') {
                try {
                    walkVNodes((value as () => unknown)(), visit, depth + 1)
                } catch {
                    // Slot factories needing component context stay opaque.
                }
            } else {
                walkVNodes(value, visit, depth + 1)
            }
        }
    }

    function collectText(node: unknown, acc: string[] = []): string[] {
        if (node == null) return acc
        if (typeof node === 'string') {
            acc.push(node)
            return acc
        }
        if (typeof node === 'number') {
            acc.push(String(node))
            return acc
        }
        if (Array.isArray(node)) {
            for (const child of node) collectText(child, acc)
            return acc
        }
        if (isVNodeLike(node)) collectText(node.children, acc)
        return acc
    }

    function normalize(text: string): string {
        return text.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim()
    }

    it('exposes the sell-blocked accessible label on an armed row action cell', () => {
        const { columnsOpenTrades } = useOpenTradeColumns({
            configuredMinTimeframe: ref({ timerange: '4h', seconds: 14_400 }),
            globalTradingPaused: ref(false),
            isMobile: ref(true),
            isMissionActionLoading: () => false,
            isTablet: ref(false),
            missionActionErrors: {},
            onAddManualBuy: vi.fn(),
            onManualOrderBuy: vi.fn(),
            onCancelManualLimit: vi.fn(),
            onDealSell: vi.fn(),
            onDealStop: vi.fn(),
            onDealDeny: vi.fn(),
            onOpenTradeDetails: vi.fn(),
            onPauseMission: vi.fn(),
            onResumeMission: vi.fn(),
            sortState: ref(null),
            maxSafetyOrders: ref(4),
            denylistValue: ref(null),
            dcaDataFresh: ref(true),
            isDenied: () => false,
        } as never)

        const columns = columnsOpenTrades.value as Array<Record<string, any>>
        const actionColumn = columns.find((column) => column.key === 'action')
        expect(
            actionColumn,
            'the open-trade columns must render an Action cell',
        ).toBeTruthy()

        const rendered = (actionColumn as { render: (row: OpenTradeRow, index: number) => unknown })
            .render(armedRow(), 0)

        // Collect every accessible name the cell exposes: aria-labels and
        // visible text of the rendered controls/status lines.
        const accessibleNames: string[] = []
        walkVNodes(rendered, (vnode) => {
            const label = vnode.props?.['aria-label']
            if (typeof label === 'string') accessibleNames.push(label)
            accessibleNames.push(collectText(vnode).join(' '))
        })
        const normalized = accessibleNames.map(normalize)

        expect(
            normalized.some(
                (name) =>
                    name.includes('sell blocked') &&
                    name.includes('cancel armed manual limit first'),
            ),
            `the armed row must carry the accessible label 'Sell blocked: cancel armed manual limit first' (exposed names: ${JSON.stringify(normalized)})`,
        ).toBe(true)
    })
})

beforeEach(() => {
    fetchJsonMock.mockReset()
    document.body.innerHTML = ''
})