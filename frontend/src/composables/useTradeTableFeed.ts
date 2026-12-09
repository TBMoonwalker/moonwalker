import { computed, ref, shallowRef, watch, type Ref } from 'vue'
import { storeToRefs } from 'pinia'

import { useWebSocketDataStore } from '../stores/websocket'

type NormalizeRows<T> = (rawRows: unknown[]) => T[]

type UseTradeTableFeedOptions<T> = {
  websocketId: string
  waitingText: string
  emptyText: string
  normalizeRows: NormalizeRows<T>
}

type UseTradeTableFeedResult<T> = {
  rows: Ref<T[]>
  hasReceivedData: Ref<boolean>
  status: Ref<string>
  isTableLoading: Ref<boolean>
  tableEmptyText: Ref<string>
  /** True while the table is showing rows retained from an earlier
   * frame that the feed has not confirmed since. Bulk actions that the
   * server applies to ALL records must stay gated on this. Seeded from
   * store state at mount, so a retraction that lands while this
   * component is unmounted (tab switch) still gates on remount. */
  feedStale: Ref<boolean>
}

export function useTradeTableFeed<T>(
  options: UseTradeTableFeedOptions<T>,
): UseTradeTableFeedResult<T> {
  const { websocketId, waitingText, emptyText, normalizeRows } = options
  const websocketStore = useWebSocketDataStore(websocketId)
  const websocketState = storeToRefs(websocketStore)
  const rows = shallowRef<T[]>([])
  // Remount-safe seed: retained data predates the last retraction when
  // its producing generation is behind the store's current one. A local
  // projection (store.setLocalData) does not stamp dataGeneration, so
  // it never clears this seed either.
  const feedStale = ref(
    websocketState.hasReceivedData.value &&
      websocketStore.generation !== websocketStore.dataGeneration,
  )

  watch(
    websocketState.data,
    (nextData) => {
      if (!Array.isArray(nextData)) {
        // A one-off bad frame degrades to a stale table instead of wiping
        // the last good rows. Unparseable and null payloads are demoted
        // by the store (setRaw sets fresh=false); a PARSEABLE non-array
        // frame would otherwise stay certified fresh, so demote it here.
        // Either way, retained rows no longer describe the server's
        // record set: bulk actions (which the server applies to ALL
        // records) must stay gated until a good frame restores
        // certification.
        if (websocketState.hasReceivedData.value) {
          websocketStore.invalidate()
          feedStale.value = true
        }
        return
      }
      rows.value = normalizeRows(nextData as unknown[])
      // Only a server frame certifies: setRaw stamps dataGeneration on a
      // successful parse, so a local projection (which leaves the stamp
      // behind after a retraction) must not clear the gate.
      if (websocketStore.generation === websocketStore.dataGeneration) {
        feedStale.value = false
      }
    },
    { immediate: true },
  )

  // Every feed retraction funnels through store.invalidate() — bad frames,
  // the socket CLOSED handler and the hidden-tab suspend path all bump
  // generation WITHOUT touching data, so the data watcher alone would miss
  // them. A generation bump means: retained rows are no longer certified
  // until the next good server frame arrives.
  watch(websocketState.generation, (generation, previousGeneration) => {
    if (generation > previousGeneration) {
      feedStale.value = true
    }
  })

  const isTableLoading = computed(
    () =>
      !websocketState.hasReceivedData.value &&
      websocketState.status.value !== 'CLOSED',
  )
  const tableEmptyText = computed(() =>
    websocketState.hasReceivedData.value ? emptyText : waitingText,
  )

  return {
    rows,
    hasReceivedData: websocketState.hasReceivedData,
    status: websocketState.status,
    isTableLoading,
    tableEmptyText,
    feedStale,
  }
}
