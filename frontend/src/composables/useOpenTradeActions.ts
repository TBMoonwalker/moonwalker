import { computed, h, ref, type Ref, type VNode } from 'vue'
import { NCheckbox } from 'naive-ui/es/checkbox'
import { NDatePicker } from 'naive-ui/es/date-picker'
import { NInputNumber } from 'naive-ui/es/input-number'
import { NRadio, NRadioGroup } from 'naive-ui/es/radio'
import { NSlider } from 'naive-ui/es/slider'
import { useDialog } from 'naive-ui/es/dialog'
import { useMessage } from 'naive-ui/es/message'

import { fetchJson, MOONWALKER_OPERATION_HEADER } from '../api/client'
import { useSharedConfigSnapshot } from '../control-center/configSnapshotStore'
import { extractApiErrorMessage } from '../helpers/apiErrors'
import {
    calculateSoPercentage,
    clampToRange,
    floorToDecimals,
    formatOrderAmount,
    formatPrice,
    getPreviousBuyPrice,
    roundToDecimals,
    snapToMarkers,
    splitTradeSymbol,
    toFiniteNonNegative,
    type OpenTradeRow,
} from '../helpers/openTrades'
import {
    createManualOrderReceipt,
    manualOrderReceiptStore,
} from '../helpers/manualOrderReceipts'
import {
    isManualOrderOperationRecovered,
    manualOrderRecoveryPositionChanged,
    signalManualOrderRecoveryRefresh,
} from '../helpers/manualOrderRecoverySignal'
import { normalizeOpenTradeRow } from '../helpers/openTradeRows'
import {
    createOrderOperationRegistry,
    orderMutationApplied,
    orderMutationFailureMessage,
    orderMutationRequiresReconciliation,
    type OrderMutationResponse,
} from '../helpers/orderMutations'

interface UseOpenTradeActionsOptions {
    availableFunds: Ref<number>
    tradableFunds?: Ref<number | null>
    dialog: ReturnType<typeof useDialog>
    message: ReturnType<typeof useMessage>
    onAfterDeny?: () => void | Promise<void>
    isFresh?: () => boolean
    generation?: () => number
    currentTrade?: (symbol: string) => OpenTradeRow | undefined
}

// Manual buy (real-order) confirm dialog support ---------------------------

export const MANUAL_LIMIT_DEVIATION_GUARD_PERCENT = 20

export interface ManualOrderConfirmInput {
    orderType: 'market' | 'limit'
    spend: number | null
    limitPrice: number | null
    deviationAcknowledged: boolean
    markPrice: number
    maxAmount: number
    quote: string
    precision?: number
}

export interface ManualOrderConfirmEvaluation {
    valid: boolean
    error: string | null
    deviationGuardActive: boolean
    deviationPercent: number | null
}

export type ManualOrderEnvironment = 'DEMO' | 'SANDBOX' | 'LIVE' | 'UNKNOWN'

type ManualOrderMutation = NonNullable<OrderMutationResponse['mutation']>

interface ManualOrderRejection {
    line: string
    cancelable: boolean
}

// The freshness fingerprint covers order-relevant fields only: routine
// current_price/profit/generation moves keep an open dialog valid, while an
// order-relevant change (the trade disappearing, a lifecycle switch) still
// rejects. Funds re-evaluate separately at submission time.
function manualOrderFingerprint(row: OpenTradeRow): string {
    return JSON.stringify([
        row.id,
        row.deal_id ?? null,
        row.symbol,
        row.amount,
        row.cost,
        row.precision ?? null,
        row.lifecycle_mode ?? null,
        row.exposure_state ?? null,
        row.automation_paused ?? false,
    ])
}

// Scoped re-verification P1 (T37): the flagged fresh-id mint's proof is
// CONTENT — the authoritative snapshot route reads the no-cache open-
// trades state, and the request is issued after the repair response, so
// the served rows provably reflect committed state. A wall-clock feed-
// frame receipt cannot prove that: a frame the server built before the
// repair can be delivered after the repair response. The deal's row
// projects through the same normalization the feed uses and fingerprints
// against the dialog-open capture: identical -> the position is unchanged
// and the mint is authorized; changed, missing, or unprovable (fetch
// failure) -> false (fail closed — an unprovable position never
// authorizes a new order).
async function authoritativeSnapshotProvesPosition(
    captured: OpenTradeRow,
    capturedFingerprint: string,
): Promise<boolean> {
    try {
        const rows = await fetchJson<Record<string, unknown>[]>(
            '/trades/open/snapshot',
        )
        if (!Array.isArray(rows)) return false
        const rawRow = rows.find((row) => row && row.id === captured.id)
        if (!rawRow) return false
        return (
            manualOrderFingerprint(
                normalizeOpenTradeRow(rawRow) as OpenTradeRow,
            ) === capturedFingerprint
        )
    } catch {
        return false
    }
}

// Scoped re-verification P2 (T36 -> T38 consolidation): receipt
// settlement requires EXPLICIT journal-resolution evidence — the backend
// marker rides only where the journal holds a terminal outcome for the
// operation id (the deduplicated replay, the replay of a resolved
// recorded placement, the resolved-mismatch variant). The store's
// dismissal is permanent (publish never clears the dismissed set), so an
// unearned dismissal hides later publications under the id: the plain
// payload mismatch (journal consulted, record unresolved), the
// pre-journal rejections (trade-state unavailable, trade-not-found,
// validation — the manual-limit path runs its trade-state lookup BEFORE
// the journal replay check), and every unresolved journal state carry
// none, and the awaiting receipt stays the operator's monitoring surface
// for a possibly-live placement.
function mutationCarriesSettlementEvidence(
    mutation: ManualOrderMutation,
): boolean {
    return (
        mutation.status === 'deduplicated' ||
        mutation.journal_resolved === true
    )
}

function resolveManualOrderEnvironment(
    snapshot: Record<string, unknown> | null,
): ManualOrderEnvironment {
    if (!snapshot) return 'UNKNOWN'
    // dry_run serializes as the string 'false' once live trading is enabled
    // (the config serialization convention the header indicator reads).
    const liveTrading =
        snapshot.dry_run === false || snapshot.dry_run === 'false'
    if (!liveTrading) return 'DEMO'
    const sandbox = snapshot.sandbox === true || snapshot.sandbox === 'true'
    return sandbox ? 'SANDBOX' : 'LIVE'
}

function manualOrderEnvironmentFingerprint(
    snapshot: Record<string, unknown> | null,
): string {
    return JSON.stringify([
        resolveManualOrderEnvironment(snapshot),
        String(snapshot?.exchange ?? ''),
    ])
}

function countManualOrderPriceDecimals(value: number): number {
    const text = String(value)
    if (text.includes('e') || text.includes('E')) {
        return Number.POSITIVE_INFINITY
    }
    const dot = text.indexOf('.')
    return dot === -1 ? 0 : text.length - dot - 1
}

// The pure confirm gate shared by the dialog and the contract tests: a
// missing or invalid spend/price never gates open, a limit price deviating
// from the mark by more than MANUAL_LIMIT_DEVIATION_GUARD_PERCENT requires
// the explicit acknowledgment, and both exact-20% boundaries stay open.
export function evaluateManualOrderConfirm(
    input: ManualOrderConfirmInput,
): ManualOrderConfirmEvaluation {
    const spend =
        typeof input.spend === 'number' && Number.isFinite(input.spend)
            ? input.spend
            : null
    const limitPrice =
        typeof input.limitPrice === 'number' &&
        Number.isFinite(input.limitPrice)
            ? input.limitPrice
            : null
    const deviationPercent =
        input.orderType === 'limit' &&
        limitPrice !== null &&
        Number.isFinite(input.markPrice) &&
        input.markPrice > 0
            ? (Math.abs(limitPrice - input.markPrice) / input.markPrice) * 100
            : null
    const deviationGuardActive =
        deviationPercent !== null &&
        deviationPercent > MANUAL_LIMIT_DEVIATION_GUARD_PERCENT
    const deviationState = { deviationGuardActive, deviationPercent }

    if (spend === null || spend <= 0) {
        return {
            ...deviationState,
            valid: false,
            error: 'Enter a spend amount greater than zero.',
        }
    }
    if (spend > input.maxAmount) {
        return {
            ...deviationState,
            valid: false,
            error: `Spend must not exceed the available ${input.quote} balance.`,
        }
    }
    if (input.orderType === 'limit') {
        if (limitPrice === null || limitPrice <= 0) {
            return {
                ...deviationState,
                valid: false,
                error: 'Enter the limit price for this order.',
            }
        }
        const precision = input.precision
        if (
            typeof precision === 'number' &&
            Number.isFinite(precision) &&
            precision >= 0 &&
            countManualOrderPriceDecimals(limitPrice) > precision
        ) {
            return {
                ...deviationState,
                valid: false,
                error: `The limit price must use at most ${precision} decimal places (exchange precision).`,
            }
        }
        if (deviationGuardActive && !input.deviationAcknowledged) {
            return {
                ...deviationState,
                valid: false,
                error:
                    'Acknowledge the deviation before placing this limit order.',
            }
        }
    }
    return { ...deviationState, valid: true, error: null }
}

// Typed backend rejections render as inline blocking lines naming the
// condition; the armed case carries the in-dialog unblock action.
function describeManualOrderRejection(
    mutation: ManualOrderMutation,
): ManualOrderRejection {
    const reasonCode = String(mutation.reason_code ?? '')
    const userMessage = String(mutation.user_message ?? '').trim()
    if (reasonCode === 'manual_limit_armed') {
        return {
            line: 'A manual limit is already armed - cancel it first.',
            cancelable: true,
        }
    }
    if (reasonCode.startsWith('blocked_')) {
        return {
            line: userMessage || 'Trading is paused for new exposure.',
            cancelable: false,
        }
    }
    if (reasonCode === 'pair_denylisted') {
        return {
            line: userMessage || 'The pair is denylisted for new entries.',
            cancelable: false,
        }
    }
    return {
        line:
            userMessage ||
            `The manual buy was rejected (${reasonCode || 'unknown reason'}).`,
        cancelable: false,
    }
}

export function useOpenTradeActions(options: UseOpenTradeActionsOptions) {
    const operationRegistry = createOrderOperationRegistry()
    const configSnapshot = useSharedConfigSnapshot()

    function checkFresh(data: OpenTradeRow, generation: number, fingerprint: string, operationKey?: string): boolean {
        if (operationKey && operationRegistry.get(operationKey)) return true
        if (options.isFresh && !options.isFresh()) {
            options.message.error('Live trade data is refreshing. Try again when it is current.')
            return false
        }
        if (options.currentTrade || (options.generation && generation !== options.generation())) {
            const current = options.currentTrade?.(data.symbol)
            const currentFingerprint = JSON.stringify([current, options.availableFunds.value])
            if (!current || currentFingerprint !== fingerprint) {
                options.message.error('Trade or available funds changed. Close this dialog and review the action again.')
                return false
            }
        }
        return true
    }

    function capture(data: OpenTradeRow) {
        return { generation: options.generation?.() ?? 0, fingerprint: JSON.stringify([data, options.availableFunds.value]) }
    }

    function handleDealSell(data: OpenTradeRow): void {
        const operationKey = `manual_sell:${data.deal_id || data.symbol}`
        const captured = capture(data)
        if (!checkFresh(data, captured.generation, captured.fingerprint, operationKey)) return
        const d = options.dialog.warning({
            title: 'Selling deal',
            content: `Do you like to sell ${data.amount} ${data.symbol} ?`,
            positiveText: 'Sell',
            negativeText: 'Do not sell',
            onPositiveClick: async () => {
                if (!checkFresh(data, captured.generation, captured.fingerprint, operationKey)) return false
                d.loading = true
                const [symbol, currency] = splitTradeSymbol(
                    data.symbol.toLowerCase(),
                )
                const operationId = operationRegistry.acquire(
                    operationKey,
                    'manual_sell',
                )
                try {
                    const result = await fetchJson<OrderMutationResponse>(
                        `/orders/sell/${symbol}-${currency}`,
                        {
                            method: 'POST',
                            headers: {
                                [MOONWALKER_OPERATION_HEADER]: operationId,
                            },
                        },
                    )
                    const requiresReconciliation =
                        orderMutationRequiresReconciliation(result)
                    if (orderMutationApplied(result, 'sell')) {
                        operationRegistry.release(operationKey)
                        options.message.success(
                            `Sold ${data.amount} ${data.symbol}`,
                        )
                    } else {
                        if (!requiresReconciliation) {
                            operationRegistry.release(operationKey)
                        }
                        options.message.error(
                            orderMutationFailureMessage(
                                result,
                                `Failed to sell ${data.amount} ${data.symbol}`,
                            ),
                            requiresReconciliation
                                ? { duration: 0, closable: true }
                                : undefined,
                        )
                        return !requiresReconciliation
                    }
                } catch (error) {
                    d.loading = false
                    options.message.error(
                        `${extractApiErrorMessage(error, 'The sell request did not return a result.')} Do not submit a new order. Retry this action to reuse operation ID: ${operationId}`,
                        { duration: 0, closable: true },
                    )
                    return false
                }
            },
            onNegativeClick: () => {
                options.message.error('Cancelled')
            },
        })
    }

    function handleDealBuy(data: OpenTradeRow): void {
        const operationKey = `manual_buy:${data.deal_id || data.symbol}`
        const captured = capture(data)
        if (!checkFresh(data, captured.generation, captured.fingerprint, operationKey)) return
        const [symbol, currency] = splitTradeSymbol(data.symbol.toLowerCase())
        const maxAmount = floorToDecimals(
            toFiniteNonNegative(options.availableFunds.value),
            2,
        )
        if (maxAmount <= 0) {
            options.message.error(`No available ${currency.toUpperCase()} funds`)
            return
        }
        const amount = ref(maxAmount)
        const marks = {
            0: '0%',
            [roundToDecimals(maxAmount * 0.25, 2)]: '25%',
            [roundToDecimals(maxAmount * 0.5, 2)]: '50%',
            [roundToDecimals(maxAmount * 0.75, 2)]: '75%',
            [maxAmount]: '100%',
        }
        const markerValues = Object.keys(marks)
            .map((key) => Number(key))
            .filter((value) => Number.isFinite(value))
        const snapTolerance = Math.max(
            0.02,
            roundToDecimals(maxAmount * 0.015, 2),
        )
        const d = options.dialog.info({
            title: 'Adding funds',
            content: () =>
                h(
                    'div',
                    {
                        style: 'display:flex; flex-direction:column; gap:10px; min-width:260px;',
                    },
                    [
                        h(
                            'div',
                            { style: 'font-size:12px; opacity:0.75;' },
                            `Available ${currency.toUpperCase()}: ${formatOrderAmount(maxAmount)}`,
                        ),
                        h(NSlider, {
                            min: 0,
                            max: maxAmount,
                            step: 0.01,
                            marks,
                            value: amount.value,
                            'onUpdate:value': (
                                value: number | [number, number],
                            ) => {
                                const resolved = Array.isArray(value)
                                    ? Number(value[0])
                                    : Number(value)
                                const clamped = roundToDecimals(
                                    clampToRange(resolved, 0, maxAmount),
                                    2,
                                )
                                amount.value = snapToMarkers(
                                    clamped,
                                    markerValues,
                                    snapTolerance,
                                )
                            },
                        }),
                        h(NInputNumber, {
                            min: 0,
                            max: maxAmount,
                            step: 0.01,
                            precision: 2,
                            value: amount.value,
                            placeholder: `Add amount in ${currency.toUpperCase()}`,
                            'onUpdate:value': (value: number | null) => {
                                amount.value = roundToDecimals(
                                    clampToRange(
                                        Number(value ?? 0),
                                        0,
                                        maxAmount,
                                    ),
                                    2,
                                )
                            },
                        }),
                    ],
                ),
            positiveText: 'Add funds',
            negativeText: 'Cancel',
            onPositiveClick: async () => {
                if (!checkFresh(data, captured.generation, captured.fingerprint, operationKey)) return false
                d.loading = true
                const finalAmount = roundToDecimals(
                    clampToRange(amount.value, 0, maxAmount),
                    2,
                )
                if (finalAmount <= 0) {
                    d.loading = false
                    options.message.error(
                        `Amount must be greater than 0 ${currency.toUpperCase()}`,
                    )
                    return false
                }
                const orderAmount = formatOrderAmount(finalAmount)
                const operationId = operationRegistry.acquire(
                    operationKey,
                    'manual_buy',
                )
                try {
                    const result = await fetchJson<OrderMutationResponse>(
                        `/orders/buy/${symbol}-${currency}/${orderAmount}`,
                        {
                            method: 'POST',
                            headers: {
                                [MOONWALKER_OPERATION_HEADER]: operationId,
                            },
                        },
                    )
                    const requiresReconciliation =
                        orderMutationRequiresReconciliation(result)
                    if (orderMutationApplied(result, 'new_so')) {
                        operationRegistry.release(operationKey)
                        options.message.success(
                            `Added ${orderAmount} ${currency.toUpperCase()} for ${symbol.toUpperCase()}`,
                        )
                    } else {
                        if (!requiresReconciliation) {
                            operationRegistry.release(operationKey)
                        }
                        options.message.error(
                            orderMutationFailureMessage(
                                result,
                                `Failed to add ${orderAmount} ${currency.toUpperCase()} for ${symbol.toUpperCase()}`,
                            ),
                            requiresReconciliation
                                ? { duration: 0, closable: true }
                                : undefined,
                        )
                        return !requiresReconciliation
                    }
                } catch (error) {
                    d.loading = false
                    options.message.error(
                        `${extractApiErrorMessage(error, 'The buy request did not return a result.')} Do not submit a new order. Retry this action to reuse operation ID: ${operationId}`,
                        { duration: 0, closable: true },
                    )
                    return false
                }
            },
            onNegativeClick: () => {
                options.message.error('Cancelled')
            },
        })
    }

    // handleManualOrderBuy: the real-order manual buy confirm dialog. The
    // dialog starts blank under a persistent label, shows the spendable
    // funds_tradable figure (explicit unknown state when the feed is
    // missing), the three-state environment badge, the amber consequence
    // line, and the keyboard-selectable Market|Limit toggle. The confirm
    // label is a render-time function so the amount-bearing state
    // re-evaluates on every render; a venue change while open resets the
    // confirm; typed rejections render inline with an unblock action.
    function handleManualOrderBuy(data: OpenTradeRow): void {
        const operationKey = `manual_buy:${data.deal_id || data.symbol}`
        const cancelOperationKey = `cancel_manual_limit:${data.deal_id || data.symbol}`
        const capturedFingerprint = manualOrderFingerprint(data)
        const environmentFingerprintAtOpen =
            manualOrderEnvironmentFingerprint(configSnapshot.snapshot.value)
        // Scoped re-verification #4 P1 (T44): a dismissal while the
        // snapshot proof is in flight invalidates the pending
        // confirmation (the post-await guard aborts without submitting).
        let confirmationInvalidated = false
        const [symbol, currency] = splitTradeSymbol(data.symbol.toLowerCase())
        const quote = currency.toUpperCase()

        const spend = ref<number | null>(null)
        const orderType = ref<'market' | 'limit'>('market')
        const limitPrice = ref<number | null>(null)
        const deviationAcknowledged = ref(false)
        const inFlight = ref(false)
        const rejection = ref<ManualOrderRejection | null>(null)
        const cancelOutcome = ref<'idle' | 'cancelling' | 'cancelled' | 'failed'>(
            'idle',
        )

        function exchangeName(): string {
            const raw = configSnapshot.snapshot.value?.exchange
            const text = raw === undefined || raw === null ? '' : String(raw).trim()
            return text || 'the configured exchange'
        }

        function environmentChanged(): boolean {
            return (
                manualOrderEnvironmentFingerprint(configSnapshot.snapshot.value) !==
                environmentFingerprintAtOpen
            )
        }

        function currentMaxAmount(): number {
            return floorToDecimals(
                toFiniteNonNegative(options.availableFunds.value),
                2,
            )
        }

        function currentEvaluation(): ManualOrderConfirmEvaluation {
            const precision = Number(data.precision)
            return evaluateManualOrderConfirm({
                orderType: orderType.value,
                spend: spend.value,
                limitPrice: limitPrice.value,
                deviationAcknowledged: deviationAcknowledged.value,
                markPrice: Number(data.current_price) || 0,
                maxAmount: currentMaxAmount(),
                quote,
                precision:
                    Number.isFinite(precision) && precision >= 0
                        ? precision
                        : undefined,
            })
        }

        function checkManualOrderFresh(): boolean {
            // A persisted operation (uncertain previous attempt) stays
            // retryable even while the feed refreshes.
            if (operationRegistry.get(operationKey)) return true
            if (options.isFresh && !options.isFresh()) {
                options.message.error(
                    'Live trade data is refreshing. Try again when it is current.',
                )
                return false
            }
            if (options.currentTrade) {
                const current = options.currentTrade(data.symbol)
                if (
                    !current ||
                    manualOrderFingerprint(current) !== capturedFingerprint
                ) {
                    options.message.error(
                        'Trade data changed. Close this dialog and review the action again.',
                    )
                    return false
                }
            }
            return true
        }

        function tradableFigureText(): string {
            const tradable = options.tradableFunds?.value
            if (
                typeof tradable !== 'number' ||
                !Number.isFinite(tradable) ||
                tradable < 0
            ) {
                return 'unknown'
            }
            return formatOrderAmount(tradable)
        }

        // The confirm label is evaluated at render time (naive-ui renders a
        // function positiveText through render()): amount-bearing only while
        // the form is valid and the venue has not changed underneath it.
        function manualOrderConfirmLabel(): string {
            if (environmentChanged()) return 'Place order'
            const evaluation = currentEvaluation()
            if (!evaluation.valid) return 'Place order'
            const orderAmount = formatOrderAmount(
                roundToDecimals(toFiniteNonNegative(spend.value), 2),
            )
            return `Place ${orderAmount} ${quote} ${orderType.value} buy`
        }

        async function cancelArmedManualLimit(): Promise<void> {
            if (cancelOutcome.value === 'cancelling') return
            cancelOutcome.value = 'cancelling'
            const cancelOperationId = operationRegistry.acquire(
                cancelOperationKey,
                'cancel_manual_limit',
            )
            try {
                const result = await fetchJson<OrderMutationResponse>(
                    `/orders/cancel-manual-limit/${symbol}-${currency}`,
                    {
                        method: 'POST',
                        headers: {
                            [MOONWALKER_OPERATION_HEADER]: cancelOperationId,
                        },
                    },
                )
                if (orderMutationApplied(result, 'cancel')) {
                    operationRegistry.release(cancelOperationKey)
                    cancelOutcome.value = 'cancelled'
                    rejection.value = null
                    options.message.success(
                        `Cancelled the armed manual limit for ${data.symbol}`,
                    )
                } else {
                    const requiresReconciliation =
                        orderMutationRequiresReconciliation(result)
                    if (!requiresReconciliation) {
                        operationRegistry.release(cancelOperationKey)
                    }
                    cancelOutcome.value = 'failed'
                    options.message.error(
                        orderMutationFailureMessage(
                            result,
                            `Failed to cancel the armed manual limit for ${data.symbol}`,
                        ),
                        requiresReconciliation
                            ? { duration: 0, closable: true }
                            : undefined,
                    )
                }
            } catch (error) {
                cancelOutcome.value = 'failed'
                options.message.error(
                    extractApiErrorMessage(
                        error,
                        `The cancel request did not return a result for ${data.symbol}.`,
                    ),
                    { duration: 0, closable: true },
                )
            }
        }

        function renderManualOrderDialogContent() {
            const environment = resolveManualOrderEnvironment(
                configSnapshot.snapshot.value,
            )
            const exchange = exchangeName()
            const evaluation = currentEvaluation()
            const disabled = inFlight.value
            // Scheme-aware token colors (never hard-coded hexes): the badge
            // re-themes with the scheme and clears 4.5:1 in both.
            const badgeColor =
                environment === 'LIVE'
                    ? 'var(--mw-color-success)'
                    : environment === 'SANDBOX'
                      ? 'var(--mw-color-warning)'
                      : 'var(--mw-color-info)'
            const children: Array<VNode | null> = [
                h(
                    'div',
                    { style: 'display:flex; align-items:center; gap:8px;' },
                    [
                        h(
                            'span',
                            {
                                style: `font-family:'IBM Plex Mono', monospace; font-weight:500; font-size:12px; padding:2px 8px; border-radius:9999px; border:1px solid ${badgeColor}; color:${badgeColor};`,
                            },
                            environment,
                        ),
                        h(
                            'span',
                            { style: 'font-size:12px; opacity:0.75;' },
                            `on ${exchange}`,
                        ),
                    ],
                ),
                h(
                    'div',
                    {
                        // The consequence copy renders at the 16px body
                        // scale; the warning wash rides the scheme-aware
                        // tokens so it re-themes between light and dark.
                        style:
                            'font-size:16px; color:var(--mw-color-warning); background:var(--mw-color-warning-soft); border-radius:6px; padding:8px 10px;',
                    },
                    `This places a real ${orderType.value} order on ${exchange}.`,
                ),
                h(
                    NRadioGroup,
                    {
                        value: orderType.value,
                        disabled,
                        'onUpdate:value': (value: 'market' | 'limit') => {
                            orderType.value = value
                            deviationAcknowledged.value = false
                        },
                    },
                    {
                        default: () => [
                            h(NRadio, { value: 'market', disabled }, () => 'Market'),
                            h(NRadio, { value: 'limit', disabled }, () => 'Limit'),
                        ],
                    },
                ),
                h(
                    'label',
                    {
                        for: 'manual-buy-spend',
                        style: 'font-size:12px; font-weight:600;',
                    },
                    `Spend (${quote})`,
                ),
                h('div', { style: 'font-size:12px; opacity:0.75;' }, [
                    'Available to trade: ',
                    h(
                        'span',
                        {
                            style:
                                "font-family:'IBM Plex Mono', monospace; font-weight:500;",
                        },
                        tradableFigureText(),
                    ),
                ]),
                h(NInputNumber, {
                    id: 'manual-buy-spend',
                    value: spend.value,
                    min: 0,
                    precision: 2,
                    placeholder: `Spend in ${quote}`,
                    disabled,
                    'onUpdate:value': (value: number | null) => {
                        spend.value = value
                    },
                }),
            ]
            if (orderType.value === 'limit') {
                const markPrice = Number(data.current_price) || 0
                children.push(
                    h(
                        'label',
                        {
                            for: 'manual-buy-limit-price',
                            style: 'font-size:12px; font-weight:600;',
                        },
                        `Limit price (${quote})`,
                    ),
                    h(NInputNumber, {
                        id: 'manual-buy-limit-price',
                        value: limitPrice.value,
                        min: 0,
                        placeholder: `Limit price in ${quote}`,
                        disabled,
                        'onUpdate:value': (value: number | null) => {
                            limitPrice.value = value
                            deviationAcknowledged.value = false
                        },
                    }),
                    h(
                        'div',
                        { style: 'font-size:12px; opacity:0.75;' },
                        'Moonwalker monitors the limit order until it fills or you cancel it.',
                    ),
                )
                if (
                    evaluation.deviationGuardActive &&
                    evaluation.deviationPercent !== null
                ) {
                    const direction =
                        (limitPrice.value ?? 0) < markPrice ? 'below' : 'above'
                    children.push(
                        h(
                            'div',
                            {
                                // Consequence copy at the 16px body scale;
                                // the wash rides the scheme-aware tokens.
                                style:
                                    'font-size:16px; color:var(--mw-color-warning); background:var(--mw-color-warning-soft); border-radius:6px; padding:8px 10px;',
                            },
                            `This limit is ${Math.round(evaluation.deviationPercent)}% ${direction} the current mark. Capital stays reserved until you cancel or it fills.`,
                        ),
                        h(
                            NCheckbox,
                            {
                                checked: deviationAcknowledged.value,
                                disabled,
                                'onUpdate:checked': (value: boolean) => {
                                    deviationAcknowledged.value = value
                                },
                            },
                            { default: () => 'Acknowledge the deviation' },
                        ),
                    )
                }
            }
            if (rejection.value) {
                children.push(
                    h('div', { style: 'font-size:12px; color:var(--mw-color-error);' }, [
                        h('div', {}, rejection.value.line),
                        rejection.value.cancelable &&
                        cancelOutcome.value !== 'cancelled'
                            ? h(
                                  'button',
                                  {
                                      type: 'button',
                                      disabled:
                                          cancelOutcome.value === 'cancelling',
                                      style:
                                          'align-self:flex-start; font-size:12px; color:var(--mw-color-error); background:transparent; border:1px solid var(--mw-color-error); border-radius:6px; padding:4px 10px; cursor:pointer;',
                                      onClick: () => {
                                          void cancelArmedManualLimit()
                                      },
                                  },
                                  cancelOutcome.value === 'cancelling'
                                      ? 'Cancelling armed limit...'
                                      : 'Cancel armed limit',
                              )
                            : null,
                    ]),
                )
            }
            if (cancelOutcome.value === 'cancelled') {
                children.push(
                    h(
                        'div',
                        { style: 'font-size:12px; opacity:0.75;' },
                        'The armed manual limit was cancelled. Retry the buy to place a new order.',
                    ),
                )
            }
            if (inFlight.value) {
                children.push(
                    h(
                        'div',
                        { style: 'font-size:12px;' },
                        `Placing order on ${exchange}...`,
                    ),
                )
            }
            if (!evaluation.valid) {
                children.push(
                    h(
                        'div',
                        { style: 'font-size:12px; color:var(--mw-color-error);' },
                        evaluation.error ?? '',
                    ),
                )
            }
            return h(
                'div',
                {
                    style:
                        'display:flex; flex-direction:column; gap:10px; min-width:300px;',
                },
                children,
            )
        }

        // The submission writes the receipt record: an applied result
        // publishes the filled claim carrying the carrier's evidence
        // figures; an unknown outcome (indeterminate/quarantined, or a
        // request that returned no result) persists the awaiting receipt
        // bound to the operation id.
        function publishManualOrderReceipt(
            state: 'filled' | 'awaiting',
            requestOperationId: string,
            result: OrderMutationResponse | null,
        ): void {
            const [base, quoteCurrency] = splitTradeSymbol(data.symbol)
            manualOrderReceiptStore().publish(
                createManualOrderReceipt({
                    operationId:
                        result?.mutation?.operation_id || requestOperationId,
                    symbol: data.symbol,
                    dealId: data.deal_id ?? null,
                    orderType: orderType.value,
                    base,
                    quote: quoteCurrency.toUpperCase(),
                    state,
                    requestedSpend:
                        typeof spend.value === 'number' &&
                        Number.isFinite(spend.value)
                            ? spend.value
                            : null,
                    limitPrice:
                        orderType.value === 'limit' ? limitPrice.value : null,
                    carrier: result?.mutation?.receipt ?? null,
                }),
            )
        }

        const d = options.dialog.info({
            title: `Manual buy for ${data.symbol}`,
            content: () => renderManualOrderDialogContent(),
            // naive-ui renders positiveText through render(), which
            // evaluates a function at render time (Dialog.mjs
            // `default: () => render(this.positiveText)`); the prop's
            // declared string type is narrower than the runtime contract
            // the amount-bearing confirm relies on.
            positiveText: (() => manualOrderConfirmLabel()) as unknown as string,
            negativeText: 'Cancel',
            // Scoped re-verification #4 P1 (T44): the dialog's dismissal
            // paths invalidate the pending confirmation — the post-await
            // guard aborts a handler whose dialog is gone. The dialog API
            // exposes exactly these two dismissal hooks (Cancel button,
            // close button); this dialog version has no ESC/mask
            // dismissal (no such props in its type).
            onNegativeClick: () => {
                confirmationInvalidated = true
            },
            onClose: () => {
                confirmationInvalidated = true
            },
            onPositiveClick: async () => {
                // Mid-flight: no parallel second request for the same intent.
                if (inFlight.value) return false
                // The venue changed while the dialog was open: reset the
                // confirm so the operator re-confirms against the new venue.
                if (environmentChanged()) {
                    spend.value = null
                    limitPrice.value = null
                    deviationAcknowledged.value = false
                    return false
                }
                // Re-review round-9 P1: retire a recovered id BEFORE the
                // freshness check. Round-6 P1: the retained id belongs to
                // an order placement recovery terminally resolved —
                // reusing it would silently dedup against the recovered
                // order. A retry under a fresh id is a genuinely NEW order
                // and must pass the full freshness gate. The retained-key
                // skip stays for uncertain retries.
                const retainedOperationId = operationRegistry.get(operationKey)
                if (
                    retainedOperationId &&
                    isManualOrderOperationRecovered(retainedOperationId)
                ) {
                    // Scoped re-verification P1 (T37): the proof is
                    // CONTENT — the authoritative snapshot (issued after
                    // the repair response, so the read reflects committed
                    // state) must show the deal's projection identical to
                    // the dialog-open capture. Changed, missing, or
                    // unprovable -> block with review guidance; the
                    // retained key keeps the block durable across
                    // confirms. The fan-out's wall-clock receipt time
                    // cannot prove this: a frame built before the repair
                    // can be delivered after the repair response.
                    if (manualOrderRecoveryPositionChanged(retainedOperationId)) {
                        // Scoped re-verification #2 P0 (T40): lock the
                        // confirm BEFORE the snapshot request — the
                        // re-entry guard above runs BEFORE this await,
                        // so without the lock a second confirm could
                        // race the proof and release the key holding
                        // this handler's freshly minted id (two buys
                        // from one dialog). Every blocked exit releases
                        // the lock; the pass path keeps it through the
                        // synchronous stretch to the submission lock.
                        inFlight.value = true
                        const proven = await authoritativeSnapshotProvesPosition(
                            data,
                            capturedFingerprint,
                        )
                        // Scoped re-verification #4 P1 (T44) + #5 P2
                        // (T46): the dismissal check comes IMMEDIATELY
                        // after the await — a dismissed dialog aborts
                        // silently regardless of the proof's outcome
                        // (the block paths' trade-review errors would be
                        // noise on a surface the operator already left).
                        // The retained key stays retained for the next
                        // attempt, and the lock releases.
                        if (confirmationInvalidated) {
                            inFlight.value = false
                            return false
                        }
                        if (!proven) {
                            inFlight.value = false
                            options.message.error(
                                'This order was resolved by placement recovery and the deal position may have changed. Close this dialog and review the current position before placing a new order.',
                            )
                            return false
                        }
                        // Defense in depth: the retained id must still
                        // hold the registry key after the await before
                        // it is replaced (with the lock above, a racing
                        // confirm never reaches here).
                        if (
                            operationRegistry.get(operationKey) !==
                            retainedOperationId
                        ) {
                            inFlight.value = false
                            options.message.error(
                                'This order was resolved by placement recovery and the deal position may have changed. Close this dialog and review the current position before placing a new order.',
                            )
                            return false
                        }
                        // Scoped re-verification #4 P0 (T43): the venue
                        // can change while the proof is in flight (the
                        // config hot-reloads from another tab) and the
                        // server executes under its CURRENT configuration.
                        // Recheck the venue after the await and before
                        // releasing the retained id: a venue change resets
                        // the confirm (the entry check's contract) so the
                        // operator re-confirms against the new venue — a
                        // demo-confirmed buy never routes to live trading.
                        if (environmentChanged()) {
                            inFlight.value = false
                            spend.value = null
                            limitPrice.value = null
                            deviationAcknowledged.value = false
                            return false
                        }
                    }
                    operationRegistry.release(operationKey)
                }
                if (!checkManualOrderFresh()) {
                    // The gate lock (if taken) must not dangle on the
                    // post-gate exits; for the unflagged path this is a
                    // no-op (the lock was never taken).
                    inFlight.value = false
                    return false
                }
                const evaluation = currentEvaluation()
                if (!evaluation.valid) {
                    inFlight.value = false
                    return false
                }
                inFlight.value = true
                d.loading = true
                rejection.value = null
                const orderAmount = formatOrderAmount(
                    roundToDecimals(toFiniteNonNegative(spend.value), 2),
                )
                // The registry persists the operation id: an uncertain
                // outcome retries under the same id instead of minting a
                // parallel order.
                const operationId = operationRegistry.acquire(
                    operationKey,
                    'manual_buy',
                )
                const body: Record<string, unknown> =
                    orderType.value === 'limit'
                        ? { type: 'limit', price: limitPrice.value }
                        : { type: 'market' }
                try {
                    const result = await fetchJson<OrderMutationResponse>(
                        `/orders/buy/${symbol}-${currency}/${orderAmount}`,
                        {
                            method: 'POST',
                            headers: {
                                [MOONWALKER_OPERATION_HEADER]: operationId,
                                'Content-Type': 'application/json',
                            },
                            body: JSON.stringify(body),
                        },
                    )
                    inFlight.value = false
                    d.loading = false
                    const requiresReconciliation =
                        orderMutationRequiresReconciliation(result)
                    if (orderMutationApplied(result, 'new_so')) {
                        operationRegistry.release(operationKey)
                        // Re-review round-7 P1 / round-8 P2:
                        // 'deduplicated' means the journal already holds
                        // the durable outcome — the exchange received NO
                        // new order. A carrier-less replay carries no fill
                        // evidence, so publishing a 'filled' receipt would
                        // render as an awaiting card (no fill figures,
                        // Dismiss hidden) — stuck on a resolved operation;
                        // settle the awaiting receipt instead. A
                        // carrier-bearing replay keeps publishing the
                        // evidence.
                        if (result.mutation?.status === 'deduplicated') {
                            if (result.mutation?.receipt) {
                                publishManualOrderReceipt(
                                    'filled',
                                    operationId,
                                    result,
                                )
                            } else if (
                                result.mutation &&
                                mutationCarriesSettlementEvidence(
                                    result.mutation,
                                )
                            ) {
                                // Scoped-verification P2-C: the settlement
                                // consults the shared evidence predicate
                                // (a carrier-less dedup always carries it —
                                // the journal holds the durable outcome).
                                manualOrderReceiptStore().dismiss(
                                    result.mutation.operation_id || operationId,
                                )
                            }
                            signalManualOrderRecoveryRefresh()
                            options.message.success(
                                'Moonwalker already recorded this order; no new order was sent.',
                            )
                        } else {
                            publishManualOrderReceipt(
                                'filled',
                                operationId,
                                result,
                            )
                            options.message.success(
                                `Placed ${orderAmount} ${quote} manual ${orderType.value} buy for ${data.symbol}`,
                            )
                        }
                        return true
                    }
                    const mutation = result.mutation
                    // Confirmed manual-limit arm: the placement outcome is
                    // known (the exchange returned the order id and the
                    // deal's armed slot is set); the fill is what remains
                    // pending. The backend reports it as indeterminate (the
                    // journal row stays non-terminal until fill/cancel), so
                    // special-case it: release the registry key (the armed
                    // single-slot guard, not the operation id, prevents
                    // duplicate arms) so the next manual buy on this deal
                    // mints a fresh operation id instead of replaying the
                    // arm's placement. No receipt is published — the armed
                    // indicator is the monitoring surface.
                    if (
                        mutation?.status === 'indeterminate' &&
                        mutation.reason_code === 'manual_limit_arming_pending'
                    ) {
                        operationRegistry.release(operationKey)
                        options.message.success(
                            `Armed a ${orderAmount} ${quote} manual limit buy for ${data.symbol}. Moonwalker monitors it until it fills or you cancel.`,
                        )
                        return true
                    }
                    if (mutation?.status === 'rejected') {
                        // Typed rejections render as inline blocking lines;
                        // the dialog stays open. The plain payload-mismatch
                        // rejection keeps the registry key: the recorded
                        // intent behind the id may still be unresolved, and
                        // releasing it would let a fresh order race the
                        // original attempt. The resolved mismatch variant
                        // (the recorded order is definitively complete or
                        // rejected) and every other rejection release the
                        // key.
                        if (
                            !requiresReconciliation &&
                            mutation.reason_code !== 'operation_payload_mismatch'
                        ) {
                            operationRegistry.release(operationKey)
                        }
                        // Re-review round-9 P2: a durable terminal
                        // rejection — the replay of a resolved recorded
                        // placement (a repair-recorded zero-fill cancel or
                        // dismissal whose response was lost) or the
                        // resolved-mismatch variant — is the durable
                        // outcome of the operation the id identifies.
                        // Settle an awaiting receipt under the echoed id
                        // and refresh the recovery surfaces (the
                        // round-8 carrier-less dedup's settlement shape).
                        // Scoped-verification P2-C: the settlement consults
                        // the shared evidence predicate — the plain
                        // operation_payload_mismatch leaves the record
                        // unresolved (the placement may still be live), and
                        // the store's dismissal is permanent, so an unearned
                        // dismissal would hide later publications under the
                        // id; the awaiting receipt stays the monitoring
                        // surface there. A pre-submission denial has no
                        // awaiting receipt under the echoed id, so its
                        // receipts stay intact — the settlement is a no-op
                        // there.
                        const settledRejectionId =
                            mutation.operation_id || operationId
                        if (mutationCarriesSettlementEvidence(mutation)) {
                            const hasAwaitingReceipt = manualOrderReceiptStore()
                                .list()
                                .some(
                                    (receipt) =>
                                        receipt.operationId ===
                                            settledRejectionId &&
                                        receipt.state === 'awaiting',
                                )
                            if (hasAwaitingReceipt) {
                                manualOrderReceiptStore().dismiss(
                                    settledRejectionId,
                                )
                                signalManualOrderRecoveryRefresh()
                            }
                        }
                        rejection.value = describeManualOrderRejection(mutation)
                        return false
                    }
                    if (!requiresReconciliation) {
                        operationRegistry.release(operationKey)
                    }
                    if (requiresReconciliation) {
                        // Re-review round-6 P2: the backend conflict guard
                        // rewrites a blocked submission's response to the
                        // BLOCKING placement's operation id. The receipt
                        // store merges per operation id with recency
                        // precedence, so publishing the attempted order's
                        // details under that foreign id would overwrite the
                        // original order's receipt — refresh the recovery
                        // surfaces instead. This branch's signal subsumes
                        // the unconfirmed-arm signal below, so exactly one
                        // signal fires for a rewritten response.
                        const returnedOperationId =
                            result.mutation?.operation_id
                        if (
                            returnedOperationId &&
                            returnedOperationId !== operationId
                        ) {
                            signalManualOrderRecoveryRefresh()
                        } else {
                            // The exchange outcome is unknown: the awaiting
                            // receipt keeps the surface honest until the
                            // journal resolves the operation.
                            publishManualOrderReceipt(
                                'awaiting',
                                operationId,
                                result,
                            )
                            if (
                                mutation?.reason_code ===
                                'manual_limit_arming_unconfirmed'
                            ) {
                                // The backend quarantined the placement for
                                // placement recovery: refresh the recovery
                                // surfaces so the failure notice and recovery
                                // controls appear without a reload (re-review
                                // P1, single-client scope).
                                signalManualOrderRecoveryRefresh()
                            }
                        }
                    }
                    rejection.value = requiresReconciliation
                        ? {
                              line: orderMutationFailureMessage(
                                  result,
                                  `The manual buy for ${data.symbol} needs reconciliation.`,
                              ),
                              cancelable: false,
                          }
                        : null
                    options.message.error(
                        orderMutationFailureMessage(
                            result,
                            `Failed to place the manual buy for ${data.symbol}`,
                        ),
                        requiresReconciliation
                            ? { duration: 0, closable: true }
                            : undefined,
                    )
                    return !requiresReconciliation
                } catch (error) {
                    inFlight.value = false
                    d.loading = false
                    // The request did not return a result: the outcome is
                    // unknown, so the awaiting receipt persists until the
                    // journal resolves the operation.
                    publishManualOrderReceipt('awaiting', operationId, null)
                    options.message.error(
                        `${extractApiErrorMessage(error, 'The manual buy request did not return a result.')} Do not submit a new order. Retry this action to reuse operation ID: ${operationId}`,
                        { duration: 0, closable: true },
                    )
                    return false
                }
            },
        })
    }

    // handleCancelManualLimit: the armed indicator's explicit cancel
    // command — an explicit mutation-contract call with no confirmation
    // dialog interposed. The operation id is registry-persisted: an
    // unresolved (indeterminate/quarantined) cancel keeps its id so a retry
    // never mints a parallel cancel order; an applied result confirms and
    // releases it.
    async function handleCancelManualLimit(
        data: OpenTradeRow,
    ): Promise<void> {
        const operationKey = `cancel_manual_limit:${data.deal_id || data.symbol}`
        const [symbol, currency] = splitTradeSymbol(data.symbol.toLowerCase())
        const operationId = operationRegistry.acquire(
            operationKey,
            'cancel_manual_limit',
        )
        try {
            const result = await fetchJson<OrderMutationResponse>(
                `/orders/cancel-manual-limit/${symbol}-${currency}`,
                {
                    method: 'POST',
                    headers: {
                        [MOONWALKER_OPERATION_HEADER]: operationId,
                    },
                },
            )
            if (orderMutationApplied(result, 'cancel')) {
                operationRegistry.release(operationKey)
                options.message.success(
                    `Cancelled the armed manual limit for ${data.symbol}`,
                )
                return
            }
            const requiresReconciliation =
                orderMutationRequiresReconciliation(result)
            if (!requiresReconciliation) {
                operationRegistry.release(operationKey)
            }
            options.message.error(
                orderMutationFailureMessage(
                    result,
                    `Failed to cancel the armed manual limit for ${data.symbol}`,
                ),
                requiresReconciliation
                    ? { duration: 0, closable: true }
                    : undefined,
            )
        } catch (error) {
            options.message.error(
                extractApiErrorMessage(
                    error,
                    `The cancel request did not return a result for ${data.symbol}.`,
                ),
                { duration: 0, closable: true },
            )
        }
    }

    function handleAddManualBuy(data: OpenTradeRow): void {
        const captured = capture(data)
        if (!checkFresh(data, captured.generation, captured.fingerprint)) return
        const symbol = String(data.symbol || '').toUpperCase()
        const previousPrice = getPreviousBuyPrice(data)
        const price = ref(
            previousPrice > 0 ? previousPrice : Number(data.current_price) || 0,
        )
        const amount = ref<number | null>(null)
        const timestampMs = ref<number | null>(Date.now())

        const orderSize = computed(() => {
            const localPrice = Number(price.value ?? 0)
            const localAmount = Number(amount.value ?? 0)
            if (!Number.isFinite(localPrice) || !Number.isFinite(localAmount)) {
                return 0
            }
            return localPrice * localAmount
        })
        const soPercentage = computed(() =>
            calculateSoPercentage(Number(price.value ?? 0), previousPrice),
        )

        const d = options.dialog.info({
            title: `Record buy for ${symbol}`,
            content: () =>
                h(
                    'div',
                    {
                        style: 'display:flex; flex-direction:column; gap:10px; min-width:300px;',
                    },
                    [
                        h(
                            'div',
                            { style: 'font-size:12px;' },
                            'No order is placed. This records an outside purchase against this deal.',
                        ),
                        h(
                            'div',
                            { style: 'font-size:12px; opacity:0.75;' },
                            `Previous buy price: ${formatPrice(previousPrice)}`,
                        ),
                        h(NDatePicker, {
                            value: timestampMs.value,
                            type: 'datetime',
                            clearable: false,
                            'onUpdate:value': (value: number | null) => {
                                timestampMs.value = value
                            },
                        }),
                        h(NInputNumber, {
                            value: price.value,
                            min: 0.00000001,
                            precision: 8,
                            placeholder: 'Price',
                            'onUpdate:value': (value: number | null) => {
                                price.value = Number(value ?? 0)
                            },
                        }),
                        h(NInputNumber, {
                            value: amount.value,
                            min: 0.00000001,
                            precision: 8,
                            placeholder: 'Amount',
                            'onUpdate:value': (value: number | null) => {
                                amount.value = value
                            },
                        }),
                        h(
                            'div',
                            { style: 'font-size:12px; opacity:0.85;' },
                            `Order size: ${formatPrice(orderSize.value)}`,
                        ),
                        h(
                            'div',
                            { style: 'font-size:12px; opacity:0.85;' },
                            `SO %: ${soPercentage.value.toFixed(2)}%`,
                        ),
                    ],
                ),
            positiveText: 'Record buy',
            negativeText: 'Cancel',
            onPositiveClick: async () => {
                if (!checkFresh(data, captured.generation, captured.fingerprint)) return false
                d.loading = true
                const finalTimestamp = Number(timestampMs.value ?? 0)
                const finalPrice = Number(price.value ?? 0)
                const finalAmount = Number(amount.value ?? 0)
                if (!Number.isFinite(finalTimestamp) || finalTimestamp <= 0) {
                    d.loading = false
                    options.message.error('Please enter a valid date')
                    return false
                }
                if (!Number.isFinite(finalPrice) || finalPrice <= 0) {
                    d.loading = false
                    options.message.error('Please enter a valid price')
                    return false
                }
                if (!Number.isFinite(finalAmount) || finalAmount <= 0) {
                    d.loading = false
                    options.message.error('Please enter a valid amount')
                    return false
                }
                try {
                    const result = await fetchJson<{
                        result: string
                        data?: { so_percentage?: number }
                    }>('/orders/buy/manual', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            symbol,
                            date: finalTimestamp,
                            price: finalPrice,
                            amount: finalAmount,
                        }),
                    })
                    if (result.result === 'manual_so') {
                        const effectiveSo = Number(
                            result.data?.so_percentage ?? soPercentage.value,
                        )
                        options.message.success(
                            `Recorded buy for ${symbol} (${formatPrice(finalAmount)} at ${formatPrice(finalPrice)}, SO ${effectiveSo.toFixed(2)}%)`,
                        )
                    } else {
                        options.message.error(
                            `Failed to record buy for ${symbol}`,
                        )
                    }
                } catch (error) {
                    d.loading = false
                    options.message.error(String(error))
                    return false
                }
                return true
            },
            onNegativeClick: () => {
                options.message.error('Cancelled')
            },
        })
    }

    function handleDealStop(data: OpenTradeRow): void {
        const captured = capture(data)
        if (!checkFresh(data, captured.generation, captured.fingerprint)) return
        const d = options.dialog.warning({
            title: 'Stopping deal',
            content: `Do you like to stop the deal for ${data.symbol} ?`,
            positiveText: 'Stop',
            negativeText: 'Do not stop',
            onPositiveClick: async () => {
                if (!checkFresh(data, captured.generation, captured.fingerprint)) return false
                d.loading = true
                try {
                    const [symbol, currency] = splitTradeSymbol(
                        data.symbol.toLowerCase(),
                     )
                    const result = await fetchJson<OrderMutationResponse>(
                         `/orders/stop/${symbol}-${currency}`,
                         { method: 'POST' },
                     )
                    if (orderMutationApplied(result, 'stop')) {
                        options.message.success(
                             `Stopped ${data.symbol} Please trade it manually on your exchange`,
                         )
                     } else {
                        options.message.error(
                            orderMutationFailureMessage(
                                result,
                                 `Failed to stop ${data.symbol}`,
                             ),
                         )
                     }
                    return true
                 } catch (error) {
                    d.loading = false
                    options.message.error(
                        extractApiErrorMessage(
                            error,
                             `Failed to stop ${data.symbol}`,
                         ),
                         { duration: 0, closable: true },
                     )
                    return false
                 }
             },
            onNegativeClick: () => {
                options.message.error('Cancelled')
             },
         })
     }

    function handleDealDeny(data: OpenTradeRow): void {
        const captured = capture(data)
        if (!checkFresh(data, captured.generation, captured.fingerprint)) return
        const d = options.dialog.warning({
            title: 'Deny symbol from new entries',
            content: `Deny ${data.symbol} from opening new signal deals? The open deal keeps running.`,
            positiveText: 'Deny',
            negativeText: 'Do not deny',
            onPositiveClick: async () => {
                if (!checkFresh(data, captured.generation, captured.fingerprint)) return false
                d.loading = true
                try {
                    const result = await fetchJson<{
                        pair_denylist?: string[] | string
                        status?: string
                     }>('/config/denylist/deny', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ symbol: String(data.symbol) }),
                     })
                    if (
                        result.status === 'denied' ||
                        Array.isArray(result.pair_denylist)
                     ) {
                        options.message.success(
                             `${data.symbol} denied from new signal entries`,
                         )
                        void options.onAfterDeny?.()
                     } else {
                        options.message.error(
                             `Failed to deny ${data.symbol}`,
                         )
                     }
                    return true
                 } catch (error) {
                    d.loading = false
                    options.message.error(
                        extractApiErrorMessage(
                            error,
                             'The deny request failed. Retry to append the symbol to the denylist.',
                         ),
                         { duration: 0, closable: true },
                     )
                    return false
                 }
             },
            onNegativeClick: () => {
                options.message.error('Cancelled')
             },
         })
     }

    return {
        canRetry: (data: OpenTradeRow, action: 'manual_sell' | 'manual_buy') =>
            !!operationRegistry.get(`${action}:${data.deal_id || data.symbol}`),
        handleAddManualBuy,
        handleDealBuy,
        handleManualOrderBuy,
        handleCancelManualLimit,
        handleDealSell,
        handleDealStop,
        handleDealDeny,
     }
}
