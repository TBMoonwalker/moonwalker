// Frozen contract: t6-buy-dialog (manual buy menu row + confirm dialog shell).
//
// Criterion map (see the run brief t6-buy-dialog-spec.md):
//   1 menu structure -> frontend/tests/tradeActionSemantics.regression-1.test.cjs
//   2 blank start + persistent label + Available to trade (funds_tradable)
//       -> 'opens blank under a persistent label ...' + 'shows an explicit unknown state ...'
//   3 three-state badge + amber consequence line + Market default toggle
//       -> 'renders the three-state environment badge ...' + 'switching to Limit ...'
//   4 amount-bearing confirm + disabled-with-reason + precision
//       -> 'makes the confirm amount-bearing ...' + evaluate/precision tests
//   5 deviation guard both boundaries
//       -> evaluate tests + 'requires an acknowledgment step beyond 20% ...'
//   6 environment change while open -> 'resets confirm and re-renders the badge ...'
//   7 typed rejections inline with unblock actions -> 'renders typed rejections ...'
//   8 mid-flight disable + close allowed + operation-id block
//       -> 'disables controls mid-flight ...' + 'reuses the persisted operation id ...'
//   9 freshness fingerprints order-relevant fields only
//       -> 'keeps the dialog valid when routine price/P&L feeds move ...'
//
// Frozen surface (deliberate contract choices, see FIDELITY):
//   - useOpenTradeActions exposes handleManualOrderBuy(row).
//   - The dialog opens through the injected dialog provider; its options
//     bundle carries content (a VNode factory) and positiveText as a
//     function evaluated at render time (the amount-bearing confirm).
//   - The environment (dry_run/sandbox -> DEMO/SANDBOX/LIVE) and the
//     exchange name derive from the shared config snapshot store.
//   - The spendable figure arrives as the tradableFunds option sourced
//     from funds_tradable (null = feed missing -> explicit unknown state).
//   - evaluateManualOrderConfirm + MANUAL_LIMIT_DEVIATION_GUARD_PERCENT
//     are the pure confirm-gating evaluation shared by dialog and tests.
import { flushPromises } from '@vue/test-utils'
import { ref } from 'vue'

import { beforeEach, describe, expect, it, vi } from 'vitest'

import { MOONWALKER_OPERATION_HEADER } from '../src/api/client'
import {
    MANUAL_LIMIT_DEVIATION_GUARD_PERCENT,
    evaluateManualOrderConfirm,
    useOpenTradeActions,
} from '../src/composables/useOpenTradeActions'
import { manualOrderReceiptStore } from '../src/helpers/manualOrderReceipts'
import {
    markManualOrderOperationRecovered,
    useManualOrderRecoveryRefreshToken,
} from '../src/helpers/manualOrderRecoverySignal'
import { normalizeOpenTradeRow } from '../src/helpers/openTradeRows'
import type { OpenTradeRow } from '../src/helpers/openTrades'
import type { OrderMutationStatus } from '../src/helpers/orderMutations'

const fetchJsonMock = vi.hoisted(() => vi.fn())
const configState = vi.hoisted(() => ({
    snapshot: null as { value: Record<string, unknown> } | null,
}))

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
    configState.snapshot = snapshot
    return {
        useSharedConfigSnapshot: () => ({
            snapshot,
            refresh: vi.fn(),
            emitLocalInvalidation: vi.fn(),
        }),
    }
})

const DEMO_SNAPSHOT: Record<string, unknown> = {
    dry_run: true,
    sandbox: false,
    exchange: 'binance',
}

function trade(overrides: Partial<OpenTradeRow> = {}): OpenTradeRow {
    return {
        id: 1,
        symbol: 'BTC/USDC',
        deal_id: 'deal-1',
        amount: 1,
        cost: 100,
        profit: 0,
        profit_percent: 0,
        current_price: 100,
        tp_price: 101,
        avg_price: 100,
        so_count: 0,
        open_date: '2026-08-02T00:00:00Z',
        baseorder: {
            id: 1,
            timestamp: '2026-08-02T00:00:00Z',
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
function mutation(
    status: OrderMutationStatus,
    reasonCode: string = status,
    userMessage = `Buy outcome: ${status}`,
    journalResolved = false,
) {
    return {
        result: '',
        mutation: {
            operation_id: 'server-operation',
            symbol: 'BTC/USDC',
            action: 'manual_buy',
            status,
            reason_code: reasonCode,
            user_message: userMessage,
            exchange_order_id: null,
            client_order_id: null,
            persisted_execution_id: null,
            // The backend omits the marker when falsy (the receipt
            // convention); stage it only for journal-derived outcomes.
            ...(journalResolved ? { journal_resolved: true } : {}),
        },
    }
}

type VNodeLike = {
    type?: unknown
    props?: Record<string, any>
    children?: unknown
}

function isVNodeLike(node: unknown): node is VNodeLike {
    return (
        typeof node === 'object' &&
        node !== null &&
        'type' in (node as Record<string, unknown>) &&
        'children' in (node as Record<string, unknown>)
    )
}

function walkVNodes(
    node: unknown,
    visit: (vnode: VNodeLike) => void,
    depth = 0,
): void {
    if (node == null || depth > 60) return
    if (Array.isArray(node)) {
        for (const child of node) walkVNodes(child, visit, depth + 1)
        return
    }
    if (!isVNodeLike(node)) return
    visit(node)
    const children = node.children
    if (children == null || typeof children !== 'object') return
    for (const value of Object.values(children as Record<string, unknown>)) {
        if (typeof value === 'function') {
            // Slot factories: invoke so slot-rendered content is visible.
            try {
                walkVNodes((value as () => unknown)(), visit, depth + 1)
            } catch {
                // Slots that need component context stay opaque.
            }
        } else {
            walkVNodes(value, visit, depth + 1)
        }
    }
}

function collectText(node: unknown, acc: string[] = []): string[] {
    if (node == null) return acc
    if (typeof node === 'string') {
        acc.push(node)
        return acc
    }
    if (typeof node === 'number') {
        acc.push(String(node))
        return acc
    }
    if (Array.isArray(node)) {
        for (const child of node) collectText(child, acc)
        return acc
    }
    if (isVNodeLike(node)) collectText(node.children, acc)
    return acc
}

const dialogs: Array<Record<string, any>> = []
const dialogHandles: Array<{ loading: boolean }> = []
const message = { error: vi.fn(), success: vi.fn() }
const dialog = {
    info: vi.fn((options: Record<string, any>) => {
        dialogs.push(options)
        const handle = { loading: false }
        dialogHandles.push(handle)
        return handle
    }),
    warning: vi.fn((options: Record<string, any>) => {
        dialogs.push(options)
        const handle = { loading: false }
        dialogHandles.push(handle)
        return handle
    }),
}

const generation = ref(1)
let currentRow: OpenTradeRow | undefined

function setupActions(overrides: Record<string, unknown> = {}) {
    const availableFunds = ref(1000)
    const tradableFunds = ref<number | null>(400)
    const actions = useOpenTradeActions({
        availableFunds,
        tradableFunds,
        dialog: dialog as never,
        message: message as never,
        isFresh: () => true,
        generation: () => generation.value,
        currentTrade: () => currentRow,
        ...overrides,
    } as never)
    return { actions, availableFunds, tradableFunds }
}

function latestDialog(): Record<string, any> {
    expect(
        dialogs.length,
        'the manual buy action must open exactly one dialog',
    ).toBeGreaterThan(0)
    return dialogs[dialogs.length - 1]
}

function contentOf(index = dialogs.length - 1): unknown {
    const content = dialogs[index].content
    expect(
        typeof content,
        'the dialog must expose its body as a content VNode factory',
    ).toBe('function')
    return (content as () => unknown)()
}

function dialogText(index = dialogs.length - 1): string {
    return collectText(contentOf(index)).join(' ')
}

function findComponents(name: string, index = dialogs.length - 1): VNodeLike[] {
    const found: VNodeLike[] = []
    walkVNodes(contentOf(index), (vnode) => {
        const type = vnode.type as { name?: string } | null | undefined
        if (type && typeof type === 'object' && type.name === name) {
            found.push(vnode)
        }
    })
    return found
}

function findLabels(index = dialogs.length - 1): VNodeLike[] {
    const labels: VNodeLike[] = []
    walkVNodes(contentOf(index), (vnode) => {
        if (vnode.type === 'label') labels.push(vnode)
    })
    return labels
}

function findNumberInputs(index = dialogs.length - 1): VNodeLike[] {
    return findComponents('InputNumber', index)
}

function findNumberInput(
    pattern: RegExp,
    index = dialogs.length - 1,
): VNodeLike | undefined {
    return findNumberInputs(index).find((vnode) => {
        const props = vnode.props ?? {}
        const inputProps = (props.inputProps ?? {}) as Record<string, unknown>
        const names = [
            props.placeholder,
            props['aria-label'],
            props.id,
            inputProps['aria-label'],
            inputProps.id,
            inputProps.placeholder,
        ]
        return names.some(
            (candidate) =>
                typeof candidate === 'string' && pattern.test(candidate),
        )
    })
}

function spendInput(index = dialogs.length - 1): VNodeLike {
    const input = findNumberInput(/spend/i, index)
    expect(
        input,
        'the dialog must expose the spend input under a Spend naming',
    ).toBeTruthy()
    return input as VNodeLike
}

function limitPriceInput(index = dialogs.length - 1): VNodeLike {
    const input = findNumberInput(/limit/i, index)
    expect(
        input,
        'limit mode must expose the limit price input',
    ).toBeTruthy()
    return input as VNodeLike
}

function setNumberInput(vnode: VNodeLike, value: number | null): void {
    const update = vnode.props?.['onUpdate:value']
    expect(
        typeof update,
        'the number input must expose an update handler',
    ).toBe('function')
    ;(update as (value: number | null) => void)(value)
}

function orderTypeGroup(): VNodeLike {
    const groups = findComponents('RadioGroup')
    expect(
        groups.length,
        'the Market|Limit toggle must be a keyboard-selectable radio group',
    ).toBeGreaterThan(0)
    return groups[0]
}

function switchOrderType(value: 'market' | 'limit'): void {
    const group = orderTypeGroup()
    const update = group.props?.['onUpdate:value']
    expect(typeof update, 'the toggle must expose an update handler').toBe(
        'function',
    )
    ;(update as (value: 'market' | 'limit') => void)(value)
}

function acknowledgmentCheckbox(): VNodeLike {
    const boxes = findComponents('Checkbox')
    expect(
        boxes.length,
        'the deviation guard must expose an acknowledgment checkbox',
    ).toBeGreaterThan(0)
    return boxes[0]
}

// The confirm label is frozen as a function-valued positiveText so the
// amount-bearing state is evaluated at render time (naive-ui renders
// function positiveText through render()).
function confirmLabel(index = dialogs.length - 1): string {
    const positiveText = dialogs[index].positiveText
    expect(
        typeof positiveText,
        'the confirm label must be a function evaluated at render time',
    ).toBe('function')
    return String((positiveText as () => unknown)())
}

const AMOUNT_BEARING_CONFIRM = /Place\s+[\d.,]+\s+USDC\s+(market|limit)\s+buy/

function formControlVNodes(index = dialogs.length - 1): VNodeLike[] {
    const names = ['InputNumber', 'RadioGroup', 'Radio', 'RadioButton', 'Checkbox']
    return names.flatMap((name) => findComponents(name, index))
}

function posts(): Array<[string, Record<string, any>]> {
    return fetchJsonMock.mock.calls.filter(
        ([, init]) => init?.method === 'POST',
    ) as Array<[string, Record<string, any>]>
}

beforeEach(() => {
    dialogs.length = 0
    dialogHandles.length = 0
    fetchJsonMock.mockReset()
    message.error.mockReset()
    message.success.mockReset()
    dialog.info.mockClear()
    dialog.warning.mockClear()
    generation.value = 1
    currentRow = undefined
    if (configState.snapshot) {
        configState.snapshot.value = { ...DEMO_SNAPSHOT }
    }
})

describe('manual order confirm evaluation (pure gating)', () => {
    const base = {
        orderType: 'market' as const,
        spend: 50 as number | null,
        limitPrice: null as number | null,
        deviationAcknowledged: false,
        markPrice: 100,
        maxAmount: 100,
        quote: 'USDC',
    }

    // Criterion 4: missing or invalid amount/price keeps the confirm
    // ungated-with-reason; a valid amount gates open.
    it('gates a blank or invalid spend with a reason', () => {
        const blank = evaluateManualOrderConfirm({ ...base, spend: null })
        expect(blank.valid).toBe(false)
        expect(blank.error).toMatch(/spend/i)

        expect(evaluateManualOrderConfirm({ ...base, spend: 0 }).valid).toBe(
            false,
        )
        expect(
            evaluateManualOrderConfirm({ ...base, spend: -5 }).valid,
        ).toBe(false)
        expect(
            evaluateManualOrderConfirm({ ...base, spend: 101 }).valid,
            'a spend above the available bound must not gate open',
        ).toBe(false)

        expect(
            evaluateManualOrderConfirm({ ...base, orderType: 'limit', limitPrice: null })
                .valid,
            'limit mode without a price must not gate open',
        ).toBe(false)
        const missingPrice = evaluateManualOrderConfirm({
            ...base,
            orderType: 'limit',
            limitPrice: null,
        })
        expect(missingPrice.error).toMatch(/limit price/i)
    })

    it('accepts a valid market order within the available bound', () => {
        const evaluation = evaluateManualOrderConfirm(base)
        expect(evaluation.valid).toBe(true)
        expect(evaluation.error).toBeNull()
    })

    // Criterion 5: the deviation guard activates strictly beyond 20% and
    // requires the acknowledgment; both exact-20% boundaries stay open.
    it('requires the deviation acknowledgment beyond the 20% guard', () => {
        expect(MANUAL_LIMIT_DEVIATION_GUARD_PERCENT).toBe(20)

        const deviated = evaluateManualOrderConfirm({
            ...base,
            orderType: 'limit',
            limitPrice: 60,
        })
        expect(deviated.deviationGuardActive).toBe(true)
        expect(deviated.deviationPercent).toBeCloseTo(40)
        expect(deviated.valid).toBe(false)
        expect(deviated.error).toMatch(/acknowledge/i)

        const acknowledged = evaluateManualOrderConfirm({
            orderType: 'limit',
            spend: base.spend,
            limitPrice: 60,
            deviationAcknowledged: true,
            markPrice: base.markPrice,
            maxAmount: base.maxAmount,
            quote: base.quote,
        })
        expect(acknowledged.valid).toBe(true)

        const above = evaluateManualOrderConfirm({
            ...base,
            orderType: 'limit',
            limitPrice: 130,
        })
        expect(above.deviationGuardActive).toBe(true)
        expect(above.deviationPercent).toBeCloseTo(30)

        // Both exact-20% boundaries: within the guard, no acknowledgment.
        const belowBoundary = evaluateManualOrderConfirm({
            ...base,
            orderType: 'limit',
            limitPrice: 80,
        })
        expect(
            belowBoundary.deviationGuardActive,
            'exactly 20% below the mark must not activate the guard',
        ).toBe(false)
        expect(belowBoundary.valid).toBe(true)

        const aboveBoundary = evaluateManualOrderConfirm({
            ...base,
            orderType: 'limit',
            limitPrice: 120,
        })
        expect(
            aboveBoundary.deviationGuardActive,
            'exactly 20% above the mark must not activate the guard',
        ).toBe(false)
        expect(aboveBoundary.valid).toBe(true)
    })
})

describe('manual buy dialog shell', () => {
    // Criterion 2: blank start under a visible persistent label; the
    // Available-to-trade figure sources funds_tradable, not funds_available.
    it('opens blank under a persistent label and shows Available to trade from funds_tradable', () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()

        actions.handleManualOrderBuy(row)
        expect(dialogs.length).toBe(1)

        // Blank start: never prefilled from the balance.
        const spend = spendInput()
        expect(
            spend.props?.value ?? null,
            'the spend field must open blank (never prefilled from the balance)',
        ).toBe(null)

        // Visible persistent label: a real label element, not placeholder-only.
        const labelText = findLabels()
            .map((label) => collectText(label).join(' '))
            .join(' ')
        expect(labelText).toMatch(/Spend \(USDC\)/)

        // Available to trade sources funds_tradable (400), not funds_available (1000).
        const text = dialogText()
        expect(text).toMatch(/Available to trade/i)
        expect(text).toContain('400.00')
        expect(
            text,
            'the dialog must not present funds_available as spendable',
        ).not.toContain('1000.00')
    })

    it('shows an explicit unknown state when the funds_tradable feed is missing', () => {
        const row = trade()
        currentRow = row
        const { actions, tradableFunds } = setupActions()
        tradableFunds.value = null

        actions.handleManualOrderBuy(row)
        const text = dialogText()
        expect(text).toMatch(/Available to trade/i)
        expect(
            text,
            'a missing funds feed must render an explicit unknown state',
        ).toMatch(/unknown/i)
        expect(
            text,
            'the unknown state must never invent a numeric figure',
        ).not.toMatch(/Available to trade:?\s*[\d]/)
    })

    // Criterion 3: three-state badge, amber consequence line, Market default.
    it('renders the three-state environment badge, the consequence line, and a Market-default toggle', () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()

        actions.handleManualOrderBuy(row)

        // dry_run -> DEMO (backend enableDemoTrading semantics).
        expect(dialogText()).toContain('DEMO')
        // Amber consequence line names the exchange and the order type.
        const text = dialogText()
        expect(text).toContain('This places a real market order on')
        expect(text).toMatch(/binance/i)

        // The toggle defaults to Market and offers both types as radios
        // (native radio inputs are keyboard-selectable).
        expect(orderTypeGroup().props?.value).toBe('market')
        const radioValues = [
            ...findComponents('Radio'),
            ...findComponents('RadioButton'),
        ]
            .map((radio) => String(radio.props?.value ?? ''))
            .sort()
        expect(radioValues).toEqual(['limit', 'market'])

        // The badge re-renders from the config snapshot: sandbox -> SANDBOX.
        configState.snapshot!.value = {
            dry_run: false,
            sandbox: true,
            exchange: 'binance',
        }
        expect(dialogText()).toContain('SANDBOX')
        expect(dialogText()).not.toContain('DEMO')

        // Neither dry_run nor sandbox -> LIVE.
        configState.snapshot!.value = {
            dry_run: false,
            sandbox: false,
            exchange: 'binance',
        }
        expect(dialogText()).toContain('LIVE')

        // The dry_run === 'false' string convention (config serialization)
        // resolves to LIVE, matching the header indicator.
        configState.snapshot!.value = {
            dry_run: 'false',
            sandbox: false,
            exchange: 'binance',
        }
        expect(dialogText()).toContain('LIVE')
    })

    it('switching to Limit rewrites the consequence line and adds the monitored price field', () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()

        actions.handleManualOrderBuy(row)
        switchOrderType('limit')

        expect(dialogText()).toContain('This places a real limit order on')
        expect(limitPriceInput()).toBeTruthy()
        // The monitoring note: Moonwalker watches the order to fill/cancel.
        expect(dialogText()).toMatch(/monitor/i)
    })

    // Criterion 4: amount-bearing confirm + disabled-with-reason + precision.
    it('makes the confirm amount-bearing once valid and gates invalid states with a reason', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()

        actions.handleManualOrderBuy(row)

        // Blank: the confirm is generic, refuses submission, and the
        // reason renders in the dialog beside the field contract.
        expect(confirmLabel()).not.toMatch(AMOUNT_BEARING_CONFIRM)
        const blankReason = evaluateManualOrderConfirm({
            orderType: 'market',
            spend: null,
            limitPrice: null,
            deviationAcknowledged: false,
            markPrice: row.current_price,
            maxAmount: 400,
            quote: 'USDC',
        }).error
        expect(blankReason).toBeTruthy()
        expect(
            dialogText(),
            'the disabled confirm must show its reason in the dialog',
        ).toContain(blankReason as string)
        expect(await (latestDialog().onPositiveClick as () => Promise<unknown>)()).toBe(
            false,
        )
        expect(posts()).toHaveLength(0)

        // Valid amount: the confirm restates the intent.
        setNumberInput(spendInput(), 500)
        expect(confirmLabel()).toBe('Place 500.00 USDC market buy')

        // The submission reuses the real-order endpoint with the operation id.
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).not.toBe(false)
        const [path, init] = posts()[0]
        expect(init.method).toBe('POST')
        expect(path).toMatch(/\/orders\/buy\/btc-usdc\//i)
        expect(path).toContain('500.00')
        expect(init.headers[MOONWALKER_OPERATION_HEADER]).toBeTruthy()
    })

    it('validates the limit price against exchange precision before arming', async () => {
        // Mark close to the test price so only precision can invalidate.
        const row = trade({ current_price: 1.12 })
        currentRow = row
        const { actions } = setupActions()

        actions.handleManualOrderBuy(row)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        // 9 decimal places against the row's exchange precision of 8.
        setNumberInput(limitPriceInput(), 1.123456789)

        expect(confirmLabel()).not.toMatch(AMOUNT_BEARING_CONFIRM)
        expect(dialogText()).toMatch(/precision|decimal/i)
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).toBe(false)
        expect(posts()).toHaveLength(0)

        // A precision-valid price gates open and carries type + price.
        setNumberInput(limitPriceInput(), 1.12)
        expect(confirmLabel()).toBe('Place 500.00 USDC limit buy')
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).not.toBe(false)
        const [path, init] = posts()[0]
        const request = `${path}${init?.body ?? ''}`
        expect(request).toMatch(/limit/)
        expect(request).toMatch(/1\.12/)
    })

    // Criterion 5: dialog-level deviation guard with exact copy + checkbox.
    it('requires an acknowledgment step beyond 20% deviation and none within it', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()

        actions.handleManualOrderBuy(row)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        // 40% below the 100 mark.
        setNumberInput(limitPriceInput(), 60)

        expect(dialogText()).toContain(
            'This limit is 40% below the current mark. Capital stays reserved until you cancel or it fills.',
        )
        // The acknowledgment checkbox exists and gates the confirm.
        const checkbox = acknowledgmentCheckbox()
        expect(checkbox.props?.checked ?? false).toBeFalsy()
        expect(confirmLabel()).not.toMatch(AMOUNT_BEARING_CONFIRM)
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).toBe(false)
        expect(posts()).toHaveLength(0)

        // Acknowledging enables the amount-bearing confirm.
        const acknowledge = checkbox.props?.['onUpdate:checked']
        expect(typeof acknowledge).toBe('function')
        ;(acknowledge as (value: boolean) => void)(true)
        expect(acknowledgmentCheckbox().props?.checked).toBe(true)
        expect(confirmLabel()).toBe('Place 500.00 USDC limit buy')

        // Exactly 20% below the mark: no acknowledgment step, confirm valid.
        const withinRow = trade()
        currentRow = withinRow
        const second = setupActions()
        second.actions.handleManualOrderBuy(withinRow)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        setNumberInput(limitPriceInput(), 80)
        expect(dialogText()).not.toContain(
            'Capital stays reserved until you cancel or it fills.',
        )
        expect(confirmLabel()).toBe('Place 500.00 USDC limit buy')

        // Exactly 20% above the mark: no acknowledgment step either.
        const third = setupActions()
        third.actions.handleManualOrderBuy(withinRow)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        setNumberInput(limitPriceInput(), 120)
        expect(dialogText()).not.toContain(
            'Capital stays reserved until you cancel or it fills.',
        )
        expect(confirmLabel()).toBe('Place 500.00 USDC limit buy')

        // 30% above the mark: the acknowledgment names the direction.
        const fourth = setupActions()
        fourth.actions.handleManualOrderBuy(withinRow)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        setNumberInput(limitPriceInput(), 130)
        expect(dialogText()).toContain(
            'This limit is 30% above the current mark. Capital stays reserved until you cancel or it fills.',
        )
    })

    // Criterion 6: environment change while open resets confirm + re-renders badge.
    it('resets confirm and re-renders the badge when the environment changes while open', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        expect(confirmLabel()).toBe('Place 500.00 USDC market buy')
        expect(dialogText()).toContain('DEMO')

        // The venue flips while the dialog is open.
        configState.snapshot!.value = {
            dry_run: false,
            sandbox: false,
            exchange: 'binance',
        }
        await flushPromises()

        // The badge re-renders to the new environment before submission.
        expect(dialogText()).toContain('LIVE')
        expect(dialogText()).not.toContain('DEMO')
        // The confirm resets: the pre-change entry no longer arms it and a
        // submission is refused until the operator re-confirms.
        expect(confirmLabel()).not.toMatch(AMOUNT_BEARING_CONFIRM)
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).toBe(false)
        expect(posts()).toHaveLength(0)
    })

    // Criterion 7: typed backend rejections render as inline blocking lines.
    it('renders typed rejections inline with an unblock action', async () => {
        // Armed case: inline line + jump-to-cancel through the cancel endpoint.
        const row = trade()
        currentRow = row
        const armed = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation(
                'rejected',
                'manual_limit_armed',
                'A manual limit is already armed for this deal. Cancel it first.',
            ),
        )

        armed.actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        // The rejection keeps the dialog open (inline, not a silent close).
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).toBe(false)
        const armedText = dialogText()
        expect(armedText).toMatch(/already armed/i)

        // The unblock action: a cancel control inside the dialog.
        let cancelAction: VNodeLike | undefined
        walkVNodes(contentOf(), (vnode) => {
            if (cancelAction) return
            const type = vnode.type
            const isButton =
                (typeof type === 'object' &&
                    type !== null &&
                    (type as { name?: string }).name === 'Button') ||
                type === 'button' ||
                type === 'a'
            if (!isButton) return
            if (!/cancel/i.test(collectText(vnode).join(' '))) return
            if (typeof vnode.props?.onClick === 'function') {
                cancelAction = vnode
            }
        })
        expect(
            cancelAction,
            'the armed rejection must render an unblock cancel action',
        ).toBeTruthy()
        fetchJsonMock.mockResolvedValueOnce(
            mutation('applied', 'mutation_applied', 'The cancel was applied.'),
        )
        ;(cancelAction as VNodeLike).props?.onClick()
        await flushPromises()
        await flushPromises()
        const cancelCall = fetchJsonMock.mock.calls.find(([path]) =>
            String(path).includes('/orders/cancel-manual-limit/'),
        )
        expect(
            cancelCall,
            'the unblock action must cancel through the manual-limit cancel endpoint',
        ).toBeTruthy()

        // Trading paused: the inline line names the condition.
        const pausedRow = trade()
        currentRow = pausedRow
        const paused = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation(
                'rejected',
                'blocked_global_pause',
                'Moonwalker is paused for new exposure. Buy-like actions for BTCUSDC are blocked until you resume.',
            ),
        )
        paused.actions.handleManualOrderBuy(pausedRow)
        setNumberInput(spendInput(), 500)
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).toBe(false)
        expect(dialogText()).toMatch(/paused/i)

        // Denylisted: the inline line names the condition.
        const deniedRow = trade()
        currentRow = deniedRow
        const denied = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation(
                'rejected',
                'pair_denylisted',
                'The pair is denylisted for new entries.',
            ),
        )
        denied.actions.handleManualOrderBuy(deniedRow)
        setNumberInput(spendInput(), 500)
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).toBe(false)
        expect(dialogText()).toMatch(/denylist/i)
    })

    // Criterion 8: mid-flight disable + close allowed + operation-id block.
    it('disables controls mid-flight, allows closing, and blocks a second submission', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        let resolveFlight: ((value: unknown) => void) | undefined
        fetchJsonMock.mockImplementationOnce(
            () =>
                new Promise((resolve) => {
                    resolveFlight = resolve
                }),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        const flight = latestDialog().onPositiveClick() as Promise<unknown>
        await flushPromises()
        await flushPromises()

        // In-flight text names the exchange.
        const text = dialogText()
        expect(text).toMatch(/Placing order on/)
        expect(text).toMatch(/binance/i)
        // The dialog handle enters loading (confirm buttons disable).
        expect(dialogHandles[0].loading).toBe(true)
        // Every dialog form control disables while the order is in flight.
        const controls = formControlVNodes()
        expect(controls.length).toBeGreaterThan(0)
        for (const control of controls) {
            expect(
                control.props?.disabled,
                'every dialog control must disable mid-flight',
            ).toBe(true)
        }
        // The operator may close mid-flight.
        expect(
            latestDialog().closable,
            'the dialog must remain closable mid-flight',
        ).not.toBe(false)

        // A second submission while in flight fires no parallel request.
        const secondPress = latestDialog().onPositiveClick() as Promise<unknown>
        await flushPromises()
        await flushPromises()
        expect(
            posts(),
            'a second submission mid-flight must not fire a parallel request',
        ).toHaveLength(1)

        resolveFlight?.(mutation('applied'))
        await Promise.allSettled([flight, secondPress])
        // Any follow-up for the same intent reuses the persisted operation id.
        const operationIds = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(new Set(operationIds).size).toBe(1)
    })

    it('reuses the persisted operation id when a second submission follows an indeterminate outcome', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(mutation('indeterminate'))

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        // Reopen and retry the same intent.
        actions.handleManualOrderBuy(row)
        expect(dialogs.length).toBe(2)
        setNumberInput(spendInput(), 500)
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const operationIds = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(operationIds).toHaveLength(2)
        expect(
            operationIds[1],
            'the retry must reuse the persisted operation id (registry reuse)',
        ).toBe(operationIds[0])
    })

    // Criterion 9: routine price/P&L feed updates must not invalidate the
    // open dialog; order-relevant changes still do.
    it('keeps the dialog valid when routine price/P&L feeds move', async () => {
        const row = trade()
        currentRow = row
        const { actions, availableFunds } = setupActions()
        fetchJsonMock.mockResolvedValue(mutation('applied'))

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 10)

        // A routine feed tick: mark and P&L move, generation bumps.
        currentRow = {
            ...row,
            current_price: 123.45,
            profit: -12.34,
            profit_percent: -7.5,
        }
        generation.value = 2
        // Funds re-evaluate separately: the spend stays within the new bound.
        availableFunds.value = 20

        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
            'routine price/P&L movement must not force the operator to reopen and re-enter',
        ).not.toBe(false)
        expect(posts()).toHaveLength(1)

        // An order-relevant change (the trade disappears) still invalidates.
        currentRow = undefined
        expect(
            await (latestDialog().onPositiveClick as () => Promise<unknown>)(),
        ).toBe(false)
    })
})

// Review-fix contract (code review, High finding): a confirmed manual-limit
// arm — the backend's typed result for a successfully armed resting order —
// is a PLACED outcome, not an unknown one. The exchange returned the order
// id and the deal's armed slot is set; only the fill is pending. The backend
// reports this as status 'indeterminate' with reason_code
// 'manual_limit_arming_pending' (the journal row stays non-terminal until
// fill/cancel), so the handler must special-case it:
//   - release the deal's operation registry key (the armed single-slot
//     guard, not the operation id, prevents duplicate arms), so the next
//     manual buy on the deal mints a fresh operation id instead of
//     replaying the arm's placement;
//   - close the dialog with a success message;
//   - publish no receipt (the armed indicator is the monitoring surface;
//     the design's armed-receipt surface is deliberately unshipped).
// A GENERIC indeterminate (reason_code other than
// 'manual_limit_arming_pending') keeps the fail-closed treatment pinned
// above: registry reuse, awaiting receipt, error message, open dialog
// (enforced by 'reuses the persisted operation id ...' below and the t7
// receipt-submission suite).
describe('confirmed manual-limit arm result', () => {
    it('releases the operation id so the next submission for the deal mints a fresh one', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation(
                'indeterminate',
                'manual_limit_arming_pending',
                'The manual limit order was placed and is monitored; the fill outcome is not yet known.',
            ),
        )

        actions.handleManualOrderBuy(row)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        setNumberInput(limitPriceInput(), 95)
        const first = await (
            latestDialog().onPositiveClick as () => Promise<unknown>
        )()
        expect(
            first,
            'a confirmed arm must close the dialog (resolve other than false)',
        ).not.toBe(false)

        // A second manual buy on the same deal must not inherit the arm's
        // operation id: the registry key was released on the confirmed arm.
        actions.handleManualOrderBuy(row)
        expect(dialogs.length).toBe(2)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        setNumberInput(limitPriceInput(), 95)
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const operationIds = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(operationIds).toHaveLength(2)
        expect(
            operationIds[1],
            'a confirmed arm must release the operation id; the next manual buy mints a fresh one',
        ).not.toBe(operationIds[0])
    })

    it('closes with a success message and publishes no awaiting receipt on a confirmed arm', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        const armOperationId = 'op-arm-confirmed'
        fetchJsonMock.mockResolvedValueOnce({
            result: '',
            mutation: {
                operation_id: armOperationId,
                symbol: 'BTC/USDC',
                action: 'manual_limit_buy',
                status: 'indeterminate',
                reason_code: 'manual_limit_arming_pending',
                user_message:
                    'The manual limit order was placed and is monitored; the fill outcome is not yet known.',
                exchange_order_id: 'exchange-arm-1',
                client_order_id: null,
                persisted_execution_id: null,
            },
        })

        actions.handleManualOrderBuy(row)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        setNumberInput(limitPriceInput(), 95)
        const closed = await (
            latestDialog().onPositiveClick as () => Promise<unknown>
        )()

        expect(
            closed,
            'a confirmed arm must close the dialog (resolve other than false)',
        ).not.toBe(false)
        expect(
            message.success.mock.calls.length,
            'a confirmed arm must announce success exactly once',
        ).toBe(1)
        expect(
            message.error.mock.calls.length,
            'a confirmed arm must never surface an error message',
        ).toBe(0)
        expect(
            manualOrderReceiptStore()
                .list()
                .some((receipt) => receipt.operationId === armOperationId),
            'a confirmed arm must not publish an awaiting receipt (the armed indicator is the monitoring surface)',
        ).toBe(false)
    })
})

// Re-review P1 contract: when the backend reports the unconfirmed arm
// (manual_limit_arming_unconfirmed — the placement quarantined for
// placement recovery), the client must signal the recovery surfaces to
// refresh so the failure notice and recovery controls appear without a
// page reload. A confirmed arm (or any other outcome) must not signal.
describe('unconfirmed arm signals the recovery surfaces', () => {
    it('signals the refresh when the backend reports an unconfirmed arm', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation(
                'indeterminate',
                'manual_limit_arming_unconfirmed',
                'The manual limit order was placed on the exchange, but Moonwalker could not arm its monitor. Reconcile the order before placing anything new.',
            ),
        )
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value

        actions.handleManualOrderBuy(row)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        setNumberInput(limitPriceInput(), 95)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(
            token.value,
            'an unconfirmed arm must signal the recovery surfaces to refresh',
        ).toBe(before + 1)
    })

    it('does not signal the refresh for a confirmed arm', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation(
                'indeterminate',
                'manual_limit_arming_pending',
                'The manual limit order was placed and is monitored; the fill outcome is not yet known.',
            ),
        )
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value

        actions.handleManualOrderBuy(row)
        switchOrderType('limit')
        setNumberInput(spendInput(), 500)
        setNumberInput(limitPriceInput(), 95)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(
            token.value,
            'a confirmed arm must not signal the recovery surfaces',
        ).toBe(before)
    })
})

// Review-fix contract (code review, blocking finding 2): an
// operation_payload_mismatch rejection proves the operation id is bound to
// a recorded placement whose resolution the client cannot see — the
// handler must RETAIN the registry key so a retry reuses the id instead of
// minting a fresh one that could race the original attempt (e.g. a
// quarantined limit whose fill is unresolved). Every other rejection is a
// pre-journal refusal and keeps releasing the key.
//
// Re-review P1 refinement: the backend splits the mismatch by the recorded
// placement's resolution — 'operation_payload_mismatch_resolved' means the
// recorded order is definitively complete/rejected, so the client RELEASES
// the key (otherwise a resolved order locks the dialog out for the session);
// the plain mismatch code keeps the retention contract above.
describe('payload-mismatch rejection keeps the retry id', () => {
    const MISMATCH_MESSAGE =
        'This operation id was already used with a different order; no duplicate order was sent.'

    it('retains the operation id so the next submission reuses it', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation('rejected', 'operation_payload_mismatch', MISMATCH_MESSAGE),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        // Reopen and submit again: the retained key must hand the same
        // operation id to the retry.
        actions.handleManualOrderBuy(row)
        expect(dialogs.length).toBe(2)
        setNumberInput(spendInput(), 500)
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const operationIds = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(operationIds).toHaveLength(2)
        expect(
            operationIds[1],
            'a payload-mismatch rejection must retain the retry id',
        ).toBe(operationIds[0])
    })

    it('releases the operation id on other rejections so the next submission mints a fresh one', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation(
                'rejected',
                'manual_limit_armed',
                'A manual limit order is already armed for this deal; only one armed manual limit is allowed.',
            ),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        actions.handleManualOrderBuy(row)
        expect(dialogs.length).toBe(2)
        setNumberInput(spendInput(), 500)
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const operationIds = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(operationIds).toHaveLength(2)
        expect(
            operationIds[1],
            'non-mismatch rejections must release the id; the retry mints a fresh one',
        ).not.toBe(operationIds[0])
    })

    it('keeps the dialog open and renders the rejection line on a payload mismatch', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation('rejected', 'operation_payload_mismatch', MISMATCH_MESSAGE),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        const result = await (
            latestDialog().onPositiveClick as () => Promise<unknown>
        )()

        expect(
            result,
            'the dialog must stay open on a mismatch rejection',
        ).toBe(false)
        expect(
            dialogText(),
            'the mismatch rejection line must render in the dialog',
        ).toMatch(/already used with a different order/i)
    })

    it('releases the operation id on a resolved mismatch so the next submission mints a fresh one', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(
            mutation(
                'rejected',
                'operation_payload_mismatch_resolved',
                'This operation id was already used with a different order that has since resolved; no duplicate order was sent. You may submit a new order.',
            ),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        const result = await (
            latestDialog().onPositiveClick as () => Promise<unknown>
        )()

        // The dialog stays open, but the key is released: the retry must
        // not be locked out behind the resolved order's id.
        expect(result).toBe(false)
        actions.handleManualOrderBuy(row)
        expect(dialogs.length).toBe(2)
        setNumberInput(spendInput(), 500)
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const operationIds = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(operationIds).toHaveLength(2)
        expect(
            operationIds[1],
            'a resolved mismatch must release the retry id',
        ).not.toBe(operationIds[0])
    })
})

// Re-review round-6 P1 contract: a retained operation id belongs to an order
// placement recovery terminally resolved. Reusing it for a fresh manual buy
// would let the backend silently dedup against the recovered order (a
// matching replay returns the journal outcome, no new order) while the
// dialog reports a false placement success. The terminal recovery result
// marks the id recovered module-side; the next acquire for the same deal
// must release the key and mint a fresh identity. A retained id that is
// NOT recovered keeps the existing reuse contract (pinned by
// 'reuses the persisted operation id when a second submission follows an
// indeterminate outcome' above).
describe('recovered operation ids are never reused', () => {
    it('mints a fresh operation id after the retained id was terminally recovered', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(mutation('indeterminate'))

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(retainedId).toBeTruthy()

        // Placement recovery resolved the quarantined order under the
        // retained id (the mark and receipt settlement happen module-side
        // in the recovery composable's terminal result path).
        markManualOrderOperationRecovered(retainedId)

        actions.handleManualOrderBuy(row)
        expect(dialogs.length).toBe(2)
        setNumberInput(spendInput(), 500)
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const operationIds = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(operationIds).toHaveLength(2)
        expect(
            operationIds[1],
            'a recovered operation id must never be reused; the next manual buy mints a fresh one',
        ).not.toBe(operationIds[0])
    })
})

// Re-review round-6 P2 contract: the backend conflict guard rewrites a
// blocked submission's response to the BLOCKING placement's operation id
// (backend regression:
// test_arming_is_blocked_by_a_quarantined_manual_limit_placement). The
// receipt store merges per operation id with recency precedence, so
// publishing the attempted order's details under that foreign id would
// overwrite the original order's receipt record. The handler must refresh
// the recovery surfaces instead — the blocking placement is theirs to
// resolve.
describe('a blocked buy never overwrites the blocking order receipt', () => {
    it('refreshes recovery without publishing under a foreign operation id', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        const blockingOperationId = 'op-quarantined-arm-block'
        // The original quarantined limit's awaiting receipt — the record a
        // fresh blocked attempt must never replace. Date.now() keeps it
        // within the store's recency-merge window (a fresh publish at the
        // same-or-later stamp overwrites; the guard must prevent that).
        manualOrderReceiptStore().publish({
            operationId: blockingOperationId,
            symbol: 'BTC/USDC',
            dealId: 'deal-1',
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
            updatedAt: Date.now(),
        })
        fetchJsonMock.mockResolvedValueOnce({
            result: '',
            mutation: {
                operation_id: blockingOperationId,
                symbol: 'BTC/USDC',
                action: 'manual_buy',
                status: 'quarantined',
                reason_code: 'manual_limit_arming_unconfirmed',
                user_message:
                    'The manual limit order was placed on the exchange, but Moonwalker could not arm its monitor. Reconcile the order before placing anything new.',
                exchange_order_id: null,
                client_order_id: null,
                persisted_execution_id: null,
            },
        })
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value

        // A fresh MARKET buy on the deal — blocked by the quarantined limit,
        // the response rewritten to the blocking placement's operation id.
        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const published = manualOrderReceiptStore()
            .list()
            .find((receipt) => receipt.operationId === blockingOperationId)
        expect(
            published?.orderType,
            'the original order receipt must keep its own details — the blocked attempt must never overwrite it',
        ).toBe('limit')
        expect(published?.limitPrice).toBe(95)
        expect(
            token.value,
            'a foreign operation id must signal the recovery surfaces',
        ).toBeGreaterThan(before)
    })
})

// Re-review round-7 P1 contract: a 'deduplicated' manual-buy response means
// the journal already holds the durable outcome — the exchange received NO
// new order. This is the lost-repair-response case: repair committed while
// its response was lost, the recovered mark never landed, and a same-payload
// retry dedups. The dialog must report the replay explicitly instead of a
// false placement success, and refresh the recovery surfaces.
describe('a deduplicated result reports the replay, not a fresh placement', () => {
    it('reports the replay and refreshes recovery without claiming a new order', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(mutation('deduplicated'))
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const successCalls = message.success.mock.calls
        expect(successCalls.length).toBe(1)
        const text = String(successCalls[0][0])
        expect(
            text,
            'a deduplicated result must not report a fresh placement',
        ).not.toMatch(/placed/i)
        expect(text).toMatch(/already recorded/i)
        expect(text).toMatch(/no new order was sent/i)
        expect(
            token.value,
            'a replay must signal the recovery surfaces',
        ).toBe(before + 1)
    })

    it('keeps the placement success for an applied result', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const successCalls = message.success.mock.calls
        expect(successCalls.length).toBe(1)
        expect(String(successCalls[0][0])).toMatch(
            /Placed .* manual market buy/,
        )
        expect(
            token.value,
            'an applied result must not signal the recovery surfaces',
        ).toBe(before)
    })
})

// Re-review round-8 P2 contract: a 'deduplicated' replay after a lost
// repair response carries no receipt carrier. Publishing a 'filled'
// receipt without evidence renders as an awaiting card (no fill figures,
// Dismiss hidden) — stuck on a resolved operation. Settle the awaiting
// receipt instead; a carrier-bearing replay keeps publishing the evidence.
describe('a deduplicated replay settles the receipt surface', () => {
    it('settles the awaiting receipt on a carrier-less deduplicated replay', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        // The original awaiting receipt under the echoed operation id (in
        // production the echo equals the submitted id; the fixture uses a
        // unique id so the store's dismissal set stays isolated per test).
        manualOrderReceiptStore().publish({
            operationId: 'op-t24-settle',
            symbol: 'BTC/USDC',
            dealId: 'deal-1',
            orderType: 'market',
            state: 'awaiting',
            quote: 'USDC',
            base: 'BTC',
            requestedSpend: 500,
            executedCost: null,
            filledQuantity: null,
            averagePrice: null,
            fee: null,
            exchangeOrderId: null,
            limitPrice: null,
            filledSoFar: null,
            requestedAmount: null,
            reservedQuote: null,
            updatedAt: Date.now(),
        })
        fetchJsonMock.mockResolvedValueOnce({
            result: '',
            mutation: {
                operation_id: 'op-t24-settle',
                symbol: 'BTC/USDC',
                action: 'manual_buy',
                status: 'deduplicated',
                reason_code: 'deduplicated',
                user_message: 'Buy outcome: deduplicated',
                exchange_order_id: null,
                client_order_id: null,
                persisted_execution_id: null,
                journal_resolved: true,
            },
        })

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(
            manualOrderReceiptStore().isDismissed('op-t24-settle'),
            'a carrier-less replay must settle the awaiting receipt',
        ).toBe(true)
        expect(
            manualOrderReceiptStore().list().some(
                (receipt) => receipt.operationId === 'op-t24-settle',
            ),
            'no receipt (filled or awaiting) stays active under the resolved id',
        ).toBe(false)
    })

    it('keeps publishing the filled receipt when the replay carries evidence', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce({
            result: '',
            mutation: {
                operation_id: 'op-t24-carrier',
                symbol: 'BTC/USDC',
                action: 'manual_buy',
                status: 'deduplicated',
                reason_code: 'deduplicated',
                user_message: 'Buy outcome: deduplicated',
                exchange_order_id: 'exchange-receipt-1',
                client_order_id: null,
                persisted_execution_id: null,
                receipt: {
                    intended_spend: 25,
                    filled_quantity: 0.002,
                    average_price: 25000,
                    fee: 0.0005,
                    exchange_order_id: 'exchange-receipt-1',
                },
            },
        })

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const published = manualOrderReceiptStore()
            .list()
            .find((receipt) => receipt.operationId === 'op-t24-carrier')
        expect(published?.state).toBe('filled')
        expect(published?.filledQuantity).toBeCloseTo(0.002, 10)
        expect(published?.averagePrice).toBeCloseTo(25000, 10)
    })
})

// Re-review round-9 P1 contract: a retained id that recovery resolved
// terminally belongs to a GENUINELY NEW order, not a retry of an
// uncertain attempt — the freshness gate must not be skipped for it.
// If the position changed while the order sat in recovery (a repair
// confirmed a fill) or the deal was replaced, the dialog must block
// instead of minting a fresh id under the dialog-open confirmation.
describe('a recovered id retires before the freshness check', () => {
    it('blocks the fresh-id mint when the deal changed while the id sat in recovery', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(mutation('indeterminate'))

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(retainedId).toBeTruthy()

        // Placement recovery terminally resolved the quarantined order
        // under the retained id (module-side mark; the receipt settlement
        // is the recovery composable's job).
        markManualOrderOperationRecovered(retainedId)

        // The position changed while the order sat in recovery: the live
        // row no longer matches the fingerprint the dialog captured at
        // open (e.g. the repair confirmed a fill).
        currentRow = trade({ amount: 2, cost: 200 })

        // Confirm the STILL-OPEN dialog — this would be a fresh order
        // under a fresh id, not a retry of the uncertain attempt.
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(
            posts(),
            'a fresh order must never submit under the stale dialog-open confirmation',
        ).toHaveLength(1)
        expect(message.error).toHaveBeenCalledWith(
            'Trade data changed. Close this dialog and review the action again.',
        )
    })
})

// Re-review round-9 P2 contract: a durable terminal rejection — a replay
// of a resolved recorded placement (a repair-recorded zero-fill cancel or
// dismissal whose response was lost) or the resolved-mismatch variant —
// is the durable outcome of the operation the id identifies. The dialog
// settles the awaiting receipt under the echoed id and refreshes the
// recovery surfaces (the round-8 carrier-less dedup's settlement shape).
// A pre-submission denial has no awaiting receipt under the echoed id,
// so its receipts stay intact.
describe('a durable terminal rejection settles the receipt surface', () => {
    function echoMutation(
        submittedId: string,
        status: OrderMutationStatus,
        reasonCode?: string,
        journalResolved = false,
    ) {
        return {
            result: '',
            mutation: {
                ...mutation(
                    status,
                    reasonCode,
                    undefined,
                    journalResolved,
                ).mutation,
                operation_id: submittedId,
            },
        }
    }

    function stageEchoingAttempts(
        secondResponse: (submittedId: string) => unknown,
    ) {
        // The first attempt is uncertain: the response echoes the
        // submitted id, so the awaiting receipt publishes under it (the
        // T17 non-foreign path) and the registry key retains. The second
        // attempt replays the staged durable outcome under the same id.
        let attempt = 0
        fetchJsonMock.mockImplementation(
            async (
                _url: unknown,
                init?: {
                    headers?: Record<string, string>
                    method?: string
                },
            ) => {
                if (init?.method !== 'POST') {
                    throw new Error('unexpected non-POST fetch')
                }
                const submittedId =
                    init?.headers?.[MOONWALKER_OPERATION_HEADER] ?? ''
                attempt += 1
                if (attempt === 1) {
                    return echoMutation(submittedId, 'indeterminate')
                }
                return secondResponse(submittedId)
            },
        )
    }

    it('settles the awaiting receipt on a rejected replay of a resolved placement', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value
        // The repair recorded a zero-fill cancel (terminal REJECTED); its
        // response was lost, so the retry replays the durable outcome
        // under the retained key (no recovered mark was set).
        stageEchoingAttempts((submittedId) =>
            echoMutation(
                submittedId,
                'rejected',
                'exchange_order_canceled',
                true,
            ),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const [submittedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(submittedId).toBeTruthy()
        expect(
            manualOrderReceiptStore()
                .list()
                .some(
                    (receipt) =>
                        receipt.operationId === submittedId &&
                        receipt.state === 'awaiting',
                ),
            'the first attempt must publish the awaiting receipt under the submitted id',
        ).toBe(true)

        // The retry replays the durable terminal rejection.
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(
            manualOrderReceiptStore().isDismissed(submittedId),
            'a rejected replay of a resolved placement must settle the awaiting receipt',
        ).toBe(true)
        expect(
            manualOrderReceiptStore()
                .list()
                .some((receipt) => receipt.operationId === submittedId),
            'no receipt stays active under the resolved id',
        ).toBe(false)
        expect(
            token.value,
            'the resolution must refresh the recovery surfaces',
        ).toBe(before + 1)
    })

    it('settles the awaiting receipt on a resolved payload mismatch', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value
        // The recorded placement is definitively resolved (repair
        // completed it); a changed-payload retry under the same id
        // reports the release-eligible mismatch variant.
        stageEchoingAttempts((submittedId) =>
            echoMutation(
                submittedId,
                'rejected',
                'operation_payload_mismatch_resolved',
                true,
            ),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const [submittedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(submittedId).toBeTruthy()

        // The changed-payload retry: a different spend under the same id.
        setNumberInput(spendInput(), 400)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(
            manualOrderReceiptStore().isDismissed(submittedId),
            'a resolved mismatch must settle the awaiting receipt',
        ).toBe(true)
        expect(token.value).toBe(before + 1)
    })

    it('keeps receipts intact for a pre-submission denial', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value
        // A fresh submission denied before any placement: no awaiting
        // receipt exists under the echoed id.
        fetchJsonMock.mockResolvedValueOnce(
            mutation('rejected', 'blocked_global_pause'),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const [submittedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(
            manualOrderReceiptStore().isDismissed(submittedId),
            'a pre-submission denial must not dismiss any receipt',
        ).toBe(false)
        expect(
            token.value,
            'a pre-submission denial leaves the recovery surfaces alone',
        ).toBe(before)
    })

    // Scoped re-verification P2: the manual-limit path's trade-state
    // lookup runs BEFORE the journal replay check — a retry under a
    // retained id can receive trade_state_unavailable without the
    // journal ever being consulted. That rejection carries no
    // journal-resolution marker, so it must not earn a permanent receipt
    // dismissal: the original order may still be live, and the awaiting
    // receipt is the operator's monitoring surface for it.
    it('keeps the awaiting receipt on a pre-journal rejection', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value
        stageEchoingAttempts((submittedId) =>
            echoMutation(submittedId, 'rejected', 'trade_state_unavailable'),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const [submittedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(submittedId).toBeTruthy()
        expect(
            manualOrderReceiptStore()
                .list()
                .some(
                    (receipt) =>
                        receipt.operationId === submittedId &&
                        receipt.state === 'awaiting',
                ),
            'the first attempt must publish the awaiting receipt under the submitted id',
        ).toBe(true)

        // The retry receives the pre-journal rejection.
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(
            manualOrderReceiptStore().isDismissed(submittedId),
            'a pre-journal rejection must not dismiss the awaiting receipt',
        ).toBe(false)
        expect(
            manualOrderReceiptStore()
                .list()
                .some((receipt) => receipt.operationId === submittedId),
            'the awaiting receipt stays the monitoring surface',
        ).toBe(true)
        expect(
            token.value,
            'a pre-journal rejection leaves the recovery surfaces alone',
        ).toBe(before)
    })

    // Scoped-verification P2-C contract: receipt settlement requires
    // evidence of terminal resolution. The store's dismissal is permanent
    // (publish never clears the dismissed set), so an unearned dismissal
    // hides later publications under the id — the plain
    // operation_payload_mismatch (the recorded placement may still be
    // unresolved) must keep the awaiting receipt: it is the operator's
    // monitoring surface for a live placement.
    it('keeps the awaiting receipt on the plain unresolved payload mismatch', async () => {
        const row = trade()
        currentRow = row
        const { actions } = setupActions()
        const token = useManualOrderRecoveryRefreshToken()
        const before = token.value
        // The first attempt is uncertain (the awaiting receipt publishes
        // under the echoed id); the retry changes the spend under the same
        // id while the recorded placement is still unresolved — the backend
        // reports the plain retention code.
        stageEchoingAttempts((submittedId) =>
            echoMutation(submittedId, 'rejected', 'operation_payload_mismatch'),
        )

        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        const [submittedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(submittedId).toBeTruthy()

        // The changed-payload retry under the retained id.
        setNumberInput(spendInput(), 400)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(
            manualOrderReceiptStore().isDismissed(submittedId),
            'an unresolved payload mismatch must not dismiss the awaiting receipt',
        ).toBe(false)
        expect(
            manualOrderReceiptStore()
                .list()
                .some(
                    (receipt) =>
                        receipt.operationId === submittedId &&
                        receipt.state === 'awaiting',
                ),
            'the awaiting receipt stays the monitoring surface for the unresolved placement',
        ).toBe(true)
        expect(
            token.value,
            'an unresolved mismatch leaves the recovery surfaces alone',
        ).toBe(before)

        // The retry key stays retained: the next confirm reuses the id
        // (a fresh mint would race the possibly-live original attempt).
        fetchJsonMock.mockResolvedValueOnce(
            echoMutation(submittedId, 'indeterminate'),
        )
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()
        const thirdId = posts()[2]?.[1]?.headers?.[MOONWALKER_OPERATION_HEADER]
        expect(
            thirdId,
            'the retained key must survive the unresolved mismatch',
        ).toBe(submittedId)
    })
})

// Scoped re-verification P1 contract: a position-changing recovery (a
// 'completed' repair — the exchange effect was applied, a booked fill
// moves the deal) must not let the stale pre-recovery row authorize a
// fresh-id mint. The gate's proof is CONTENT, not a receipt time: the
// flagged confirm fetches the authoritative open-trades snapshot (the
// request is issued after the repair response, so the read reflects
// committed state) and compares the deal's projected fingerprint against
// the dialog-open capture. Changed, missing, or unprovable -> block with
// review guidance (the retained key keeps the block durable); proven
// unchanged -> the mint proceeds under a fresh id.
describe('a position-changing recovery gates the fresh-id mint', () => {
    // The raw server row for the deal (the snapshot's shape): integers as
    // the database serializes them. The captured row carries the store
    // projection of it — the runtime shape the feed produces (projected
    // numeric strings) — so the gate's snapshot projection and the
    // dialog-open capture fingerprint identically (the production basis:
    // server raw -> store projection -> capture).
    function rawDealRow(): Record<string, unknown> {
        return {
            id: 1,
            deal_id: 'deal-1',
            symbol: 'BTC/USDC',
            amount: 1,
            cost: 100,
            current_price: 100,
        }
    }

    function capturedRow(): OpenTradeRow {
        return {
            ...trade(),
            ...normalizeOpenTradeRow(rawDealRow()),
        } as OpenTradeRow
    }

    function changedRawDealRow(): Record<string, unknown> {
        // The post-repair position: the repair booked a fill.
        return { ...rawDealRow(), amount: 2, cost: 200 }
    }

    function capturedChangedRow(): OpenTradeRow {
        return {
            ...trade(),
            ...normalizeOpenTradeRow(changedRawDealRow()),
        } as OpenTradeRow
    }

    async function stageIndeterminateFirstAttempt(row: OpenTradeRow) {
        currentRow = row
        const { actions } = setupActions()
        fetchJsonMock.mockResolvedValueOnce(mutation('indeterminate'))
        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()
        const [submittedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(submittedId).toBeTruthy()
        return { actions, submittedId }
    }

    it('blocks the mint while the authoritative snapshot shows a changed position', async () => {
        const row = capturedRow()
        const { actions } = await stageIndeterminateFirstAttempt(row)
        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )

        // The repair confirmed a booked fill; the store row is still the
        // pre-repair projection.
        markManualOrderOperationRecovered(retainedId, {
            positionMayHaveChanged: true,
        })

        // The authoritative snapshot reflects the post-repair position.
        fetchJsonMock.mockResolvedValueOnce([changedRawDealRow()])
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()
        expect(
            posts(),
            'the changed position must block the mint',
        ).toHaveLength(1)
        expect(message.error).toHaveBeenCalledWith(
            'This order was resolved by placement recovery and the deal position may have changed. Close this dialog and review the current position before placing a new order.',
        )

        // The retained key keeps the block durable across confirms.
        fetchJsonMock.mockResolvedValueOnce([changedRawDealRow()])
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()
        expect(
            posts(),
            'the durable block must survive a second confirm',
        ).toHaveLength(1)
    })

    it('mints a fresh id when the authoritative snapshot proves the position unchanged', async () => {
        const row = capturedRow()
        const { actions } = await stageIndeterminateFirstAttempt(row)
        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        markManualOrderOperationRecovered(retainedId, {
            positionMayHaveChanged: true,
        })

        // The repair resolved the placement without moving this deal's
        // position: the authoritative snapshot matches the capture.
        fetchJsonMock.mockResolvedValueOnce([rawDealRow()])
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(
            posts(),
            'the proven-unchanged position authorizes the mint',
        ).toHaveLength(2)
        const ids = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(ids[1], 'the recovered id must never be reused').not.toBe(ids[0])
    })

    it('blocks the mint when the authoritative snapshot omits the deal', async () => {
        const row = capturedRow()
        const { actions } = await stageIndeterminateFirstAttempt(row)
        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        markManualOrderOperationRecovered(retainedId, {
            positionMayHaveChanged: true,
        })

        // The deal is gone from the authoritative state (closed or
        // replaced): unprovable — fail closed.
        fetchJsonMock.mockResolvedValueOnce([])
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(posts()).toHaveLength(1)
        expect(message.error).toHaveBeenCalledWith(
            'This order was resolved by placement recovery and the deal position may have changed. Close this dialog and review the current position before placing a new order.',
        )
    })

    it('blocks the mint when the authoritative snapshot fetch fails', async () => {
        const row = capturedRow()
        const { actions } = await stageIndeterminateFirstAttempt(row)
        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        markManualOrderOperationRecovered(retainedId, {
            positionMayHaveChanged: true,
        })

        // The proof is unreachable: an unprovable position never
        // authorizes a new order.
        fetchJsonMock.mockRejectedValueOnce(new Error('snapshot unavailable'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(posts()).toHaveLength(1)
        expect(message.error).toHaveBeenCalledWith(
            'This order was resolved by placement recovery and the deal position may have changed. Close this dialog and review the current position before placing a new order.',
        )
    })

    it('completes the review path when the operator reopens against the updated row', async () => {
        const row = capturedRow()
        const { actions } = await stageIndeterminateFirstAttempt(row)
        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        markManualOrderOperationRecovered(retainedId, {
            positionMayHaveChanged: true,
        })

        // Confirm against the stale capture blocks (the snapshot shows
        // the post-repair position).
        fetchJsonMock.mockResolvedValueOnce([changedRawDealRow()])
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()
        expect(posts()).toHaveLength(1)

        // The operator reviews the updated position and reopens the
        // dialog against it; the snapshot now matches the new capture.
        const updatedRow = capturedChangedRow()
        currentRow = updatedRow
        actions.handleManualOrderBuy(updatedRow)
        expect(dialogs.length).toBe(2)
        setNumberInput(spendInput(), 500)
        fetchJsonMock.mockResolvedValueOnce([changedRawDealRow()])
        fetchJsonMock.mockResolvedValueOnce(mutation('applied'))
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()

        expect(posts()).toHaveLength(2)
        const ids = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(
            ids[1],
            'the reopened dialog submits under a fresh id',
        ).not.toBe(retainedId)
    })

    // Scoped re-verification #2 P0: the confirm handler's re-entry guard
    // precedes the snapshot proof's await — a second confirm fired before
    // the proof resolves must be rejected by the in-flight lock, not race
    // the first handler's freshly minted id into a second submission.
    it('rejects a second confirm that races the snapshot proof', async () => {
        const row = capturedRow()
        await stageIndeterminateFirstAttempt(row)
        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        markManualOrderOperationRecovered(retainedId, {
            positionMayHaveChanged: true,
        })

        // The proof passes (the snapshot proves the position unchanged);
        // POSTs resolve as applied.
        fetchJsonMock.mockImplementation(
            async (
                _url: unknown,
                init?: { method?: string },
            ) => (init?.method === 'POST' ? mutation('applied') : [rawDealRow()]),
        )

        // Two confirms fire before either snapshot read resolves.
        const first = latestDialog().onPositiveClick as () => Promise<unknown>
        const second = latestDialog().onPositiveClick as () => Promise<unknown>
        await Promise.all([first(), second()])
        await flushPromises()

        expect(
            posts(),
            'one dialog confirmation must produce at most one submission',
        ).toHaveLength(2)
        expect(
            fetchJsonMock.mock.calls.filter(
                ([, init]) => init?.method !== 'POST',
            ).length,
            'the losing confirm must not even start a second snapshot read',
        ).toBe(1)
        const ids = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        expect(
            ids[1],
            'the mint proceeds under a single fresh id',
        ).not.toBe(retainedId)
    })


// Scoped re-verification #4 P0: the venue check runs BEFORE the snapshot
// proof's await, and the server executes under its CURRENT configuration.
// A venue change during the proof wait (config hot-reload from another
// tab) must abort the handler before it releases the retained id — a
// demo-confirmed buy must never route to live trading without
// re-confirmation.

    it('resets the confirm instead of submitting when the venue flips live mid-proof', async () => {
        const row = capturedRow()
        await stageIndeterminateFirstAttempt(row)
        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        markManualOrderOperationRecovered(retainedId, {
            positionMayHaveChanged: true,
        })

        // The proof is deferred: the venue flips while the snapshot read
        // is in flight (another tab activated live trading — the config
        // hot-reloads into this client's snapshot store).
        let resolveSnapshot!: (value: unknown) => void
        fetchJsonMock.mockImplementationOnce(
            () =>
                new Promise((resolve) => {
                    resolveSnapshot = resolve
                }),
        )
        const pendingConfirm = (
            latestDialog().onPositiveClick as () => Promise<unknown>
        )()
        configState.snapshot!.value = {
            dry_run: false,
            sandbox: false,
            exchange: 'binance',
        }
        resolveSnapshot([rawDealRow()])
        await pendingConfirm
        await flushPromises()

        expect(
            posts(),
            'a venue change during the proof must block the submission',
        ).toHaveLength(1)
        expect(
            spendInput().props?.value,
            'the confirm resets for re-confirmation against the new venue (the entry check contract)',
        ).toBeNull()

        // The lock released: back on demo, the operator re-confirms and
        // the flagged path completes.
        configState.snapshot!.value = { ...DEMO_SNAPSHOT }
        fetchJsonMock.mockImplementation(
            async (
                _url: unknown,
                init?: { method?: string },
            ) =>
                init?.method === 'POST'
                    ? mutation('applied')
                    : [rawDealRow()],
        )
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()
        expect(posts()).toHaveLength(2)
    })

    // Scoped re-verification #4 P1: during the proof await, a dismissal
    // (Cancel/X/ESC/mask) closes the dialog — the pending handler must
    // abort post-await (no POST, lock released, key retained, silent)
    // instead of minting and submitting after the dialog is gone.
    it('sends no POST when the dialog is dismissed while the proof is in flight', async () => {
        const row = capturedRow()
        const { actions } = await stageIndeterminateFirstAttempt(row)
        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        markManualOrderOperationRecovered(retainedId, {
            positionMayHaveChanged: true,
        })

        // The proof is deferred; the operator dismisses the dialog while
        // the read is in flight (Cancel — the dialog API's dismissal
        // hooks: onNegativeClick + onClose).
        let resolveSnapshot!: (value: unknown) => void
        fetchJsonMock.mockImplementationOnce(
            () =>
                new Promise((resolve) => {
                    resolveSnapshot = resolve
                }),
        )
        const pendingConfirm = (
            latestDialog().onPositiveClick as () => Promise<unknown>
        )()
        ;(latestDialog().onNegativeClick as (() => void) | undefined)?.()
        const errorsBefore = message.error.mock.calls.length
        const successesBefore = message.success.mock.calls.length
        resolveSnapshot([rawDealRow()])
        await pendingConfirm
        await flushPromises()

        expect(
            posts(),
            'a dismissed confirmation must never submit',
        ).toHaveLength(1)
        expect(
            message.error.mock.calls.length,
            'the dismissal abort is silent',
        ).toBe(errorsBefore)
        expect(
            message.success.mock.calls.length,
            'the dismissal abort is silent',
        ).toBe(successesBefore)

        // The lock released and the retained key stays retained: the
        // reopened dialog's confirm runs the gate again (one proof fetch)
        // and mints under a fresh id.
        fetchJsonMock.mockImplementation(
            async (
                _url: unknown,
                init?: { method?: string },
            ) =>
                init?.method === 'POST'
                    ? mutation('applied')
                    : [rawDealRow()],
        )
        const getsBefore = fetchJsonMock.mock.calls.filter(
            ([, init]) => init?.method !== 'POST',
        ).length
        currentRow = row
        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()
        expect(posts()).toHaveLength(2)
        expect(
            fetchJsonMock.mock.calls.filter(
                ([, init]) => init?.method !== 'POST',
            ).length,
            'the reopened confirm re-ran the gate (the retained key survived)',
        ).toBe(getsBefore + 1)
    })

    // Scoped re-verification #5 P2 (T46): the dismissal check must come
    // IMMEDIATELY after the await — a dismissed dialog must not show a
    // trade-review error when the proof then fails or shows a changed
    // position (the T44 silent-abort contract extends to the block paths).
    it('shows no trade-review error when a dismissed proof fails', async () => {
        const row = capturedRow()
        const { actions } = await stageIndeterminateFirstAttempt(row)
        const [retainedId] = posts().map(
            ([, init]) => init.headers[MOONWALKER_OPERATION_HEADER],
        )
        markManualOrderOperationRecovered(retainedId, {
            positionMayHaveChanged: true,
        })

        // The proof is deferred; the operator dismisses; the proof then
        // FAILS (the snapshot fetch rejects — unprovable position).
        let rejectSnapshot!: (reason: unknown) => void
        fetchJsonMock.mockImplementationOnce(
            () =>
                new Promise((_resolve, reject) => {
                    rejectSnapshot = reject
                }),
        )
        const pendingConfirm = (
            latestDialog().onPositiveClick as () => Promise<unknown>
        )()
        ;(latestDialog().onNegativeClick as (() => void) | undefined)?.()
        const errorsBefore = message.error.mock.calls.length
        rejectSnapshot(new Error('snapshot unavailable'))
        await pendingConfirm
        await flushPromises()

        expect(
            posts(),
            'a dismissed confirmation must never submit',
        ).toHaveLength(1)
        expect(
            message.error.mock.calls.length,
            'a dismissed proof failure must not surface the trade-review error',
        ).toBe(errorsBefore)

        // The lock released and the key retained: the reopened dialog's
        // confirm re-runs the gate (one proof fetch) and mints.
        fetchJsonMock.mockImplementation(
            async (
                _url: unknown,
                init?: { method?: string },
            ) =>
                init?.method === 'POST'
                    ? mutation('applied')
                    : [rawDealRow()],
        )
        const getsBefore = fetchJsonMock.mock.calls.filter(
            ([, init]) => init?.method !== 'POST',
        ).length
        currentRow = row
        actions.handleManualOrderBuy(row)
        setNumberInput(spendInput(), 500)
        await (latestDialog().onPositiveClick as () => Promise<unknown>)()
        expect(posts()).toHaveLength(2)
        expect(
            fetchJsonMock.mock.calls.filter(
                ([, init]) => init?.method !== 'POST',
            ).length,
            'the reopened confirm re-ran the gate (the retained key survived)',
        ).toBe(getsBefore + 1)
    })
})