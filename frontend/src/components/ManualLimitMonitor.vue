<template>
  <section class="manual-limit-monitor" role="status" aria-live="polite">
    <div class="monitor-head">
      <p class="monitor-line">
        Monitoring {{ formatPrice(armed.filledAmount) }}/{{
            formatPrice(armed.requestedAmount)
        }} {{ base }}
      </p>
      <n-button size="small" @click="emit('cancel')">
        Cancel remainder
      </n-button>
    </div>
    <p class="monitor-limit">
      Limit price:
      <span class="monitor-limit-figure">{{
          formatPrice(armed.limitPrice)
      }} {{ quote }}</span>
    </p>
    <p v-if="armed.filledAmount > 0" class="monitor-partial">
      Filled {{ formatPrice(armed.filledAmount) }} of {{
          formatPrice(armed.requestedAmount)
      }} {{ base }}
    </p>
    <p class="monitor-reserved">
      The remaining quote stays reserved until the order fills or you cancel
      it.
      <span v-if="armed.reservedQuote !== null" class="monitor-reserved-figure">{{
          formatPrice(armed.reservedQuote)
      }} {{ quote }} reserved</span>
    </p>
  </section>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { NButton } from 'naive-ui/es/button'

import { formatPrice, splitTradeSymbol } from '../helpers/openTrades'
import type { ManualLimitArmedState } from '../helpers/manualOrderReceipts'

// The armed indicator renders one durable armed-state record (the row/journal
// projection on load) and fetches nothing itself; the cancel travels through
// the mutation contract on the actions surface.
const props = defineProps<{
    armed: ManualLimitArmedState
}>()

const emit = defineEmits<{
    (event: 'cancel'): void
}>()

const [base, quote] = [
    computed(
        () =>
            splitTradeSymbol(String(props.armed.symbol ?? ''))[0].toUpperCase(),
    ),
    computed(
        () =>
            splitTradeSymbol(String(props.armed.symbol ?? ''))[1].toUpperCase(),
    ),
]
</script>

<style scoped>
.manual-limit-monitor {
    display: grid;
    gap: 8px;
    padding: 12px;
    border: 1px solid var(--mw-color-border);
    border-radius: var(--mw-radius-sm);
    background: var(--mw-color-surface-panel);
    color: var(--mw-color-text-primary);
}

.monitor-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
}

.monitor-line,
.monitor-limit,
.monitor-partial,
.monitor-reserved {
    margin: 0;
}

.monitor-line,
.monitor-limit,
.monitor-partial {
    font-size: 13px;
}

.monitor-line {
    /* The armed-indicator headline is body copy: the 16px body scale
     * (the a11y/mobile contract). */
    font-size: 16px;
    font-weight: 600;
}

.monitor-limit-figure,
.monitor-partial,
.monitor-reserved-figure {
    font-family: var(--mw-font-mono);
    font-variant-numeric: tabular-nums;
    font-weight: 500;
}

.monitor-partial {
    font-weight: 400;
}

.monitor-reserved {
    font-size: 12px;
    color: var(--mw-color-text-muted);
}

.monitor-reserved-figure {
    font-weight: 400;
    color: var(--mw-color-text-secondary);
}
</style>
