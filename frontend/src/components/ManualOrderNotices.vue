<template>
  <div
    v-if="notices.length > 0"
    class="manual-order-notices"
    role="group"
    aria-label="Manual order notices"
  >
    <ManualOrderNoticeBanner
      v-for="notice in notices"
      :key="notice.id"
      :notice="notice"
      @dismiss="dismiss(notice)"
      @unblock="handleUnblock"
    />
  </div>
</template>

<script setup lang="ts">
import { useManualOrderNotices } from '../composables/useManualOrderNotices'
import type { ManualOrderNotice } from '../helpers/manualOrderReceipts'
import ManualOrderNoticeBanner from './ManualOrderNoticeBanner.vue'

// The position-surface notice strip: the journal-derived manual-order
// announcements (engine cancels, fail-closed placements) for the open trades,
// following the PlacementRecoveryCard mount pattern.
const props = defineProps<{
    symbols: string[]
}>()

const { notices, reload, dismiss } = useManualOrderNotices(
    () => props.symbols,
)

function handleUnblock(_notice: ManualOrderNotice): void {
    // The unblock action routes to the placement journal: scroll to the
    // recovery panel when it is on the page, then re-read the feed.
    const recovery = document.querySelector('[aria-label="Placement recovery"]')
    if (recovery instanceof HTMLElement) {
        recovery.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }
    void reload()
}
</script>

<style scoped>
.manual-order-notices {
    display: grid;
    gap: 10px;
    margin: 16px 0;
}
</style>
