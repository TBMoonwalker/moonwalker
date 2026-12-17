// Re-review P1: the recovery surfaces refresh in place when an unconfirmed
// manual-limit arm arrives — the backend quarantined the placement, and the
// failure notice + recovery controls must appear without a page reload.
// Single-client scope: other open dashboards pick the state up on their next
// load; cross-client push is out of scope.
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import ManualOrderNotices from '../src/components/ManualOrderNotices.vue'
import PlacementRecoveryCard from '../src/components/PlacementRecoveryCard.vue'
import { manualOrderReceiptStore } from '../src/helpers/manualOrderReceipts'
import {
    isManualOrderOperationRecovered,
    signalManualOrderNoticeRefresh,
    signalManualOrderRecoveryRefresh,
    useManualOrderRecoveryRefreshToken,
} from '../src/helpers/manualOrderRecoverySignal'

const api = vi.hoisted(() => ({
    fetchJson: vi.fn(),
}))
const recoveryApi = vi.hoisted(() => ({
    fetchPlacementRecoveryIntents: vi.fn(),
    repairPlacementIntent: vi.fn(),
    dismissPlacementIntent: vi.fn(),
    placementRecoveryError: (error: unknown) =>
        error instanceof Error ? error.message : String(error),
}))
vi.mock('../src/api/client', () => api)
vi.mock('../src/api/placementRecovery', () => recoveryApi)

describe('manual-order recovery refresh signal', () => {
    beforeEach(() => {
        // The receipt store is durable (localStorage-backed); isolate the
        // terminal-repair receipt-settlement tests from prior state.
        window.localStorage.clear()
    })
    afterEach(() => {
        vi.clearAllMocks()
    })

    it('increments the in-session token once per signal', () => {
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value
        signalManualOrderRecoveryRefresh()
        expect(token.value).toBe(before + 1)
    })

    it('reloads the manual-order notice feed on a signal', async () => {
        api.fetchJson.mockResolvedValue({ notices: [] })
        mount(ManualOrderNotices, {
            props: { symbols: ['BTC/USDC'] },
            attachTo: document.body,
        })
        await flushPromises()
        const fetchesAfterMount = api.fetchJson.mock.calls.length
        expect(
            fetchesAfterMount,
            'the feed must fetch once on mount',
        ).toBeGreaterThan(0)

        signalManualOrderRecoveryRefresh()
        await nextTick()
        await flushPromises()

        expect(
            api.fetchJson.mock.calls.length,
            'one signal must trigger exactly one feed reload',
        ).toBe(fetchesAfterMount + 1)
    })

    it('reloads the placement recovery card on a signal', async () => {
        recoveryApi.fetchPlacementRecoveryIntents.mockResolvedValue({
            intents: [],
            recovery_mode: null,
        })
        mount(PlacementRecoveryCard)
        await flushPromises()
        const fetchesAfterMount =
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length
        expect(fetchesAfterMount).toBe(1)

        signalManualOrderRecoveryRefresh()
        await nextTick()
        await flushPromises()

        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
            'one signal must trigger exactly one recovery-list reload',
        ).toBe(2)
    })

    it('queues a signal that lands while the initial fetch is in flight', async () => {
        // Re-review round-4 P1: load() returns early while a fetch is in
        // flight — a signal arriving during the initial (pre-quarantine)
        // fetch must queue a follow-up, not be swallowed.
        let resolveInitial!: (value: {
            intents: unknown[]
            recovery_mode: null
        }) => void
        recoveryApi.fetchPlacementRecoveryIntents
            .mockImplementationOnce(
                () =>
                    new Promise((resolve) => {
                        resolveInitial = resolve
                    }),
            )
            .mockResolvedValue({
                intents: [
                    {
                        operation_id: 'manual_limit_buy-quarantined-race',
                        symbol: 'BTC/USDC',
                        action: 'manual_limit_buy',
                        side: 'buy',
                        order_type: 'limit',
                        state: 'quarantined',
                        exchange_name: 'binance',
                        reason_code: 'manual_limit_arming_unconfirmed',
                        error_message: null,
                        exchange_order_id: 'exchange-race-1',
                        client_order_id: 'mw-race-identity',
                        has_lookup_identity: true,
                        limit_price: 95,
                        amount: 0.26,
                        requested_quote: 25,
                        route: 'classic_dca',
                        created_at: '2026-12-17T12:00:00Z',
                        completed_at: null,
                    },
                ],
                recovery_mode: null,
            })
        const wrapper = mount(PlacementRecoveryCard)
        await flushPromises()
        // The initial fetch is still pending (loading guard active).
        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
        ).toBe(1)

        signalManualOrderRecoveryRefresh()
        await nextTick()

        // The in-flight fetch completes with the PRE-quarantine (empty)
        // list; the queued follow-up must land the post-quarantine row.
        resolveInitial({ intents: [], recovery_mode: null })
        await flushPromises()
        await flushPromises()

        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
            'the swallowed signal must queue exactly one follow-up fetch',
        ).toBe(2)
        expect(wrapper.text()).toContain('manual_limit_arming_unconfirmed')
    })

    it('reloads the manual-order notice feed on a post-action notice signal', async () => {
        // Re-review round-5 P2: a terminal repair/dismiss retires the
        // journal-derived failure notice server-side; the feed must
        // refresh so the banner stops calling for action on a resolved
        // placement. The card's local result display stays undisturbed —
        // the notice signal is dedicated and does not reload the card.
        api.fetchJson.mockResolvedValue({ notices: [] })
        mount(ManualOrderNotices, {
            props: { symbols: ['BTC/USDC'] },
            attachTo: document.body,
        })
        await flushPromises()
        const fetchesAfterMount = api.fetchJson.mock.calls.length
        expect(
            fetchesAfterMount,
            'the feed must fetch once on mount',
        ).toBeGreaterThan(0)

        signalManualOrderNoticeRefresh()
        await nextTick()
        await flushPromises()

        expect(
            api.fetchJson.mock.calls.length,
            'one notice signal must trigger exactly one feed reload',
        ).toBe(fetchesAfterMount + 1)
    })

    it('marks the operation recovered and settles its awaiting receipt after a terminal repair', async () => {
        // Re-review round-6 P1: a terminal repair retires the operation.
        // The retained operation id must never be reused for a fresh
        // manual buy (the backend would silently dedup against the
        // recovered order and report a false placement success), and the
        // id's awaiting receipt must stop nagging for a resolved order.
        const operationId = 'manual_limit_buy-t16-terminal'
        recoveryApi.fetchPlacementRecoveryIntents.mockResolvedValue({
            intents: [t16Intent(operationId)],
            recovery_mode: 'placement',
        })
        recoveryApi.repairPlacementIntent.mockResolvedValue({
            operation_id: operationId,
            status: 'completed',
            state: 'completed',
            message: 'Resolved.',
        })
        const store = manualOrderReceiptStore()
        store.publish(t16Receipt(operationId))
        const wrapper = mount(PlacementRecoveryCard)
        await flushPromises()
        await wrapper
            .findAll('button')
            .find((button) => button.text() === 'Repair')!
            .trigger('click')
        await flushPromises()

        expect(
            isManualOrderOperationRecovered(operationId),
            'a terminal repair must mark the operation id recovered',
        ).toBe(true)
        expect(
            store.isDismissed(operationId),
            'a terminal repair must settle the operation id awaiting receipt',
        ).toBe(true)
    })

    it('marks neither the operation nor its receipt after an inconclusive repair', async () => {
        const operationId = 'manual_limit_buy-t16-inconclusive'
        recoveryApi.fetchPlacementRecoveryIntents.mockResolvedValue({
            intents: [t16Intent(operationId)],
            recovery_mode: 'placement',
        })
        recoveryApi.repairPlacementIntent.mockResolvedValue({
            operation_id: operationId,
            status: 'unchanged',
            state: 'quarantined',
            message: 'The exchange lookup is inconclusive.',
        })
        const store = manualOrderReceiptStore()
        store.publish(t16Receipt(operationId))
        const wrapper = mount(PlacementRecoveryCard)
        await flushPromises()
        await wrapper
            .findAll('button')
            .find((button) => button.text() === 'Repair')!
            .trigger('click')
        await flushPromises()

        expect(
            isManualOrderOperationRecovered(operationId),
            'an inconclusive repair leaves the placement quarantined; the id stays reusable for its retry',
        ).toBe(false)
        expect(
            store.isDismissed(operationId),
            'an inconclusive repair leaves the awaiting receipt standing',
        ).toBe(false)
    })
})

function t16Intent(operationId: string): Record<string, unknown> {
    return {
        operation_id: operationId,
        symbol: 'BTC/USDC',
        action: 'buy',
        side: 'buy',
        order_type: 'limit',
        state: 'quarantined',
        exchange_name: 'binance',
        reason_code: 'manual_limit_arming_unconfirmed',
        error_message: null,
        exchange_order_id: 'exchange-t16-1',
        client_order_id: 'mw-t16-identity',
        has_lookup_identity: true,
        limit_price: 95,
        amount: 0.26,
        requested_quote: 25,
        route: 'classic_dca',
        created_at: '2026-12-17T12:00:00Z',
        completed_at: null,
    }
}

function t16Receipt(operationId: string): Parameters<
    ReturnType<typeof manualOrderReceiptStore>['publish']
>[0] {
    return {
        operationId,
        symbol: 'BTC/USDC',
        dealId: 'deal-t16',
        orderType: 'limit',
        state: 'awaiting',
        quote: 'USDC',
        base: 'BTC',
        requestedSpend: 25,
        executedCost: null,
        filledQuantity: null,
        averagePrice: null,
        fee: null,
        exchangeOrderId: null,
        limitPrice: 95,
        filledSoFar: null,
        requestedAmount: 0.26,
        reservedQuote: null,
        updatedAt: 1_800_000_000_000,
    }
}