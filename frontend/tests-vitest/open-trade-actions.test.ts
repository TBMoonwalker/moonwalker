import { ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { MOONWALKER_OPERATION_HEADER } from '../src/api/client'
import {
    evaluateManualOrderConfirm,
    MANUAL_LIMIT_DEVIATION_GUARD_PERCENT,
    useOpenTradeActions,
} from '../src/composables/useOpenTradeActions'
import type { OpenTradeRow } from '../src/helpers/openTrades'
import { manualOrderReceiptStore } from '../src/helpers/manualOrderReceipts'
import type { OrderMutationStatus } from '../src/helpers/orderMutations'

const fetchJsonMock = vi.hoisted(() => vi.fn())

vi.mock('../src/api/client', () => ({
    fetchJson: fetchJsonMock,
    MOONWALKER_OPERATION_HEADER: 'X-Moonwalker-Operation-Id',
}))

function trade(): OpenTradeRow {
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
    }
}

function mutation(status: OrderMutationStatus) {
    return {
        result: '',
        mutation: {
            operation_id: 'server-operation',
            symbol: 'BTC/USDC',
            action: 'manual_buy',
            status,
            reason_code: status,
            user_message: `Buy outcome: ${status}`,
            exchange_order_id: null,
            client_order_id: null,
            persisted_execution_id: null,
        },
    }
}

describe('open trade order actions', () => {
    const dialogs: Array<Record<string, unknown>> = []
    const message = {
        error: vi.fn(),
        success: vi.fn(),
    }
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

    beforeEach(() => {
        dialogs.length = 0
        fetchJsonMock.mockReset()
        message.error.mockReset()
        message.success.mockReset()
         dialog.info.mockClear()
         dialog.warning.mockClear()
      })

    it('rejects an old confirmation after visibility recovery changes the trade', async () => {
        const row = trade()
        const fresh = ref(true)
        const generation = ref(1)
        const current = ref(row)
        const actions = useOpenTradeActions({
            availableFunds: ref(100), dialog: dialog as never, message: message as never,
            isFresh: () => fresh.value, generation: () => generation.value,
            currentTrade: () => current.value,
        })
        actions.handleDealSell(row)
        fresh.value = false
        generation.value++
        expect(await (dialogs[0].onPositiveClick as () => Promise<unknown>)()).toBe(false)
        fresh.value = true
        current.value = { ...row, amount: 2 }
        expect(await (dialogs[0].onPositiveClick as () => Promise<unknown>)()).toBe(false)
        expect(fetchJsonMock).not.toHaveBeenCalled()
    })

    it('rejects a confirmation when funds change on the same connection', async () => {
        const row = trade()
        const funds = ref(100)
        const actions = useOpenTradeActions({ availableFunds: funds, dialog: dialog as never,
            message: message as never, isFresh: () => true, generation: () => 1,
            currentTrade: () => row })
        actions.handleDealSell(row)
        funds.value = 20
        expect(await (dialogs[0].onPositiveClick as () => Promise<unknown>)()).toBe(false)
        expect(fetchJsonMock).not.toHaveBeenCalled()
    })

    it('allows an uncertain sell to retry with the same operation while data is stale', async () => {
        const fresh = ref(true)
        const generation = ref(1)
        fetchJsonMock.mockRejectedValueOnce(new Error('lost response')).mockResolvedValueOnce(mutation('applied'))
        const row = trade()
        const actions = useOpenTradeActions({
            availableFunds: ref(100), dialog: dialog as never, message: message as never,
            isFresh: () => fresh.value, generation: () => generation.value, currentTrade: () => row,
        })
        actions.handleDealSell(row)
        await (dialogs[0].onPositiveClick as () => Promise<unknown>)()
        const firstId = fetchJsonMock.mock.calls[0][1].headers[MOONWALKER_OPERATION_HEADER]
        fresh.value = false
        generation.value++
        expect(actions.canRetry(row, 'manual_sell')).toBe(true)
        actions.handleDealSell(row)
        await (dialogs[1].onPositiveClick as () => Promise<unknown>)()
        expect(fetchJsonMock.mock.calls[1][1].headers[MOONWALKER_OPERATION_HEADER]).toBe(firstId)
    })

    it('denies a symbol from new entries and refreshes the denylist', async () => {
        fetchJsonMock.mockResolvedValueOnce({
            status: 'denied',
            pair_denylist: ['BTC'],
          })
        const onAfterDeny = vi.fn()
        const actions = useOpenTradeActions({
            availableFunds: ref(100),
            dialog: dialog as never,
            message: message as never,
            onAfterDeny,
          })

        actions.handleDealDeny(trade())
        await (dialogs[0].onPositiveClick as () => Promise<unknown>)()

        const [path, init] = fetchJsonMock.mock.calls[0]
        expect(path).toBe('/config/denylist/deny')
        expect(init.method).toBe('POST')
        expect(JSON.parse(init.body as string)).toEqual({
            symbol: 'BTC/USDC',
          })
        expect(message.success).toHaveBeenCalledTimes(1)
        expect(onAfterDeny).toHaveBeenCalledTimes(1)
       })

       it('resets the loading spinner when the deny request fails', async () => {
         const deniedHandle = { loading: false }
         dialog.warning.mockImplementationOnce((options: Record<string, unknown>) => {
             dialogs.push(options)
             return deniedHandle
            })
         fetchJsonMock.mockRejectedValueOnce(new Error('boom'))

         const actions = useOpenTradeActions({
             availableFunds: ref(100),
             dialog: dialog as never,
             message: message as never,
            })

         actions.handleDealDeny(trade())
         await (dialogs[0].onPositiveClick as () => Promise<unknown>)()

         expect(deniedHandle.loading).toBe(false)
         expect(message.error).toHaveBeenCalledTimes(1)
        })

    it('starts the manual-order dialog blank and gates confirmation', async () => {
        fetchJsonMock.mockResolvedValueOnce({
            armed: false,
            environment: 'demo',
            exchange: 'binance',
        })
        const actions = useOpenTradeActions({
            availableFunds: ref(100),
            dialog: dialog as never,
            message: message as never,
        })

        actions.handleManualOrderBuy(trade())
        // Blank start: confirming without entering a spend submits nothing.
        expect(
            await (dialogs[0].onPositiveClick as () => Promise<unknown>)(),
        ).toBe(false)
        const posts = fetchJsonMock.mock.calls.filter(
            ([, init]) =>
                (init as { method?: string } | undefined)?.method === 'POST',
        )
        expect(posts).toHaveLength(0)
    })

    it('reuses an indeterminate manual buy operation and releases it after success', async () => {
        fetchJsonMock
            .mockResolvedValueOnce({
                armed: false,
                environment: 'demo',
                exchange: 'binance',
            })
            .mockResolvedValueOnce(mutation('indeterminate'))
            .mockResolvedValueOnce({
                armed: false,
                environment: 'demo',
                exchange: 'binance',
            })
            .mockResolvedValueOnce(mutation('applied'))
        const actions = useOpenTradeActions({
            availableFunds: ref(100),
            dialog: dialog as never,
            message: message as never,
        })

        actions.handleManualOrderBuy(trade())
        const setSpend = findInputUpdater(dialogs[0], 'Spend in USDC')
        expect(setSpend).not.toBeNull()
        setSpend!(50)
        await (dialogs[0].onPositiveClick as () => Promise<unknown>)()
        // The awaiting-reconciliation receipt persists until dismissed.
        expect(
            manualOrderReceiptStore
                .forSymbol('BTC/USDC')
                .some((receipt) => receipt.state === 'awaiting_reconciliation'),
        ).toBe(true)

        actions.handleManualOrderBuy(trade())
        const setSpendRetry = findInputUpdater(dialogs[1], 'Spend in USDC')
        setSpendRetry!(50)
        await (dialogs[1].onPositiveClick as () => Promise<unknown>)()

        const posts = fetchJsonMock.mock.calls.filter(
            ([, init]) =>
                (init as { method?: string } | undefined)?.method === 'POST',
        )
        const operationIds = posts.map(
            ([, init]) =>
                (init as { headers: Record<string, string> }).headers[
                    MOONWALKER_OPERATION_HEADER
                ],
        )
        expect(operationIds[1]).toBe(operationIds[0])
        expect(posts[0][0]).toContain('type=market')
        expect(message.error).toHaveBeenCalledWith(
            expect.stringContaining('Buy outcome: indeterminate'),
            { duration: 0, closable: true },
        )
        expect(message.success).toHaveBeenCalledTimes(1)
        // Success releases the operation identity for a fresh order.
        expect(actions.canRetry(trade(), 'manual_buy')).toBe(false)
        manualOrderReceiptStore.dismiss('BTC/USDC', 'server-operation')
    })

    it('rejects a second manual limit while one is armed, inline', async () => {
        fetchJsonMock
            .mockResolvedValueOnce({
                armed: false,
                environment: 'demo',
                exchange: 'binance',
            })
            .mockResolvedValueOnce({
                result: '',
                mutation: {
                    operation_id: 'server-operation',
                    symbol: 'BTC/USDC',
                    action: 'manual_buy',
                    status: 'rejected',
                    reason_code: 'manual_limit_armed',
                    user_message:
                        'A manual limit is already armed for this deal. Cancel it first.',
                    exchange_order_id: null,
                    client_order_id: null,
                    persisted_execution_id: null,
                },
            })
        const actions = useOpenTradeActions({
            availableFunds: ref(100),
            dialog: dialog as never,
            message: message as never,
        })

        actions.handleManualOrderBuy(trade())
        const setSpend = findInputUpdater(dialogs[0], 'Spend in USDC')
        setSpend!(50)
        const result = await (
            dialogs[0].onPositiveClick as () => Promise<unknown>
        )()
        expect(result).toBe(false)
        // The rejection stays inline (dialog open) instead of a toast.
        const content = (dialogs[0].content as () => unknown)()
        expect(collectText(content).join(' ')).toContain('already armed')
    })
})

/** Finds a rendered NInputNumber updater by aria-label inside dialog content. */
function findInputUpdater(
    dialogOptions: Record<string, unknown>,
    ariaLabel: string,
): ((value: number | null) => void) | null {
    const content = dialogOptions.content as () => unknown
    const walk = (node: unknown): ((value: number | null) => void) | null => {
        if (node == null) return null
        if (Array.isArray(node)) {
            for (const child of node) {
                const found = walk(child)
                if (found) return found
            }
            return null
        }
        const vnode = node as {
            props?: Record<string, unknown>
            children?: unknown
        }
        if (
            vnode.props?.['aria-label'] === ariaLabel &&
            typeof vnode.props['onUpdate:value'] === 'function'
        ) {
            return vnode.props['onUpdate:value'] as (
                value: number | null,
            ) => void
        }
        return walk(vnode.children)
    }
    return walk(content())
}

/** Collects every plain-text node inside a rendered VNode tree. */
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
        for (const child of node) {
            collectText(child, acc)
        }
        return acc
    }
    const vnode = node as { children?: unknown }
    collectText(vnode.children, acc)
    return acc
}

describe('manual order confirm evaluation', () => {
    const base = {
        orderType: 'market' as const,
        spend: 50 as number | null,
        limitPrice: null as number | null,
        deviationAcknowledged: false,
        markPrice: 100,
        maxAmount: 100,
        quote: 'USDC',
    }

    it('gates a blank dialog', () => {
        const evaluation = evaluateManualOrderConfirm({
            ...base,
            spend: null,
        })
        expect(evaluation.valid).toBe(false)
        expect(evaluation.error).toContain('Enter the spend')
    })

    it('accepts a valid market order within the available bound', () => {
        expect(evaluateManualOrderConfirm(base).valid).toBe(true)
        expect(
            evaluateManualOrderConfirm({ ...base, spend: 101 }).valid,
        ).toBe(false)
    })

    it('requires the deviation acknowledgment beyond the guard threshold', () => {
        const deviated = {
            ...base,
            orderType: 'limit' as const,
            limitPrice: 60,
        }
        const unacknowledged = evaluateManualOrderConfirm(deviated)
        expect(unacknowledged.deviationGuardActive).toBe(true)
        expect(unacknowledged.deviationPercent).toBeCloseTo(40)
        expect(unacknowledged.valid).toBe(false)
        expect(unacknowledged.error).toContain('Acknowledge')

        const acknowledged = evaluateManualOrderConfirm({
            ...deviated,
            deviationAcknowledged: true,
        })
        expect(acknowledged.valid).toBe(true)

        const withinGuard = evaluateManualOrderConfirm({
            ...base,
            orderType: 'limit' as const,
            limitPrice: 90,
        })
        expect(withinGuard.deviationGuardActive).toBe(false)
        expect(withinGuard.valid).toBe(true)
        expect(MANUAL_LIMIT_DEVIATION_GUARD_PERCENT).toBe(20)
    })

    it('requires a limit price for limit orders', () => {
        const evaluation = evaluateManualOrderConfirm({
            ...base,
            orderType: 'limit',
            limitPrice: null,
        })
        expect(evaluation.valid).toBe(false)
        expect(evaluation.error).toContain('limit price')
    })
})
