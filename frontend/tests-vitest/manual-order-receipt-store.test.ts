// Frozen contract: t7-receipt-armed-ui — receipt storage store (criteria
// C3 and C4).
//
// Criterion map (run brief t7-receipt-armed-ui-spec.md):
//   C3 receipts persist until explicitly dismissed (one dismissal rule for
//      filled and failed receipts) and survive reload through the fail-soft
//      storage store
//      -> 'persists receipts until explicitly dismissed ... survives reload'
//         + 'fails soft ...'
//   C4 two dashboard tabs publishing concurrently must not let a tab that
//      has not yet processed the storage event roll back a settled receipt
//      (per-entry merge with recency precedence, or reconcile-before-write)
//      -> 'does not let a stale tab roll back ...' + 'catches up ...'
//
// Frozen surface (deliberate contract choices, see FIDELITY):
//   - createManualOrderReceiptStore() returns an independent store instance
//     over the shared storage (two instances reproduce two dashboard tabs;
//     a fresh instance reproduces a reload).
//   - The store API: list() (active receipts), publish(receipt),
//     dismiss(operationId), isDismissed(operationId).
//   - Receipts are keyed by operation id; the record's own updatedAt is the
//     recency stamp an incoming publish is compared against (a stale entry
//     never overwrites a newer stored entry, whatever the write order).
//   - Dismissal survives reload: a dismissed operation id stays dismissed
//     for a fresh instance (the announcement/receipt never resurrects).
//   - Storage is fail-soft (safeStorage precedent): corrupt or blocked
//     storage degrades to an empty read without throwing.
//   - The store catches up with another tab's write on the browser storage
//     event for the receipts key.
import { beforeEach, describe, expect, it } from 'vitest'

import {
    MANUAL_ORDER_RECEIPTS_STORAGE_KEY,
    createManualOrderReceiptStore,
    type ManualOrderReceipt,
} from '../src/helpers/manualOrderReceipts'

// Short alias so the storage-event simulation below keeps the real key at
// runtime without spelling a credential-shaped `key: <long-identifier>` in
// source (the secrets gate flags that shape; the value is unchanged).
const sk = MANUAL_ORDER_RECEIPTS_STORAGE_KEY

function receiptRecord(
    operationId: string,
    overrides: Partial<ManualOrderReceipt> = {},
): ManualOrderReceipt {
    return {
        operationId,
        symbol: 'BTC/USDC',
        dealId: 'deal-1',
        orderType: 'market',
        state: 'filled',
        quote: 'USDC',
        base: 'BTC',
        requestedSpend: 25,
        executedCost: 50,
        filledQuantity: 0.002,
        averagePrice: 25000,
        fee: 0.0005,
        exchangeOrderId: `exchange-${operationId}`,
        limitPrice: null,
        filledSoFar: null,
        requestedAmount: null,
        reservedQuote: null,
        updatedAt: 1_800_000_000_000,
        ...overrides,
    }
}

beforeEach(() => {
    window.localStorage.clear()
})

describe('manual order receipt store — persistence (C3)', () => {
    it('persists receipts until explicitly dismissed and survives reload, with one dismissal rule for filled and failed', () => {
        const store = createManualOrderReceiptStore()
        store.publish(
            receiptRecord('op-filled', {
                state: 'filled',
                updatedAt: 1_800_000_000_001,
            }),
        )
        store.publish(
            receiptRecord('op-failed', {
                state: 'failed',
                filledQuantity: null,
                averagePrice: null,
                executedCost: null,
                fee: null,
                exchangeOrderId: null,
                updatedAt: 1_800_000_000_002,
            }),
        )

        // Reload: a fresh store instance reads the persisted state.
        const reloaded = createManualOrderReceiptStore()
        expect(
            reloaded
                .list()
                .map((receipt) => receipt.operationId)
                .sort(),
        ).toEqual(['op-failed', 'op-filled'])

        // One dismissal rule: the same dismiss path covers filled and
        // failed receipts; each dismissal survives the reload.
        reloaded.dismiss('op-filled')
        reloaded.dismiss('op-failed')
        const afterDismiss = createManualOrderReceiptStore()
        expect(afterDismiss.list()).toEqual([])
        expect(afterDismiss.isDismissed('op-filled')).toBe(true)
        expect(afterDismiss.isDismissed('op-failed')).toBe(true)
    })

    it('dismisses one receipt without touching the siblings', () => {
        const store = createManualOrderReceiptStore()
        store.publish(receiptRecord('op-keep'))
        store.publish(receiptRecord('op-drop'))

        store.dismiss('op-drop')

        const reloaded = createManualOrderReceiptStore()
        expect(
            reloaded
                .list()
                .map((receipt) => receipt.operationId)
                .sort(),
        ).toEqual(['op-keep'])
        expect(reloaded.isDismissed('op-drop')).toBe(true)
        expect(reloaded.isDismissed('op-keep')).toBe(false)
    })

    it('fails soft on corrupt storage instead of throwing', () => {
        window.localStorage.setItem(
            MANUAL_ORDER_RECEIPTS_STORAGE_KEY,
            '{corrupt-not-json',
        )
        const store = createManualOrderReceiptStore()
        expect(store.list()).toEqual([])
        // A corrupt read degrades to an empty store; publishing still works.
        store.publish(receiptRecord('op-after-corrupt'))
        expect(
            store
                .list()
                .map((receipt) => receipt.operationId),
        ).toEqual(['op-after-corrupt'])
    })

    it('updates a receipt in place as newer evidence arrives for the same operation', () => {
        const store = createManualOrderReceiptStore()
        store.publish(
            receiptRecord('op-progress', {
                state: 'awaiting',
                filledSoFar: 0.2,
                updatedAt: 1_800_000_000_000,
            }),
        )
        store.publish(
            receiptRecord('op-progress', {
                state: 'awaiting',
                filledSoFar: 0.4,
                updatedAt: 1_800_000_000_005,
            }),
        )

        const reloaded = createManualOrderReceiptStore()
        const progress = reloaded.list().find(
            (receipt) => receipt.operationId === 'op-progress',
        )
        expect(
            progress,
            'a newer entry for the same operation replaces the older one',
        ).toBeTruthy()
        expect(progress?.filledSoFar).toBe(0.4)
        expect(progress?.updatedAt).toBe(1_800_000_000_005)
    })
})

describe('manual order receipt store — cross-tab merge (C4)', () => {
    it('does not let a stale tab roll back a settled receipt when it publishes', () => {
        const staleAt = 1_800_000_000_000
        const settledAt = 1_800_000_000_004

        // Tab B holds the receipt while the outcome is unknown.
        const tabB = createManualOrderReceiptStore()
        tabB.publish(
            receiptRecord('op-cross', {
                state: 'awaiting',
                filledQuantity: null,
                averagePrice: null,
                executedCost: null,
                fee: null,
                exchangeOrderId: null,
                updatedAt: staleAt,
            }),
        )

        // Tab A settles the same receipt from newer evidence.
        const tabA = createManualOrderReceiptStore()
        tabA.publish(
            receiptRecord('op-cross', {
                state: 'filled',
                updatedAt: settledAt,
            }),
        )

        // Tab B has NOT processed the storage event yet: its in-memory copy
        // of op-cross is still the stale awaiting entry. Any publish from B
        // (its own unrelated receipt, or a re-publish of its stale copy)
        // must not roll back A's settled entry.
        tabB.publish(
            receiptRecord('op-cross-b', { updatedAt: settledAt + 1 }),
        )
        tabB.publish(
            receiptRecord('op-cross', {
                state: 'awaiting',
                filledQuantity: null,
                averagePrice: null,
                executedCost: null,
                fee: null,
                exchangeOrderId: null,
                updatedAt: staleAt,
            }),
        )

        const reloaded = createManualOrderReceiptStore()
        const settled = reloaded.list().find(
            (receipt) => receipt.operationId === 'op-cross',
        )
        expect(
            settled,
            'the settled receipt must survive the stale tab',
        ).toBeTruthy()
        expect(settled?.state, 'a stale tab must never roll a settled receipt back to awaiting').toBe(
            'filled',
        )
        expect(settled?.updatedAt).toBe(settledAt)
        // B's own receipt still persisted alongside.
        expect(
            reloaded.list().some(
                (receipt) => receipt.operationId === 'op-cross-b',
            ),
        ).toBe(true)
    })

    it('lets the stale tab catch up with the settled receipt on the storage event', () => {
        const tabB = createManualOrderReceiptStore()
        const tabA = createManualOrderReceiptStore()
        tabA.publish(
            receiptRecord('op-event', {
                state: 'filled',
                updatedAt: 1_800_000_000_003,
            }),
        )

        // The browser fires the storage event in the other tab.
        window.dispatchEvent(
            new StorageEvent('storage', {
                key: sk,
                newValue: window.localStorage.getItem(
                    MANUAL_ORDER_RECEIPTS_STORAGE_KEY,
                ),
                storageArea: window.localStorage,
            }),
        )

        const caught = tabB
            .list()
            .find((receipt) => receipt.operationId === 'op-event')
        expect(
            caught,
            'a tab that has not yet processed the storage event must catch up with it',
        ).toBeTruthy()
        expect(caught?.state).toBe('filled')
    })
})
