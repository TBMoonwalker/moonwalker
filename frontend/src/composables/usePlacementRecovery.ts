import { onScopeDispose, reactive, ref } from 'vue'
import {
  dismissPlacementIntent,
  fetchPlacementRecoveryIntents,
  placementRecoveryError,
  repairPlacementIntent,
} from '../api/placementRecovery'
import {
  markManualOrderOperationRecovered,
  signalManualOrderNoticeRefresh,
} from '../helpers/manualOrderRecoverySignal'
import type {
  PlacementRecoveryActionResult,
  PlacementRecoveryActionStatus,
  PlacementRecoveryIntent,
} from '../types/placementRecovery'

// Re-review round-5 P2 / round-6 P1: repair/dismiss dispositions that
// retire the placement ('unchanged' leaves the quarantine standing — the
// notice stays valid and the id stays reusable for its retry, no signal
// and no recovered mark).
const TERMINAL_ACTION_STATUSES: ReadonlySet<PlacementRecoveryActionStatus> =
  new Set<PlacementRecoveryActionStatus>(['completed', 'rejected', 'dismissed'])

export interface PlacementRecoveryActionState {
  pending: boolean
  error: string
  last: PlacementRecoveryActionResult | null
}

/**
 * Owns the quarantined placement list and the operator action state for each
 * intent. Every intent keeps its own action history so an inconclusive repair
 * ("unchanged") can be retried or followed by an explicit dismissal.
 */
export function usePlacementRecovery() {
  const intents = ref<PlacementRecoveryIntent[]>([])
  const loading = ref(false)
  const placementRecoveryActive = ref(false)
  const loadError = ref('')
  const actions = reactive(new Map<string, PlacementRecoveryActionState>())
  const dismissing = ref<string | null>(null)
  const dismissNote = ref('')
  let disposed = false
  let actionVersion = 0
  // Re-review round-4 P1: a load requested while a fetch is in flight
  // (e.g. a recovery-surface refresh signal landing during the initial
  // mount load) must not be swallowed — queue exactly one follow-up so
  // the list reflects state that changed after the in-flight response.
  let pendingRefresh = false

  onScopeDispose(() => { disposed = true })

  async function load(): Promise<void> {
    if (disposed) return
    if (loading.value) {
      pendingRefresh = true
      return
    }
    loading.value = true
    loadError.value = ''
    const version = actionVersion
    let staleDiscard = false
    try {
      const page = await fetchPlacementRecoveryIntents()
      if (!disposed && version === actionVersion) {
        intents.value = page.intents
        placementRecoveryActive.value = page.recovery_mode === 'placement'
        for (const intent of page.intents) {
          const state = actions.get(intent.operation_id)
          if (state && !state.pending && state.last?.status !== 'unchanged') state.last = null
        }
      } else if (!disposed) {
        // Re-review round-5 P1: this response was fetched before an
        // operator action completed. Applying it could overwrite the
        // action's local result — but silently discarding it could drop
        // a placement quarantined before the fetch returned. Queue
        // exactly one fresh fetch so the list reflects the current
        // server state.
        staleDiscard = true
      }
    } catch (cause) {
      if (!disposed) loadError.value = placementRecoveryError(cause)
    } finally {
      if (!disposed) {
        loading.value = false
        if (pendingRefresh || staleDiscard) {
          pendingRefresh = false
          void load()
        }
      }
    }
  }

  function actionState(operationId: string): PlacementRecoveryActionState {
    const existing = actions.get(operationId)
    if (existing) {
      return existing
    }
    actions.set(operationId, { pending: false, error: '', last: null })
    // Read the value back so mutations go through the reactive proxy;
    // mutating the raw object would not invalidate dependent computed.
    const created = actions.get(operationId)
    if (!created) {
      throw new Error(`Placement recovery state for ${operationId} is unavailable`)
    }
    return created
  }

  async function repair(operationId: string): Promise<PlacementRecoveryActionResult | null> {
    const state = actionState(operationId)
    if (state.pending) return null
    state.pending = true
    actionVersion += 1
    state.error = ''
    try {
      const result = await repairPlacementIntent(operationId)
      if (!disposed) state.last = result
      if (result && TERMINAL_ACTION_STATUSES.has(result.status)) {
        // Re-review round-5 P2 / round-6 P1: the terminal disposition
        // retires the placement. Signal the notice feed so the banner
        // stops calling for action, and mark the operation recovered so
        // its retained id is never reused for a fresh submission (the
        // card's local result display stays undisturbed).
        // Scoped-verification P1-A: a 'completed' repair applied the
        // confirmed exchange effect — a booked fill moves the deal — so
        // the mark records the position-changing flag for the dialog's
        // post-recovery-snapshot gate.
        signalManualOrderNoticeRefresh()
        markManualOrderOperationRecovered(result.operation_id, {
          positionMayHaveChanged: result.status === 'completed',
        })
      }
      return result
    } catch (cause) {
      if (!disposed) state.error = placementRecoveryError(cause)
      return null
    } finally {
      actionVersion += 1
      if (!disposed) state.pending = false
    }
  }

  function openDismiss(operationId: string): void {
    dismissing.value = operationId
    dismissNote.value = ''
  }

  function closeDismiss(): void {
    dismissing.value = null
    dismissNote.value = ''
  }

  async function dismiss(operationId: string): Promise<PlacementRecoveryActionResult | null> {
    const state = actionState(operationId)
    if (state.pending) return null
    state.pending = true
    actionVersion += 1
    state.error = ''
    try {
      const result = await dismissPlacementIntent(operationId, dismissNote.value)
      if (!disposed) state.last = result
      if (result && TERMINAL_ACTION_STATUSES.has(result.status)) {
        // Re-review round-5 P2 / round-6 P1: the dismissal retires the
        // placement. Signal the notice feed and mark the operation
        // recovered so its retained id is never reused (the card's local
        // result display stays undisturbed). A dismissal records no
        // exchange effect, so the position-changing flag stays false —
        // the dialog's immediate mint is unchanged.
        signalManualOrderNoticeRefresh()
        markManualOrderOperationRecovered(result.operation_id, {
          positionMayHaveChanged: result.status === 'completed',
        })
      }
      closeDismiss()
      return result
    } catch (cause) {
      if (!disposed) state.error = placementRecoveryError(cause)
      return null
    } finally {
      actionVersion += 1
      if (!disposed) state.pending = false
    }
  }

  return {
    intents,
    placementRecoveryActive,
    loading,
    loadError,
    actions,
    dismissing,
    dismissNote,
    load,
    repair,
    openDismiss,
    closeDismiss,
    dismiss,
  }
}
