// Frozen contract: t7-receipt-armed-ui — history rendering + expanded-row
// integration (criteria C6, C5-derived-on-load, C3-history-rerender).
//
// Criterion map (run brief t7-receipt-armed-ui-spec.md):
//   C6 real manual orders render 'Manual buy (market/limit)' from the
//      manual_order role and order type, distinguishable from 'Recorded
//      buy' (ledger rows) and from strategy safety orders — in BOTH
//      expanded-row components
//      -> 'renders real manual orders as Manual buy (market/limit) ...'
//   C5 derived on load: the armed indicator renders from durable row state
//      (the open-trade row's manual_limit_* projection) without new
//      submissions — survives reload/restart
//      -> 'renders the armed indicator from durable row state ...'
//   C3 history re-render: the persisted receipt re-renders inside the
//      expanded history row so it is always re-readable
//      -> 're-renders the persisted receipt ...' (open + closed rows)
//
// Frozen surface (deliberate contract choices, see FIDELITY):
//   - The executions feed (GET /trades/executions/{deal_id}) carries role
//     and order_type (t2 ledger marking): role 'manual_order' with
//     order_type 'market'|'limit' renders 'Manual buy (market)' /
//     'Manual buy (limit)'; role 'manual_buy' keeps 'Recorded buy';
//     safety rows keep the safety-order titles.
//   - The open-trade row's manual_limit_* fields (manual_limit_order_id,
//     manual_limit_order_price, manual_limit_order_amount,
//     manual_limit_order_armed_at, manual_limit_order_filled) are the
//     durable armed-state projection the expanded row renders from on
//     load; rendering fires no submission (no POST).
//   - The receipt store singleton feeds the expanded rows: a receipt bound
//     to the row's deal re-renders inside the row (open and closed); a
//     receipt for another deal never renders.
import { flushPromises, mount } from '@vue/test-utils'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import { manualOrderReceiptStore } from '../src/helpers/manualOrderReceipts'
import type { ManualOrderReceipt } from '../src/helpers/manualOrderReceipts'

import ClosedTradeExpandedRow from '../src/components/ClosedTradeExpandedRow.vue'
import OpenTradeExpandedRow from '../src/components/OpenTradeExpandedRow.vue'
import type { ClosedTradeRow } from '../src/stores/trades'

const fetchJsonMock = vi.hoisted(() => vi.fn())

vi.mock('../src/api/client', () => ({
    fetchJson: fetchJsonMock,
    MOONWALKER_OPERATION_HEADER: 'X-Moonwalker-Operation-Id',
}))

const MIN_TIMEFRAME = { timerange: '4h', seconds: 14_400 }

function execution(overrides: Record<string, unknown> = {}) {
    return {
        id: 1,
        deal_id: 'deal-roles',
        symbol: 'BTC/USDC',
        side: 'buy',
        role: 'manual_order',
        timestamp: '2000',
        price: 25000,
        amount: 0.002,
        ordersize: 50,
        fee: 0,
        order_type: 'market',
        ...overrides,
    }
}

function openRow(dealId: string, extra: Record<string, unknown> = {}) {
    // Built as a variable: the manual_limit_* projection rides the row
    // payload ahead of (and independently of) the expanded row's typing.
    return {
        symbol: 'BTC/USDC',
        deal_id: dealId,
        tp_price: 0,
        precision: 2,
        ...extra,
    }
}

function closedRow(dealId: string): ClosedTradeRow {
    return {
        id: 7,
        symbol: 'BTC/USDC',
        deal_id: dealId,
        execution_history_complete: true,
        amount: '0.002',
        cost: '50',
        tp_price: '25250',
        avg_price: '25000',
        profit: '0',
        profit_percent: '0',
        so_count: 0,
        open_date: '2026-12-15T00:00:00Z',
        duration: '1 days',
        close_date: '2026-12-16T00:00:00Z',
        close_reason: null,
        precision: 2,
        key: 7,
    }
}

function receiptRecord(
    operationId: string,
    dealId: string,
    overrides: Partial<ManualOrderReceipt> = {},
): ManualOrderReceipt {
    return {
        operationId,
        symbol: 'BTC/USDC',
        dealId,
        orderType: 'market',
        state: 'filled',
        quote: 'USDC',
        base: 'BTC',
        requestedSpend: 25,
        executedCost: 50,
        filledQuantity: 0.002,
        averagePrice: 25000,
        fee: 0.0005,
        exchangeOrderId: `exchange-order-${operationId}`,
        limitPrice: null,
        filledSoFar: null,
        requestedAmount: null,
        reservedQuote: null,
        updatedAt: 1_800_000_000_000,
        ...overrides,
    }
}

function mountOpenRow(row: ReturnType<typeof openRow>) {
    return mount(OpenTradeExpandedRow, {
        props: { rowData: row, minTimeframe: MIN_TIMEFRAME },
        global: {
            stubs: { TradeReplayChart: true, RecoveryDcaStatus: true },
        },
    })
}

function mountClosedRow(row: ClosedTradeRow) {
    return mount(ClosedTradeExpandedRow, {
        props: { rowData: row, minTimeframe: MIN_TIMEFRAME },
        global: { stubs: { TradeReplayChart: true } },
    })
}

function executionsFor(rows: Array<Record<string, unknown>>) {
    return {
        result: rows.map((row, index) => ({
            ...execution(),
            id: index + 1,
            timestamp: String(2000 + index),
            ...row,
        })),
        declared_purchases: [],
        declaration_status: 'available',
    }
}

beforeEach(() => {
    fetchJsonMock.mockReset()
    fetchJsonMock.mockResolvedValue(executionsFor([]))
})

describe('expanded history rows render the manual_order role (C6)', () => {
    it('renders real manual orders as Manual buy (market/limit), distinguishable from Recorded buy and safety orders (open row)', async () => {
        fetchJsonMock.mockResolvedValue(
            executionsFor([
                { role: 'manual_order', order_type: 'market' },
                { role: 'manual_order', order_type: 'limit' },
                { role: 'manual_buy', order_type: null },
                { role: 'safety_order', order_type: 'market', order_count: 1 },
            ]),
        )
        const wrapper = mountOpenRow(openRow('deal-roles'))
        await flushPromises()

        const text = wrapper.text()
        expect(text).toContain('Manual buy (market)')
        expect(text).toContain('Manual buy (limit)')
        // Distinguishable from the ledger record (Record buy) rows ...
        expect(text).toContain('Recorded buy')
        // ... and from strategy safety orders.
        expect(text).toMatch(/Safety order/)
    })

    it('renders real manual orders as Manual buy (market/limit), distinguishable from Recorded buy and safety orders (closed row)', async () => {
        fetchJsonMock.mockResolvedValue(
            executionsFor([
                { role: 'manual_order', order_type: 'market' },
                { role: 'manual_order', order_type: 'limit' },
                { role: 'manual_buy', order_type: null },
                { role: 'safety_order', order_type: 'market', order_count: 1 },
            ]),
        )
        const wrapper = mountClosedRow(closedRow('deal-roles'))
        await flushPromises()

        const text = wrapper.text()
        expect(text).toContain('Manual buy (market)')
        expect(text).toContain('Manual buy (limit)')
        expect(text).toContain('Recorded buy')
        expect(text).toMatch(/Safety order/)
    })
})

describe('armed indicator derived from durable row state on load (C5)', () => {
    it('renders the armed indicator from the row manual_limit_* projection without firing any submission', async () => {
        fetchJsonMock.mockResolvedValue(executionsFor([]))
        const armedRow = openRow('deal-armed-row', {
            manual_limit_order_id: 'ex-armed-row',
            manual_limit_order_price: 98765.4321,
            manual_limit_order_amount: 1,
            manual_limit_order_armed_at: '2026-12-16T10:00:00Z',
            manual_limit_order_filled: 0.4,
        })
        const wrapper = mountOpenRow(armedRow)
        await flushPromises()

        // The armed state renders from the durable projection alone: the
        // surface loads (as after a reload/restart) and shows the
        // monitoring state with no new submission.
        expect(wrapper.text()).toMatch(
            /Monitoring\s+0\.40?\/1(\.0+)?\s*BTC/,
        )
        expect(wrapper.text()).toMatch(/Cancel remainder/i)
        expect(wrapper.text()).toContain('98765')
        expect(wrapper.text()).toMatch(/reserved/i)

        // Nothing was submitted: the only request is the execution-history
        // read; the armed surface fires no POST.
        expect(
            fetchJsonMock.mock.calls.every(
                ([, init]) => !init || init.method !== 'POST',
            ),
            'the armed indicator must derive on load without submissions',
        ).toBe(true)
    })
})

describe('persisted receipt re-renders inside the expanded history row (C3)', () => {
    it('re-renders the receipt for its own deal in the open row and never for another deal', async () => {
        manualOrderReceiptStore().publish(
            receiptRecord('op-history-open', 'deal-receipt-open'),
        )
        fetchJsonMock.mockResolvedValue(executionsFor([]))

        const matching = mountOpenRow(openRow('deal-receipt-open'))
        await flushPromises()
        expect(matching.text()).toContain('Manual buy filled')
        expect(matching.text()).toContain('exchange-order-op-history-open')

        const other = mountOpenRow(openRow('deal-receipt-other'))
        await flushPromises()
        expect(
            other.text(),
            'a receipt bound to another deal must not render',
        ).not.toContain('exchange-order-op-history-open')
    })

    it('re-renders the receipt inside the closed row so it is always re-readable', async () => {
        manualOrderReceiptStore().publish(
            receiptRecord('op-history-closed', 'deal-receipt-closed'),
        )
        fetchJsonMock.mockResolvedValue(executionsFor([]))

        const wrapper = mountClosedRow(closedRow('deal-receipt-closed'))
        await flushPromises()
        expect(wrapper.text()).toContain('Manual buy filled')
        expect(wrapper.text()).toContain('exchange-order-op-history-closed')
    })
})
