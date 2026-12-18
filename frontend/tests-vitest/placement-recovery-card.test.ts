import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import PlacementRecoveryCard from '../src/components/PlacementRecoveryCard.vue'
import {
    signalManualOrderRecoveryRefresh,
    useManualOrderNoticeRefreshToken,
} from '../src/helpers/manualOrderRecoverySignal'

const api = vi.hoisted(() => ({
  fetchPlacementRecoveryIntents: vi.fn(),
  repairPlacementIntent: vi.fn(),
  dismissPlacementIntent: vi.fn(),
  placementRecoveryError: (error: unknown) => {
    if (error && typeof error === 'object' && 'status' in error && 'message' in error) {
      return String((error as { message: unknown }).message)
    }
    return error instanceof Error ? error.message : String(error)
  },
}))
vi.mock('../src/api/placementRecovery', () => api)

function intent(overrides: Record<string, unknown> = {}) {
  return {
    operation_id: 'limit_sell-abc123',
    symbol: 'BTC/USDC',
    action: 'limit_sell',
    side: 'sell',
    order_type: 'limit',
    state: 'quarantined',
    exchange_name: 'binance',
    reason_code: 'reconciliation_account_scope_unverified',
    error_message: 'Order account/environment does not match verified server configuration.',
    exchange_order_id: '7788',
    client_order_id: 'mw-test-identity',
    has_lookup_identity: true,
    limit_price: 0.2,
    amount: 0.6,
    requested_quote: 120,
    route: 'classic_dca',
    created_at: '2026-11-07T12:00:00Z',
    completed_at: null,
    ...overrides,
  }
}

function render() {
  const wrapper = mount(PlacementRecoveryCard)
  return wrapper
}

async function settle() {
  await flushPromises()
}

function axiosError(status: number, message: string) {
  const error = new Error(message)
  return { ...error, status, message }
}

describe('placement recovery card', () => {
  afterEach(() => {
    vi.clearAllMocks()
  })

  it('does not offer classic DCA actions for accumulation or blocked ownership', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({
      intents: [intent({ route: 'accumulation' }), intent({ operation_id: 'blocked', route: 'blocked' })],
    })
    const wrapper = render()
    await settle()
    expect(wrapper.text()).toContain('Use the accumulation recovery controls')
    expect(wrapper.findAll('button').some((button) => button.text() === 'Repair')).toBe(false)
    expect(wrapper.findAll('button').some((button) => button.text() === 'Dismiss…')).toBe(false)
  })

  it('stays hidden when no placement intent blocks startup', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ intents: [] })
    const wrapper = render()
    await settle()
    expect(wrapper.find('section').exists()).toBe(false)
    expect(api.fetchPlacementRecoveryIntents).toHaveBeenCalledTimes(1)
  })

  it('surfaces a load failure instead of hiding the gate state', async () => {
    api.fetchPlacementRecoveryIntents.mockRejectedValue(axiosError(500, 'boom'))
    const wrapper = render()
    await settle()
    expect(wrapper.find('section').exists()).toBe(true)
    expect(wrapper.find('[role="alert"]').text()).toContain('Could not load quarantined placements')
    expect(wrapper.text()).toContain('boom')
  })

  it('offers a retry and unknown-status state when the list cannot be loaded', async () => {
    let attempts = 0
    api.fetchPlacementRecoveryIntents.mockImplementation(() => {
      attempts += 1
      if (attempts === 1) {
        return Promise.reject(axiosError(500, 'boom'))
      }
      return Promise.resolve({ intents: [intent()], recovery_mode: 'placement' })
    })
    const wrapper = render()
    await settle()

    expect(wrapper.text()).toContain('Status unknown')
    expect(wrapper.text()).not.toContain('Startup gate closed')
    expect(wrapper.text()).not.toContain('placement intents are blocking')

    const retry = wrapper.findAll('button').find((button) => button.text() === 'Retry')!
    await retry.trigger('click')
    await settle()

    expect(api.fetchPlacementRecoveryIntents).toHaveBeenCalledTimes(2)
    expect(wrapper.text()).toContain('Startup gate closed')
    expect(wrapper.text()).toContain('1 placement intent is blocking startup')
  })

  it('describes every quarantined intent with its exchange details', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({
      recovery_mode: 'placement',
      intents: [
        intent(),
        intent({
          operation_id: 'restored-1',
          symbol: 'SOL/USDC',
          action: 'buy',
          side: 'buy',
          state: 'restored_quarantined',
          reason_code: 'portable_restore_quarantine',
          error_message: null,
          exchange_order_id: null,
          has_lookup_identity: false,
          limit_price: null,
          amount: null,
          requested_quote: null,
        }),
      ],
    })
    const wrapper = render()
    await settle()

    expect(wrapper.text()).toContain('2 placement intents are blocking startup')
    expect(wrapper.text()).toContain('Limit sell 0.6 BTC @ 0.2 USDC')
    expect(wrapper.text()).toContain('Order account/environment does not match verified server configuration.')
    expect(wrapper.text()).toContain('Quarantined')
    expect(wrapper.text()).toContain('Restored quarantined')
    expect(wrapper.text()).toContain('no exchange order identity')
    // Falls back to the reason code when no operator-facing message exists.
    expect(wrapper.text()).toContain('portable_restore_quarantine')
    expect(wrapper.findAll('button').some((button) => button.text() === 'Repair')).toBe(true)
    expect(wrapper.findAll('button').some((button) => button.text() === 'Dismiss…')).toBe(true)
  })

  it('shows the received order identity and full numeric precision', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({
      intents: [intent({ amount: 123456789, limit_price: 0.000123456789, exchange_order_id: 'order-123' })],
    })
    const wrapper = render()
    await settle()
    expect(wrapper.text()).toContain('123456789 BTC @ 0.000123456789 USDC')
    expect(wrapper.text()).toContain('Exchange order ID: order-123')
  })

  it('shows the client order ID when exchange identity is unavailable', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({
      intents: [intent({ exchange_order_id: null, client_order_id: 'client-only' })],
    })
    const wrapper = render()
    await settle()
    expect(wrapper.text()).toContain('Client order ID: client-only')
  })

  it('applies a completed repair result and hides the actions for that intent', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ recovery_mode: 'placement', intents: [intent(), intent({ operation_id: 'limit_sell-2nd' })] })
    api.repairPlacementIntent.mockResolvedValue({
      operation_id: 'limit_sell-abc123',
      status: 'completed',
      state: 'completed',
      message: 'Exchange fill evidence was applied and the trade finalized.',
    })
    const wrapper = render()
    await settle()
    expect(wrapper.text()).toContain('2 placement intents are blocking startup')

    const repairButtons = wrapper.findAll('button').filter((button) => button.text() === 'Repair')
    await repairButtons[0].trigger('click')
    await settle()

    expect(api.repairPlacementIntent).toHaveBeenCalledWith('limit_sell-abc123')
    expect(wrapper.text()).toContain('Resolved')
    expect(wrapper.text()).toContain('Exchange fill evidence was applied and the trade finalized.')
    expect(wrapper.text()).toContain('1 placement intent is blocking startup')
    // The untouched intent keeps its actions.
    expect(wrapper.findAll('button').filter((button) => button.text() === 'Repair')).toHaveLength(1)
  })

  it('keeps the actions after an inconclusive repair', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ recovery_mode: 'placement', intents: [intent()] })
    api.repairPlacementIntent.mockResolvedValue({
      operation_id: 'limit_sell-abc123',
      status: 'unchanged',
      state: 'quarantined',
      message: 'The exchange lookup is inconclusive (no status). Retry when the exchange is reachable.',
    })
    const wrapper = render()
    await settle()

    const repair = wrapper.findAll('button').find((button) => button.text() === 'Repair')!
    await repair.trigger('click')
    await settle()

    expect(wrapper.text()).toContain('Still quarantined')
    expect(wrapper.text()).toContain('The exchange lookup is inconclusive')
    expect(wrapper.text()).toContain('1 placement intent is blocking startup')
    expect(wrapper.findAll('button').some((button) => button.text() === 'Repair')).toBe(true)
  })

  it('shows the backend error when repair is rejected', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ intents: [intent()] })
    api.repairPlacementIntent.mockRejectedValue(axiosError(409, 'Placement limit_sell-abc123 is in state completed, not quarantined.'))
    const wrapper = render()
    await settle()

    const repair = wrapper.findAll('button').find((button) => button.text() === 'Repair')!
    await repair.trigger('click')
    await settle()

    expect(wrapper.find('[role="alert"]').text()).toContain('is in state completed, not quarantined')
    expect(wrapper.findAll('button').some((button) => button.text() === 'Repair')).toBe(true)
  })

  it('records a dismissal only with a non-empty note', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ recovery_mode: 'placement', intents: [intent()] })
    api.dismissPlacementIntent.mockResolvedValue({
      operation_id: 'limit_sell-abc123',
      status: 'dismissed',
      state: 'rejected',
      message: 'The operator dismissal was recorded; the intent is terminal and no longer blocks startup.',
    })
    const wrapper = render()
    await settle()

    const dismissToggle = wrapper.findAll('button').find((button) => button.text() === 'Dismiss…')!
    await dismissToggle.trigger('click')
    await settle()

    const input = wrapper.find('input.dismiss-input')
    expect(input.exists()).toBe(true)
    let confirm = wrapper.findAll('button').find((button) => button.text() === 'Dismiss intent')!
    expect(confirm.attributes('disabled')).toBeDefined()
    expect(api.dismissPlacementIntent).not.toHaveBeenCalled()

    await input.setValue('Verified manually on the exchange; no open order.')
    await settle()
    confirm = wrapper.findAll('button').find((button) => button.text() === 'Dismiss intent')!
    expect(confirm.attributes('disabled')).toBeUndefined()
    await confirm.trigger('click')
    await settle()

    expect(api.dismissPlacementIntent).toHaveBeenCalledWith(
      'limit_sell-abc123',
      'Verified manually on the exchange; no open order.',
    )
    expect(wrapper.text()).toContain('Dismissed')
    expect(wrapper.text()).toContain('The operator dismissal was recorded')
    expect(wrapper.text()).toContain('0 placement intents are blocking startup')
    expect(wrapper.find('input.dismiss-input').exists()).toBe(false)
  })

  it('follows an inconclusive repair with a dismissal on the same intent', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ recovery_mode: 'placement', intents: [intent()] })
    api.repairPlacementIntent.mockResolvedValue({
      operation_id: 'limit_sell-abc123',
      status: 'unchanged',
      state: 'quarantined',
      message: 'The exchange lookup is inconclusive.',
    })
    api.dismissPlacementIntent.mockResolvedValue({
      operation_id: 'limit_sell-abc123',
      status: 'dismissed',
      state: 'rejected',
      message: 'The operator dismissal was recorded.',
    })
    const wrapper = render()
    await settle()

    const repair = wrapper.findAll('button').find((button) => button.text() === 'Repair')!
    await repair.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('Still quarantined')

    const dismissToggle = wrapper.findAll('button').find((button) => button.text() === 'Dismiss…')!
    await dismissToggle.trigger('click')
    await settle()
    await wrapper.find('input.dismiss-input').setValue('Manually verified; safe to close.')
    await settle()
    const confirm = wrapper.findAll('button').find((button) => button.text() === 'Dismiss intent')!
    await confirm.trigger('click')
    await settle()

    expect(api.dismissPlacementIntent).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('Dismissed')
    expect(wrapper.text()).toContain('0 placement intents are blocking startup')
  })

  it('keeps the dismissal form open when the backend rejects the dismissal', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ intents: [intent()] })
    api.dismissPlacementIntent.mockRejectedValue(axiosError(409, 'Placement limit_sell-abc123 is in state completed, not quarantined.'))
    const wrapper = render()
    await settle()

    const dismissToggle = wrapper.findAll('button').find((button) => button.text() === 'Dismiss…')!
    await dismissToggle.trigger('click')
    await settle()
    const input = wrapper.find('input.dismiss-input')
    await input.setValue('I checked the exchange.')
    await settle()

    const confirm = wrapper.findAll('button').find((button) => button.text() === 'Dismiss intent')!
    await confirm.trigger('click')
    await settle()

    expect(wrapper.find('[role="alert"]').text()).toContain('is in state completed, not quarantined')
    // The note survives the failed attempt so the operator can correct it.
    expect((wrapper.find('input.dismiss-input').element as HTMLInputElement).value).toBe('I checked the exchange.')
  })

  it('cancels the dismissal form without calling the backend', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ intents: [intent()] })
    const wrapper = render()
    await settle()

    const dismissToggle = wrapper.findAll('button').find((button) => button.text() === 'Dismiss…')!
    await dismissToggle.trigger('click')
    await settle()
    expect(wrapper.find('input.dismiss-input').exists()).toBe(true)

    const cancel = wrapper.findAll('button').find((button) => button.text() === 'Cancel')!
    await cancel.trigger('click')
    await settle()
    expect(wrapper.find('input.dismiss-input').exists()).toBe(false)
    expect(api.dismissPlacementIntent).not.toHaveBeenCalled()
  })

  it('moves focus to the dismissal note and back to the trigger on cancel', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ intents: [intent()] })
    // Attach to the document so focus() can move document.activeElement.
    const attachTo = document.createElement('div')
    document.body.appendChild(attachTo)
    const wrapper = mount(PlacementRecoveryCard, { attachTo })
    try {
      await settle()

      const dismissToggle = wrapper.findAll('button').find((button) => button.text() === 'Dismiss…')!
      await dismissToggle.trigger('click')
      await settle()

      const input = wrapper.find('input.dismiss-input')
      expect(input.exists()).toBe(true)
      expect(document.activeElement).toBe(input.element)

      const cancel = wrapper.findAll('button').find((button) => button.text() === 'Cancel')!
      await cancel.trigger('click')
      await settle()

      expect(wrapper.find('input.dismiss-input').exists()).toBe(false)
      expect(document.activeElement).toBe(dismissToggle.element)
      expect(api.dismissPlacementIntent).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
      attachTo.remove()
    }
  })

  it('reserves restart guidance for startup recovery mode and renders runtime resolution copy', async () => {
    // Re-review round-4 P2: a runtime quarantine (the card refreshed in
    // place after an unconfirmed arm) must not tell the operator to
    // restart a running instance.
    api.fetchPlacementRecoveryIntents.mockResolvedValue({
      intents: [
        intent({
          operation_id: 'manual_limit_buy-runtime-quarantine',
          action: 'buy',
          side: 'buy',
          order_type: 'limit',
          // The card renders error_message || reason_code; clear the
          // helper's message so the runtime reason code is the rendered
          // condition.
          error_message: null,
          reason_code: 'manual_limit_arming_unconfirmed',
        }),
      ],
      // No recovery_mode: the instance is running, not in placement
      // recovery mode.
    })
    const wrapper = render()
    await settle()

    expect(wrapper.text()).toContain('manual_limit_arming_unconfirmed')
    expect(wrapper.text()).not.toContain('Startup gate closed')
    expect(wrapper.text()).not.toContain('blocking startup')
    expect(wrapper.text()).not.toContain('Restart Moonwalker')
    expect(wrapper.text()).toContain('No restart is required')
    expect(wrapper.text()).toContain('awaiting operator resolution')
  })

  it('signals a notice-feed refresh after a terminal repair', async () => {
    // Re-review round-5 P2: a terminal disposition retires the journal-
    // derived failure notice server-side; the notice feed must refresh so
    // the banner stops calling for action on a resolved placement. The
    // card's local result display stays undisturbed (no card reload).
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ recovery_mode: 'placement', intents: [intent()] })
    api.repairPlacementIntent.mockResolvedValue({ operation_id: 'limit_sell-abc123', status: 'completed', state: 'completed', message: 'Resolved.' })
    const token = useManualOrderNoticeRefreshToken()
    const wrapper = render()
    await settle()
    // T42: the card's first successful load converges the crossed reads
    // (it signals the notice feed); the action's delta is measured from
    // this baseline.
    const before = token.value
    await wrapper.findAll('button').find(button => button.text() === 'Repair')!.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('Resolved.')
    expect(
      token.value,
      'a terminal repair must signal the notice-feed refresh',
    ).toBe(before + 1)
  })

  it('reflects the resolved state in the heading and lead after the last placement resolves', async () => {
    // Re-review round-7 P3: after the last placement is resolved the card
    // keeps the resolved rows visible (the local result display stays
    // undisturbed until the next refresh), but the heading and lead must
    // stop calling for quarantine action. Runtime mode only — startup
    // mode keeps its restart guidance.
    api.fetchPlacementRecoveryIntents.mockResolvedValue({
      recovery_mode: null,
      intents: [intent()],
    })
    api.repairPlacementIntent.mockResolvedValue({ operation_id: 'limit_sell-abc123', status: 'completed', state: 'completed', message: 'Resolved.' })
    const wrapper = render()
    await settle()
    await wrapper.findAll('button').find(button => button.text() === 'Repair')!.trigger('click')
    await settle()

    expect(
      wrapper.text(),
      'the resolved state must not carry the quarantine warning heading',
    ).not.toContain('Quarantined placement')
    expect(wrapper.text()).toContain('All resolved')
    expect(wrapper.text()).toContain('guards are lifted')
    expect(
      wrapper.text(),
      'the resolved rows and their action results stay visible',
    ).toContain('Limit sell 0.6 BTC @ 0.2 USDC')
    expect(wrapper.text()).toContain('Resolved.')
  })

  it('keeps the quarantine heading and lead while an intent stays unresolved', async () => {
    // Guard pin, green from RED: openCount > 0 keeps the existing copy.
    api.fetchPlacementRecoveryIntents.mockResolvedValue({
      recovery_mode: null,
      intents: [intent()],
    })
    const wrapper = render()
    await settle()

    expect(wrapper.text()).toContain('Quarantined placement')
    expect(wrapper.text()).toContain('awaiting operator resolution')
  })

  it('does not signal a notice refresh after an inconclusive repair', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ recovery_mode: 'placement', intents: [intent()] })
    api.repairPlacementIntent.mockResolvedValue({ operation_id: 'limit_sell-abc123', status: 'unchanged', state: 'quarantined', message: 'The exchange lookup is inconclusive.' })
    const token = useManualOrderNoticeRefreshToken()
    const wrapper = render()
    await settle()
    // T42: the card's first successful load converges the crossed reads
    // (it signals the notice feed); the action's delta is measured from
    // this baseline.
    const before = token.value
    await wrapper.findAll('button').find(button => button.text() === 'Repair')!.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('Still quarantined')
    expect(
      token.value,
      'an inconclusive repair leaves the notice standing; no refresh signal',
    ).toBe(before)
  })

  it('signals a notice-feed refresh after a dismissal', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ recovery_mode: 'placement', intents: [intent()] })
    api.dismissPlacementIntent.mockResolvedValue({ operation_id: 'limit_sell-abc123', status: 'dismissed', state: 'rejected', message: 'The operator dismissal was recorded.' })
    const token = useManualOrderNoticeRefreshToken()
    const wrapper = render()
    await settle()
    // T42: the card's first successful load converges the crossed reads
    // (it signals the notice feed); the action's delta is measured from
    // this baseline.
    const before = token.value
    await wrapper.findAll('button').find(button => button.text() === 'Dismiss…')!.trigger('click')
    await settle()
    await wrapper.find('input.dismiss-input').setValue('Verified manually on the exchange; no open order.')
    await settle()
    await wrapper.findAll('button').find(button => button.text() === 'Dismiss intent')!.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('Dismissed')
    expect(
      token.value,
      'a dismissal must signal the notice-feed refresh',
    ).toBe(before + 1)
  })

  it('offers retry guidance without restart wording when a runtime list load fails', async () => {
    // Re-review round-5 P2: restarting a running instance to chase a
    // failed refresh can put it behind the startup gate; the runtime
    // error copy must not advise it.
    api.fetchPlacementRecoveryIntents.mockRejectedValue(axiosError(500, 'boom'))
    const wrapper = render()
    await settle()
    expect(wrapper.text()).toContain('Status unknown')
    expect(wrapper.text()).toContain('Retry the load')
    expect(wrapper.text()).not.toContain('restart Moonwalker')
  })

  it('preserves restart guidance on list-load failure in confirmed recovery mode', async () => {
    api.fetchPlacementRecoveryIntents
      .mockResolvedValueOnce({ intents: [intent()], recovery_mode: 'placement' })
      .mockRejectedValueOnce(axiosError(500, 'boom'))
    const wrapper = render()
    await settle()
    await wrapper.findAll('button').find(button => button.text() === 'Refresh')!.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('Status unknown')
    expect(wrapper.text()).toContain('restart Moonwalker')
  })
})

describe('placement recovery refresh across clients', () => {
  afterEach(() => { vi.resetAllMocks() })
  it('refreshes after another client resolves an intent and shows restart guidance', async () => {
    api.fetchPlacementRecoveryIntents
      .mockResolvedValueOnce({ intents: [intent(), intent({ operation_id: 'other', symbol: 'ETH/USDC' })] })
      .mockResolvedValueOnce({ intents: [intent({ operation_id: 'other', symbol: 'ETH/USDC' })], recovery_mode: 'placement' })
      .mockResolvedValueOnce({ intents: [], recovery_mode: 'placement' })
    const wrapper = render()
    await settle()
    await wrapper.findAll('button').find(button => button.text() === 'Refresh')!.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('1 placement intent is blocking startup')
    expect(wrapper.text()).not.toContain('BTC/USDC')
    expect(wrapper.text()).toContain('ETH/USDC')
    await wrapper.findAll('button').find(button => button.text() === 'Refresh')!.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('No quarantined placements remain')
    expect(wrapper.text()).toContain('Restart Moonwalker')
    expect(wrapper.findAll('button').filter(button => button.text() === 'Repair')).toHaveLength(0)
  })

  it('keeps unresolved intents visible on refresh failure and allows retry', async () => {
    api.fetchPlacementRecoveryIntents
      .mockResolvedValueOnce({ intents: [intent()] })
      .mockRejectedValueOnce(new Error('network failure'))
      .mockResolvedValueOnce({ intents: [intent()], recovery_mode: 'placement' })
    const wrapper = render()
    await settle()
    await wrapper.findAll('button').find(button => button.text() === 'Refresh')!.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('network failure')
    expect(wrapper.text()).toContain('BTC/USDC')
    expect(wrapper.text()).toContain('Status unknown')
    await wrapper.findAll('button').find(button => button.text() === 'Retry')!.trigger('click')
    await settle()
    expect(wrapper.text()).not.toContain('network failure')
    expect(wrapper.text()).toContain('1 placement intent is blocking startup')
  })

  it('restores actions if the server still reports a locally resolved intent', async () => {
    api.fetchPlacementRecoveryIntents.mockResolvedValue({ recovery_mode: 'placement', intents: [intent()] })
    api.repairPlacementIntent.mockResolvedValue({ operation_id: 'limit_sell-abc123', status: 'completed', state: 'completed', message: 'Resolved.' })
    const wrapper = render()
    await settle()
    await wrapper.findAll('button').find(button => button.text() === 'Repair')!.trigger('click')
    await settle()
    expect(wrapper.findAll('button').some(button => button.text() === 'Repair')).toBe(false)
    await wrapper.findAll('button').find(button => button.text() === 'Refresh')!.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('1 placement intent is blocking startup')
    expect(wrapper.findAll('button').some(button => button.text() === 'Repair')).toBe(true)
  })

  it('ignores a pending refresh after disposal', async () => {
    let resolveRefresh!: (value: { intents: unknown[] }) => void
    api.fetchPlacementRecoveryIntents
      .mockResolvedValueOnce({ intents: [intent()] })
      .mockImplementationOnce(() => new Promise(resolve => { resolveRefresh = resolve }))
    const wrapper = render()
    await settle()
    await wrapper.findAll('button').find(button => button.text() === 'Refresh')!.trigger('click')
    wrapper.unmount()
    resolveRefresh({ intents: [] })
    await settle()
    expect(api.fetchPlacementRecoveryIntents).toHaveBeenCalledTimes(2)
  })


  it.each([['placement', true], ['accumulation', false], [null, false]] as const)(
    'handles an initially empty %s recovery list', async (mode, showRestart) => {
      api.fetchPlacementRecoveryIntents.mockResolvedValue({ intents: [], recovery_mode: mode })
      const wrapper = render()
      await settle()
      expect(wrapper.text().includes('Restart Moonwalker')).toBe(showRestart)
    },
  )

  it('discards a stale refresh, preserves the completed action, and retries with the current state', async () => {
    // Re-review round-5 P1 refinement: the stale in-flight response is
    // still never applied (the completed action's result survives), but
    // the composable now queues one fresh retry so a quarantine committed
    // before the discard is not lost. The retry is deferred here so the
    // discard itself is observable before the fresh state lands.
    let finishRefresh!: (value: { intents: unknown[]; recovery_mode: string }) => void
    let finishRetry!: (value: { intents: unknown[]; recovery_mode: string }) => void
    api.fetchPlacementRecoveryIntents
      .mockResolvedValueOnce({ intents: [intent()], recovery_mode: 'placement' })
      .mockImplementationOnce(() => new Promise(resolve => { finishRefresh = resolve }))
      .mockImplementationOnce(() => new Promise(resolve => { finishRetry = resolve }))
    api.repairPlacementIntent.mockResolvedValue({ operation_id: 'limit_sell-abc123', status: 'completed', state: 'completed', message: 'Resolved.' })
    const wrapper = render()
    await settle()
    await wrapper.findAll('button').find(button => button.text() === 'Refresh')!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === 'Repair')!.trigger('click')
    await settle()
    expect(wrapper.text()).toContain('Resolved.')

    // The in-flight response was fetched before the repair completed:
    // discarding it must not erase the completed action's result, and the
    // queued fresh retry is already in flight (deferred).
    finishRefresh({ intents: [intent()], recovery_mode: 'placement' })
    await settle()
    expect(wrapper.text()).toContain('Resolved.')
    expect(wrapper.findAll('button').some(button => button.text() === 'Repair')).toBe(false)
    expect(api.fetchPlacementRecoveryIntents).toHaveBeenCalledTimes(3)

    // The retry's fresh response lands the current server state.
    finishRetry({ intents: [], recovery_mode: 'placement' })
    await settle()
    expect(wrapper.text()).toContain('No quarantined placements remain')
  })

  it('retries a signal-triggered fetch discarded by an overlapping action', async () => {
    // Re-review round-5 P1: an unconfirmed arm quarantines a new placement
    // and signals the refresh; the signal-triggered fetch is in flight
    // while the operator repairs a pre-existing placement. The discarded
    // response must not lose the new quarantine: the queued retry lands it.
    const newQuarantine = intent({
      operation_id: 'manual_limit_buy-new-quarantine',
      action: 'buy',
      side: 'buy',
      order_type: 'limit',
      reason_code: 'manual_limit_arming_unconfirmed',
      error_message: null,
      exchange_order_id: null,
      client_order_id: null,
      has_lookup_identity: true,
      limit_price: 95,
      amount: 0.26,
      requested_quote: 25,
    })
    let finishSignalFetch!: (value: { intents: unknown[]; recovery_mode: string }) => void
    api.fetchPlacementRecoveryIntents
      .mockResolvedValueOnce({ intents: [intent()], recovery_mode: 'placement' })
      .mockImplementationOnce(() => new Promise(resolve => { finishSignalFetch = resolve }))
      .mockResolvedValue({ intents: [newQuarantine], recovery_mode: 'placement' })
    api.repairPlacementIntent.mockResolvedValue({ operation_id: 'limit_sell-abc123', status: 'completed', state: 'completed', message: 'Resolved.' })
    const wrapper = render()
    await settle()

    // The unconfirmed arm's signal triggers the in-flight fetch...
    signalManualOrderRecoveryRefresh()
    await nextTick()
    // ...while the operator repairs the pre-existing placement.
    await wrapper.findAll('button').find(button => button.text() === 'Repair')!.trigger('click')
    await settle()

    // The signal-triggered response (fetched before the repair) is
    // discarded...
    finishSignalFetch({ intents: [intent(), newQuarantine], recovery_mode: 'placement' })
    await settle()
    await settle()

    // ...and the queued retry lands the current state: the new quarantine
    // renders with its controls; the repaired placement is gone.
    expect(api.fetchPlacementRecoveryIntents).toHaveBeenCalledTimes(3)
    expect(wrapper.text()).toContain('manual_limit_arming_unconfirmed')
    expect(wrapper.text()).not.toContain('Limit sell')
  })

})

// Re-review round-8 P3: the T21 negative control's revert re-added the
// round-7 P3 heading comment, leaving a duplicate above the 'All
// resolved' tag. Keep exactly one template comment — a source-level
// pin so the revert artifact cannot return. (The script section's
// '// Re-review round-7 P3' note over the allResolved computed is a
// separate, legitimate comment and is not counted.)
describe('the resolved-heading comment stays single', () => {
    it('has exactly one round-7 P3 heading comment above the All resolved tag', () => {
        const source = readFileSync(
            resolve(import.meta.dirname, '../src/components/PlacementRecoveryCard.vue'),
            'utf8',
        )
        const headingComment =
            '<!-- Re-review round-7 P3: once every listed placement is resolved'
        expect(
            source.split(headingComment).length - 1,
            'the duplicate heading comment above the All resolved tag is a revert artifact; keep exactly one',
        ).toBe(1)
    })
})
