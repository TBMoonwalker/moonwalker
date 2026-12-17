// Re-review P1: the recovery surfaces refresh in place when an unconfirmed
// manual-limit arm arrives — the backend quarantined the placement, and the
// failure notice + recovery controls must appear without a page reload.
// Single-client scope: other open dashboards pick the state up on their next
// load; cross-client push is out of scope.
import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'

import ManualOrderNotices from '../src/components/ManualOrderNotices.vue'
import PlacementRecoveryCard from '../src/components/PlacementRecoveryCard.vue'
import {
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
})