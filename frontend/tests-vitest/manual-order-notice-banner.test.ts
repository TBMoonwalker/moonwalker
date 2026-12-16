// Frozen contract: t7-receipt-armed-ui — persistent notice banners
// (criteria C7 and C8).
//
// Criterion map (run brief t7-receipt-armed-ui-spec.md):
//   C7 WHEN the engine cancels an armed manual limit before an engine sell
//      THEN a persistent dismissible banner ('Armed manual limit cancelled
//      to allow the {TP/SL/autopilot} sell') renders on the position
//      surface until explicitly dismissed
//      -> 'announces the engine cancel naming the {context} sell' (all
//         three named contexts) + 'stays until explicitly dismissed'
//   C8 WHEN a post-submission failure occurs (journal-resolution failure,
//      engine-cancel abort, quarantine) THEN a persistent dismissible
//      banner naming the condition plus an unblock action renders until
//      explicitly dismissed
//      -> 'names the failure condition with its unblock action'
//
// Frozen surface (deliberate contract choices, see FIDELITY):
//   - ManualOrderNoticeBanner.vue renders one notice record (the helper
//     module's ManualOrderNotice shape) and nothing else fetches:
//       * kind 'engine_cancel' renders
//         'Armed manual limit cancelled to allow the {engineSellContext}
//         sell' naming the TP/SL/autopilot context.
//       * kind 'failure' renders the condition text plus an unblock action
//         button labelled from the record's unblockLabel (emits
//         'unblock').
//     Both kinds render a dismiss control (emits 'dismiss') and stay on
//     the surface as long as the record is given (no auto-dismiss).
//   - Dismissal is durable: dismissManualOrderNotice(id) records the id in
//     the fail-soft notice-dismissal store; readDismissedManualOrderNoticeIds()
//     re-reads it from storage (a reload keeps the dismissal — the durable
//     announcement never resurrects after an explicit dismissal).
//   - DATA GAP (orchestrator decision): no current frontend-visible
//     backend surface carries the engine-cancel announcement or the
//     fail-closed journal rows (the placement-recovery endpoint lists only
//     quarantined/restored_quarantined intents; a successful engine cancel
//     retires its journal row; the t5 announcement is a Telegram message).
//     The banner contract is frozen against the notice record shape any
//     ratified exposure can carry; the position-surface feed wiring lands
//     with that exposure.
import { mount } from '@vue/test-utils'

import { beforeEach, describe, expect, it } from 'vitest'

import ManualOrderNoticeBanner from '../src/components/ManualOrderNoticeBanner.vue'
import {
    MANUAL_ORDER_NOTICE_DISMISSALS_STORAGE_KEY,
    dismissManualOrderNotice,
    readDismissedManualOrderNoticeIds,
    type ManualOrderNotice,
} from '../src/helpers/manualOrderReceipts'

function notice(overrides: Partial<ManualOrderNotice> = {}): ManualOrderNotice {
    return {
        id: 'cancel-manual-limit-op-1',
        symbol: 'BTC/USDC',
        kind: 'engine_cancel',
        engineSellContext: 'TP',
        condition: null,
        unblockLabel: null,
        exchangeOrderId: 'exchange-armed-1',
        createdAt: '2026-12-16T10:00:00Z',
        ...overrides,
    }
}

function renderBanner(record: ManualOrderNotice) {
    return mount(ManualOrderNoticeBanner, { props: { notice: record } })
}

function buttonMatching(wrapper: ReturnType<typeof renderBanner>, pattern: RegExp) {
    return wrapper
        .findAll('button')
        .find((button) => pattern.test(button.text()))
}

beforeEach(() => {
    window.localStorage.clear()
})

describe('engine-cancel announcement banner (C7)', () => {
    it.each(['TP', 'SL', 'autopilot'] as const)(
        'announces the engine cancel naming the %s sell',
        (context) => {
            // Completeness: every context the criterion names renders its
            // own announcement line. Whitespace-normalized: the line may
            // wrap across template nodes.
            const wrapper = renderBanner(
                notice({ engineSellContext: context }),
            )
            const text = wrapper.text().replace(/\s+/g, ' ')
            expect(text).toMatch(
                new RegExp(
                    `Armed manual limit cancelled to allow the ${context} sell`,
                    'i',
                ),
            )
        },
    )

    it('stays on the surface until explicitly dismissed', async () => {
        const wrapper = renderBanner(notice())
        // Persistent: the banner renders for as long as the record is
        // given — it never auto-dismisses on its own.
        expect(wrapper.text().replace(/\s+/g, ' ')).toMatch(
            /Armed manual limit cancelled/,
        )

        const dismiss = buttonMatching(wrapper, /dismiss/i)
        expect(
            dismiss,
            'the announcement banner must be dismissible',
        ).toBeTruthy()
        await dismiss?.trigger('click')
        expect(wrapper.emitted('dismiss')).toBeTruthy()
    })
})

describe('post-submission failure banner (C8)', () => {
    it('names the failure condition with its unblock action', async () => {
        const wrapper = renderBanner(
            notice({
                id: 'fail-journal-1',
                kind: 'failure',
                engineSellContext: null,
                condition:
                    'Journal resolution failed for the armed manual limit; the order is kept and the outcome is unresolved.',
                unblockLabel: 'Check order status',
            }),
        )

        // The condition is named ...
        expect(wrapper.text()).toContain(
            'Journal resolution failed for the armed manual limit',
        )
        // ... with its unblock action.
        const unblock = buttonMatching(wrapper, /Check order status/i)
        expect(
            unblock,
            'the failure banner must offer its unblock action',
        ).toBeTruthy()
        await unblock?.trigger('click')
        expect(wrapper.emitted('unblock')).toBeTruthy()

        // Persistent dismissible: the same dismissal control as the
        // announcement banner.
        const dismiss = buttonMatching(wrapper, /dismiss/i)
        expect(dismiss).toBeTruthy()
        await dismiss?.trigger('click')
        expect(wrapper.emitted('dismiss')).toBeTruthy()
    })
})

describe('notice dismissal durability', () => {
    it('keeps an explicit dismissal until the storage is cleared (fail-soft)', () => {
        dismissManualOrderNotice('cancel-manual-limit-op-1')
        // The dismissal is recorded ...
        expect(readDismissedManualOrderNoticeIds()).toContain(
            'cancel-manual-limit-op-1',
        )
        // ... and survives a re-read (reload): the durable announcement
        // never resurrects after an explicit dismissal.
        expect(readDismissedManualOrderNoticeIds()).toContain(
            'cancel-manual-limit-op-1',
        )
        // An undismissed announcement is not in the set.
        expect(readDismissedManualOrderNoticeIds()).not.toContain('other-op')
    })

    it('degrades to an empty dismissal set on corrupt storage', () => {
        window.localStorage.setItem(
            MANUAL_ORDER_NOTICE_DISMISSALS_STORAGE_KEY,
            '{{not-json',
        )
        expect(readDismissedManualOrderNoticeIds()).toEqual([])
        // Dismissal still works after a corrupt read.
        dismissManualOrderNotice('cancel-after-corrupt')
        expect(readDismissedManualOrderNoticeIds()).toContain(
            'cancel-after-corrupt',
        )
    })
})
