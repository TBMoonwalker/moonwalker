<template>
  <section
    class="manual-order-receipt"
    :class="{ 'is-warning': !claimsFill }"
    role="status"
    aria-live="polite"
  >
    <h3 class="receipt-heading">{{ heading }}</h3>
    <dl class="receipt-figures">
      <div class="receipt-figure">
        <dt>Requested spend</dt>
        <dd>{{ requestedSpendFigure }}</dd>
      </div>
      <div class="receipt-figure">
        <dt>Executed cost</dt>
        <dd>{{ executedCostFigure }}</dd>
      </div>
      <div class="receipt-figure">
        <dt>Filled quantity</dt>
        <dd>{{ filledQuantityFigure }}</dd>
      </div>
      <div class="receipt-figure">
        <dt>Average price</dt>
        <dd>{{ averagePriceFigure }}</dd>
      </div>
      <div class="receipt-figure">
        <dt>Fee</dt>
        <dd>{{ feeFigure }}</dd>
      </div>
      <div class="receipt-figure">
        <dt>Exchange order ID</dt>
        <dd>{{ exchangeOrderFigure }}</dd>
      </div>
    </dl>
    <p v-if="partialFillLine" class="receipt-partial-fill">{{ partialFillLine }}</p>
    <p v-if="!claimsFill" class="receipt-operation">
      Operation ID:
      <span class="receipt-operation-id">{{ receipt.operationId }}</span>
    </p>
    <p v-if="!claimsFill" class="receipt-guidance">
      The exchange outcome is not confirmed yet. Do not resend this order —
      check its status before submitting anything new.
    </p>
    <div class="receipt-actions">
      <n-button size="small" @click="emit('checkStatus', receipt)">
        Check order status
      </n-button>
      <n-button
        v-if="dismissable"
        size="small"
        tertiary
        @click="emit('dismiss', receipt)"
      >
        Dismiss
      </n-button>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { NButton } from 'naive-ui/es/button'

import { formatPrice } from '../helpers/openTrades'
import type { ManualOrderReceipt } from '../helpers/manualOrderReceipts'

const UNAVAILABLE = 'Unavailable'

const props = defineProps<{
    receipt: ManualOrderReceipt
}>()

const emit = defineEmits<{
    (event: 'checkStatus', receipt: ManualOrderReceipt): void
    (event: 'dismiss', receipt: ManualOrderReceipt): void
}>()

// The fill claim is evidence-bound: a 'filled' record whose bound fill
// quantity or average price is null never claims filled — it renders the
// awaiting treatment (the owner's downgrade ruling).
const claimsFill = computed(
    () =>
        props.receipt.state === 'filled' &&
        props.receipt.filledQuantity !== null &&
        props.receipt.averagePrice !== null,
)

const heading = computed(() => {
    if (claimsFill.value) return 'Manual buy filled'
    if (props.receipt.state === 'failed') return 'Manual buy failed'
    return 'Awaiting reconciliation'
})

// One dismissal rule: the terminal states (a filled claim with bound
// evidence, and failed) carry the same explicit dismiss control; an
// awaiting receipt persists until the journal resolves it.
const dismissable = computed(
    () =>
        (props.receipt.state === 'filled' && claimsFill.value) ||
        props.receipt.state === 'failed',
)

function monetaryFigure(value: number | null): string {
    return value === null ? UNAVAILABLE : `${formatPrice(value)} ${props.receipt.quote}`
}

const requestedSpendFigure = computed(() =>
    monetaryFigure(props.receipt.requestedSpend),
)
const executedCostFigure = computed(() =>
    monetaryFigure(props.receipt.executedCost),
)
const averagePriceFigure = computed(() =>
    monetaryFigure(props.receipt.averagePrice),
)
const feeFigure = computed(() => monetaryFigure(props.receipt.fee))

const filledQuantityFigure = computed(() =>
    props.receipt.filledQuantity === null
        ? UNAVAILABLE
        : `${formatPrice(props.receipt.filledQuantity)} ${props.receipt.base}`,
)

const exchangeOrderFigure = computed(
    () => props.receipt.exchangeOrderId ?? UNAVAILABLE,
)

// Partial-fill evidence renders the progress line plus the remaining
// reserved quote, and re-renders in place as newer evidence arrives.
const partialFillLine = computed(() => {
    const { filledSoFar, requestedAmount, reservedQuote } = props.receipt
    if (filledSoFar === null || requestedAmount === null) return ''
    const line = `Filled ${formatPrice(filledSoFar)} of ${formatPrice(
        requestedAmount,
    )} ${props.receipt.base}`
    if (reservedQuote === null) return line
    return `${line} · ${formatPrice(reservedQuote)} ${props.receipt.quote} still reserved`
})
</script>

<style scoped>
.manual-order-receipt {
    display: grid;
    gap: 10px;
    padding: 12px;
    border: 1px solid var(--mw-color-border);
    border-radius: var(--mw-radius-sm);
    background: var(--mw-color-surface-panel);
    color: var(--mw-color-text-primary);
}

/* The unknown-outcome warning wash: the DESIGN.md warning pair. */
.manual-order-receipt.is-warning {
    border-color: var(--mw-color-warning);
    background: var(--mw-color-warning-soft);
}

.manual-order-receipt.is-warning .receipt-heading {
    color: var(--mw-color-warning);
}

.receipt-heading {
    margin: 0;
    font-size: 14px;
    font-weight: 600;
}

.receipt-figures {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
    gap: 8px 16px;
    margin: 0;
}

.receipt-figure {
    display: grid;
    gap: 2px;
    min-width: 0;
}

.receipt-figure dt {
    /* Label floor: no sub-scale type on the new surfaces (>=12px). */
    font-size: 12px;
    color: var(--mw-color-text-muted);
}

.receipt-figure dd {
    margin: 0;
    font-family: var(--mw-font-mono);
    font-variant-numeric: tabular-nums;
    font-weight: 500;
    font-size: 13px;
    overflow-wrap: anywhere;
}

.manual-order-receipt.is-warning .receipt-figure dt {
    color: var(--mw-color-warning);
}

.receipt-partial-fill,
.receipt-operation {
    margin: 0;
    font-size: 12px;
}

.receipt-guidance {
    margin: 0;
    /* The unknown-outcome guidance is consequence copy: the 16px body
     * scale (the a11y/mobile contract). */
    font-size: 16px;
}

.receipt-partial-fill {
    font-family: var(--mw-font-mono);
    font-variant-numeric: tabular-nums;
    font-weight: 400;
}

.receipt-operation-id {
    font-family: var(--mw-font-mono);
    font-weight: 400;
    overflow-wrap: anywhere;
}

.receipt-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
}
</style>
