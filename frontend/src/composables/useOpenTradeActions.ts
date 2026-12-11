import { computed, h, ref, watch, type Ref } from 'vue'
import { NDatePicker } from 'naive-ui/es/date-picker'
import { NInputNumber } from 'naive-ui/es/input-number'
import { useDialog } from 'naive-ui/es/dialog'
import { useMessage } from 'naive-ui/es/message'
import { NCheckbox } from 'naive-ui/es/checkbox'
import { NRadio, NRadioGroup } from 'naive-ui/es/radio'

import { fetchJson, MOONWALKER_OPERATION_HEADER } from '../api/client'
import { extractApiErrorMessage } from '../helpers/apiErrors'
import {
    calculateSoPercentage,
    formatOrderAmount,
    formatPrice,
    getPreviousBuyPrice,
    roundToDecimals,
    splitTradeSymbol,
    toFiniteNonNegative,
    floorToDecimals,
    type OpenTradeRow,
} from '../helpers/openTrades'
import {
    createOrderOperationRegistry,
    orderMutationApplied,
    orderMutationFailureMessage,
    orderMutationRequiresReconciliation,
    type OrderMutationResponse,
} from '../helpers/orderMutations'
import { manualOrderReceiptStore } from '../helpers/manualOrderReceipts'

/** Limit-price deviation (percent from mark) that requires acknowledgment. */
export const MANUAL_LIMIT_DEVIATION_GUARD_PERCENT = 20

export interface ManualOrderConfirmEvaluation {
    valid: boolean
    error: string | null
    deviationPercent: number | null
    deviationGuardActive: boolean
}

/**
 * Pure confirm-gating evaluation shared by the dialog and its tests:
 * blank-start validation, spend bound, limit-price requirement, and the
 * 20% deviation-guard acknowledgment (design P2-e / P7).
 */
export function evaluateManualOrderConfirm(input: {
    orderType: 'market' | 'limit'
    spend: number | null
    limitPrice: number | null
    deviationAcknowledged: boolean
    markPrice: number
    maxAmount: number
    quote: string
}): ManualOrderConfirmEvaluation {
    const spendValue = Number(input.spend ?? 0)
    const limitPriceValue = Number(input.limitPrice ?? 0)
    let deviationPercent: number | null = null
    if (
        input.orderType === 'limit' &&
        Number.isFinite(limitPriceValue) &&
        limitPriceValue > 0 &&
        Number.isFinite(input.markPrice) &&
        input.markPrice > 0
    ) {
        deviationPercent =
            (Math.abs(limitPriceValue - input.markPrice) / input.markPrice) * 100
    }
    const deviationGuardActive =
        deviationPercent !== null &&
        deviationPercent > MANUAL_LIMIT_DEVIATION_GUARD_PERCENT

    if (!Number.isFinite(spendValue) || spendValue <= 0) {
        return {
            valid: false,
            error: `Enter the spend in ${input.quote} (greater than 0).`,
            deviationPercent,
            deviationGuardActive,
        }
    }
    if (spendValue > input.maxAmount) {
        return {
            valid: false,
            error: `Spend exceeds Available to trade (${formatOrderAmount(input.maxAmount)} ${input.quote}).`,
            deviationPercent,
            deviationGuardActive,
        }
    }
    if (input.orderType === 'limit') {
        if (!Number.isFinite(limitPriceValue) || limitPriceValue <= 0) {
            return {
                valid: false,
                error: 'Enter a limit price greater than 0.',
                deviationPercent,
                deviationGuardActive,
            }
        }
        if (deviationGuardActive && !input.deviationAcknowledged) {
            return {
                valid: false,
                error: 'Acknowledge the limit-price deviation to continue.',
                deviationPercent,
                deviationGuardActive,
            }
        }
    }
    return {
        valid: true,
        error: null,
        deviationPercent,
        deviationGuardActive,
    }
}

interface ManualOrderStatusResponse {
    symbol: string
    armed: boolean
    environment: 'live' | 'sandbox' | 'demo'
    exchange: string | null
    order_id: string | null
    price: number | null
    amount: number | null
    armed_at: string | null
    operation_id: string | null
    reserved_quote: number | null
    last_engine_cancel: {
        operation_id: string
        exchange_order_id: string | null
        state: string
        canceled_at: string | null
    } | null
}

interface UseOpenTradeActionsOptions {
    availableFunds: Ref<number>
    dialog: ReturnType<typeof useDialog>
    message: ReturnType<typeof useMessage>
    onAfterDeny?: () => void | Promise<void>
    isFresh?: () => boolean
    generation?: () => number
    currentTrade?: (symbol: string) => OpenTradeRow | undefined
}

export function useOpenTradeActions(options: UseOpenTradeActionsOptions) {
    const operationRegistry = createOrderOperationRegistry()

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

    function handleManualOrderBuy(data: OpenTradeRow): void {
        const operationKey = `manual_buy:${data.deal_id || data.symbol}`
        const captured = capture(data)
        if (!checkFresh(data, captured.generation, captured.fingerprint, operationKey)) return
        const [symbol, currency] = splitTradeSymbol(data.symbol.toLowerCase())
        const base = symbol.toUpperCase()
        const quote = currency.toUpperCase()
        const maxAmount = floorToDecimals(
            toFiniteNonNegative(options.availableFunds.value),
            2,
        )
        const markPrice = Number(data.current_price) || 0

        // Blank start (fat-finger guard): the amount field never prefills.
        const orderType = ref<'market' | 'limit'>('market')
        const spend = ref<number | null>(null)
        const limitPrice = ref<number | null>(null)
        const deviationAcknowledged = ref(false)
        const submitting = ref(false)
        const inlineError = ref<string | null>(null)
        const environment = ref<'live' | 'sandbox' | 'demo' | null>(null)
        const exchangeName = ref<string | null>(null)
        const armedElsewhere = ref(false)

        void (async () => {
            try {
                const status = await fetchJson<ManualOrderStatusResponse>(
                    `/orders/manual-limit/${encodeURIComponent(symbol)}-${currency}`,
                )
                environment.value = status.environment
                exchangeName.value = status.exchange
                armedElsewhere.value = Boolean(status.armed)
            } catch {
                environment.value = null
            }
        })()

        const spendValue = computed(() => Number(spend.value ?? 0))
        const limitPriceValue = computed(() => Number(limitPrice.value ?? 0))
        const evaluation = computed(() =>
            evaluateManualOrderConfirm({
                orderType: orderType.value,
                spend: spend.value,
                limitPrice: limitPrice.value,
                deviationAcknowledged: deviationAcknowledged.value,
                markPrice,
                maxAmount,
                quote,
            }),
        )
        const deviationPercent = computed(
            () => evaluation.value.deviationPercent,
        )
        const deviationGuardActive = computed(
            () => evaluation.value.deviationGuardActive,
        )
        const validationError = computed(() => evaluation.value.error)
        const confirmLabel = computed(() => {
            if (
                validationError.value !== null ||
                submitting.value ||
                armedElsewhere.value
            ) {
                return 'Place manual buy'
            }
            return `Place ${formatOrderAmount(spendValue.value)} ${quote} ${orderType.value} buy`
        })
        const venue = computed(
            () => exchangeName.value?.toUpperCase() ?? 'the exchange',
        )

        const d = options.dialog.info({
            title: `Manual buy — ${data.symbol}`,
            style: 'max-width: 520px; width: 100%;',
            content: () =>
                h(
                    'div',
                    {
                        style: 'display:flex; flex-direction:column; gap:12px; min-width:280px;',
                        'aria-live': 'polite',
                    },
                    [
                        armedElsewhere.value
                            ? h(
                                  'div',
                                  {
                                      role: 'alert',
                                      style: 'font-size:14px; color:var(--mw-color-warning);',
                                  },
                                  'A manual limit is already armed for this deal. Cancel it first.',
                              )
                            : null,
                        h(
                            'div',
                            {
                                style: 'display:flex; align-items:center; gap:10px; flex-wrap:wrap;',
                            },
                            [
                                h(
                                    'span',
                                    { style: 'font-size:14px;' },
                                    `${data.symbol} on ${venue.value}`,
                                ),
                                environment.value
                                    ? h(
                                          'span',
                                          {
                                              class: `manual-order-badge manual-order-badge--${environment.value}`,
                                              style: 'font-family:var(--mw-font-mono); font-size:12px; font-weight:500; border:1px solid currentColor; border-radius:6px; padding:1px 6px;',
                                          },
                                          environment.value.toUpperCase(),
                                      )
                                    : null,
                            ],
                        ),
                        h(
                            'p',
                            {
                                style: 'font-size:16px; margin:0; color:var(--mw-color-warning);',
                            },
                            `This places a real ${orderType.value} order on ${venue.value}. Coins move on the exchange when it fills.`,
                        ),
                        h(
                            'div',
                            { style: 'display:flex; flex-direction:column; gap:6px;' },
                            [
                                h(
                                    'label',
                                    { style: 'font-size:14px; font-weight:500;' },
                                    'Order type',
                                ),
                                h(
                                    NRadioGroup,
                                    {
                                        value: orderType.value,
                                        disabled: submitting.value,
                                        'onUpdate:value': (value: 'market' | 'limit') => {
                                            orderType.value = value
                                            deviationAcknowledged.value = false
                                        },
                                    },
                                    () => [
                                        h(NRadio, { value: 'market', label: 'Market' }),
                                        h(NRadio, { value: 'limit', label: 'Limit' }),
                                    ],
                                ),
                            ],
                        ),
                        h(
                            'div',
                            { style: 'display:flex; flex-direction:column; gap:6px;' },
                            [
                                h(
                                    'div',
                                    {
                                        style: 'display:flex; align-items:baseline; justify-content:space-between; gap:8px; flex-wrap:wrap;',
                                    },
                                    [
                                        h(
                                            'label',
                                            {
                                                style: 'font-size:14px; font-weight:500;',
                                                for: 'manual-order-spend',
                                            },
                                            `Spend (${quote})`,
                                        ),
                                        h(
                                            'span',
                                            {
                                                style: 'font-size:12px; color:var(--mw-color-text-muted);',
                                            },
                                            `Available to trade: ${formatOrderAmount(maxAmount)} ${quote}`,
                                        ),
                                    ],
                                ),
                                h(NInputNumber, {
                                    id: 'manual-order-spend',
                                    value: spend.value,
                                    min: 0,
                                    max: maxAmount > 0 ? maxAmount : undefined,
                                    step: 0.01,
                                    placeholder: `Spend in ${quote}`,
                                    disabled: submitting.value,
                                    'aria-label': `Spend in ${quote}`,
                                    'onUpdate:value': (value: number | null) => {
                                        spend.value = value
                                        inlineError.value = null
                                    },
                                }),
                            ],
                        ),
                        orderType.value === 'limit'
                            ? h(
                                  'div',
                                  { style: 'display:flex; flex-direction:column; gap:6px;' },
                                  [
                                      h(
                                          'label',
                                          {
                                              style: 'font-size:14px; font-weight:500;',
                                              for: 'manual-order-limit-price',
                                          },
                                          `Limit price (${quote} per ${base})`,
                                      ),
                                      h(NInputNumber, {
                                          id: 'manual-order-limit-price',
                                          value: limitPrice.value,
                                          min: 0,
                                          step: 0.01,
                                          placeholder: `Limit price in ${quote}`,
                                          disabled: submitting.value,
                                          'aria-label': `Limit price in ${quote} per ${base}`,
                                          'onUpdate:value': (value: number | null) => {
                                              limitPrice.value = value
                                              deviationAcknowledged.value = false
                                              inlineError.value = null
                                          },
                                      }),
                                      h(
                                          'p',
                                          {
                                              style: 'font-size:12px; margin:0; color:var(--mw-color-text-muted);',
                                          },
                                          'Moonwalker monitors the order until it fills or you cancel it. Capital stays reserved until then.',
                                      ),
                                      deviationGuardActive.value
                                          ? h(
                                                'div',
                                                { style: 'display:flex; flex-direction:column; gap:6px;' },
                                                [
                                                    h(
                                                        'p',
                                                        {
                                                            role: 'alert',
                                                            style: 'font-size:14px; margin:0; color:var(--mw-color-warning);',
                                                        },
                                                        `This limit is ${Math.round(deviationPercent.value ?? 0)}% ${limitPriceValue.value < markPrice ? 'below' : 'above'} the current mark. Capital stays reserved until you cancel or it fills.`,
                                                    ),
                                                    h(
                                                        NCheckbox,
                                                        {
                                                            checked: deviationAcknowledged.value,
                                                            disabled: submitting.value,
                                                            'onUpdate:checked': (value: boolean) => {
                                                                deviationAcknowledged.value = value
                                                            },
                                                        },
                                                        () => 'I understand the deviation',
                                                    ),
                                                ],
                                            )
                                          : null,
                                  ],
                              )
                            : null,
                        validationError.value && (spend.value !== null || limitPrice.value !== null)
                            ? h(
                                  'p',
                                  {
                                      style: 'font-size:12px; margin:0; color:var(--mw-color-text-muted);',
                                  },
                                  validationError.value,
                              )
                            : null,
                        inlineError.value
                            ? h(
                                  'p',
                                  {
                                      role: 'alert',
                                      style: 'font-size:14px; margin:0; color:var(--mw-color-error);',
                                  },
                                  inlineError.value,
                              )
                            : null,
                        submitting.value
                            ? h(
                                  'p',
                                  {
                                      role: 'status',
                                      style: 'font-size:14px; margin:0;',
                                  },
                                  `Placing order on ${venue.value}… You can close this dialog; the receipt stays on the position.`,
                              )
                            : null,
                    ],
                ),
            positiveText: confirmLabel.value,
            negativeText: 'Cancel',
            onPositiveClick: async () => {
                if (submitting.value) return false
                if (armedElsewhere.value) {
                    inlineError.value =
                        'A manual limit is already armed for this deal. Cancel it first.'
                    return false
                }
                if (validationError.value !== null) {
                    inlineError.value = validationError.value
                    return false
                }
                if (!checkFresh(data, captured.generation, captured.fingerprint, operationKey)) {
                    return false
                }
                submitting.value = true
                const finalSpend = roundToDecimals(spendValue.value, 2)
                const orderAmount = formatOrderAmount(finalSpend)
                const operationId = operationRegistry.acquire(
                    operationKey,
                    'manual_buy',
                )
                const query = new URLSearchParams({ type: orderType.value })
                if (orderType.value === 'limit') {
                    query.set('price', String(limitPriceValue.value))
                }
                try {
                    const result = await fetchJson<OrderMutationResponse>(
                        `/orders/buy/${symbol}-${currency}/${orderAmount}?${query.toString()}`,
                        {
                            method: 'POST',
                            headers: {
                                [MOONWALKER_OPERATION_HEADER]: operationId,
                            },
                        },
                    )
                    const mutation = result.mutation
                    const receiptEnvironment =
                        environment.value ?? 'live'
                    if (orderMutationApplied(result, 'new_so')) {
                        operationRegistry.release(operationKey)
                        manualOrderReceiptStore.publish({
                            symbol: data.symbol,
                            orderType: orderType.value,
                            environment: receiptEnvironment,
                            // A limit order that was accepted rests armed;
                            // only a market fill is terminal at submit time.
                            state: orderType.value === 'limit' ? 'armed' : 'filled',
                            requestedQuote: finalSpend,
                            executedCost: null,
                            filledAmount: null,
                            requestedAmount: null,
                            averagePrice: null,
                            fee: null,
                            exchangeOrderId: mutation?.exchange_order_id ?? null,
                            operationId: mutation?.operation_id ?? operationId,
                            limitPrice:
                                orderType.value === 'limit' ? limitPriceValue.value : null,
                            currency,
                            base,
                        })
                        options.message.success(
                            `Manual ${orderType.value} buy submitted for ${data.symbol}`,
                        )
                        return true
                    }
                    if (
                        mutation?.status === 'rejected' &&
                        mutation.reason_code === 'manual_limit_armed'
                    ) {
                        operationRegistry.release(operationKey)
                        inlineError.value =
                            'A manual limit is already armed for this deal. Cancel it first.'
                        submitting.value = false
                        return false
                    }
                    if (orderMutationRequiresReconciliation(result)) {
                        // Unknown outcome: amber awaiting-reconciliation card,
                        // never a resend path. The operator may close the dialog.
                        manualOrderReceiptStore.publish({
                            symbol: data.symbol,
                            orderType: orderType.value,
                            environment: receiptEnvironment,
                            state: 'awaiting_reconciliation',
                            requestedQuote: finalSpend,
                            executedCost: null,
                            filledAmount: null,
                            requestedAmount: null,
                            averagePrice: null,
                            fee: null,
                            exchangeOrderId: mutation?.exchange_order_id ?? null,
                            operationId: mutation?.operation_id ?? operationId,
                            limitPrice:
                                orderType.value === 'limit' ? limitPriceValue.value : null,
                            currency,
                            base,
                        })
                        options.message.error(
                            orderMutationFailureMessage(
                                result,
                                `The manual buy outcome for ${data.symbol} is unknown`,
                            ),
                            { duration: 0, closable: true },
                        )
                        return true
                    }
                    operationRegistry.release(operationKey)
                    inlineError.value = orderMutationFailureMessage(
                        result,
                        `Failed to place the manual buy for ${data.symbol}`,
                    )
                    submitting.value = false
                    return false
                } catch (error) {
                    options.message.error(
                        `${extractApiErrorMessage(error, 'The manual buy request did not return a result.')} Do not submit a new order. Retry this action to reuse operation ID: ${operationId}`,
                        { duration: 0, closable: true },
                    )
                    return true
                }
            },
        })
        // Keep the confirm button amount-bearing once valid (design P2-e).
        watch(confirmLabel, (label) => {
            d.positiveText = label
        })
        void d
    }

    function handleManualLimitCancel(data: OpenTradeRow): void {
        const [symbol, currency] = splitTradeSymbol(data.symbol.toLowerCase())
        const d = options.dialog.warning({
            title: `Cancel manual limit — ${data.symbol}`,
            content:
                'Cancel the armed manual limit order? Its remaining reserved capital is released. Any partial fill already executed is recorded.',
            positiveText: 'Cancel remainder',
            negativeText: 'Keep monitoring',
            onPositiveClick: async () => {
                d.loading = true
                try {
                    const result = await fetchJson<OrderMutationResponse>(
                        `/orders/manual-limit/${encodeURIComponent(symbol)}-${currency}/cancel`,
                        { method: 'POST' },
                    )
                    if (orderMutationApplied(result, 'cancel')) {
                        manualOrderReceiptStore.update(data.symbol, {
                            state: 'filled',
                        })
                        options.message.success(
                            result.mutation?.user_message ??
                                'The armed manual limit was canceled.',
                        )
                        return true
                    }
                    if (orderMutationRequiresReconciliation(result)) {
                        options.message.error(
                            orderMutationFailureMessage(
                                result,
                                'The cancel outcome is unknown',
                            ),
                            { duration: 0, closable: true },
                        )
                        return true
                    }
                    options.message.error(
                        orderMutationFailureMessage(
                            result,
                            `Failed to cancel the manual limit for ${data.symbol}`,
                        ),
                    )
                    return false
                } catch (error) {
                    d.loading = false
                    options.message.error(
                        extractApiErrorMessage(
                            error,
                            `Failed to cancel the manual limit for ${data.symbol}`,
                        ),
                        { duration: 0, closable: true },
                    )
                    return false
                }
            },
        })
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
            title: `Record buy — ${symbol}`,
            positiveButtonProps: { type: 'default' },
            content: () =>
                h(
                    'div',
                    {
                        style: 'display:flex; flex-direction:column; gap:10px; min-width:300px;',
                    },
                    [
                        h(
                            'p',
                            {
                                style: 'font-size:16px; margin:0;',
                            },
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
                            `Failed to record the buy for ${symbol}`,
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
        handleManualOrderBuy,
        handleManualLimitCancel,
        handleDealSell,
        handleDealStop,
        handleDealDeny,
     }
}
