import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, KeepAlive, nextTick, reactive, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import AccumulationOrderTimeline from '../src/components/AccumulationOrderTimeline.vue'
import AccumulationPanel from '../src/components/AccumulationPanel.vue'
import AccumulationPendingEntries from '../src/components/AccumulationPendingEntries.vue'
import AccumulationTradeStatus from '../src/components/AccumulationTradeStatus.vue'
import AccumulationStrategyAssignment from '../src/components/config/AccumulationStrategyAssignment.vue'
import { NSelect } from 'naive-ui/es/select'
import { useAccumulationPanel } from '../src/composables/useAccumulationPanel'
import { accumulationActions } from '../src/helpers/accumulation'
import type { AccumulationCustody, AccumulationDetail, AccumulationCommand } from '../src/types/accumulation'

const api = vi.hoisted(() => ({ ACTIVATION_PAGE_SIZE: 25, fetchAccumulationPage: vi.fn(), fetchAccumulationDetail: vi.fn(), fetchAccumulationStrategies: vi.fn(), sendAccumulationCommand: vi.fn(), accumulationErrorStatus: vi.fn() }))
vi.mock('../src/api/accumulation', () => api)
const routing = vi.hoisted(() => ({ route: null as any }))
vi.mock('vue-router', async importOriginal => ({ ...await importOriginal<typeof import('vue-router')>(), useRoute: () => routing.route }))

const live = vi.hoisted(() => ({ options: null as any, socket: {} as any, ctl: null as any, openUrls: [] as string[] }))
vi.mock('@vueuse/core', async importOriginal => {
  const original = await importOriginal<typeof import('@vueuse/core')>()
  const { ref, shallowRef } = await import('vue')
  return { ...original, useWebSocket: (url: unknown, options: unknown) => {
    live.options = options
    live.socket = {}
    const status = ref('OPEN')
    live.ctl = {
      status,
      // Mirror @vueuse/core: closing flips the status to CLOSED, so a
      // reconnect must go through open(). The URL is recorded so tests can
      // assert what the stream re-binds to.
      open: vi.fn(() => { status.value = 'OPEN'; live.openUrls.push(String((url as { value?: unknown }).value ?? url)) }),
      close: vi.fn(() => { status.value = 'CLOSED' }),
    }
    return { status, ws: shallowRef(live.socket), open: live.ctl.open, close: live.ctl.close }
  } }
})

function snapshot(overrides: Partial<AccumulationDetail> = {}): AccumulationDetail {
  return {
    activation_id: 'activation-1', symbol: 'BTC/USDC', state: 'enabled', explicitly_paused: false,
    revision: 12, reason: null, runtime_wait_reason: null, observations_initialized: true,
    strategy_version_id: 5, strategy_slug: 'accumulation_dip_v1', strategy_version: 2,
    holding_integrity: 'owned',
    holding: { deal_id: null, net_quantity: '0.100000000000000001', remaining_cost: null, contributed_quote: '12.000000000000000001', disposal_proceeds: '0', basis_provenance: 'unknown', execution_history_complete: false, fees: null },
    entry: null, operations: [], older_operations_available: false, ...overrides,
  }
}

function operation(command: AccumulationCommand, status = 'pending') {
  return { operation: { operation_id: command.operation_id, activation_id: 'activation-1', status, state: 'closing', revision: 13, reason: null } }
}

function harness() {
  let panel!: ReturnType<typeof useAccumulationPanel>
  const wrapper = mount(defineComponent({ setup() { panel = useAccumulationPanel(); return () => null } }))
  return { wrapper, get panel() { return panel } }
}

async function click(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find(item => item.text() === text)
  expect(button, `Missing ${text}`).toBeDefined()
  await button!.trigger('click')
  await flushPromises()
}

describe('accumulation controls', () => {
  it('reviews dust quantity and cost before archiving with the current close identity', async () => {
    const row = snapshot({ state: 'closing', runtime_wait_reason: 'WAIT_REMAINDER',
      holding: { ...snapshot().holding!, net_quantity: '0.0000048', remaining_cost: '0.390128303007857464591', execution_history_complete: true, fees: { totals: {}, pending_reports: 0 } },
      operations: [{ operation_id: 'close-1', action: 'close', status: 'pending', result_state: 'closing', result_revision: 12, reason: null }] })
    api.fetchAccumulationDetail.mockResolvedValue(row)
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    await click(wrapper, 'Archive remaining dust')
    expect(wrapper.text()).toContain('0.0000048')
    expect(wrapper.text()).toContain('0.390128303007857464591')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    await click(wrapper, 'Confirm archive remaining dust')
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({
      action: 'archive_dust', previous_operation_id: 'close-1', expected_revision: 12,
    })
  })


  it('reviews exact inventory corrections and retains the same declaration after a lost response', async () => {
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ state: 'paused', explicitly_paused: true }))
    const { panel } = harness()
    await flushPromises()
    panel.prepare('adjust_inventory')
    expect(panel.draft.value).toBeNull()
    panel.adjustmentQuantity.value = '0.000000000000000001'
    panel.adjustmentCost.value = '0.000000000000000009'
    panel.adjustmentNote.value = 'Correct imported net coins'
    panel.prepare('adjust_inventory')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(panel.draft.value).toMatchObject({ direction: 'add', quantity: '0.000000000000000001', acquisition_cost: '0.000000000000000009', note: 'Correct imported net coins', expected_revision: 12 })
    api.sendAccumulationCommand.mockRejectedValueOnce(new Error('Lost response'))
    await panel.submit()
    const first = { ...api.sendAccumulationCommand.mock.calls[0][0] }
    panel.adjustmentQuantity.value = '99'
    await panel.submit()
    expect(api.sendAccumulationCommand.mock.calls[1][0]).toEqual(first)
    expect(panel.uncertain.value).toBeNull()
  })

  it('offers corrections only for explicitly paused, owned inventory', () => {
    expect(accumulationActions(snapshot())).not.toContain('adjust_inventory')
    expect(accumulationActions(snapshot({ state: 'closing', explicitly_paused: true }))).not.toContain('adjust_inventory')
    expect(accumulationActions(snapshot({ state: 'paused', explicitly_paused: true }))).toContain('adjust_inventory')
    expect(accumulationActions(snapshot({ state: 'paused', explicitly_paused: true, account_matches: false }))).not.toContain('adjust_inventory')
  })

  beforeEach(() => {
    routing.route = reactive({ query: {} as Record<string, string> })
    vi.clearAllMocks()
    api.fetchAccumulationPage.mockResolvedValue({ activations: [snapshot()], next_after: null })
    api.fetchAccumulationDetail.mockResolvedValue(snapshot())
    api.fetchAccumulationStrategies.mockResolvedValue({ versions: [{ id: 17, name: 'Patient dip', version: 1, slug: 'patient', parameters: { timeframe: '4h' } }], next_after_id: null })
    api.accumulationErrorStatus.mockImplementation(error => error?.status)
    api.sendAccumulationCommand.mockImplementation(command => Promise.resolve(operation(command)))
  })

  it('does not accept accumulation snapshots while the tab is hidden', async () => {
    let hidden = false
    const visibility = vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden)
    const { panel, wrapper } = harness()
    await flushPromises()
    expect(panel.fresh.value).toBe(true)

    hidden = true
    document.dispatchEvent(new Event('visibilitychange'))
    const next = snapshot({ revision: 99 })
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [next], next_after: null }, detail: next }) })
    await flushPromises()
    expect(panel.fresh.value).toBe(false)
    expect(panel.detail.value?.revision).not.toBe(99)

    hidden = false
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(panel.fresh.value).toBe(true)
    wrapper.unmount()
    visibility.mockRestore()
  })

  it('starts a new page request after returning while the old request hangs', async () => {
    let hidden = false
    const visibility = vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden)
    api.fetchAccumulationPage.mockReset()
    api.fetchAccumulationPage.mockImplementationOnce(() => new Promise(() => {}))
      .mockResolvedValueOnce({ activations: [snapshot()], next_after: null })
    const { panel, wrapper } = harness()
    hidden = true
    document.dispatchEvent(new Event('visibilitychange'))
    hidden = false
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(2)
    expect(panel.fresh.value).toBe(true)
    wrapper.unmount()
    visibility.mockRestore()
  })

  it('invalidates freshness immediately when the browser goes offline', async () => {
    const online = vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false)
    const { panel, wrapper } = harness()
    online.mockReturnValue(true)
    await panel.loadPage()
    await flushPromises()
    expect(panel.fresh.value).toBe(true)
    online.mockReturnValue(false)
    window.dispatchEvent(new Event('offline'))
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [snapshot()], next_after: null }, detail: snapshot() }) })
    expect(panel.fresh.value).toBe(false)
    online.mockReturnValue(true)
    window.dispatchEvent(new Event('online'))
    await flushPromises()
    expect(panel.fresh.value).toBe(true)
    wrapper.unmount()
    online.mockRestore()
  })

  it('clears the interrupted detail loading state if the resumed page fails', async () => {
    let hidden = false
    const visibility = vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden)
    const { panel, wrapper } = harness()
    await flushPromises()
    api.fetchAccumulationDetail.mockImplementationOnce(() => new Promise(() => {}))
    void panel.refreshDetail()
    expect(panel.loading.value).toBe(true)
    hidden = true
    document.dispatchEvent(new Event('visibilitychange'))
    api.fetchAccumulationPage.mockRejectedValueOnce(new Error('offline'))
    hidden = false
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    expect(panel.loading.value).toBe(false)
    expect(panel.fresh.value).toBe(false)
    wrapper.unmount()
    visibility.mockRestore()
  })

  // Value: protects=resumed status ignores a page started before hiding;
  // fails_when=an old page response overwrites the refreshed page;
  // why_new=the visibility test does not delay the page request; seam=none;
  // no_claim=real network timing (the API uses controlled promises).
  it('reloads the accumulation page after an in-flight request spans hiding', async () => {
    let hidden = false
    const visibility = vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden)
    let resolveOld!: (value: unknown) => void
    api.fetchAccumulationPage.mockReset()
    api.fetchAccumulationPage.mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve }))
      .mockResolvedValueOnce({ activations: [snapshot({ revision: 20 })], next_after: null })
    const { panel, wrapper } = harness()
    hidden = true
    document.dispatchEvent(new Event('visibilitychange'))
    hidden = false
    document.dispatchEvent(new Event('visibilitychange'))
    resolveOld({ activations: [snapshot({ revision: 1 })], next_after: null })
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(2)
    expect(panel.rows.value[0]?.revision).toBe(20)
    wrapper.unmount()
    visibility.mockRestore()
  })

  // Value: protects=obsolete accumulation sockets cannot replace current state;
  // fails_when=events from a replaced socket are accepted; why_new=the existing
  // visibility test uses the current socket; seam=none;
  // no_claim=browser event scheduling (the socket is mocked).
  it('ignores a snapshot from an obsolete accumulation socket', async () => {
    const { panel, wrapper } = harness()
    await flushPromises()
    live.options.onMessage({}, { data: JSON.stringify({ type: 'snapshot', page: { activations: [snapshot({ revision: 99 })], next_after: null }, detail: snapshot({ revision: 99 }) }) })
    await flushPromises()
    expect(panel.detail.value?.revision).toBe(12)
    expect(panel.rows.value[0]?.revision).not.toBe(99)
    wrapper.unmount()
  })

  it('keeps the panel hidden when the release gate is disabled', async () => {
    api.fetchAccumulationPage.mockRejectedValue({ status: 503 })
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.find('section').exists()).toBe(false)
    expect(api.fetchAccumulationDetail).not.toHaveBeenCalled()
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
  })

  // Value: protects=later registrations remain reachable after a fully open page;
  // fails_when=filtering open holdings hides the only pagination control;
  // why_new=existing panel tests do not render registration pagination; seam=none;
  // no_claim=HTTP pagination implementation (API responses are routed fixtures).
  it('loads later registrations when the first page contains only open holdings', async () => {
    const first = Array.from({ length: 25 }, (_, index) => snapshot({
      activation_id: `open-${index}`, symbol: `COIN${index}/USDC`,
    }))
    api.fetchAccumulationPage.mockResolvedValueOnce({ activations: first, next_after: 'page-2' })
      .mockResolvedValueOnce({ activations: [snapshot({ symbol: 'ZZZ/USDC', state: 'paused', holding: null })], next_after: null })
    const wrapper = mount(defineComponent({ setup() {
      const panel = useAccumulationPanel()
      return () => h(AccumulationPendingEntries, { context: panel, openSymbols: first.map(row => row.symbol) })
    } }))
    await flushPromises()
    expect(wrapper.findAll('details')).toHaveLength(0)
    await click(wrapper, 'Load more registrations')
    expect(api.fetchAccumulationPage).toHaveBeenLastCalledWith('page-2', expect.any(AbortSignal))
    expect(wrapper.text()).toContain('ZZZ/USDC')
    expect(wrapper.findAll('details')).toHaveLength(1)
    expect(wrapper.text()).not.toContain('Load more registrations')
    wrapper.unmount()
  })

  it.each([0, 1])('labels declared CSV returns and preserves pending native fee warnings (%i)', async pending => {
    const detail = snapshot({ holding: { ...snapshot().holding!, basis_provenance: 'csv_declared_fees', fees: { totals: { USDC: '0.1' }, pending_reports: pending } } })
    api.fetchAccumulationPage.mockResolvedValue({ activations: [detail], next_after: null })
    api.fetchAccumulationDetail.mockResolvedValue(detail)
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.text()).toContain('Returns use CSV-declared purchases and fees.')
    expect(wrapper.text()).toContain('Historical purchases are not exchange-verified.')
    expect(wrapper.text().includes('Fee or execution history is incomplete')).toBe(pending > 0)
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
  })

  it('keeps holding summaries out of history and reviews a close before journaling', async () => {
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.text()).not.toContain('Current holding')
    expect(wrapper.text()).not.toContain('Managed quantity')
    expect(wrapper.text()).toContain('Fee or execution history is incomplete')
    await click(wrapper, 'Sell and close')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Any unsellable remainder stays recorded')
    await click(wrapper, 'Confirm close holding')
    expect(api.sendAccumulationCommand).toHaveBeenCalledTimes(1)
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ action: 'close', expected_revision: 12, symbol: 'BTC/USDC' })
    expect(wrapper.text()).toContain('Work is pending')
    expect(wrapper.text()).not.toContain('Sold ')
  })

  it('retains the exact request across a lost response and component remount', async () => {
    const first = harness()
    await flushPromises()
    api.sendAccumulationCommand.mockRejectedValueOnce(new Error('Connection lost'))
    first.panel.quantity.value = '0.000000000000000001'
    first.panel.prepare('sell_partial')
    await first.panel.submit()
    const original = api.sendAccumulationCommand.mock.calls[0][0]
    expect(first.panel.uncertain.value).toEqual(original)
    first.wrapper.unmount()
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ revision: 13, state: 'paused' }))
    const second = harness()
    await flushPromises()
    second.panel.prepare('close')
    expect(second.panel.draft.value).toBeNull()
    await second.panel.submit()
    expect(api.sendAccumulationCommand.mock.calls[1][0]).toEqual(original)
    expect(second.panel.uncertain.value).toBeNull()
    expect(window.sessionStorage.length).toBe(0)
  })

  it('refreshes a conflict without resubmitting or reusing its stale snapshot', async () => {
    const { panel } = harness()
    await flushPromises()
    panel.prepare('close')
    api.sendAccumulationCommand.mockRejectedValueOnce({ status: 409, message: 'Stale revision' })
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ state: 'paused', revision: 14 }))
    await panel.submit()
    expect(api.sendAccumulationCommand).toHaveBeenCalledTimes(1)
    expect(panel.uncertain.value).toBeNull()
    expect(panel.detail.value?.revision).toBe(14)
    expect(panel.draft.value).toBeNull()
  })

  it('ignores an old symbol response after selecting another holding', async () => {
    const { panel } = harness()
    await flushPromises()
    let resolveOld!: (value: AccumulationDetail) => void
    api.fetchAccumulationDetail.mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve }))
    const old = panel.refreshDetail()
    api.fetchAccumulationDetail.mockResolvedValueOnce(snapshot({ symbol: 'ETH/USDC' }))
    await panel.selectSymbol('ETH/USDC')
    resolveOld(snapshot())
    await old
    expect(panel.detail.value?.symbol).toBe('ETH/USDC')
  })

  it('blocks new commands after failed refresh and when a reviewed revision changes', async () => {
    const { panel } = harness()
    await flushPromises()
    panel.prepare('close')
    api.fetchAccumulationDetail.mockResolvedValueOnce(snapshot({ revision: 14 }))
    await panel.refreshDetail()
    await panel.submit()
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    panel.draft.value = null
    api.fetchAccumulationDetail.mockRejectedValueOnce(new Error('Offline'))
    await panel.refreshDetail()
    panel.prepare('pause')
    expect(panel.draft.value).toBeNull()
  })

  it('stages corrected CSV against the displayed predecessor without enabling it', async () => {
    const entry = { operation_id: 'entry-1', action: 'activate', status: 'pending', result_state: 'validating', result_revision: 12, reason: 'validation_required', source: 'csv' as const, declaration_invalid: false, declaration: { net_quantity: '1', acquisition_cost: '10', row_count: 1, historical_fees_known: false } }
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ state: 'validating', observations_initialized: false, holding: null, holding_integrity: 'unlinked', entry }))
    const { panel } = harness()
    await flushPromises()
    panel.csv.value = '2026-10-01;BTC/USDC;12;0.2'
    panel.prepare('correct_import')
    await panel.submit()
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ action: 'correct_import', previous_operation_id: 'entry-1', csv_content: panel.csv.value, expected_revision: 12 })
    expect(api.sendAccumulationCommand).toHaveBeenCalledTimes(1)
  })

  it('shows retained dust with only the explicit remaining-sale retry', async () => {
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ state: 'closing', runtime_wait_reason: 'WAIT_MINIMUM', operations: [{ operation_id: 'close-1', action: 'close', status: 'pending', result_state: 'closing', result_revision: 12, reason: null }] }))
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.text()).toContain('including dust below the exchange minimum')
    await click(wrapper, 'Retry remaining sale')
    await click(wrapper, 'Confirm retry remaining sale')
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ action: 'retry_close', previous_operation_id: 'close-1' })
    expect(wrapper.findAll('button').some(button => button.text() === 'Resume accumulation')).toBe(false)
  })

  it('does not offer reactivation of abandoned or restored quarantined entries', () => {
    expect(accumulationActions(snapshot({ state: 'stopped', observations_initialized: false, holding: null }))).toEqual([])
    expect(accumulationActions(snapshot({ holding_integrity: 'invalid' }))).toEqual([])
    expect(accumulationActions(snapshot({ state: 'validating', observations_initialized: false, entry: { operation_id: 'restored', action: 'activate', status: 'quarantined', result_state: 'validating', result_revision: 1, reason: null, source: 'csv', declaration: null, declaration_invalid: false } }))).toEqual([])
  })

  it('reviews the exact compatible strategy version and rejects an unknown selection', async () => {
    const { panel } = harness()
    await flushPromises()
    panel.targetVersion.value = 999
    panel.prepare('switch_strategy')
    expect(panel.draft.value).toBeNull()
    panel.targetVersion.value = 17
    panel.prepare('switch_strategy')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    await panel.submit()
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ action: 'switch_strategy', target_version_id: 17, expected_revision: 12 })
  })

  it('keeps previous holding orders out of an empty new cycle', async () => {
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({
      state: 'enabled', holding: null, holding_integrity: 'unlinked',
      portfolio: { holding_count: 2, unverified_holding_count: 1, valuation_available: false, by_quote: [{ quote: 'USDC', holding_count: 2, known_remaining_cost: '0.300000000000000003', remaining_cost: null, unknown_cost_count: 1 }] },
      orders: [{ checkpoint_id: 5, deal_id: 'closed', side: 'sell', filled_quantity: '0.100000000000000001', quote_cost: '12.000000000000000001', fees: { BNB: '0.000000000000000001' }, fees_complete: true, terminal: true, updated_at: '2026-10-21T10:00:00Z', inventory_at_update: { net_quantity: '0', remaining_cost: null, contributed_quote: null, disposal_proceeds: '12.000000000000000001', fees: {}, pending_fee_reports: 0, basis_provenance: 'unknown' } }],
      operations: [{ operation_id: 'old-entry', action: 'activate', status: 'applied', result_state: 'enabled', result_revision: 1, reason: 'retry_entry' }],
      older_operations_available: true,
      older_orders_available: true,
    }))
    const { panel } = harness()
    await flushPromises()
    const history = mount(AccumulationOrderTimeline, { props: { detail: panel.detail.value } })
    expect(history.text()).not.toContain('Earlier holding')
    expect(history.text()).not.toContain('0.100000000000000001')
    expect(history.text()).not.toContain('Recorded fees')
    expect(history.text()).not.toContain('activate')
    expect(history.text()).not.toContain('retry entry')
    expect(history.findAll('details')).toHaveLength(0)
    expect(history.text()).not.toContain('Order size:')
    expect(history.text()).not.toContain('Unknown')
    expect(history.text()).not.toContain('Older executed orders remain recorded')
  })

  it('reviews one restored order and explicitly retries the identical lookup request', async () => {
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ state: 'paused', explicitly_paused: true,
      quarantined_orders: [{ placement_operation_id: 'restored-buy', side: 'buy', has_lookup_identity: true }],
    }))
    api.sendAccumulationCommand.mockImplementation(command => Promise.resolve(operation(command, 'quarantined')))
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.findAll('button').some(button => button.text() === 'Resume accumulation')).toBe(false)
    await click(wrapper, 'Reconcile restored order')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    await click(wrapper, 'Confirm reconcile restored order')
    const request = api.sendAccumulationCommand.mock.calls[0][0]
    expect(request).toMatchObject({ action: 'repair_order', placement_operation_id: 'restored-buy', expected_revision: 12 })
    expect(wrapper.text()).toContain('Terminal order evidence is not available')
    api.sendAccumulationCommand.mockImplementation(command => Promise.resolve(operation(command, 'applied')))
    await click(wrapper, 'Retry same request')
    expect(api.sendAccumulationCommand.mock.calls[1][0]).toEqual(request)
  })

  it('retires only the selected interrupted command after review and keeps buys paused', async () => {
    const interrupted = { operation_id: 'interrupted-switch', action: 'switch_strategy', status: 'quarantined', result_state: 'switching', result_revision: 10, reason: 'restore_validation_required' }
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ state: 'switching', explicitly_paused: true, quarantined_commands: [interrupted] }))
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.findAll('button').some(button => button.text() === 'Resume accumulation')).toBe(false)
    await click(wrapper, 'Retire interrupted command')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Buying stays paused')
    expect(wrapper.text()).toContain('Selected command: switch strategy')
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ state: 'paused', explicitly_paused: true, quarantined_commands: [] }))
    api.sendAccumulationCommand.mockImplementation(command => Promise.resolve(operation(command, 'applied')))
    await click(wrapper, 'Confirm retire interrupted command')
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ action: 'retire_command', expected_revision: 12, previous_operation_id: 'interrupted-switch' })
    expect(wrapper.text()).toContain('paused')
  })

  it('finds the retired close predecessor outside the recent request list', async () => {
    const previous = { operation_id: 'retired-close', action: 'close', status: 'cancelled', result_state: 'closing', result_revision: 12, reason: 'restore_intent_retired' }
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ state: 'closing', explicitly_paused: true, operations: [], close_predecessor: previous }))
    const { panel } = harness()
    await flushPromises()
    expect(panel.actions.value).toEqual(['retry_close'])
    panel.prepare('retry_close')
    expect(panel.draft.value).toMatchObject({ action: 'retry_close', previous_operation_id: 'retired-close' })
  })

  it('reviews credential rebinding and retains the original request until account proof completes', async () => {
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ account_matches: false }))
    api.sendAccumulationCommand.mockImplementation(command => Promise.resolve(operation(command, 'quarantined')))
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    await click(wrapper, 'Revalidate rotated API key')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('This does not transfer coins')
    await click(wrapper, 'Confirm revalidate rotated api key')
    const request = api.sendAccumulationCommand.mock.calls[0][0]
    expect(request).toMatchObject({ action: 'rebind_account', expected_revision: 12 })
    expect(request.account_scope).toBeUndefined()
    expect(wrapper.text()).toContain('Account ownership evidence is incomplete')
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ account_matches: true, state: 'paused', explicitly_paused: true }))
    api.sendAccumulationCommand.mockImplementation(command => Promise.resolve(operation(command, 'applied')))
    await click(wrapper, 'Retry same request')
    expect(api.sendAccumulationCommand.mock.calls[1][0]).toEqual(request)
    expect(wrapper.text()).toContain('paused')
  })
  it('requires a typed ownership declaration and retains the request while evidence is incomplete', async () => {
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ account_matches: false, state: 'paused', explicitly_paused: true }))
    const { panel } = harness()
    await flushPromises()
    panel.prepare('declare_ownership')
    expect(panel.draft.value).toBeNull()
    panel.ownershipConfirmation.value = 'BTC/USDC'
    panel.ownershipNote.value = 'I verified these coins in the configured account'
    panel.prepare('declare_ownership')
    expect(panel.draft.value).toMatchObject({ confirmation: 'BTC/USDC', note: panel.ownershipNote.value, expected_revision: 12 })
    api.sendAccumulationCommand.mockImplementation(command => Promise.resolve(operation(command, 'quarantined')))
    await panel.submit()
    const request = panel.uncertain.value
    expect(request?.action).toBe('declare_ownership')
    panel.ownershipNote.value = 'Changed input must not replace the request'
    api.sendAccumulationCommand.mockImplementation(command => Promise.resolve(operation(command, 'applied')))
    await panel.submit()
    expect(api.sendAccumulationCommand.mock.calls[1][0]).toEqual(request)
    expect(panel.uncertain.value).toBeNull()
  })

  it('offers exact inventory restoration before acknowledgement when ownership is missing', () => {
    expect(accumulationActions(snapshot({ state: 'closing', explicitly_paused: true, holding_integrity: 'unlinked', holding: null, inventory_restore_required: true }))).toEqual(['restore_inventory'])
    expect(accumulationActions(snapshot({ state: 'closing', explicitly_paused: true, settled_commands: [{ operation_id: 'settled-close', action: 'close', status: 'quarantined', result_state: 'closing', result_revision: 12, reason: null }] }))).toEqual(['acknowledge_settlement'])
  })

  it('applies a pushed snapshot and invalidates an older reviewed revision without an HTTP refresh', async () => {
    const { panel } = harness()
    await flushPromises()
    panel.prepare('close')
    const reads = api.fetchAccumulationDetail.mock.calls.length
    const next = snapshot({ revision: 13, state: 'paused', explicitly_paused: true })
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [next], next_after: null }, detail: next }) })
    expect(panel.detail.value?.revision).toBe(13)
    expect(panel.draft.value?.expected_revision).toBe(12)
    await panel.submit()
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(api.fetchAccumulationDetail).toHaveBeenCalledTimes(reads)
    live.options.onDisconnected(live.socket)
    expect(panel.fresh.value).toBe(false)
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [next], next_after: null }, detail: next }) })
    expect(panel.fresh.value).toBe(true)
  })

  it('does not schedule HTTP status polling', async () => {
    const timer = vi.spyOn(globalThis, 'setInterval')
    const { wrapper } = harness()
    await flushPromises()
    expect(timer).not.toHaveBeenCalled()
    wrapper.unmount()
    timer.mockRestore()
  })

  it('accepts an authoritative restored snapshot and cancels a review when ownership changes', async () => {
    const { panel } = harness()
    await flushPromises()
    panel.prepare('close')
    const restored = snapshot({ revision: 2, state: 'paused', explicitly_paused: true, holding: null })
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [restored], next_after: null }, detail: restored }) })
    expect(panel.detail.value?.revision).toBe(2)
    expect(panel.draft.value).toBeNull()
    expect(panel.notice.value).toContain('changed')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
  })

  it('will not confirm a command that is no longer offered by the latest state', async () => {
    const { panel } = harness()
    await flushPromises()
    panel.prepare('close')
    const changed = snapshot({ account_matches: false })
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [changed], next_after: null }, detail: changed }) })
    await panel.submit()
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(panel.draft.value).toBeNull()
  })

  it('binds all trade information and recovery controls to their trade symbol', async () => {
    api.fetchAccumulationDetail.mockImplementation((symbol: string) => Promise.resolve(snapshot({ symbol })))
    const wrapper = mount(AccumulationTradeStatus, { props: { symbol: 'ETH/USDC' }, global: { stubs: { RouterLink: true } } })
    await flushPromises()
    expect(api.fetchAccumulationDetail).toHaveBeenCalledWith('ETH/USDC', expect.any(AbortSignal))
    expect(wrapper.html()).toContain('ETH/USDC')
    expect(wrapper.text()).not.toContain('Manage accumulation')
    expect(wrapper.text()).not.toContain('Inventory and history')
    expect(wrapper.text()).not.toContain('Holding information')
    expect(wrapper.text()).not.toContain('Current holding')
    expect(wrapper.text()).not.toContain('Change strategy')
    expect(wrapper.text()).not.toContain('Use strategy')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    await click(wrapper, 'Sell and close')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(wrapper.html()).toContain('ETH/USDC')
    expect(wrapper.text()).toContain('Confirm close holding')
    const confirm = wrapper.findAll('button').find(button => button.text() === 'Confirm close holding')!
    expect(confirm.attributes('disabled')).toBeUndefined()
    await confirm.trigger('click')
    await flushPromises()
    expect(api.sendAccumulationCommand).toHaveBeenCalledTimes(1)
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ symbol: 'ETH/USDC', action: 'close', expected_revision: 12 })
    wrapper.unmount()
  })

  it('reveals a partial sale and submits only the exact reviewed quantity', async () => {
    const wrapper = mount(AccumulationTradeStatus, { props: { symbol: 'BTC/USDC' }, global: { stubs: { RouterLink: true } } })
    await flushPromises()
    expect(wrapper.find('input[inputmode="decimal"]').exists()).toBe(false)
    await click(wrapper, 'Sell part')
    await wrapper.get('input[inputmode="decimal"]').setValue('0.000000000000000001')
    await click(wrapper, 'Review partial sale')
    expect(wrapper.text()).toContain('Quantity: 0.000000000000000001 BTC')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    await click(wrapper, 'Confirm sell part')
    expect(api.sendAccumulationCommand).toHaveBeenCalledTimes(1)
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ symbol: 'BTC/USDC', quantity: '0.000000000000000001', action: 'sell_partial' })
    wrapper.unmount()
  })

  it('changes a registration strategy only through the configuration control', async () => {
    const utilities = mount(AccumulationPanel)
    await flushPromises()
    expect(utilities.find('#accumulation-strategy').exists()).toBe(false)
    expect(utilities.findAll('button').some(button => button.text() === 'Switch strategy')).toBe(false)
    utilities.unmount()
    const wrapper = mount(AccumulationStrategyAssignment)
    await flushPromises()
    const selector = wrapper.findAllComponents(NSelect).find(select => select.props('options')?.some(option => option.value === 17))!
    expect(selector).toBeDefined()
    selector.vm.$emit('update:value', 17)
    await flushPromises()
    await click(wrapper, 'Review strategy change')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('Selected strategy: Patient dip · v1')
    await click(wrapper, 'Confirm strategy change')
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ action: 'switch_strategy', symbol: 'BTC/USDC', target_version_id: 17, expected_revision: 12 })
    wrapper.unmount()
  })

  it('retries an uncertain strategy change only in trade-mode configuration', async () => {
    const stubs = { RouterLink: { template: '<a><slot /></a>' } }
    const first = harness()
    await flushPromises()
    first.panel.targetVersion.value = 17
    first.panel.prepare('switch_strategy')
    api.sendAccumulationCommand.mockRejectedValueOnce(new Error('Lost response'))
    await first.panel.submit()
    const original = api.sendAccumulationCommand.mock.calls[0][0]
    first.wrapper.unmount()
    const utilities = mount(AccumulationPanel, { global: { stubs } })
    const trade = mount(AccumulationTradeStatus, { props: { symbol: 'BTC/USDC' }, global: { stubs } })
    await flushPromises()
    for (const wrapper of [utilities, trade]) {
      expect(wrapper.findAll('button').some(button => button.text() === 'Retry same request')).toBe(false)
      expect(wrapper.text()).toContain('Review strategy request in Configuration')
      wrapper.unmount()
    }
    const settings = mount(AccumulationStrategyAssignment, { global: { stubs } })
    await flushPromises()
    await click(settings, 'Retry same strategy request')
    expect(api.sendAccumulationCommand.mock.calls[1][0]).toEqual(original)
    settings.unmount()
  })

  it('explains why an inline confirmation is blocked after a pushed revision change', async () => {
    const wrapper = mount(AccumulationTradeStatus, { props: { symbol: 'BTC/USDC' }, global: { stubs: { RouterLink: true } } })
    await flushPromises()
    await click(wrapper, 'Sell and close')
    const changed = snapshot({ revision: 13 })
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [changed], next_after: null }, detail: changed }) })
    await flushPromises()
    expect(wrapper.text()).toContain('The holding changed. Cancel and review the action again.')
    const confirm = wrapper.findAll('button').find(button => button.text() === 'Confirm close holding')!
    expect(confirm.attributes('disabled')).toBeDefined()
    await confirm.trigger('click')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('keeps the route symbol even outside the first page and follows route changes', async () => {
    routing.route.query.symbol = 'ETH/USDC'
    api.fetchAccumulationDetail.mockImplementation((symbol: string) => Promise.resolve(snapshot({ symbol })))
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(api.fetchAccumulationDetail).toHaveBeenCalledWith('ETH/USDC', expect.any(AbortSignal))
    expect(wrapper.html()).toContain('ETH/USDC')
    routing.route.query.symbol = 'SOL/USDC'
    await flushPromises()
    expect(api.fetchAccumulationDetail).toHaveBeenLastCalledWith('SOL/USDC', expect.any(AbortSignal))
    expect(wrapper.html()).toContain('SOL/USDC')
    wrapper.unmount()
  })

  it('reports a missing route symbol without substituting the first registration', async () => {
    routing.route.query.symbol = 'ETH/USDC'
    api.fetchAccumulationDetail.mockRejectedValue(new Error('Not found'))
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(api.fetchAccumulationDetail.mock.calls.every(([symbol]) => symbol === 'ETH/USDC')).toBe(true)
    expect(wrapper.text()).toContain('ETH/USDC:')
    expect(wrapper.text()).not.toContain('Managed quantity')
    wrapper.unmount()
  })

  it('preserves a different symbol’s uncertain request while following a recovery route', async () => {
    const first = harness()
    await flushPromises()
    api.sendAccumulationCommand.mockRejectedValueOnce(new Error('Lost response'))
    first.panel.prepare('close')
    await first.panel.submit()
    const original = api.sendAccumulationCommand.mock.calls[0][0]
    first.wrapper.unmount()
    routing.route.query.symbol = 'ETH/USDC'
    api.fetchAccumulationDetail.mockImplementation((symbol: string) => Promise.resolve(snapshot({ symbol })))
    const wrapper = mount(AccumulationPanel, { global: { stubs: { RouterLink: true } } })
    await flushPromises()
    expect(wrapper.text()).toContain('Resolve the pending request for BTC/USDC')
    expect(api.sendAccumulationCommand).toHaveBeenCalledTimes(1)
    routing.route.query.symbol = 'BTC/USDC'
    await flushPromises()
    await click(wrapper, 'Retry same request')
    expect(api.sendAccumulationCommand.mock.calls[1][0]).toEqual(original)
    wrapper.unmount()
  })

  it('reviews a row action once and never reopens it after a later status update', async () => {
    const wrapper = mount(AccumulationTradeStatus, { props: { symbol: 'BTC/USDC', intent: { action: 'pause', id: 1 } }, global: { stubs: { RouterLink: true } } })
    await flushPromises()
    expect(wrapper.text()).toContain('Confirm pause accumulation')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    await click(wrapper, 'Cancel')
    const changed = snapshot({ revision: 13 })
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [changed], next_after: null }, detail: changed }) })
    await flushPromises()
    expect(wrapper.text()).not.toContain('Confirm pause accumulation')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('does not duplicate row actions or strategy testing in expanded trade information', async () => {
    const wrapper = mount(AccumulationTradeStatus, { props: { symbol: 'BTC/USDC', hideOutlook: true, intent: { action: 'pause', id: 1 } }, global: { stubs: { RouterLink: true } } })
    await flushPromises()
    expect(wrapper.text()).toContain('Confirm pause accumulation')
    await click(wrapper, 'Cancel')
    for (const label of ['Sell and close', 'Pause accumulation', 'Sell part']) {
      expect(wrapper.findAll('button').some(button => button.text() === label)).toBe(false)
    }
    expect(wrapper.text()).not.toContain('Historical strategy comparison')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('focuses the review heading and restores the initiating button on cancel', async () => {
    const wrapper = mount(AccumulationTradeStatus, { props: { symbol: 'BTC/USDC' }, attachTo: document.body, global: { stubs: { RouterLink: true } } })
    await flushPromises()
    const button = wrapper.findAll('button').find(button => button.text() === 'Sell and close')!
    await button.trigger('click')
    await flushPromises()
    expect(document.activeElement).toBe(wrapper.get('h4').element)
    await click(wrapper, 'Cancel')
    expect(document.activeElement).toBe(button.element)
    wrapper.unmount()
  })

  const custodyRow = (overrides: Partial<AccumulationCustody> = {}): AccumulationCustody => ({
    venue: 'binance', state: 'active', revision: 0, latched: true, off_exchange_base: '1.5',
    custody_fee_base: '0.0003', dust_tolerance: '0.0003', dust_tolerance_source: 'derived',
    key_scope_attested: false, latched_since_ms: null, cross_check: null, cross_check_ms: null, ...overrides,
  })

  it('offers custody controls only once detection has initialized, in idle states', () => {
    expect(accumulationActions(snapshot())).not.toContain('set_custody_tolerance')
    expect(accumulationActions(snapshot())).not.toContain('reconcile_custody')
    expect(accumulationActions(snapshot())).not.toContain('attest_custody_key_scope')
    const latched = accumulationActions(snapshot({ custody: custodyRow() }))
    expect(latched).toContain('reconcile_custody')
    expect(latched).toContain('set_custody_tolerance')
    expect(latched).toContain('attest_custody_key_scope')
    // A recorded statement is not offered again.
    expect(accumulationActions(snapshot({ custody: custodyRow({ key_scope_attested: true }) }))).not.toContain('attest_custody_key_scope')
    // No latch and no mismatch: only the tolerance control is offered.
    const dust = accumulationActions(snapshot({ custody: custodyRow({ latched: false, state: 'dust_pending', off_exchange_base: '0.0002' }) }))
    expect(dust).not.toContain('reconcile_custody')
    expect(dust).not.toContain('acknowledge_custody_cross_check')
    expect(dust).toContain('set_custody_tolerance')
    // A cross-check mismatch offers the reconciliation even without a latch,
    // and the acceptance beside it.
    const mismatch = accumulationActions(snapshot({ custody: custodyRow({ latched: false, state: 'dust_pending', off_exchange_base: '0.0002', cross_check: 'venue_surplus' }) }))
    expect(mismatch).toContain('reconcile_custody')
    expect(mismatch).toContain('acknowledge_custody_cross_check')
    // The dry-run surface has no row: no custody control is offered.
    expect(accumulationActions(snapshot({ custody: { disabled: 'dry_run' } }))).not.toContain('attest_custody_key_scope')
    expect(accumulationActions(snapshot({ custody: { disabled: 'dry_run' } }))).not.toContain('set_custody_tolerance')
    // An in-flight close keeps the latch-release controls beside the sale
    // controls: they release the custody latch without touching the close.
    // The attestation stays an idle control.
    const closing = accumulationActions(snapshot({ state: 'closing', custody: custodyRow(), operations: [{ operation_id: 'close-1', action: 'close', status: 'pending', result_state: 'closing', result_revision: 12, reason: null }] }))
    expect(closing).toContain('retry_close')
    expect(closing).toContain('reconcile_custody')
    expect(closing).toContain('set_custody_tolerance')
    expect(closing).not.toContain('attest_custody_key_scope')
    // No standing mismatch while closing: nothing to accept.
    expect(closing).not.toContain('acknowledge_custody_cross_check')
    // A mismatch beside an in-flight close offers the acceptance too: the
    // stranded-sale case is exactly when the operator needs it.
    const closingMismatch = accumulationActions(snapshot({ state: 'closing', custody: custodyRow({ cross_check: 'venue_surplus' }), operations: [{ operation_id: 'close-1', action: 'close', status: 'pending', result_state: 'closing', result_revision: 12, reason: null }] }))
    expect(closingMismatch).toContain('acknowledge_custody_cross_check')
  })

  it('keeps the latch-release controls beside a pending partial sale', () => {
    // The backend admits the review-based custody commands beside a pending
    // partial sale; the dashboard must offer them there too - the stuck
    // sale is exactly the state where the operator needs them.
    const sale = { operation_id: 'sell-1', action: 'sell_partial', status: 'pending', result_state: 'selling_partial', result_revision: 12, reason: null }
    const partial = accumulationActions(snapshot({ state: 'selling_partial', custody: custodyRow(), operations: [sale] }))
    expect(partial).toContain('reconcile_custody')
    expect(partial).toContain('set_custody_tolerance')
    // The attestation and the exit controls stay out of the pending sale.
    expect(partial).not.toContain('attest_custody_key_scope')
    expect(partial).not.toContain('retry_close')
    // No standing mismatch: nothing to accept.
    expect(partial).not.toContain('acknowledge_custody_cross_check')
    // A mismatch beside the stuck partial sale offers the acceptance too.
    const partialMismatch = accumulationActions(snapshot({ state: 'selling_partial', custody: custodyRow({ cross_check: 'venue_surplus' }), operations: [sale] }))
    expect(partialMismatch).toContain('acknowledge_custody_cross_check')
    // Detection not initialized yet: nothing to offer.
    expect(accumulationActions(snapshot({ state: 'selling_partial', operations: [sale] }))).toEqual([])
  })

  it('shows the latch since time and the latest movement in the blocked banner', async () => {
    const since = Date.parse('2026-12-06T10:00:00Z')
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({
      custody: custodyRow({ latched_since_ms: since }),
      custody_movements: [
        { movement_id: 'reconciliation-1', txid: null, direction: 'out', status: 'final', amount: '1.5', fee: '0', internal: false, counted: true, cleared: false, reconciliation: true, observed_ms: since - 60000 },
        { movement_id: 'm2', txid: 'chain-tx-abc', direction: 'out', status: 'final', amount: '1.5', fee: '0.0003', internal: false, counted: true, cleared: false, reconciliation: false, observed_ms: since - 30000 },
      ],
    }))
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.text()).toContain('detected since')
    expect(wrapper.text()).toContain(new Date(since).toLocaleString())
    // The reconciliation marker has no txid: the latest venue movement wins.
    expect(wrapper.text()).toContain('last move chain-tx-abc')
    wrapper.unmount()
  })

  it('picks the latest movement by venue time, not append order', async () => {
    // The projection concatenates every withdrawal before every deposit
    // regardless of the venue timestamps: an older deposit sits after a
    // newer withdrawal in the list, so the latest movement is the max
    // observed_ms, never the last appended entry.
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({
      custody: custodyRow(),
      custody_movements: [
        { movement_id: 'm-withdraw', txid: 'chain-tx-newer', direction: 'out', status: 'final', amount: '1.5', fee: '0.0003', internal: false, counted: true, cleared: false, reconciliation: false, observed_ms: 2_000_000 },
        { movement_id: 'm-deposit', txid: 'chain-tx-older', direction: 'in', status: 'final', amount: '1', fee: '0', internal: false, counted: true, cleared: false, reconciliation: false, observed_ms: 1_000_000 },
      ],
    }))
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.text()).toContain('last move chain-tx-newer')
    expect(wrapper.text()).not.toContain('chain-tx-older')
    wrapper.unmount()
  })

  it('states that custody detection is disabled in dry run, with or without stale evidence', async () => {
    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ custody: { disabled: 'dry_run' } }))
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.text()).toContain('Custody detection is disabled (dry run)')
    expect(wrapper.text()).not.toContain('The sell leg is blocked')
    wrapper.unmount()

    api.fetchAccumulationDetail.mockResolvedValue(snapshot({ custody: custodyRow({ disabled: 'dry_run' }) }))
    const stale = mount(AccumulationPanel)
    await flushPromises()
    expect(stale.text()).toContain('Custody detection is disabled (dry run)')
    // The stale latch evidence stays visible alongside the note.
    expect(stale.text()).toContain('The sell leg is blocked')
    stale.unmount()
  })

  it('records the key-scope attestation only after the explicit statement', async () => {
    const row = snapshot({ custody: custodyRow() })
    api.fetchAccumulationDetail.mockResolvedValue(row)
    const { panel } = harness()
    await flushPromises()
    panel.prepare('attest_custody_key_scope')
    expect(panel.draft.value).toBeNull()
    panel.custodyAttestation.value = true
    panel.prepare('attest_custody_key_scope')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(panel.draft.value).toMatchObject({ action: 'attest_custody_key_scope', expected_revision: 12 })
    await panel.submit()
    expect(api.sendAccumulationCommand).toHaveBeenCalledTimes(1)
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ symbol: 'BTC/USDC', action: 'attest_custody_key_scope' })
    expect(api.sendAccumulationCommand.mock.calls[0][0]).not.toHaveProperty('off_exchange_base')
    expect(api.sendAccumulationCommand.mock.calls[0][0]).not.toHaveProperty('dust_tolerance')
  })

  it('surfaces the blocked sell leg and reviews a custody reconciliation', async () => {
    const row = snapshot({ custody: custodyRow() })
    api.fetchAccumulationDetail.mockResolvedValue(row)
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.text()).toContain('1.5 BTC sits off-exchange beyond the 0.0003 BTC tolerance')
    expect(wrapper.text()).toContain('The sell leg is blocked')
    expect(wrapper.text()).not.toContain('Custody cross-check')
    const reconciliation = wrapper.findAll('details').find(details => details.text().includes('Custody reconciliation'))
    expect(reconciliation, 'reconciliation section').toBeDefined()
    wrapper.unmount()

    api.fetchAccumulationDetail.mockResolvedValue(row)
    const { panel } = harness()
    await flushPromises()
    panel.prepare('reconcile_custody')
    expect(panel.draft.value).toBeNull()
    panel.custodyReconciliation.value = '0.5'
    panel.prepare('reconcile_custody')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    // The declaration commits over the reviewed row: the row's revision
    // travels with the command.
    expect(panel.draft.value).toMatchObject({ action: 'reconcile_custody', off_exchange_base: '0.5', expected_revision: 12, custody_revision: 0 })
    await panel.submit()
    expect(api.sendAccumulationCommand).toHaveBeenCalledTimes(1)
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ symbol: 'BTC/USDC', action: 'reconcile_custody', off_exchange_base: '0.5', custody_revision: 0 })
  })

  it('surfaces the cross-check mismatch and reviews a custody tolerance override', async () => {
    const row = snapshot({ custody: custodyRow({ latched: false, state: 'dust_pending', off_exchange_base: '0.0002', cross_check: 'venue_surplus', dust_tolerance_source: 'operator', dust_tolerance: '2' }) })
    api.fetchAccumulationDetail.mockResolvedValue(row)
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.text()).toContain('Custody cross-check')
    expect(wrapper.text()).toContain('more base on the exchange than the ledger expects')
    expect(wrapper.text()).not.toContain('The sell leg is blocked')
    wrapper.unmount()

    api.fetchAccumulationDetail.mockResolvedValue(row)
    const { panel } = harness()
    await flushPromises()
    panel.custodyTolerance.value = '0'
    panel.prepare('set_custody_tolerance')
    expect(panel.draft.value).toBeNull()
    panel.custodyTolerance.value = '3.5'
    panel.prepare('set_custody_tolerance')
    expect(panel.draft.value).toMatchObject({ action: 'set_custody_tolerance', dust_tolerance: '3.5', expected_revision: 12, custody_revision: 0 })
    await panel.submit()
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ symbol: 'BTC/USDC', action: 'set_custody_tolerance', dust_tolerance: '3.5', custody_revision: 0 })
  })

  it('keeps the cross-check banner visible while the latch holds, and reviews an acceptance', async () => {
    // The stranded-sale case: the latch blocks the sell leg and the
    // mismatch explains why; both must be visible at once.
    const row = snapshot({ custody: custodyRow({ cross_check: 'venue_surplus', cross_check_ms: 9000 }) })
    api.fetchAccumulationDetail.mockResolvedValue(row)
    const wrapper = mount(AccumulationPanel)
    await flushPromises()
    expect(wrapper.text()).toContain('The sell leg is blocked')
    expect(wrapper.text()).toContain('Custody cross-check')
    expect(wrapper.text()).not.toContain('acknowledged')
    wrapper.unmount()

    // An accepted mismatch states that the repeated alert is paused.
    api.fetchAccumulationDetail.mockResolvedValue(
      snapshot({ custody: custodyRow({ cross_check: 'venue_surplus', cross_check_acknowledged_ms: 1234 }) }),
    )
    const acknowledged = mount(AccumulationPanel)
    await flushPromises()
    expect(acknowledged.text()).toContain('Custody cross-check')
    expect(acknowledged.text()).toContain('acknowledged')
    acknowledged.unmount()

    api.fetchAccumulationDetail.mockResolvedValue(row)
    const { panel } = harness()
    await flushPromises()
    panel.prepare('acknowledge_custody_cross_check')
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(panel.draft.value).toMatchObject({ action: 'acknowledge_custody_cross_check', expected_revision: 12 })
    await panel.submit()
    expect(api.sendAccumulationCommand).toHaveBeenCalledTimes(1)
    // The acceptance confirms the exact mismatch the operator reviewed:
    // the kind, its timestamp and the row revision all travel with it.
    expect(api.sendAccumulationCommand.mock.calls[0][0]).toMatchObject({ symbol: 'BTC/USDC', action: 'acknowledge_custody_cross_check', custody_revision: 0, cross_check: 'venue_surplus', cross_check_ms: 9000 })
    expect(api.sendAccumulationCommand.mock.calls[0][0]).not.toHaveProperty('off_exchange_base')
    expect(api.sendAccumulationCommand.mock.calls[0][0]).not.toHaveProperty('dust_tolerance')
  })

  it('does not prepare an acceptance from an incomplete mismatch view', async () => {
    // The kind without its timestamp is not a complete review: the
    // acceptance must not be drafted over a view it cannot name exactly.
    const row = snapshot({ custody: custodyRow({ cross_check: 'venue_surplus', cross_check_ms: null }) })
    api.fetchAccumulationDetail.mockResolvedValue(row)
    const { panel } = harness()
    await flushPromises()
    panel.prepare('acknowledge_custody_cross_check')
    expect(panel.draft.value).toBeNull()
    expect(api.sendAccumulationCommand).not.toHaveBeenCalled()
    expect(panel.error.value).toContain('no standing cross-check mismatch')
  })

})


it('renders CSV purchase evidence in the existing timeline before the native accumulation order', () => {
  const history = mount(AccumulationOrderTimeline, { props: {
    detail: null, dealId: 'current',
    declarations: [{ key: 'csv-1', deal_id: 'current', symbol: 'BTC/USDC', timestamp: '1000', price: '81.123456789123456789', amount: '0.01227109', ordersize: '1000.139592', fees: {}, fees_known: false, provenance: 'csv_declaration' }],
    executions: [{ id: 1, deal_id: 'current', symbol: 'BTC/USDC', side: 'buy', role: 'accumulation_buy', timestamp: '2000', price: 80, amount: 0.01, ordersize: 0.8, fee: 0, metadata_json: '{"accumulation":{"operation_id":"native"}}' }],
  } })
  expect(history.text()).toContain('Base order · CSV')
  expect(history.text()).toContain('Accumulation order 1')
  expect(history.text()).toContain('Price: 81.123456789123456789')
  expect(history.text()).not.toContain('Current holding')
  expect(history.findAll('button')).toHaveLength(0)
})


it('reloads CSV chart context on a new deal and ignores a late older history response', async () => {
  const apiClient = await import('../src/api/client')
  const { default: ExpandedRow } = await import('../src/components/OpenTradeExpandedRow.vue')
  let finishOld!: (value: any) => void
  const oldResponse = new Promise(resolve => { finishOld = resolve })
  const declaration = { key: 'csv-new', deal_id: 'new', symbol: 'BTC/USDC', timestamp: '1000', price: '81.123456789', amount: '0.1', ordersize: '8.1123456789', fees: {}, fees_known: false, provenance: 'csv_declaration' }
  const history = vi.spyOn(apiClient, 'fetchJson').mockImplementationOnce(() => oldResponse as any).mockResolvedValueOnce({ result: [], declared_purchases: [declaration], declaration_status: 'available' })
  api.fetchAccumulationDetail.mockResolvedValue(snapshot())
  const Chart = defineComponent({ props: ['startTimestamp', 'markers'], template: '<div class="chart-context" />' })
  const rowData = { symbol: 'BTC/USDC', lifecycle_mode: 'accumulation', deal_id: 'old', tp_price: 0, precision: 2 }
  const wrapper = mount(ExpandedRow, { props: { rowData, minTimeframe: { timerange: '60min', seconds: 3600 } }, global: { stubs: { TradeReplayChart: Chart, AccumulationTradeStatus: true, AccumulationOutlook: true } } })
  try {
    await wrapper.setProps({ rowData: { ...rowData, deal_id: 'new' } })
    await flushPromises()
    expect(wrapper.text()).toContain('Base order · CSV')
    expect(wrapper.getComponent(Chart).props('startTimestamp')).toBe('1000')
    expect(wrapper.getComponent(Chart).props('markers')).toEqual([expect.objectContaining({ timestamp: '1000', text: 'Buy · CSV' })])
    finishOld({ result: [], declared_purchases: [{ ...declaration, key: 'csv-old', deal_id: 'old', timestamp: '1' }], declaration_status: 'available' })
    await flushPromises()
    expect(wrapper.getComponent(Chart).props('startTimestamp')).toBe('1000')
    expect(wrapper.text()).not.toContain('Loading order history')
    expect(history).toHaveBeenCalledWith('/trades/executions/new')

    history.mockResolvedValueOnce({ result: [{ id: 1, deal_id: 'new', symbol: 'BTC/USDC', side: 'buy', role: 'accumulation_buy', timestamp: '2000', price: 80, amount: 0.01, ordersize: 0.8, fee: 0, metadata_json: '{"accumulation":{"operation_id":"pushed-buy"}}' }], declared_purchases: [declaration], declaration_status: 'available' })
    const pushed = snapshot({ revision: 13, orders: [{ checkpoint_id: 1, placement_operation_id: 'pushed-buy', deal_id: 'new', side: 'buy', filled_quantity: '0.01', quote_cost: '0.8', fees: {}, fees_complete: true, terminal: true, updated_at: '2026-10-24T18:00:00Z', inventory_at_update: null }] })
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [pushed], next_after: null }, detail: pushed }) })
    await flushPromises()
    expect(wrapper.text()).toContain('Accumulation order 1')
    expect(wrapper.text()).toContain('Price: 80')
    expect(wrapper.getComponent(Chart).props('markers')).toHaveLength(2)
    const requests = history.mock.calls.length
    // Status-only pushes do not reload order history or introduce polling.
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [pushed], next_after: null }, detail: { ...pushed, revision: 14 } }) })
    await flushPromises()
    expect(history.mock.calls).toHaveLength(requests)
  } finally {
    wrapper.unmount()
    history.mockRestore()
  }
})

it('reuses a freshly loaded page on route reactivation, reconnecting the stream', async () => {
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockResolvedValue({ activations: [], next_after: null })
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(null)
  api.accumulationErrorStatus.mockReturnValue(500)
  live.ctl = null

  let now = Date.now()
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)
  const Host = defineComponent({ setup() { useAccumulationPanel(); return () => null } })
  const active = ref(true)
  const Blank = defineComponent({ name: 'Blank', template: '<div class="blank" />' })
  const wrapper = mount(
    defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (active.value ? h(Host) : h(Blank)) })
      },
    }),
  )
  try {
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    // The initial page load connected the live stream.
    expect(live.ctl.open).toHaveBeenCalledTimes(1)

    // Leaving the route deactivates the cached view (closing the stream);
    // returning within the window must not refetch the page, but the
    // stream has to come back.
    active.value = false
    await nextTick()
    active.value = true
    await nextTick()
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    expect(live.ctl.open).toHaveBeenCalledTimes(2)
    expect(live.ctl.status.value).toBe('OPEN')

    // Once the window elapses, the same reactivation refetches.
    now += 31_000
    active.value = false
    await nextTick()
    active.value = true
    await nextTick()
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(2)
  } finally {
    nowSpy.mockRestore()
    wrapper.unmount()
  }
})

// Value: protects=an in-window reactivation after a successful load that
// reported stream_available=false refetches the page (with no stream there
// is no snapshot to restore freshness; skipping would leave the panel
// stale with its actions disabled);
// fails_when=the skip path fires for the no-stream load, the stream
// reconnect is a no-op, and fresh stays false until the window elapses or
// the user clicks Refresh status;
// why_new=the in-window skip test only covers loads with a live stream;
// on origin/main the no-stream case self-healed because reactivation
// always refetched;
// seam=none; no_claim=real network timing (the API uses controlled
// promises).
it('refetches the accumulation page on in-window reactivation when the page load reported no stream', async () => {
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockResolvedValue({ activations: [], next_after: null, stream_available: false })
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(null)
  api.accumulationErrorStatus.mockReturnValue(500)
  live.ctl = null

  let now = Date.now()
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)
  const Host = defineComponent({ setup() { useAccumulationPanel(); return () => null } })
  const active = ref(true)
  const Blank = defineComponent({ name: 'Blank', template: '<div class="blank" />' })
  const wrapper = mount(
    defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (active.value ? h(Host) : h(Blank)) })
      },
    }),
  )
  try {
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    // No stream was reported, so none is connected.
    expect(live.ctl.open).not.toHaveBeenCalled()

    // Reactivating inside the window must still load a page: without the
    // stream there is nothing to restore freshness.
    active.value = false
    await nextTick()
    active.value = true
    await nextTick()
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(2)
  } finally {
    nowSpy.mockRestore()
    wrapper.unmount()
  }
})

// Value: protects=an in-window reactivation after the panel lost
// availability (a 503 detail fetch sets available=false while the
// successful page load still stamped the window) refetches the page;
// with the panel unavailable the stream cannot be reconnected either, so
// skipping would leave it stale with its actions disabled;
// fails_when=the skip path fires while available=false, connectStream()
// early-returns, and the panel stays unavailable until the 30-second
// window elapses or the user clicks Refresh status;
// why_new=the skip guard was introduced on this branch (origin/main
// refetched on every reactivation, auto-retrying this state); the
// no-stream sibling test covers the page-level flag, not a post-load
// availability loss;
// seam=none; no_claim=real network timing (the API uses controlled
// promises).
it('refetches the accumulation page on in-window reactivation after the panel lost availability', async () => {
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockResolvedValue({ activations: [{ symbol: 'BTC/USDC' }], next_after: null })
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(null)
  api.fetchAccumulationDetail.mockRejectedValueOnce(new Error('detail failed'))
  api.accumulationErrorStatus.mockReturnValueOnce(503)
  live.ctl = null

  let panel!: ReturnType<typeof useAccumulationPanel>
  let now = Date.now()
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)
  const Host = defineComponent({ setup() { panel = useAccumulationPanel(); return () => null } })
  const active = ref(true)
  const Blank = defineComponent({ name: 'Blank', template: '<div class="blank" />' })
  const wrapper = mount(
    defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (active.value ? h(Host) : h(Blank)) })
      },
    }),
  )
  try {
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    // The successful page load stamped the window, but the 503 detail
    // fetch left the panel unavailable, so no stream is connected.
    expect(panel.available.value).toBe(false)
    expect(live.ctl.open).not.toHaveBeenCalled()

    // Reactivating inside the window must still load a page: with the
    // panel unavailable nothing can restore freshness.
    active.value = false
    await nextTick()
    active.value = true
    await nextTick()
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(2)
  } finally {
    nowSpy.mockRestore()
    wrapper.unmount()
  }
})

// Value: protects=a multi-page view (the loaded page has a further page)
// refetches on in-window reactivation instead of skipping: the stream
// snapshot only describes the first page, so later pages and removed rows
// would otherwise stay stale until the window elapses;
// fails_when=a regression skips the multi-page view and repeated short
// round trips never repair the later pages;
// why_new=the in-window skip tests only cover complete (single-page)
// loads; seam=none; no_claim=real network timing (the API uses controlled
// promises).
it('refetches the accumulation page on in-window reactivation when the page has a further page', async () => {
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockResolvedValue({ activations: [{ symbol: 'BTC/USDC' }, { symbol: 'ETH/USDC' }], next_after: 'page-2' })
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(snapshot())
  live.ctl = null

  let panel!: ReturnType<typeof useAccumulationPanel>
  const now = Date.now()
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)
  const Host = defineComponent({ setup() { panel = useAccumulationPanel(); return () => null } })
  const active = ref(true)
  const Blank = defineComponent({ name: 'Blank', template: '<div class="blank" />' })
  const wrapper = mount(
    defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (active.value ? h(Host) : h(Blank)) })
      },
    }),
  )
  try {
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    expect(panel.next.value).toBe('page-2')

    // A multi-page view cannot be skipped: the reactivation refetches.
    active.value = false
    await nextTick()
    active.value = true
    await nextTick()
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(2)
  } finally {
    nowSpy.mockRestore()
    wrapper.unmount()
  }
})

// Value: protects=a complete view (no further page) reconciles its rows
// against the stream snapshot: a holding that disappeared while the panel
// was away comes off the page and its selection is dropped, instead of
// staying visible;
// fails_when=a regression keeps merging the snapshot into the cached rows
// and the removed row stays visible after the round trip;
// why_new=the in-window skip tests assert the refetch/skip decision but
// not the row merge against a shrunken page; seam=none; no_claim=real
// network timing (the API and the stream use controlled promises).
it('drops a row that disappeared while away when the loaded page is complete', async () => {
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockResolvedValue({ activations: [{ symbol: 'BTC/USDC' }], next_after: null })
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(snapshot())
  live.ctl = null

  let panel!: ReturnType<typeof useAccumulationPanel>
  const now = Date.now()
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)
  const Host = defineComponent({ setup() { panel = useAccumulationPanel(); return () => null } })
  const active = ref(true)
  const Blank = defineComponent({ name: 'Blank', template: '<div class="blank" />' })
  const wrapper = mount(
    defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (active.value ? h(Host) : h(Blank)) })
      },
    }),
  )
  try {
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    expect(panel.rows.value.map(row => row.symbol)).toEqual(['BTC/USDC'])

    // The complete view is skipped on in-window reactivation; the stream
    // reconnects instead of refetching.
    active.value = false
    await nextTick()
    active.value = true
    await nextTick()
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    expect(live.ctl.open).toHaveBeenCalled()

    // While away the holding disappeared: the snapshot carries the empty
    // page and no detail for the (now gone) selection.
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [], next_after: null, portfolio: null }, detail: null }) })
    await flushPromises()
    expect(panel.rows.value).toEqual([])
    expect(panel.selected.value).toBeNull()
  } finally {
    nowSpy.mockRestore()
    wrapper.unmount()
  }
})

// Value: protects=when the stream reconnect after a skipped reactivation
// cannot deliver a snapshot (blocked or failed WebSocket), the panel falls
// back to the HTTP refetch instead of staying stale until the 30-second
// window elapses;
// fails_when=a regression drops the fallback timer and the panel stays
// disabled (actions off) for the whole window even though HTTP works;
// why_new=the in-window skip tests assume the snapshot arrives or cover
// the no-skip path; seam=none; no_claim=real timer scheduling (the
// fallback is a real 3-second setTimeout; the API uses controlled
// promises).
it('falls back to the HTTP refetch when the stream reconnect delivers no snapshot', async () => {
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockResolvedValue({ activations: [{ symbol: 'BTC/USDC' }], next_after: null })
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(snapshot())
  live.ctl = null

  let panel!: ReturnType<typeof useAccumulationPanel>
  const now = Date.now()
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)
  const Host = defineComponent({ setup() { panel = useAccumulationPanel(); return () => null } })
  const active = ref(true)
  const Blank = defineComponent({ name: 'Blank', template: '<div class="blank" />' })
  const wrapper = mount(
    defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (active.value ? h(Host) : h(Blank)) })
      },
    }),
  )
  try {
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)

    // The in-window round trip skips the refetch and only reconnects the
    // (faked, snapshotless) stream.
    active.value = false
    await nextTick()
    active.value = true
    await nextTick()
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    expect(live.ctl.open).toHaveBeenCalledTimes(2)

    // No snapshot arrives; after the reconnect fallback elapses the panel
    // refetches over HTTP.
    await vi.waitFor(() => expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(2), { timeout: 6000, interval: 100 })
  } finally {
    nowSpy.mockRestore()
    wrapper.unmount()
  }
})

// Value: protects=a fully loaded multi-page view (every page already in, so
// next is null while the rows span more than one page) keeps its
// later-page rows when a stream snapshot arrives: the page-1 snapshot
// merges instead of replacing, so holdings beyond the first page do not
// silently come off the panel;
// fails_when=a regression treats next===null as a complete view and the
// snapshot replaces the rows with its first page, dropping the rest;
// why_new=the skip-window and reconcile tests only use single-page views;
// seam=none; no_claim=real network timing (the API and the stream use
// controlled promises).
it('keeps later-page rows when a stream snapshot arrives on a fully loaded view', async () => {
  const page1 = Array.from({ length: 25 }, (_, i) => ({ symbol: `S${i}/USDC` }))
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockImplementation((after?: string) =>
    Promise.resolve(after
      ? { activations: [{ symbol: 'ZZZ/USDC' }], next_after: null, portfolio: null }
      : { activations: page1, next_after: 'p2', portfolio: null }),
  )
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(snapshot({ symbol: 'S0/USDC' }))
  live.ctl = null

  let panel!: ReturnType<typeof useAccumulationPanel>
  const now = Date.now()
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)
  const Host = defineComponent({ setup() { panel = useAccumulationPanel(); return () => null } })
  const wrapper = mount(Host)
  try {
    await flushPromises()
    // Load the second page: the view is fully loaded, rows span two pages
    // while next is null.
    await panel.loadPage(true)
    await flushPromises()
    expect(panel.rows.value).toHaveLength(26)
    expect(panel.next.value).toBeNull()

    // A stream snapshot carrying only the first page must merge, not
    // replace: the later-page row stays on the panel.
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: page1, next_after: 'p2', portfolio: null }, detail: snapshot({ symbol: 'S0/USDC' }) }) })
    await flushPromises()
    expect(panel.rows.value).toHaveLength(26)
    expect(panel.rows.value.some(row => row.symbol === 'ZZZ/USDC')).toBe(true)
  } finally {
    nowSpy.mockRestore()
    wrapper.unmount()
  }
})

// Value: protects=a selection whose activation disappeared while the panel
// was away (the branch's target scenario) recovers: after the rows
// reconcile, the stream reconnects unbound so the server re-binds the
// first surviving row, whose detail arrives with the next snapshot — the
// panel ends with a usable selection, not an unexplained empty detail
// pane with disabled actions;
// fails_when=a regression stays bound to the vanished symbol and every
// later snapshot keeps arriving with no detail, so only a manual click
// recovers the panel;
// why_new=the reconcile test covers rows and selection clearing but not the
// recovery of a usable selection afterwards; seam=none; no_claim=real timer
// scheduling (the API and the stream use controlled promises).
it('re-binds the first surviving row after the selected activation disappears while away', async () => {
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockResolvedValue({ activations: [{ symbol: 'BTC/USDC' }, { symbol: 'ETH/USDC' }], next_after: null })
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(snapshot())
  live.ctl = null
  live.openUrls.length = 0

  let panel!: ReturnType<typeof useAccumulationPanel>
  const now = Date.now()
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)
  const Host = defineComponent({ setup() { panel = useAccumulationPanel(); return () => null } })
  const active = ref(true)
  const Blank = defineComponent({ name: 'Blank', template: '<div class="blank" />' })
  const wrapper = mount(
    defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (active.value ? h(Host) : h(Blank)) })
      },
    }),
  )
  try {
    await flushPromises()
    expect(panel.selected.value).toBe('BTC/USDC')

    // The in-window round trip skips the refetch and reconnects the stream
    // bound to the selection.
    active.value = false
    await nextTick()
    active.value = true
    await nextTick()
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    expect(live.openUrls.at(-1)).toContain('symbol=BTC%2FUSDC')

    // While away the selection disappeared: the snapshot carries the
    // surviving page and no detail for the (now gone) selection.
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [{ symbol: 'ETH/USDC' }], next_after: null, portfolio: null }, detail: null }) })
    await flushPromises()
    expect(panel.rows.value.map(row => row.symbol)).toEqual(['ETH/USDC'])
    expect(panel.selected.value).toBeNull()
    // The stream was reconnected without the vanished symbol so the server
    // can bind a surviving row.
    expect(live.openUrls.at(-1)).not.toContain('symbol=')

    // The server's re-bound first row arrives with its detail: the panel
    // recovers a usable selection without operator input.
    live.options.onMessage(live.socket, { data: JSON.stringify({ type: 'snapshot', page: { activations: [{ symbol: 'ETH/USDC' }], next_after: null, portfolio: null }, detail: snapshot({ symbol: 'ETH/USDC' }) }) })
    await flushPromises()
    expect(panel.selected.value).toBe('ETH/USDC')
    expect(panel.detail.value?.symbol).toBe('ETH/USDC')
    expect(panel.fresh.value).toBe(true)
  } finally {
    nowSpy.mockRestore()
    wrapper.unmount()
  }
})

// Value: protects=reactivation inside the 30-second window still starts a
// new page load when the previous request was interrupted by deactivation
// (an aborted load must not start the skip window);
// fails_when=lastPageLoadAt is recorded when the request starts or on
// abort, leaving the panel without a page after a menu round trip;
// why_new=the completed-load reactivation test cannot observe an aborted
// load, and the visibility tests always refetch regardless of the window;
// seam=none; no_claim=real network timing (the API uses controlled promises).
it('refetches the accumulation page on reactivation when the previous load was interrupted', async () => {
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockImplementationOnce(() => new Promise(() => {}))
    .mockResolvedValueOnce({ activations: [], next_after: null })
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(null)
  live.ctl = null

  const Host = defineComponent({ setup() { useAccumulationPanel(); return () => null } })
  const active = ref(true)
  const Blank = defineComponent({ name: 'Blank', template: '<div class="blank" />' })
  const wrapper = mount(
    defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (active.value ? h(Host) : h(Blank)) })
      },
    }),
  )
  try {
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)

    // Deactivation aborts the in-flight request; its response never lands.
    active.value = false
    await nextTick()
    // Reactivation inside the skip window must still load a page.
    active.value = true
    await nextTick()
    await flushPromises()

    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(2)
  } finally {
    wrapper.unmount()
  }
})

// Value: protects=a one-off page-load failure self-heals on the next route
// reactivation inside the 30-second window (a failed load is not a loaded
// page, so it must not start the skip window);
// fails_when=reactivation inside the window reuses the failed state without
// refetching, leaving the error on screen until the window elapses or the
// tab visibility changes;
// why_new=REGRESSION (branch-introduced, fixed pre-landing): a
// completion stamp left in loadPage's finally block would record failed
// loads too, and the new skip path would swallow the retry that every
// reactivation issued; red against that intermediate implementation,
// green at HEAD (no skip path) and after the success-only stamp fix;
// seam=none; no_claim=real network timing (the API uses a controlled
// rejection).
it('refetches the accumulation page on reactivation after a failed load', async () => {
  api.fetchAccumulationPage.mockReset()
  api.fetchAccumulationPage.mockRejectedValueOnce(new Error('transient failure'))
  api.fetchAccumulationStrategies.mockReset()
  api.fetchAccumulationStrategies.mockResolvedValue({ versions: [], next_after_id: null })
  api.fetchAccumulationDetail.mockReset()
  api.fetchAccumulationDetail.mockResolvedValue(null)
  live.ctl = null

  let panel!: ReturnType<typeof useAccumulationPanel>
  const Host = defineComponent({ setup() { panel = useAccumulationPanel(); return () => null } })
  const active = ref(true)
  const Blank = defineComponent({ name: 'Blank', template: '<div class="blank" />' })
  const wrapper = mount(
    defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (active.value ? h(Host) : h(Blank)) })
      },
    }),
  )
  try {
    await flushPromises()
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(1)
    expect(panel.error.value).not.toBe('')

    // Leaving and returning within the window after the failure.
    active.value = false
    await nextTick()
    active.value = true
    await nextTick()
    await flushPromises()

    // The failed load must not suppress the retry.
    expect(api.fetchAccumulationPage).toHaveBeenCalledTimes(2)
  } finally {
    wrapper.unmount()
  }
})
