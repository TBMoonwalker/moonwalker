import { mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import UnsellableTrades from '../src/components/UnsellableTrades.vue'

const testState = vi.hoisted(() => ({
    rows: [] as Array<Record<string, unknown>>,
    feedStaleRef: null as null | { value: boolean },
    dialogOptions: null as null | {
        onPositiveClick?: () => Promise<void>
        content?: string
    },
    warning: vi.fn(),
    fetchJson: vi.fn(),
    applyLocalRows: vi.fn(),
    setRaw: vi.fn(),
}))

// The component imports naive-ui entry points directly (not via the
// resolver), so each one is mocked at its module path. NButton forwards
// clicks even when disabled so the handler-side guard stays testable as
// defense in depth; the disabled prop itself is asserted separately.
vi.mock('naive-ui/es/button', async () => {
    const { defineComponent, h } = await import('vue')
    return {
        NButton: defineComponent({
            name: 'NButton',
            props: { disabled: { type: Boolean, default: false } },
            emits: ['click'],
            setup(_props, { emit, slots }) {
                return () =>
                    h(
                        'button',
                        { 'data-testid': 'resolve-all', onClick: () => emit('click') },
                        slots.default?.(),
                    )
            },
        }),
    }
})

vi.mock('naive-ui/es/data-table', () => ({
    NDataTable: { name: 'NDataTable', render: () => null },
}))

vi.mock('naive-ui/es/dialog', () => ({
    useDialog: () => ({
        warning: (options: Record<string, unknown>) => {
            testState.dialogOptions = options as typeof testState.dialogOptions
            return { loading: false }
        },
    }),
}))

vi.mock('naive-ui/es/message', () => ({
    useMessage: () => ({
        info: vi.fn(),
        warning: testState.warning,
        success: vi.fn(),
        error: vi.fn(),
    }),
}))

vi.mock('../src/api/client', () => ({
    fetchJson: testState.fetchJson,
}))

vi.mock('../src/composables/useTradeTableFeed', async () => {
    const { ref } = await import('vue')
    // A real ref so the template unwraps it for the :disabled binding,
    // exactly like the production composable.
    const feedStale = ref(false)
    testState.feedStaleRef = feedStale
    return {
        useTradeTableFeed: () => ({
            rows: ref(testState.rows),
            hasReceivedData: ref(true),
            status: ref('OPEN'),
            isTableLoading: ref(false),
            tableEmptyText: ref('No unsellable trades'),
            feedStale,
            applyLocalRows: testState.applyLocalRows,
        }),
    }
})

vi.mock('../src/composables/useViewport', async () => {
    const { ref } = await import('vue')
    return {
        useViewport: () => ({
            viewportWidth: ref(1400),
            isMobile: ref(false),
            isTablet: ref(false),
        }),
    }
})

vi.mock('../src/stores/trades', () => ({
    useTradesStore: () => ({
        unsellableTrades: [],
        setUnsellableTrades: vi.fn(),
    }),
}))

vi.mock('../src/stores/websocket', () => ({
    useWebSocketDataStore: () => ({
        setRaw: testState.setRaw,
    }),
}))

function makeRow(id: number) {
    return {
        id,
        symbol: 'BTC/USDC',
        amount: '1',
        cost: '100',
        profit: '-1',
        profit_percent: '-1',
        unsellable_reason: 'minimum notional',
        open_date: '2026-12-01T00:00:00+00:00',
        unsellable_since: '2026-12-02T00:00:00+00:00',
        so_count: 0,
        current_price: '100',
        avg_price: '100',
    }
}

function mountWithRows(rows: Array<Record<string, unknown>>) {
    testState.rows.splice(0, testState.rows.length, ...rows)
    return mount(UnsellableTrades, {
        global: {
            stubs: { teleport: true },
        },
    })
}

beforeEach(() => {
    vi.clearAllMocks()
    if (testState.feedStaleRef) testState.feedStaleRef.value = false
    testState.dialogOptions = null
    testState.fetchJson.mockResolvedValue({ result: 'deleted', count: 1 })
})

describe('UnsellableTrades · Resolve-all gated on feed freshness', () => {
    it("disables the Resolve-all button while the feed is stale", () => {
        if (testState.feedStaleRef) testState.feedStaleRef.value = true
        const wrapper = mountWithRows([makeRow(1)])
        const button = wrapper.findComponent({ name: 'NButton' })
        expect(button.props('disabled')).toBe(true)
    })

    it('enables Resolve-all on a fresh feed with rows', () => {
        const wrapper = mountWithRows([makeRow(1)])
        const button = wrapper.findComponent({ name: 'NButton' })
        expect(button.props('disabled')).toBe(false)
    })

    it('refuses to open the confirmation while stale (handler guard)', async () => {
        if (testState.feedStaleRef) testState.feedStaleRef.value = true
        const wrapper = mountWithRows([makeRow(1)])
        await wrapper.find('[data-testid="resolve-all"]').trigger('click')
        expect(testState.dialogOptions).toBeNull()
        expect(testState.warning).toHaveBeenCalled()
        expect(testState.fetchJson).not.toHaveBeenCalled()
    })

    it('re-checks freshness in onPositiveClick: a stale feed at confirm time blocks the delete', async () => {
        const wrapper = mountWithRows([makeRow(1), makeRow(2)])
        await wrapper.find('[data-testid="resolve-all"]').trigger('click')
        expect(testState.dialogOptions).not.toBeNull()

        // The feed degrades while the dialog is open.
        if (testState.feedStaleRef) testState.feedStaleRef.value = true
        await testState.dialogOptions?.onPositiveClick?.()
        expect(testState.fetchJson).not.toHaveBeenCalled()
        expect(testState.warning).toHaveBeenCalled()
    })

    it('deletes through the server once the feed is fresh at confirm time', async () => {
        const wrapper = mountWithRows([makeRow(1)])
        await wrapper.find('[data-testid="resolve-all"]').trigger('click')
        await testState.dialogOptions?.onPositiveClick?.()
        expect(testState.fetchJson).toHaveBeenCalledWith(
            '/trades/unsellable/delete/all',
            { method: 'POST' },
        )
        // The server-confirmed full delete still syncs the local rows.
        expect(testState.setRaw).toHaveBeenCalled()
    })
})
