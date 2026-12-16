// Frozen contract: t7-receipt-armed-ui — armed manual-limit indicator
// (criteria C5 and C9-armed side).
//
// Criterion map (run brief t7-receipt-armed-ui-spec.md):
//   C5 WHEN a manual limit is armed THEN the row shows
//      'Monitoring {filled}/{requested} - Cancel remainder' with the limit
//      price and the quote-still-reserved note, derived from
//      journal/operation state on load (the test loads the surface with
//      durable armed state and asserts it renders without new submissions);
//      WHEN the operator cancels THEN cancel confirms through the mutation
//      contract
//      -> 'renders the monitoring line ... without any submission' +
//         'cancels the armed remainder through the mutation contract'
//   C9 armed side: the partial-fill line 'Filled 0.4 of 1.0 BTC' plus the
//      remaining reserved quote, updating in place as evidence arrives
//      -> 'shows the partial-fill line plus the remaining reserved quote'
//
// Frozen surface (deliberate contract choices, see FIDELITY):
//   - ManualLimitMonitor.vue renders one armed-state record (the helper
//     module's ManualLimitArmedState shape: symbol, limitPrice,
//     requestedAmount, filledAmount, armedAt, reservedQuote) and fetches
//     nothing itself — the state arrives from the durable row/journal
//     projection on load.
//   - The monitoring line renders 'Monitoring {filled}/{requested} {BASE}'
//     and the cancel control is labelled 'Cancel remainder' (emits
//     'cancel'). The limit price renders with the quote currency, and the
//     quote-still-reserved note renders ('reserved').
//   - When partial-fill evidence is carried (filledAmount > 0), the
//     indicator additionally renders 'Filled {filled} of {requested}
//     {BASE}' plus the remaining reserved quote.
//   - The operator cancel is an explicit command through the typed mutation
//     contract: useOpenTradeActions.handleCancelManualLimit(row) POSTs
//     /orders/cancel-manual-limit/{symbol-currency} with the durable
//     operation id header; an applied result confirms (success message),
//     an indeterminate/quarantined result stays visible (persistent error)
//     and the retry reuses the same operation id (the t6 dialog's
//     mutation-handling convention). No confirmation dialog interposes.
import { ref } from 'vue'

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'

import { MOONWALKER_OPERATION_HEADER } from '../src/api/client'
import ManualLimitMonitor from '../src/components/ManualLimitMonitor.vue'
import { useOpenTradeActions } from '../src/composables/useOpenTradeActions'
import type { OpenTradeRow } from '../src/helpers/openTrades'
import type { OrderMutationStatus } from '../src/helpers/orderMutations'
import type { ManualLimitArmedState } from '../src/helpers/manualOrderReceipts'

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

// Durable armed state as the open-trade row projection carries it: the
// limit armed at 98765.4321 USDC for 1 BTC, partially filled at 0.4 BTC
// with 0.6 BTC of quote capital still reserved.
const ARMED: ManualLimitArmedState = {
    symbol: 'BTC/USDC',
    limitPrice: 98765.4321,
    requestedAmount: 1,
    filledAmount: 0.4,
    armedAt: '2026-12-16T10:00:00Z',
    reservedQuote: 59259.25926,
}

function renderMonitor(armed: ManualLimitArmedState) {
    return mount(ManualLimitMonitor, {
        props: { armed },
    })
}

function trade(overrides: Partial<OpenTradeRow> = {}): OpenTradeRow {
    return {
        id: 1,
        symbol: 'BTC/USDC',
        deal_id: 'deal-armed-1',
        amount: 1,
        cost: 100,
        profit: 0,
        profit_percent: 0,
        current_price: 100,
        tp_price: 101,
        avg_price: 100,
        so_count: 0,
        open_date: '2026-12-16T00:00:00Z',
        baseorder: {
            id: 1,
            timestamp: '2026-12-16T00:00:00Z',
            ordersize: 100,
            amount: 1,
            symbol: 'BTC/USDC',
            price: 100,
        },
        safetyorder: [],
        precision: 8,
        ...overrides,
    }
}

// Mirrors the backend typed mutation shape (OrderMutationResult.to_dict).
function mutation(status: OrderMutationStatus) {
    return {
        result: status === 'applied' ? 'cancel' : '',
        mutation: {
            operation_id: 'server-operation',
            symbol: 'BTC/USDC',
            action: 'cancel_manual_limit',
            status,
            reason_code: status,
            user_message: `Cancel outcome: ${status}`,
            exchange_order_id: 'exchange-armed-1',
            client_order_id: null,
            persisted_execution_id: null,
        },
    }
}

const dialogs: Array<Record<string, unknown>> = []
const message = { error: vi.fn(), success: vi.fn() }
const dialog = {
    info: vi.fn((options: Record<string, unknown>) => {
        dialogs.push(options)
        return { loading: false }
    }),
    warning: vi.fn((options: Record<string, unknown>) => {
        dialogs.push(options)
        return { loading: false }
    }),
}

function setupActions() {
    const actions = useOpenTradeActions({
        availableFunds: ref(1000),
        tradableFunds: ref(400),
        dialog: dialog as never,
        message: message as never,
        isFresh: () => true,
        generation: () => 1,
    } as never)
    return actions
}

function posts(): Array<[string, Record<string, any>]> {
    return fetchJsonMock.mock.calls.filter(
        ([, init]) => init?.method === 'POST',
    ) as Array<[string, Record<string, any>]>
}

beforeEach(() => {
    dialogs.length = 0
    fetchJsonMock.mockReset()
    message.error.mockReset()
    message.success.mockReset()
    dialog.info.mockClear()
    dialog.warning.mockClear()
})

describe('armed manual-limit indicator (C5)', () => {
    it('renders the monitoring line, limit price and reserved note from durable armed state without any submission', () => {
        // The surface loads with durable armed state (the row/journal
        // projection) and renders — no submission fires from the component.
        const wrapper = renderMonitor(ARMED)

        expect(wrapper.text()).toMatch(/Monitoring\s+0\.40?\/1(\.0+)?\s*BTC/)
        expect(wrapper.text()).toMatch(/Cancel remainder/i)
        // The limit price with its quote currency.
        expect(wrapper.text()).toMatch(/limit/i)
        expect(wrapper.text()).toContain('98765')
        expect(wrapper.text()).toContain('USDC')
        // The quote-still-reserved note.
        expect(wrapper.text()).toMatch(/reserved/i)
    })

    it('renders the fully resting limit as Monitoring 0 of the requested amount', () => {
        const wrapper = renderMonitor({
            ...ARMED,
            filledAmount: 0,
            reservedQuote: 98765.4321,
        })
        expect(wrapper.text()).toMatch(/Monitoring\s+0(\.0+)?\/1(\.0+)?\s*BTC/)
        expect(wrapper.text()).toMatch(/Cancel remainder/i)
    })

    it('shows the partial-fill line plus the remaining reserved quote, updating in place as evidence arrives', async () => {
        const wrapper = renderMonitor(ARMED)
        // C9: the armed indicator carries the partial-fill line and the
        // remaining reserved quote.
        expect(wrapper.text()).toMatch(
            /Filled\s+0\.40?\s+of\s+1(\.0+)?\s*BTC/,
        )
        expect(wrapper.text()).toMatch(/59259(\.25926)?\s*USDC/)

        // Successive evidence states re-render in place (no remount).
        await wrapper.setProps({
            armed: { ...ARMED, filledAmount: 0.6, reservedQuote: 39506.17296 },
        })
        expect(wrapper.text()).toMatch(
            /Filled\s+0\.6\s+of\s+1(\.0+)?\s*BTC/,
        )
        expect(wrapper.text()).toMatch(/39506(\.17296)?\s*USDC/)
        expect(wrapper.text()).not.toMatch(/Filled\s+0\.4/)
    })

    it('emits the cancel command from the Cancel remainder control', async () => {
        const wrapper = renderMonitor(ARMED)
        const cancel = wrapper
            .findAll('button')
            .find((button) => /Cancel remainder/i.test(button.text()))
        expect(
            cancel,
            'the armed indicator must expose the Cancel remainder control',
        ).toBeTruthy()
        await cancel?.trigger('click')
        expect(wrapper.emitted('cancel')).toBeTruthy()
        // The component itself fires no request: the command travels
        // through the mutation contract on the actions surface.
        expect(fetchJsonMock).not.toHaveBeenCalled()
    })
})

describe('armed manual-limit cancel — mutation contract (C5)', () => {
    it('cancels through POST /orders/cancel-manual-limit/ with the durable operation id and confirms on applied', async () => {
        const row = trade()
        const actions = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation('applied') as never,
        )

        await actions.handleCancelManualLimit(row)

        const sent = posts()
        expect(sent).toHaveLength(1)
        expect(sent[0][0]).toBe('/orders/cancel-manual-limit/btc-usdc')
        expect(
            sent[0][1].headers[MOONWALKER_OPERATION_HEADER],
            'the cancel must carry the durable operation id',
        ).toBeTruthy()
        expect(
            message.success,
            'a confirmed cancel reports success',
        ).toHaveBeenCalled()
        // The cancel is an explicit command: no confirmation dialog
        // interposes between the operator and the mutation contract.
        expect(dialog.info).not.toHaveBeenCalled()
        expect(dialog.warning).not.toHaveBeenCalled()
    })

    it('keeps an unresolved cancel visible and reuses the operation id on retry', async () => {
        const row = trade()
        const actions = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation('indeterminate') as never,
        )

        await actions.handleCancelManualLimit(row)

        // The unresolved outcome stays visible (the t6 persistent-error
        // convention for reconciliation-required results).
        expect(message.error).toHaveBeenCalled()
        const errorCall = message.error.mock.calls.at(-1)
        expect(errorCall?.[1]).toMatchObject({ duration: 0 })

        // The retry reuses the same operation id: no parallel cancel order.
        fetchJsonMock.mockResolvedValueOnce(mutation('applied') as never)
        await actions.handleCancelManualLimit(row)

        const operationIds = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(operationIds).toHaveLength(2)
        expect(
            operationIds[1],
            'an unresolved cancel must retry under the same operation id',
        ).toBe(operationIds[0])
    })
})
