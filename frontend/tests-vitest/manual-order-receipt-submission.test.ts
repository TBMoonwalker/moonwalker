// Frozen contract: t7-receipt-armed-ui — submission wiring (criteria C1 and
// C2 trigger halves: "WHEN a manual buy is submitted and fill evidence
// arrives" / "WHEN the exchange outcome is unknown").
//
// The t6 confirm dialog (frozen, manual-buy-dialog.test.ts) submits through
// POST /orders/buy/{symbol}/{ordersize} and receives the typed mutation
// result. The t3 receipt carrier puts the evidence figures on the mutation
// payload (intended_spend, filled_quantity, average_price, fee,
// exchange_order_id — omitted when there is no fill evidence). This file
// pins the mapping from that payload into the persisted receipt record:
//   - applied + receipt  -> a 'filled' receipt record carrying the five
//     evidence figures under the contract field names (never the requested
//     amount under a fill field), bound to the operation id, symbol, deal
//     and order type.
//   - indeterminate      -> an 'awaiting' receipt record bound to the
//     operation id (the awaiting card's feed for an unknown outcome).
//
// The executed cost is deliberately NOT asserted here: the t3 carrier does
// not carry it (the run's DATA GAP item); the card contract (C1) stages it
// directly and the exposure repair decides its source.
import { ref } from 'vue'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import { MOONWALKER_OPERATION_HEADER } from '../src/api/client'
import { useOpenTradeActions } from '../src/composables/useOpenTradeActions'
import type { OpenTradeRow } from '../src/helpers/openTrades'
import { manualOrderReceiptStore } from '../src/helpers/manualOrderReceipts'

const fetchJsonMock = vi.hoisted(() => vi.fn())

vi.mock('../src/api/client', () => ({
    fetchJson: fetchJsonMock,
    MOONWALKER_OPERATION_HEADER: 'X-Moonwalker-Operation-Id',
}))

vi.mock('../src/control-center/configSnapshotStore', async () => {
    const { ref: vueRef } = await import('vue')
    const snapshot = vueRef<Record<string, unknown>>({
        dry_run: true,
        sandbox: false,
        exchange: 'binance',
    })
    return {
        useSharedConfigSnapshot: () => ({
            snapshot,
            refresh: vi.fn(),
            emitLocalInvalidation: vi.fn(),
        }),
    }
})

function trade(overrides: Partial<OpenTradeRow> = {}): OpenTradeRow {
    return {
        id: 1,
        symbol: 'BTC/USDC',
        deal_id: 'deal-submit-1',
        amount: 1,
        cost: 100,
        profit: 0,
        profit_percent: 0,
        current_price: 25000,
        tp_price: 25250,
        avg_price: 25000,
        so_count: 0,
        open_date: '2026-12-16T00:00:00Z',
        baseorder: {
            id: 1,
            timestamp: '2026-12-16T00:00:00Z',
            ordersize: 100,
            amount: 1,
            symbol: 'BTC/USDC',
            price: 25000,
        },
        safetyorder: [],
        precision: 8,
        ...overrides,
    }
}

// Mirrors the t3 typed mutation payload with the receipt carrier attached.
function appliedMutationWithReceipt(operationId: string) {
    return {
        result: 'new_so',
        mutation: {
            operation_id: operationId,
            symbol: 'BTC/USDC',
            action: 'manual_buy',
            status: 'applied',
            reason_code: 'mutation_applied',
            user_message: 'The manual buy was placed and filled.',
            exchange_order_id: 'exchange-receipt-1',
            client_order_id: null,
            persisted_execution_id: null,
            receipt: {
                intended_spend: 25,
                filled_quantity: 0.002,
                average_price: 25000,
                fee: 0.0005,
                exchange_order_id: 'exchange-receipt-1',
            },
        },
    }
}

function indeterminateMutation(operationId: string) {
    return {
        result: '',
        mutation: {
            operation_id: operationId,
            symbol: 'BTC/USDC',
            action: 'manual_buy',
            status: 'indeterminate',
            reason_code: 'placement_indeterminate',
            user_message: 'The exchange outcome is not yet known.',
            exchange_order_id: null,
            client_order_id: null,
            persisted_execution_id: null,
        },
    }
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

// Walks the dialog content VNodes (t6 harness convention) so slot-rendered
// form controls are reachable.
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
                // Slots that need component context stay opaque.
            }
        } else {
            walkVNodes(value, visit, depth + 1)
        }
    }
}

const dialogs: Array<Record<string, any>> = []
const message = { error: vi.fn(), success: vi.fn() }
const dialog = {
    info: vi.fn((options: Record<string, any>) => {
        dialogs.push(options)
        return { loading: false }
    }),
    warning: vi.fn((options: Record<string, any>) => {
        dialogs.push(options)
        return { loading: false }
    }),
}

function setupActions(row: OpenTradeRow) {
    return {
        actions: useOpenTradeActions({
            availableFunds: ref(1000),
            tradableFunds: ref(400),
            dialog: dialog as never,
            message: message as never,
            isFresh: () => true,
            generation: () => 1,
            currentTrade: () => row,
        } as never),
    }
}

function latestDialog(): Record<string, any> {
    expect(
        dialogs.length,
        'the manual buy action must open exactly one dialog',
    ).toBeGreaterThan(0)
    return dialogs[dialogs.length - 1]
}

// The spend input is the dialog's number input under the frozen id from the
// t6 contract; setting it through its update handler is the dialog's own
// submission gate path.
function setSpend(value: number): void {
    const content = (latestDialog().content as () => unknown)()
    let spend: VNodeLike | undefined
    walkVNodes(content, (vnode) => {
        if (spend) return
        const type = vnode.type as { name?: string } | null | undefined
        if (type && typeof type === 'object' && type.name === 'InputNumber') {
            if (vnode.props?.id === 'manual-buy-spend') {
                spend = vnode
            }
        }
    })
    expect(
        spend,
        'the dialog must expose the spend input under the t6 contract id',
    ).toBeTruthy()
    const update = (spend as VNodeLike).props?.['onUpdate:value']
    expect(typeof update).toBe('function')
    ;(update as (value: number | null) => void)(value)
}

function receiptFor(operationId: string) {
    return manualOrderReceiptStore()
        .list()
        .find((receipt) => receipt.operationId === operationId)
}

beforeEach(() => {
    dialogs.length = 0
    fetchJsonMock.mockReset()
    message.error.mockReset()
    message.success.mockReset()
    dialog.info.mockClear()
    dialog.warning.mockClear()
})

describe('manual buy submission writes the receipt record', () => {
    it('maps the evidence receipt onto the record when the buy is submitted and fills', async () => {
        const row = trade()
        const { actions } = setupActions(row)
        // T17 contract refinement (re-review round-6 P2): the receipt binds
        // to the operation id the submission carries and the backend echoes
        // it. The fixture echoes the request header instead of hard-coding
        // an unrelated id — a FOREIGN returned id is the conflict guard's
        // rewrite to the blocking placement, which never publishes the
        // attempted order's details (pinned in manual-buy-dialog.test.ts).
        fetchJsonMock.mockImplementationOnce(
            async (_url: string, init: Record<string, any>) =>
                appliedMutationWithReceipt(
                    init.headers[MOONWALKER_OPERATION_HEADER],
                ),
        )

        actions.handleManualOrderBuy(row)
        setSpend(500)
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).not.toBe(false)

        const submitted = fetchJsonMock.mock.calls.find(
            ([, init]) => init?.method === 'POST',
        )
        const published = receiptFor(
            submitted![1].headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(
            published,
            'a submitted manual buy with fill evidence must persist a receipt',
        ).toBeTruthy()
        expect(published?.state).toBe('filled')
        expect(published?.symbol).toBe('BTC/USDC')
        expect(published?.dealId).toBe('deal-submit-1')
        expect(published?.orderType).toBe('market')
        expect(published?.quote).toBe('USDC')
        expect(published?.base).toBe('BTC')
        // The five carrier figures map under the contract field names —
        // each distinct from the request, so a swapped mapping fails.
        expect(published?.requestedSpend).toBeCloseTo(25, 10)
        expect(published?.filledQuantity).toBeCloseTo(0.002, 10)
        expect(published?.averagePrice).toBeCloseTo(25000, 10)
        expect(published?.fee).toBeCloseTo(0.0005, 10)
        expect(published?.exchangeOrderId).toBe('exchange-receipt-1')
    })

    it('persists an awaiting receipt bound to the operation id when the outcome is unknown', async () => {
        const row = trade()
        const { actions } = setupActions(row)
        // T17 contract refinement (re-review round-6 P2): echo the
        // submission's operation id, as the backend does for a non-rewritten
        // response.
        fetchJsonMock.mockImplementationOnce(
            async (_url: string, init: Record<string, any>) =>
                indeterminateMutation(
                    init.headers[MOONWALKER_OPERATION_HEADER],
                ),
        )

        actions.handleManualOrderBuy(row)
        setSpend(500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const submitted = fetchJsonMock.mock.calls.find(
            ([, init]) => init?.method === 'POST',
        )
        const submittedOperationId =
            submitted![1].headers[MOONWALKER_OPERATION_HEADER]
        const published = receiptFor(submittedOperationId)
        expect(
            published,
            'an unknown exchange outcome must persist an awaiting receipt',
        ).toBeTruthy()
        expect(published?.state).toBe('awaiting')
        expect(published?.operationId).toBe(submittedOperationId)
        expect(published?.symbol).toBe('BTC/USDC')
        expect(published?.orderType).toBe('market')
        // No evidence arrived: no fill figure may be claimed.
        expect(published?.filledQuantity ?? null).toBeNull()
        expect(published?.averagePrice ?? null).toBeNull()
    })

    it('submits through the real-order endpoint with the durable operation id', async () => {
        const row = trade()
        const { actions } = setupActions(row)
        fetchJsonMock.mockResolvedValueOnce(
            appliedMutationWithReceipt('op-submit-endpoint'),
        )

        actions.handleManualOrderBuy(row)
        setSpend(500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const posts = fetchJsonMock.mock.calls.filter(
            ([, init]) => init?.method === 'POST',
        )
        expect(posts).toHaveLength(1)
        expect(posts[0][0]).toMatch(/\/orders\/buy\/btc-usdc\//i)
        expect(
            posts[0][1].headers[MOONWALKER_OPERATION_HEADER],
            'the submission must carry the durable operation id',
        ).toBeTruthy()
    })
})

