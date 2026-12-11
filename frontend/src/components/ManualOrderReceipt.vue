<script setup lang="ts">
import { computed } from 'vue'

import { formatPrice } from '../helpers/openTrades'
import type {
    ManualOrderReceiptData,
    ManualOrderReceiptState,
} from '../helpers/manualOrderReceipts'

export type { ManualOrderReceiptData, ManualOrderReceiptState }

const props = defineProps<{
    receipt: ManualOrderReceiptData
}>()

const emit = defineEmits<{
    (e: 'dismiss'): void
    (e: 'cancel-remainder'): void
    (e: 'check-status'): void
}>()

const HEADINGS: Record<ManualOrderReceiptState, string> = {
    filled: 'Manual buy filled',
    armed: 'Manual limit monitoring',
    awaiting_reconciliation: 'Awaiting reconciliation',
    failed: 'Manual buy failed',
}

const ENVIRONMENT_LABELS: Record<
    ManualOrderReceiptData['environment'],
    string
> = {
    live: 'LIVE',
    sandbox: 'SANDBOX',
    demo: 'DEMO',
}

const heading = computed(() => HEADINGS[props.receipt.state])
const environmentLabel = computed(
    () => ENVIRONMENT_LABELS[props.receipt.environment] ?? 'LIVE',
)
const isWarning = computed(
    () =>
        props.receipt.state === 'awaiting_reconciliation' ||
        props.receipt.state === 'failed',
)
const amountLabel = computed(
    () => `${props.receipt.base.toUpperCase()} amount`,
)

function money(value: number | null): string {
    if (value === null || !Number.isFinite(value)) return '—'
    return `${formatPrice(value)} ${props.receipt.currency.toUpperCase()}`
}

function quantity(value: number | null): string {
    if (value === null || !Number.isFinite(value)) return '—'
    return formatPrice(value)
}

const monitoringLine = computed(() => {
    const filled = props.receipt.filledSoFar ?? props.receipt.filledAmount
    const requested = props.receipt.requestedAmount
    if (filled === null || requested === null) return null
    return `Monitoring ${quantity(filled)}/${quantity(requested)} ${props.receipt.base.toUpperCase()}`
})
</script>

<template>
    <section
        class="manual-order-receipt"
        :class="{ 'manual-order-receipt--warning': isWarning }"
        :aria-label="heading"
    >
        <div class="manual-order-receipt__head" aria-live="polite">
            <div class="manual-order-receipt__titles">
                <strong class="manual-order-receipt__heading">{{ heading }}</strong>
                <span class="manual-order-receipt__pair">
                    {{ receipt.symbol }}
                    <span
                        class="manual-order-receipt__badge"
                        :class="`manual-order-receipt__badge--${receipt.environment}`"
                        >{{ environmentLabel }}</span
                    >
                    <span class="manual-order-receipt__type">
                        {{ receipt.orderType === 'limit' ? 'limit' : 'market' }}
                    </span>
                </span>
            </div>
            <button
                type="button"
                class="manual-order-receipt__dismiss"
                aria-label="Dismiss manual buy receipt"
                @click="emit('dismiss')"
            >
                Dismiss
            </button>
        </div>

        <dl class="manual-order-receipt__figures">
            <div v-if="receipt.requestedQuote !== null">
                <dt>Requested spend</dt>
                <dd>{{ money(receipt.requestedQuote) }}</dd>
            </div>
            <div v-if="receipt.executedCost !== null">
                <dt>Executed cost</dt>
                <dd>{{ money(receipt.executedCost) }}</dd>
            </div>
            <div v-if="receipt.filledAmount !== null || receipt.state === 'armed'">
                <dt>{{ amountLabel }}</dt>
                <dd>{{ quantity(receipt.filledAmount) }}</dd>
            </div>
            <div v-if="receipt.averagePrice !== null">
                <dt>Average price</dt>
                <dd>{{ money(receipt.averagePrice) }}</dd>
            </div>
            <div v-if="receipt.limitPrice !== null">
                <dt>Limit price</dt>
                <dd>{{ money(receipt.limitPrice) }}</dd>
            </div>
            <div v-if="receipt.fee !== null">
                <dt>Fee</dt>
                <dd>{{ money(receipt.fee) }}</dd>
            </div>
            <div v-if="receipt.reservedQuote != null && receipt.state === 'armed'">
                <dt>Reserved</dt>
                <dd>{{ money(receipt.reservedQuote ?? null) }}</dd>
            </div>
            <div v-if="receipt.exchangeOrderId">
                <dt>Order ID</dt>
                <dd class="manual-order-receipt__order-id">
                    {{ receipt.exchangeOrderId }}
                </dd>
            </div>
        </dl>

        <p v-if="monitoringLine" class="manual-order-receipt__monitoring">
            {{ monitoringLine }} · quote still reserved until filled or cancelled
        </p>

        <p
            v-if="receipt.state === 'awaiting_reconciliation'"
            class="manual-order-receipt__note"
        >
            The exchange outcome is not yet known. Do not resend.
            <span v-if="receipt.operationId">Operation ID: {{ receipt.operationId }}</span>
        </p>

        <div class="manual-order-receipt__actions">
            <button
                v-if="receipt.state === 'awaiting_reconciliation'"
                type="button"
                @click="emit('check-status')"
            >
                Check order status
            </button>
            <button
                v-if="receipt.state === 'armed'"
                type="button"
                @click="emit('cancel-remainder')"
            >
                Cancel remainder
            </button>
        </div>
    </section>
</template>

<style scoped>
.manual-order-receipt {
    display: flex;
    flex-direction: column;
    gap: 10px;
    border: 1px solid var(--mw-color-border);
    border-radius: var(--mw-radius-md);
    background: var(--mw-surface-card);
    padding: 12px 14px;
    font-size: 16px;
}
.manual-order-receipt--warning {
    background: var(--mw-surface-card-warning);
    border-color: var(--mw-color-warning);
}
.manual-order-receipt__head {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 8px;
}
.manual-order-receipt__titles {
    display: flex;
    flex-direction: column;
    gap: 2px;
}
.manual-order-receipt__heading {
    font-size: 16px;
    color: var(--mw-color-text-primary);
}
.manual-order-receipt__pair {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    font-size: 12px;
    color: var(--mw-color-text-muted);
}
.manual-order-receipt__badge {
    display: inline-block;
    border: 1px solid var(--mw-color-border-strong);
    border-radius: var(--mw-radius-sm);
    padding: 1px 6px;
    font-family: var(--mw-font-mono);
    font-size: 12px;
    font-weight: 500;
    letter-spacing: 0.04em;
}
.manual-order-receipt__badge--live {
    color: var(--mw-color-error);
    border-color: var(--mw-color-error);
}
.manual-order-receipt__badge--sandbox {
    color: var(--mw-color-info);
    border-color: var(--mw-color-info);
}
.manual-order-receipt__badge--demo {
    color: var(--mw-color-secondary);
    border-color: var(--mw-color-secondary);
}
.manual-order-receipt__figures {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 8px 16px;
    margin: 0;
}
.manual-order-receipt__figures dt {
    font-size: 12px;
    color: var(--mw-color-text-muted);
}
.manual-order-receipt__figures dd {
    margin: 0;
    font-family: var(--mw-font-mono);
    font-weight: 500;
    font-variant-numeric: tabular-nums;
    color: var(--mw-color-text-primary);
    overflow-wrap: anywhere;
}
.manual-order-receipt__order-id {
    font-size: 12px;
}
.manual-order-receipt__monitoring,
.manual-order-receipt__note {
    margin: 0;
    font-size: 12px;
    color: var(--mw-color-text-secondary);
}
.manual-order-receipt__note {
    color: var(--mw-color-warning);
}
.manual-order-receipt__actions {
    display: flex;
    gap: 8px;
    flex-wrap: wrap;
}
.manual-order-receipt__actions button,
.manual-order-receipt__dismiss {
    min-height: 44px;
    min-width: 44px;
    padding: 0 14px;
    border: 1px solid var(--mw-color-border-strong);
    border-radius: var(--mw-radius-sm);
    background: var(--mw-surface-card);
    color: var(--mw-color-text-primary);
    font-size: 14px;
    cursor: pointer;
}
.manual-order-receipt__dismiss {
    min-height: 32px;
    padding: 0 10px;
    font-size: 12px;
    color: var(--mw-color-text-muted);
}
.manual-order-receipt__actions button:focus-visible,
.manual-order-receipt__dismiss:focus-visible {
    outline: var(--mw-focus-ring);
    outline-offset: var(--mw-focus-offset);
}
@media (max-width: 520px) {
    .manual-order-receipt {
        width: 100%;
        padding: 10px;
    }
}
</style>