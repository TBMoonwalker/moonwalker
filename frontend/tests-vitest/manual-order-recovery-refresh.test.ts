// Re-review P1: the recovery surfaces refresh in place when an unconfirmed
// manual-limit arm arrives — the backend quarantined the placement, and the
// failure notice + recovery controls must appear without a page reload.
// Single-client scope: other open dashboards pick the state up on their next
// load; cross-client push is out of scope.
import { readFileSync, readdirSync } from 'node:fs'
import { relative, resolve } from 'node:path'

import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import ManualOrderNotices from '../src/components/ManualOrderNotices.vue'
import PlacementRecoveryCard from '../src/components/PlacementRecoveryCard.vue'
import { manualOrderReceiptStore } from '../src/helpers/manualOrderReceipts'
import {
    createArmedSlotObserver,
    isManualOrderOperationRecovered,
    manualOrderRecoveryPositionChanged,
    signalManualOrderNoticeRefresh,
    signalManualOrderRecoveryRefresh,
    useManualOrderNoticeRefreshToken,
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
            manualOrderRecoveryPositionChanged(operationId),
            "a 'completed' repair records the position-changing flag (the confirmed exchange effect may have moved the deal)",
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
// Re-review round-9 P1 closure suite (P-SYNC): the watcher's
// quarantine/retire/booking clears the armed slot engine-side, but the
// recovery surfaces fetch on mount / refresh signal only — an open
// dashboard kept an empty recovery list while the engine was blocked.
// The dashboard's row feed observes the slot: when a previously armed
// slot clears, the recovery surfaces refresh in place.
describe('recovery-surface sync closure', () => {
    function armedRow(dealId: string, overrides: Record<string, unknown> = {}) {
        return {
            id: dealId,
            deal_id: dealId,
            symbol: 'BTC/USDC',
            manual_limit_order_id: `order-${dealId}`,
            manual_limit_order_price: 95,
            manual_limit_order_amount: 0.26,
            ...overrides,
        }
    }

    function unarmedRow(dealId: string) {
        return { id: dealId, deal_id: dealId, symbol: 'BTC/USDC' }
    }

    it('signals the recovery surfaces when an observed armed slot clears', () => {
        const token = useManualOrderRecoveryRefreshToken()
        const observe = createArmedSlotObserver()
        // The first observation establishes the baseline (the mount is
        // quiet); the watcher then quarantines the order and clears the
        // slot — the next row projection shows the deal unarmed.
        observe([armedRow('deal-1')])
        const before = token.value
        observe([unarmedRow('deal-1')])
        expect(
            token.value,
            'the observed slot clear must refresh the recovery surfaces',
        ).toBe(before + 1)
    })

    it('stays quiet while no slot clears', () => {
        const token = useManualOrderRecoveryRefreshToken()
        const observe = createArmedSlotObserver()
        observe([unarmedRow('deal-1')])
        const before = token.value
        // Unrelated refreshes without an armed slot stay quiet...
        observe([unarmedRow('deal-1'), unarmedRow('deal-2')])
        expect(token.value).toBe(before)
        // ...and a slot that stays armed (partial fill included) stays
        // quiet too.
        observe([armedRow('deal-3')])
        observe([armedRow('deal-3', { manual_limit_order_filled: 0.1 })])
        expect(token.value).toBe(before)
    })

    it('wires the armed-slot observer into the open-trades feed', () => {
        // The observer only surfaces what the dashboard actually
        // observes: the row feed's normalizeRows must hand the fresh
        // rows to it (the single landing point of the row projection).
        const source = readFileSync(
            resolve(
                import.meta.dirname,
                '../src/components/OpenTrades.vue',
            ),
            'utf8',
        )
        expect(source).toContain('createArmedSlotObserver')
        expect(
            source,
            'the open-trades feed must observe the armed slot on every row refresh',
        ).toMatch(/observeArmedSlots\(\s*trades_store\.openTrades/)
    })
})

// Re-review round-9 P2 (P-SYNC closure): the enumerated-consumer proof
// over the cumulative tree — every recovery-refresh call site in the
// source tree is enumerated here, so a new engine-state surface without
// a signal (or a removed one) fails the suite until the enumeration is
// consciously updated. The dialog-result surfaces (unconfirmed arm,
// conflict rewrite, dedup replay, durable terminal rejection) are
// frozen in manual-buy-dialog.test.ts; the armed-slot observer is
// frozen above and wired into the open-trades feed.
describe('recovery-refresh call-site enumeration', () => {
    function scanCallSites(): Record<string, number> {
        const root = resolve(import.meta.dirname, '../src')
        const found: Record<string, number> = {}
        const walk = (dir: string) => {
            for (const entry of readdirSync(dir, { withFileTypes: true })) {
                const full = resolve(dir, entry.name)
                if (entry.isDirectory()) {
                    walk(full)
                    continue
                }
                if (!/\.(ts|vue)$/.test(entry.name)) continue
                const source = readFileSync(full, 'utf8')
                let count = 0
                for (const line of source.split('\n')) {
                    if (
                        line.includes('signalManualOrderRecoveryRefresh()') &&
                        !line.includes('export function')
                    ) {
                        count += 1
                    }
                }
                if (count > 0) {
                    found[relative(root, full)] = count
                }
            }
        }
        walk(root)
        return found
    }

    it('enumerates every recovery-refresh call site in the source tree', () => {
        expect(scanCallSites()).toEqual({
            // dedup replay (round-7/8), conflict rewrite (round-6 P2),
            // unconfirmed arm (round-3 P1), durable terminal rejection
            // (round-9 P2).
            'composables/useOpenTradeActions.ts': 4,
            // the armed-slot clear observer (round-9 P1).
            'helpers/manualOrderRecoverySignal.ts': 1,
        })
    })

    it('enumerates the durable recovery-state consumer', () => {
        // Scoped-verification P1-B (P-SYNC consolidation): the durable-
        // state consumer is the surfacing consumer that covers the
        // unmounted-observer (tab switch) and between-frames cases —
        // every engine-side change flows through the durable recovery
        // list, so the consumer that re-reads that list joins the
        // enumerated set. A file qualifies when it reads the durable
        // recovery list AND wires a repeating reload.
        const root = resolve(import.meta.dirname, '../src')
        const consumers: string[] = []
        const walk = (dir: string) => {
            for (const entry of readdirSync(dir, { withFileTypes: true })) {
                const full = resolve(dir, entry.name)
                if (entry.isDirectory()) {
                    walk(full)
                    continue
                }
                if (!/\.(ts|vue)$/.test(entry.name)) continue
                const source = readFileSync(full, 'utf8')
                if (
                    source.includes('fetchPlacementRecoveryIntents') &&
                    source.includes('setInterval')
                ) {
                    consumers.push(relative(root, full))
                }
            }
        }
        walk(root)
        expect(consumers).toEqual(['composables/usePlacementRecovery.ts'])
    })
})

// Scoped-verification P1-B (P-SYNC consolidation): the recovery card is
// mounted at the dashboard level while the armed-slot observer lives inside
// the Open-trades tab. Engine-side state changes must surface regardless of
// client-side observation: the card's composable re-fetches the durable
// recovery list on a fixed interval (the codebase's established dashboard
// refresh convention). The card-only mount IS the unmounted-table case —
// no observer exists — and no signal or feed frame is involved.
describe('durable recovery-state refresh (scoped-verification P1-B)', () => {
    beforeEach(() => {
        vi.useFakeTimers()
    })
    afterEach(() => {
        vi.useRealTimers()
        vi.restoreAllMocks()
    })

    it('surfaces an engine quarantine within the interval with the open-trades table unmounted', async () => {
        const operationId = 'manual_limit_buy-t35-poll'
        recoveryApi.fetchPlacementRecoveryIntents
            .mockResolvedValueOnce({ intents: [], recovery_mode: null })
            .mockResolvedValue({
                intents: [t16Intent(operationId)],
                recovery_mode: null,
            })
        // Mounting the card alone is the unmounted-table case: the
        // observer never existed, so the card's own polling is the only
        // surfacing path.
        const wrapper = mount(PlacementRecoveryCard)
        await flushPromises()
        expect(wrapper.text()).not.toContain('manual_limit_arming_unconfirmed')

        await vi.advanceTimersByTimeAsync(15_000)
        await flushPromises()

        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
            'the card polls the durable recovery list on its own interval',
        ).toBe(2)
        expect(wrapper.text()).toContain('manual_limit_arming_unconfirmed')
    })

    it('surfaces a quarantine that landed between feed frames without any signal', async () => {
        // The observer cannot see an arm and its engine-side disposition
        // that happen between two feed frames; the durable-state consumer
        // covers exactly that gap. No signal is fired and no frame
        // arrives — only the interval.
        const operationId = 'manual_limit_buy-t35-between-frames'
        recoveryApi.fetchPlacementRecoveryIntents
            .mockResolvedValueOnce({ intents: [], recovery_mode: null })
            .mockResolvedValue({
                intents: [t16Intent(operationId)],
                recovery_mode: null,
            })
        const wrapper = mount(PlacementRecoveryCard)
        await flushPromises()

        await vi.advanceTimersByTimeAsync(15_000)
        await flushPromises()

        expect(wrapper.text()).toContain('manual_limit_arming_unconfirmed')
    })

    it('queues exactly one follow-up fetch when the interval lands during an in-flight load', async () => {
        // Round-5 P1 contract, extended to the poller: ticks during an
        // in-flight load must not stack requests.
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
            .mockResolvedValue({ intents: [], recovery_mode: null })
        mount(PlacementRecoveryCard)
        await flushPromises()
        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
        ).toBe(1)

        // Two interval ticks while the initial load is still in flight.
        await vi.advanceTimersByTimeAsync(15_000)
        await vi.advanceTimersByTimeAsync(15_000)
        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
            'ticks during an in-flight load must not stack requests',
        ).toBe(1)

        resolveInitial({ intents: [], recovery_mode: null })
        await flushPromises()
        await flushPromises()
        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
            'the queued follow-up lands exactly once',
        ).toBe(2)

        await vi.advanceTimersByTimeAsync(15_000)
        await flushPromises()
        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
        ).toBe(3)
    })

    it('skips the poll while the tab is hidden and resumes when it is visible again', async () => {
        const hidden = vi
            .spyOn(document, 'hidden', 'get')
            .mockReturnValue(true)
        recoveryApi.fetchPlacementRecoveryIntents.mockResolvedValue({
            intents: [],
            recovery_mode: null,
        })
        mount(PlacementRecoveryCard)
        await flushPromises()
        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
        ).toBe(1)

        await vi.advanceTimersByTimeAsync(15_000)
        await flushPromises()
        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
            'a hidden tab must not poll',
        ).toBe(1)

        hidden.mockReturnValue(false)
        await vi.advanceTimersByTimeAsync(15_000)
        await flushPromises()
        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
            'a visible tab resumes polling',
        ).toBe(2)
    })
})

// Scoped re-verification P2 (T39): the durable poll that keeps the card
// current must not leave the journal-derived failure banner stale — when
// the poll observes the recovery-list change (an intent resolved
// server-side, e.g. by another dashboard's repair), the notice feed must
// refresh so the banner retires with the card. An unchanged list across
// a poll signals nothing.
describe('durable poll syncs the notice feed on observed change', () => {
    beforeEach(() => {
        vi.useFakeTimers()
    })
    afterEach(() => {
        vi.useRealTimers()
        vi.restoreAllMocks()
    })

    function t39Notice(): Record<string, unknown> {
        return {
            id: 't39-quarantine-notice',
            symbol: 'BTC/USDC',
            kind: 'engine_cancel',
            engine_sell_context: 'SL',
            condition: null,
            unblock_label: null,
            exchange_order_id: null,
            created_at: '2026-12-18T12:00:00Z',
        }
    }

    it('signals the notice feed when the poll observes the intent resolved, with both surfaces mounted', async () => {
        const operationId = 'manual_limit_buy-t39-release'
        // The notice feed shows the journal-derived failure notice on its
        // mount fetch; the first-load convergence signal (T42) and the
        // change signal both refresh it — only the LAST read (after the
        // resolution) comes back empty.
        api.fetchJson
            .mockResolvedValueOnce({ notices: [t39Notice()] })
            .mockResolvedValueOnce({ notices: [t39Notice()] })
            .mockResolvedValue({ notices: [] })
        // The card's first load observes the quarantined intent; the
        // poll's second fetch observes its resolution — the engine pushed
        // nothing to this client.
        recoveryApi.fetchPlacementRecoveryIntents
            .mockResolvedValueOnce({
                intents: [t16Intent(operationId)],
                recovery_mode: null,
            })
            .mockResolvedValue({ intents: [], recovery_mode: null })

        const notices = mount(ManualOrderNotices, {
            props: { symbols: ['BTC/USDC'] },
        })
        mount(PlacementRecoveryCard)
        await flushPromises()
        expect(
            notices.find('.manual-order-notices').exists(),
            'the failure banner must be active while the notice stands',
        ).toBe(true)

        const token = useManualOrderNoticeRefreshToken()
        const tokenBefore = token.value

        await vi.advanceTimersByTimeAsync(15_000)
        await flushPromises()

        expect(
            token.value,
            'the observed list change must signal the notice feed',
        ).toBe(tokenBefore + 1)
        expect(
            api.fetchJson.mock.calls.length,
            'the notice feed refreshed on mount, on the first-load convergence, and on the change signal',
        ).toBe(3)
        expect(
            notices.find('.manual-order-notices').exists(),
            'the banner must retire with the card',
        ).toBe(false)
    })

    it('signals nothing when the poll observes an unchanged intent list', async () => {
        const operationId = 'manual_limit_buy-t39-quiet'
        recoveryApi.fetchPlacementRecoveryIntents.mockResolvedValue({
            intents: [t16Intent(operationId)],
            recovery_mode: null,
        })
        mount(PlacementRecoveryCard)
        await flushPromises()
        const token = useManualOrderNoticeRefreshToken()
        const tokenBefore = token.value

        await vi.advanceTimersByTimeAsync(15_000)
        await flushPromises()

        expect(
            recoveryApi.fetchPlacementRecoveryIntents.mock.calls.length,
            'the poll re-fetched the durable list',
        ).toBe(2)
        expect(
            token.value,
            'an unchanged list must not consume the signal budget',
        ).toBe(tokenBefore)
    })

    // Scoped re-verification #2 P2 (T42): the crossed reads — the notice
    // feed reads the quarantine failure notice, and another dashboard
    // resolves the placement BEFORE the card's first successful read.
    // The card baselines the empty list; without a first-load signal the
    // banner would keep asking for a repair of an already-resolved order
    // (later polls see the same empty list). The first successful load
    // converges the two surfaces; the feed's requestSequence guard
    // discards the stale crossed read.
    it('converges the crossed reads on the first successful card load', async () => {
        recoveryApi.fetchPlacementRecoveryIntents.mockResolvedValue({
            intents: [],
            recovery_mode: null,
        })
        // The notice feed's mount read caught the quarantine failure
        // notice (kind 'failure' — the repair-calling banner); the
        // post-convergence re-read comes back empty (resolved elsewhere).
        api.fetchJson
            .mockResolvedValueOnce({
                notices: [
                    {
                        id: 't42-quarantine-failure',
                        symbol: 'BTC/USDC',
                        kind: 'failure',
                        engine_sell_context: null,
                        condition: 'manual_limit_arming_unconfirmed',
                        unblock_label: null,
                        exchange_order_id: null,
                        created_at: '2026-12-18T12:00:00Z',
                    },
                ],
            })
            .mockResolvedValue({ notices: [] })

        const notices = mount(ManualOrderNotices, {
            props: { symbols: ['BTC/USDC'] },
        })
        mount(PlacementRecoveryCard)
        await flushPromises()

        const token = useManualOrderNoticeRefreshToken()
        expect(
            token.value,
            'the first successful card load must signal the notice feed (crossed-read convergence)',
        ).toBeGreaterThan(0)
        expect(
            api.fetchJson.mock.calls.length,
            'the notice feed re-read exactly once on the convergence signal',
        ).toBe(2)
        expect(
            notices.find('.manual-order-notices').exists(),
            'the crossed-read banner must clear on the first load',
        ).toBe(false)

        // The converged state is the baseline: the next poll observes no
        // change and signals nothing.
        const tokenBefore = token.value
        await vi.advanceTimersByTimeAsync(15_000)
        await flushPromises()
        expect(token.value).toBe(tokenBefore)
        expect(api.fetchJson.mock.calls.length).toBe(2)
    })

    // Scoped re-verification #4 P2 (T45): the notice feed's reload skips
    // failed pages, so a failed convergence refresh blanks the symbol's
    // banner — and with the card's baseline converged, later polls never
    // signal again: an active quarantine can be hidden indefinitely. The
    // feed retains the last successful per-symbol result on a failed
    // refresh (a trading-safety surface fails conservative); the next
    // signal retries and converges.
    it('keeps the last successful banner when the convergence refresh fails', async () => {
        recoveryApi.fetchPlacementRecoveryIntents.mockResolvedValue({
            intents: [],
            recovery_mode: null,
        })
        // The mount read shows the quarantine failure notice; the
        // convergence refresh (the card's first-load signal) FAILS.
        api.fetchJson
            .mockResolvedValueOnce({
                notices: [
                    {
                        id: 't45-quarantine-failure',
                        symbol: 'BTC/USDC',
                        kind: 'failure',
                        engine_sell_context: null,
                        condition: 'manual_limit_arming_unconfirmed',
                        unblock_label: null,
                        exchange_order_id: null,
                        created_at: '2026-12-19T12:00:00Z',
                    },
                ],
            })
            .mockRejectedValueOnce(new Error('notices unavailable'))
            .mockResolvedValue({ notices: [] })

        const notices = mount(ManualOrderNotices, {
            props: { symbols: ['BTC/USDC'] },
        })
        mount(PlacementRecoveryCard)
        await flushPromises()

        expect(
            notices.find('.manual-order-notices').exists(),
            'a failed refresh must retain the last successful banner (the quarantine stays visible)',
        ).toBe(true)

        // The next signal retries and converges to the server state.
        signalManualOrderNoticeRefresh()
        await flushPromises()
        expect(
            notices.find('.manual-order-notices').exists(),
            'the retry converges to the server state (the resolved notice clears)',
        ).toBe(false)
    })
})

// Scoped re-verification #5 P2 (T48): a failed notice read must not wait
// for the next signal to be retried — with the card's converged signature
// (T42), an observed resolution followed by a failed refresh would
// persist the desync indefinitely. The feed retries failed reads on a
// bounded delayed schedule, independent of card-list changes.
describe('the notice feed retries failed reads on its own schedule', () => {
    beforeEach(() => {
        vi.useFakeTimers()
    })
    afterEach(() => {
        vi.useRealTimers()
        vi.restoreAllMocks()
    })

    function t48Notice(): Record<string, unknown> {
        return {
            id: 't48-quarantine-failure',
            symbol: 'BTC/USDC',
            kind: 'failure',
            engine_sell_context: null,
            condition: 'manual_limit_arming_unconfirmed',
            unblock_label: null,
            exchange_order_id: null,
            created_at: '2026-12-19T12:00:00Z',
        }
    }

    it('converges a failed read on its own retry schedule (no manual signal)', async () => {
        recoveryApi.fetchPlacementRecoveryIntents.mockResolvedValue({
            intents: [],
            recovery_mode: null,
        })
        // The mount read shows the failure notice; the card's first-load
        // convergence refresh FAILS (the banner is retained, T45); the
        // feed's OWN retry then succeeds (the resolution landed).
        api.fetchJson
            .mockResolvedValueOnce({ notices: [t48Notice()] })
            .mockRejectedValueOnce(new Error('notices unavailable'))
            .mockResolvedValue({ notices: [] })
        const notices = mount(ManualOrderNotices, {
            props: { symbols: ['BTC/USDC'] },
        })
        mount(PlacementRecoveryCard)
        await flushPromises()
        expect(
            notices.find('.manual-order-notices').exists(),
            'the failed refresh retains the banner (T45)',
        ).toBe(true)

        // No manual signal: the feed's own retry schedule converges.
        await vi.advanceTimersByTimeAsync(5_000)
        await flushPromises()
        expect(
            notices.find('.manual-order-notices').exists(),
            'the independent retry converges the banner to the server state',
        ).toBe(false)
    })

    it('bounds the retry chain while reads keep failing', async () => {
        api.fetchJson.mockRejectedValue(new Error('notices unavailable'))
        mount(ManualOrderNotices, { props: { symbols: ['BTC/USDC'] } })
        await flushPromises()
        expect(api.fetchJson.mock.calls.length).toBe(1)

        for (let attempt = 0; attempt < 4; attempt += 1) {
            await vi.advanceTimersByTimeAsync(5_000)
            await flushPromises()
        }
        expect(
            api.fetchJson.mock.calls.length,
            'the retry chain is bounded (mount read + 3 retries, then it stops)',
        ).toBe(4)
    })

    it('clears the pending retry on unmount', async () => {
        api.fetchJson.mockRejectedValue(new Error('notices unavailable'))
        const wrapper = mount(ManualOrderNotices, {
            props: { symbols: ['BTC/USDC'] },
        })
        await flushPromises()
        wrapper.unmount()
        await vi.advanceTimersByTimeAsync(5_000)
        await flushPromises()
        expect(
            api.fetchJson.mock.calls.length,
            'the unmounted feed schedules no retry (no leak)',
        ).toBe(1)
    })
})
