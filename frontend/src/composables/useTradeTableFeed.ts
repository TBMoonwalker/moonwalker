import { computed, shallowRef, watch, type Ref } from 'vue'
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
}

export function useTradeTableFeed<T>(
  options: UseTradeTableFeedOptions<T>,
): UseTradeTableFeedResult<T> {
  const { websocketId, waitingText, emptyText, normalizeRows } = options
  const websocketStore = useWebSocketDataStore(websocketId)
  const websocketState = storeToRefs(websocketStore)
  const rows = shallowRef<T[]>([])

  watch(
    websocketState.data,
    (nextData) => {
      if (!Array.isArray(nextData)) {
        // A one-off bad frame degrades to a stale table instead of wiping
        // the last good rows. Unparseable payloads are demoted by the
        // store (setRaw sets fresh=false); a PARSEABLE non-array frame
        // would otherwise stay certified fresh, so demote it here: the
        // table then shows stale rows under a not-fresh indicator instead
        // of passing them off as current.
        if (nextData !== null && websocketState.hasReceivedData.value) {
          websocketStore.invalidate()
        }
        return
      }
      rows.value = normalizeRows(nextData as unknown[])
    },
    { immediate: true },
  )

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
  }
}
