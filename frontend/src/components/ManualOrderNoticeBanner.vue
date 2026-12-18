<template>
  <section class="manual-order-notice" role="status" aria-live="polite">
    <p v-if="notice.kind === 'engine_cancel'" class="notice-text">
      Armed manual limit cancelled to allow the {{ notice.engineSellContext }}
      sell
    </p>
    <template v-else>
      <p class="notice-text">
        {{
            notice.condition ??
            'A manual order ended with an unresolved outcome.'
        }}
      </p>
      <div class="notice-actions">
        <n-button size="small" @click="emit('unblock', notice)">
          {{ notice.unblockLabel ?? 'Check order status' }}
        </n-button>
      </div>
    </template>
    <div class="notice-actions">
      <n-button size="small" tertiary @click="emit('dismiss', notice)">
        Dismiss
      </n-button>
    </div>
  </section>
</template>

<script setup lang="ts">
import { NButton } from 'naive-ui/es/button'

import type { ManualOrderNotice } from '../helpers/manualOrderReceipts'

// The persistent announcement banner: engine cancels name the TP/SL/autopilot
// engine-sell context; post-submission failures name the condition plus their
// unblock action. The banner stays on the surface as long as the record is
// given — dismissal is explicit and durable (the store records it).
defineProps<{
    notice: ManualOrderNotice
}>()

const emit = defineEmits<{
    (event: 'unblock', notice: ManualOrderNotice): void
    (event: 'dismiss', notice: ManualOrderNotice): void
}>()
</script>

<style scoped>
.manual-order-notice {
    display: grid;
    gap: 8px;
    padding: 12px;
    border: 1px solid var(--mw-color-warning);
    border-radius: var(--mw-radius-sm);
    background: var(--mw-color-warning-soft);
    color: var(--mw-color-warning);
}

.notice-text {
    margin: 0;
    /* Body/consequence copy on the new surfaces renders at the 16px body
     * scale (the a11y/mobile contract; DESIGN.md body scale). */
    font-size: 16px;
}

.notice-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
}
</style>
