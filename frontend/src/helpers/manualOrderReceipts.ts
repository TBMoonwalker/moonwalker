import { reactive } from 'vue'

export type ManualOrderReceiptState =
    | 'filled'
    | 'armed'
    | 'awaiting_reconciliation'
    | 'failed'

export interface ManualOrderReceiptData {
    symbol: string
    orderType: 'market' | 'limit'
    environment: 'live' | 'sandbox' | 'demo'
    state: ManualOrderReceiptState
    requestedQuote: number | null
    executedCost: number | null
    filledAmount: number | null
    requestedAmount: number | null
    averagePrice: number | null
    fee: number | null
    exchangeOrderId: string | null
    operationId: string | null
    limitPrice: number | null
    currency: string
    base: string
    armedAt?: string | null
    reservedQuote?: number | null
    filledSoFar?: number | null
}

const DISMISSAL_KEY = 'moonwalker.manual-order-receipt.dismissed'

function readDismissed(): Record<string, true> {
    try {
        const raw = window.localStorage.getItem(DISMISSAL_KEY)
        if (!raw) return {}
        const parsed = JSON.parse(raw)
        return parsed && typeof parsed === 'object' ? parsed : {}
    } catch {
        return {}
    }
}

function writeDismissed(dismissed: Record<string, true>): void {
    try {
        window.localStorage.setItem(DISMISSAL_KEY, JSON.stringify(dismissed))
    } catch {
        // Storage can be unavailable (private mode); dismissal stays
        // session-local in that case.
    }
}

/**
 * Receipt lifecycle store (design P1-c): a manual-order receipt persists
 * on the position until explicitly dismissed and survives reloads. One
 * dismissal rule covers filled and failed receipts.
 */
function createManualOrderReceiptStore() {
    const receipts = reactive<Record<string, ManualOrderReceiptData>>({})
    const dismissed = reactive<Record<string, true>>(readDismissed())

    function storeKey(symbol: string, operationId: string | null): string {
        return `${symbol.trim().toUpperCase()}::${operationId ?? 'latest'}`
    }

    return {
        receipts,
        dismissed,
        publish(receipt: ManualOrderReceiptData): void {
            const key = storeKey(receipt.symbol, receipt.operationId)
            delete dismissed[key]
            receipts[key] = receipt
            writeDismissed({ ...dismissed })
        },
        /** Update an existing receipt in place as evidence arrives. */
        update(symbol: string, patch: Partial<ManualOrderReceiptData>): void {
            const upper = symbol.trim().toUpperCase()
            for (const key of Object.keys(receipts)) {
                if (!key.startsWith(`${upper}::`)) continue
                receipts[key] = { ...receipts[key], ...patch }
            }
        },
        dismiss(symbol: string, operationId: string | null): void {
            const key = storeKey(symbol, operationId)
            delete receipts[key]
            dismissed[key] = true
            writeDismissed({ ...dismissed })
        },
        forSymbol(symbol: string): ManualOrderReceiptData[] {
            const upper = symbol.trim().toUpperCase()
            return Object.entries(receipts)
                .filter(
                    ([key, receipt]) =>
                        key.startsWith(`${upper}::`) &&
                        receipt.state !== 'armed' &&
                        !dismissed[key],
                )
                .map(([, receipt]) => receipt)
        },
        armedFor(symbol: string): ManualOrderReceiptData | null {
            const upper = symbol.trim().toUpperCase()
            for (const [key, receipt] of Object.entries(receipts)) {
                if (
                    key.startsWith(`${upper}::`) &&
                    receipt.state === 'armed' &&
                    !dismissed[key]
                ) {
                    return receipt
                }
            }
            return null
        },
    }
}

export const manualOrderReceiptStore = createManualOrderReceiptStore()