/**
 * Manual-order receipts, armed-limit state and notice records.
 *
 * The receipt store persists post-submission manual-buy receipts until the
 * operator explicitly dismisses them (one dismissal rule for filled and
 * failed receipts) and survives reloads through the fail-soft safeStorage
 * helpers. Concurrent dashboard tabs merge per entry with recency
 * precedence: a tab that has not yet processed the browser storage event can
 * never roll a settled receipt back to an earlier evidence state, and the
 * storage event lets a stale tab catch up instead of overwriting.
 */

import { readJSON, writeJSON } from './safeStorage'

export const MANUAL_ORDER_RECEIPTS_STORAGE_KEY =
    'moonwalker.manualOrder.receipts'
export const MANUAL_ORDER_NOTICE_DISMISSALS_STORAGE_KEY =
    'moonwalker.manualOrder.noticeDismissals'

export type ManualOrderReceiptState = 'awaiting' | 'filled' | 'failed'

/**
 * One persisted manual-buy receipt record.
 *
 * Fill figures are evidence-derived and nullable: a figure whose feed never
 * arrived stays null so the receipt card renders an unavailable state
 * instead of inventing a value.
 */
export interface ManualOrderReceipt {
    operationId: string
    symbol: string
    dealId: string | null
    orderType: 'market' | 'limit'
    state: ManualOrderReceiptState
    quote: string
    base: string
    requestedSpend: number | null
    executedCost: number | null
    filledQuantity: number | null
    averagePrice: number | null
    fee: number | null
    exchangeOrderId: string | null
    limitPrice: number | null
    filledSoFar: number | null
    requestedAmount: number | null
    reservedQuote: number | null
    updatedAt: number
}

/**
 * The durable armed state of one resting manual limit, as the open-trade
 * row projection carries it on load (no submission required to render).
 */
export interface ManualLimitArmedState {
    symbol: string
    limitPrice: number
    requestedAmount: number
    filledAmount: number
    armedAt: string
    reservedQuote: number | null
}

/**
 * One journal-derived manual-order notice (engine cancel before an engine
 * sell, or a fail-closed placement/cancel), in the frozen camelCase record
 * shape the banner contract renders.
 */
export interface ManualOrderNotice {
    id: string
    symbol: string
    kind: 'engine_cancel' | 'failure'
    engineSellContext: 'TP' | 'SL' | 'autopilot' | null
    condition: string | null
    unblockLabel: string | null
    exchangeOrderId: string | null
    createdAt: string
}

/** The snake_case wire shape of the per-symbol notice feed. */
export interface ManualOrderNoticeWire {
    id?: unknown
    symbol?: unknown
    kind?: unknown
    engine_sell_context?: unknown
    condition?: unknown
    unblock_label?: unknown
    exchange_order_id?: unknown
    created_at?: unknown
}

/** The t3 receipt carrier on the typed manual-buy mutation result. */
export interface ManualOrderReceiptCarrier {
    intended_spend?: unknown
    executed_cost?: unknown
    filled_quantity?: unknown
    average_price?: unknown
    fee?: unknown
    exchange_order_id?: unknown
}

/** The open-trades row fields carrying the durable armed-limit projection. */
export interface ManualLimitOrderProjection {
    symbol?: unknown
    manual_limit_order_id?: unknown
    manual_limit_order_price?: unknown
    manual_limit_order_amount?: unknown
    manual_limit_order_armed_at?: unknown
    manual_limit_order_filled?: unknown
}

export interface ManualOrderReceiptStore {
    /** The active (not dismissed) receipts, newest evidence first. */
    list(): ManualOrderReceipt[]
    /** Persist one receipt, merged per entry with recency precedence. */
    publish(receipt: ManualOrderReceipt): void
    /** Record the explicit dismissal of one operation id. */
    dismiss(operationId: string): void
    /** Whether one operation id has been explicitly dismissed. */
    isDismissed(operationId: string): boolean
    /** Subscribe to store changes (publish/dismiss/catch-up); returns the unsubscribe. */
    subscribe(listener: () => void): () => void
}

interface PersistedReceiptState {
    receipts: Record<string, ManualOrderReceipt>
    dismissed: string[]
}

function toFiniteNumber(value: unknown): number | null {
    if (value === null || value === undefined || value === '') return null
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : null
}

function toNullableText(value: unknown): string | null {
    return typeof value === 'string' && value.trim() !== '' ? value : null
}

function isManualOrderReceipt(value: unknown): value is ManualOrderReceipt {
    if (typeof value !== 'object' || value === null) return false
    const candidate = value as Record<string, unknown>
    return (
        typeof candidate.operationId === 'string' &&
        typeof candidate.updatedAt === 'number' &&
        Number.isFinite(candidate.updatedAt)
    )
}

function readPersistedReceiptState(): PersistedReceiptState {
    const parsed = readJSON<unknown>(MANUAL_ORDER_RECEIPTS_STORAGE_KEY)
    if (typeof parsed !== 'object' || parsed === null) {
        return { receipts: {}, dismissed: [] }
    }
    const container = parsed as Record<string, unknown>
    const receipts: Record<string, ManualOrderReceipt> = {}
    const rawReceipts = container.receipts
    if (typeof rawReceipts === 'object' && rawReceipts !== null) {
        for (const [operationId, receipt] of Object.entries(rawReceipts)) {
            if (isManualOrderReceipt(receipt)) receipts[operationId] = receipt
        }
    }
    const dismissed = Array.isArray(container.dismissed)
        ? container.dismissed.filter(
              (id): id is string => typeof id === 'string',
          )
        : []
    return { receipts, dismissed }
}

function writePersistedReceiptState(
    receipts: Map<string, ManualOrderReceipt>,
    dismissed: Set<string>,
): void {
    writeJSON(MANUAL_ORDER_RECEIPTS_STORAGE_KEY, {
        receipts: Object.fromEntries(receipts),
        dismissed: [...dismissed],
    })
}

/**
 * Create one receipt store instance over the shared browser storage. Two
 * instances model two dashboard tabs; a fresh instance models a reload.
 *
 * Writes reconcile-before-write with per-entry recency precedence: the
 * stored map is re-read and merged into memory first, then the incoming
 * receipt replaces the stored entry only when it is at least as recent as
 * what is stored. A stale tab therefore can never roll a settled receipt
 * back, whatever the write order.
 */
export function createManualOrderReceiptStore(): ManualOrderReceiptStore {
    const persisted = readPersistedReceiptState()
    const receipts = new Map<string, ManualOrderReceipt>()
    for (const [operationId, receipt] of Object.entries(persisted.receipts)) {
        receipts.set(operationId, receipt)
    }
    const dismissed = new Set(persisted.dismissed)
    const listeners = new Set<() => void>()

    function notify(): void {
        for (const listener of [...listeners]) listener()
    }

    // Reconcile-before-write: adopt newer stored entries (and dismissals
    // recorded elsewhere) so this instance never writes over newer evidence.
    function mergeStoredState(): void {
        const stored = readPersistedReceiptState()
        for (const [operationId, receipt] of Object.entries(stored.receipts)) {
            const local = receipts.get(operationId)
            if (!local || receipt.updatedAt > local.updatedAt) {
                receipts.set(operationId, receipt)
            }
        }
        for (const operationId of stored.dismissed) {
            dismissed.add(operationId)
        }
    }

    function publish(receipt: ManualOrderReceipt): void {
        mergeStoredState()
        const existing = receipts.get(receipt.operationId)
        // Per-entry recency precedence: a stale entry never overwrites a
        // newer stored one (the cross-tab settled-receipt rollback guard).
        if (!existing || receipt.updatedAt >= existing.updatedAt) {
            receipts.set(receipt.operationId, receipt)
        }
        writePersistedReceiptState(receipts, dismissed)
        notify()
    }

    function dismiss(operationId: string): void {
        mergeStoredState()
        receipts.delete(operationId)
        dismissed.add(operationId)
        writePersistedReceiptState(receipts, dismissed)
        notify()
    }

    function list(): ManualOrderReceipt[] {
        return [...receipts.values()]
            .filter((receipt) => !dismissed.has(receipt.operationId))
            .sort((left, right) => right.updatedAt - left.updatedAt)
    }

    function isDismissed(operationId: string): boolean {
        return dismissed.has(operationId)
    }

    function subscribe(listener: () => void): () => void {
        listeners.add(listener)
        return () => {
            listeners.delete(listener)
        }
    }

    // Catch up with another tab's write on the browser storage event.
    if (
        typeof window !== 'undefined' &&
        typeof window.addEventListener === 'function'
    ) {
        window.addEventListener('storage', (event: StorageEvent) => {
            if (
                event.key !== null &&
                event.key !== MANUAL_ORDER_RECEIPTS_STORAGE_KEY
            ) {
                return
            }
            mergeStoredState()
            notify()
        })
    }

    return { list, publish, dismiss, isDismissed, subscribe }
}

let sharedReceiptStore: ManualOrderReceiptStore | null = null

/** The shared receipt store singleton (one per dashboard document). */
export function manualOrderReceiptStore(): ManualOrderReceiptStore {
    if (!sharedReceiptStore) {
        sharedReceiptStore = createManualOrderReceiptStore()
    }
    return sharedReceiptStore
}

/**
 * Project one open-trade row's durable manual_limit_* fields onto the armed
 * state, or null when no manual limit is armed on the row. The reserved
 * quote is the un-filled remainder at the limit price.
 */
export function manualLimitArmedStateFromRow(
    row: ManualLimitOrderProjection,
): ManualLimitArmedState | null {
    const orderId = toNullableText(row.manual_limit_order_id)
    if (!orderId) return null
    const limitPrice = toFiniteNumber(row.manual_limit_order_price)
    const requestedAmount = toFiniteNumber(row.manual_limit_order_amount)
    if (
        limitPrice === null ||
        limitPrice <= 0 ||
        requestedAmount === null ||
        requestedAmount <= 0
    ) {
        return null
    }
    const filledAmount = Math.max(
        0,
        Math.min(requestedAmount, toFiniteNumber(row.manual_limit_order_filled) ?? 0),
    )
    const reservedQuote = Math.max(
        0,
        (requestedAmount - filledAmount) * limitPrice,
    )
    return {
        symbol: toNullableText(row.symbol) ?? '',
        limitPrice,
        requestedAmount,
        filledAmount,
        armedAt: toNullableText(row.manual_limit_order_armed_at) ?? '',
        reservedQuote,
    }
}

/**
 * Build one receipt record from the submission context and the typed
 * mutation's receipt carrier. Fill figures come from the carrier (exchange
 * evidence) only; the requested spend falls back to the operator's request
 * when the carrier does not carry the intended spend.
 */
export function createManualOrderReceipt(input: {
    operationId: string
    symbol: string
    dealId: string | null
    orderType: 'market' | 'limit'
    base: string
    quote: string
    state: ManualOrderReceiptState
    requestedSpend?: number | null
    limitPrice?: number | null
    filledSoFar?: number | null
    requestedAmount?: number | null
    reservedQuote?: number | null
    carrier?: ManualOrderReceiptCarrier | null
}): ManualOrderReceipt {
    const carrier = input.carrier ?? {}
    return {
        operationId: input.operationId,
        symbol: input.symbol,
        dealId: input.dealId,
        orderType: input.orderType,
        state: input.state,
        quote: input.quote,
        base: input.base,
        requestedSpend:
            toFiniteNumber(carrier.intended_spend) ??
            toFiniteNumber(input.requestedSpend),
        executedCost: toFiniteNumber(carrier.executed_cost),
        filledQuantity: toFiniteNumber(carrier.filled_quantity),
        averagePrice: toFiniteNumber(carrier.average_price),
        fee: toFiniteNumber(carrier.fee),
        exchangeOrderId: toNullableText(carrier.exchange_order_id),
        limitPrice: toFiniteNumber(input.limitPrice),
        filledSoFar: toFiniteNumber(input.filledSoFar),
        requestedAmount: toFiniteNumber(input.requestedAmount),
        reservedQuote: toFiniteNumber(input.reservedQuote),
        updatedAt: Date.now(),
    }
}

/**
 * Map one wire notice record onto the frozen camelCase ManualOrderNotice
 * shape, or null when the record does not carry the contract identity.
 */
export function mapManualOrderNoticeWire(
    wire: ManualOrderNoticeWire,
): ManualOrderNotice | null {
    const id = toNullableText(wire.id)
    const symbol = toNullableText(wire.symbol)
    const kind =
        wire.kind === 'engine_cancel' || wire.kind === 'failure'
            ? wire.kind
            : null
    if (!id || !symbol || !kind) return null
    const context = toNullableText(wire.engine_sell_context)
    return {
        id,
        symbol,
        kind,
        engineSellContext:
            context === 'TP' || context === 'SL' || context === 'autopilot'
                ? context
                : null,
        condition: toNullableText(wire.condition),
        unblockLabel: toNullableText(wire.unblock_label),
        exchangeOrderId: toNullableText(wire.exchange_order_id),
        createdAt: toNullableText(wire.created_at) ?? '',
    }
}

/** The explicitly dismissed notice ids, surviving reloads (fail-soft). */
export function readDismissedManualOrderNoticeIds(): string[] {
    const stored = readJSON<unknown>(
        MANUAL_ORDER_NOTICE_DISMISSALS_STORAGE_KEY,
    )
    if (!Array.isArray(stored)) return []
    return stored.filter((id): id is string => typeof id === 'string')
}

/** Record one explicit notice dismissal; a dismissal never resurrects. */
export function dismissManualOrderNotice(id: string): void {
    const ids = readDismissedManualOrderNoticeIds()
    if (!ids.includes(id)) {
        writeJSON(MANUAL_ORDER_NOTICE_DISMISSALS_STORAGE_KEY, [...ids, id])
    }
}
