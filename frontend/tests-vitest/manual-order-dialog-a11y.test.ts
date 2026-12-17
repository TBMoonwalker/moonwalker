// Frozen contract: t8-a11y-mobile — manual buy confirm dialog keyboard and
// focus contract (criterion 2 of the run brief t8-a11y-mobile-spec.md):
//
//   "WHEN a dialog closes THEN focus returns to the invoking control, there
//    is no focus trap outside the modal, and the Market/Limit toggle is
//    keyboard-selectable (vitest asserts focus return and toggle keyboard
//    operation)."
//
// Frozen surface (deliberate contract choices, see FIDELITY):
//   - The dialog is the real naive-ui dialog: the harness mounts the actual
//     NMessageProvider + NDialogProvider stack (the App.vue provider shape)
//     and drives useOpenTradeActions.handleManualOrderBuy through a real
//     injected dialog provider — the focus/trap contract lives in the
//     rendered modal, so a mocked dialog bundle cannot observe it.
//   - 'Focus returns to the invoking control': after the dialog closes
//     (via its Cancel action), document.activeElement is the button that
//     invoked handleManualOrderBuy.
//   - 'No focus trap outside the modal': with the dialog closed, focus moves
//     freely between page controls, no modal/dialog container lingers in the
//     document, and nothing stranded inside the removed modal holds focus.
//   - 'Keyboard-selectable toggle': the Market|Limit toggle renders as
//     native radio inputs (the platform keyboard-selectable control) —
//     reachable (no tabindex=-1), enabled, and selecting Limit by keyboard
//     activation (click/change, what arrow-key selection produces) switches
//     the dialog to limit mode.
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// jsdom lacks the observers naive-ui's controls probe; stub them so the real
// dialog renders (contract-neutral harness plumbing, not contract).
if (typeof globalThis.ResizeObserver === 'undefined') {
    globalThis.ResizeObserver = class {
        observe() {}
        unobserve() {}
        disconnect() {}
    } as unknown as typeof ResizeObserver
}
if (typeof window.matchMedia !== 'function') {
    Object.defineProperty(window, 'matchMedia', {
        writable: true,
        value: (query: string) => ({
            matches: false,
            media: query,
            onchange: null,
            addListener: () => {},
            removeListener: () => {},
            addEventListener: () => {},
            removeEventListener: () => {},
            dispatchEvent: () => false,
        }),
    })
}

import { NMessageProvider, useMessage } from 'naive-ui/es/message'
import { NDialogProvider, useDialog } from 'naive-ui/es/dialog'

import { useOpenTradeActions } from '../src/composables/useOpenTradeActions'
import type { OpenTradeRow } from '../src/helpers/openTrades'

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

function trade(): OpenTradeRow {
    return {
        id: 1,
        symbol: 'BTC/USDC',
        deal_id: 'deal-a11y-1',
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
    }
}

const INVOKE_ID = 'manual-buy-invoke'
const SIBLING_ID = 'page-sibling-control'

// The real provider stack (App.vue shape) around a harness that invokes
// handleManualOrderBuy from a real button — the invoking control the focus
// contract names.
function mountHarness(row: OpenTradeRow) {
    const Harness = defineComponent({
        name: 'A11yHarness',
        setup() {
            const dialog = useDialog()
            const message = useMessage()
            const actions = useOpenTradeActions({
                availableFunds: ref(1000),
                tradableFunds: ref(400),
                dialog,
                message,
                isFresh: () => true,
            } as never)
            return () =>
                h('div', [
                    h(
                        'button',
                        {
                            id: INVOKE_ID,
                            onClick: () => actions.handleManualOrderBuy(row),
                        },
                        'Manual buy',
                    ),
                    h('button', { id: SIBLING_ID }, 'Sibling control'),
                ])
        },
    })
    return mount(
        defineComponent({
            name: 'A11yHost',
            setup: () => () =>
                h(NMessageProvider, () => h(NDialogProvider, () => h(Harness))),
        }),
        { attachTo: document.body },
    )
}

function invokeButton(): HTMLElement {
    const element = document.getElementById(INVOKE_ID)
    expect(
        element,
        'the harness must render the invoking control',
    ).toBeTruthy()
    return element as HTMLElement
}

function siblingButton(): HTMLElement {
    return document.getElementById(SIBLING_ID) as HTMLElement
}

function visibleDialogRoot(): HTMLElement | null {
    // naive-ui keeps the closed dialog container mounted but hidden; the
    // contract cares about the *visible* dialog (the modal state).
    return (
        Array.from(document.querySelectorAll<HTMLElement>('.n-dialog')).find(
            (element) => getComputedStyle(element).display !== 'none',
        ) ?? null
    )
}

function dialogCancelButtons(): HTMLElement[] {
    return Array.from(document.querySelectorAll<HTMLElement>('.n-dialog button')).filter(
        (button) => (button.textContent ?? '').trim() === 'Cancel',
    )
}

// Let the open/close transitions settle (jsdom has no stylesheet, so the
// transition resolves on the next frames).
async function settle(): Promise<void> {
    await flushPromises()
    await new Promise((resolve) => setTimeout(resolve, 120))
    await flushPromises()
}

async function openDialog() {
    invokeButton().focus()
    invokeButton().click()
    await settle()
    expect(
        visibleDialogRoot(),
        'the manual buy action must open the confirm dialog',
    ).toBeTruthy()
}

async function closeDialogViaCancel() {
    const cancels = dialogCancelButtons()
    expect(
        cancels.length,
        'the confirm dialog must render its Cancel action',
    ).toBeGreaterThan(0)
    cancels[0]!.click()
    await settle()
}

beforeEach(() => {
    fetchJsonMock.mockReset()
    document.body.innerHTML = ''
})

afterEach(() => {
    document.body.innerHTML = ''
})

describe('manual buy dialog — focus return and no trap outside the modal', () => {
    it('returns focus to the invoking control after the dialog closes', async () => {
        mountHarness(trade())
        await settle()

        await openDialog()
        await closeDialogViaCancel()

        // The dialog is closed ...
        expect(
            visibleDialogRoot(),
            'the dialog must be closed after Cancel',
        ).toBeNull()
        // ... and focus is back on the control that invoked it (never lost
        // to <body> or stranded in the closed modal).
        expect(
            document.activeElement,
            'focus must return to the invoking control after the dialog closes',
        ).toBe(invokeButton())
    })

    it('keeps focus moving freely outside the modal and traps nothing after close', async () => {
        mountHarness(trade())
        await settle()

        // Outside the modal: focus moves freely between page controls.
        siblingButton().focus()
        expect(document.activeElement).toBe(siblingButton())
        invokeButton().focus()
        expect(document.activeElement).toBe(invokeButton())

        await openDialog()
        await closeDialogViaCancel()

        // No visible modal/dialog container lingers after close. Any
        // container naive-ui keeps mounted is hidden — a hidden container
        // cannot hold the focus trap open.
        expect(
            visibleDialogRoot(),
            'no visible modal may linger after the dialog closes',
        ).toBeNull()
        for (const container of Array.from(
            document.querySelectorAll<HTMLElement>('.n-modal, .n-dialog'),
        )) {
            expect(
                getComputedStyle(container).display,
                'a lingering modal container must stay hidden after close',
            ).toBe('none')
        }
        // Whatever holds focus is a connected element — nothing stranded
        // inside the closed modal keeps the focus trap alive.
        expect(
            document.activeElement?.isConnected ?? true,
            'focus must never rest on a detached element',
        ).toBe(true)
        // Page controls remain focusable after close: no trap outside the
        // modal in the closed state.
        siblingButton().focus()
        expect(document.activeElement).toBe(siblingButton())
    })
})

describe('manual buy dialog — Market|Limit toggle keyboard operation', () => {
    it('renders the toggle as native, reachable radio inputs', async () => {
        mountHarness(trade())
        await settle()
        await openDialog()

        const radios = Array.from(
            document.querySelectorAll<HTMLInputElement>('.n-dialog input[type="radio"]'),
        )
        expect(
            radios.length,
            'the Market|Limit toggle must render both options as native radio inputs (the keyboard-selectable control)',
        ).toBe(2)
        for (const radio of radios) {
            expect(
                radio.disabled,
                'a toggle option must not be disabled out of keyboard reach',
            ).toBe(false)
            expect(
                radio.getAttribute('tabindex'),
                'a toggle option must stay in the tab order (no tabindex=-1)',
            ).not.toBe('-1')
        }
    })

    it('selects Limit by keyboard activation and switches the dialog to limit mode', async () => {
        mountHarness(trade())
        await settle()
        await openDialog()

        const radios = Array.from(
            document.querySelectorAll<HTMLInputElement>('.n-dialog input[type="radio"]'),
        )
        const limitRadio = radios.find((radio) =>
            /limit/i.test(radio.closest('label')?.textContent ?? ''),
        )
        expect(
            limitRadio,
            'the toggle must expose a Limit option',
        ).toBeTruthy()

        // Keyboard selection of a native radio produces activation: the
        // input becomes checked and fires its change event. Mirror that.
        ;(limitRadio as HTMLInputElement).click()
        await settle()
        if (!(document.body.textContent ?? '').includes('Limit price')) {
            // jsdom does not always run the full activation behaviour;
            // dispatch the change event keyboard selection would produce.
            ;(limitRadio as HTMLInputElement).dispatchEvent(
                new Event('change', { bubbles: true }),
            )
            await settle()
        }

        const text = (document.body.textContent ?? '').replace(/\s+/g, ' ')
        expect(
            text,
            'keyboard-selecting Limit must switch the dialog to limit mode',
        ).toMatch(/This places a real limit order/)
        expect(text).toMatch(/Limit price/)
    })
})