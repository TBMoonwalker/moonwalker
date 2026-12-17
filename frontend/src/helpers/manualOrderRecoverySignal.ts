import { ref } from 'vue'

import { manualOrderReceiptStore } from './manualOrderReceipts'

// Re-review P1: an unconfirmed manual-limit arm quarantines the placement
// for placement recovery. The recovery surfaces (the placement-recovery
// card and the manual-order notice feed) fetch on mount / symbol change
// only, so the client signals an in-session refresh when that result
// arrives — the operator sees the failure notice and recovery controls
// without a page reload. Single-client scope: other open dashboards pick
// the state up on their next load; cross-client push is out of scope.
const recoveryRefreshToken = ref(0)

/** Signal the mounted recovery surfaces to re-fetch. */
export function signalManualOrderRecoveryRefresh(): void {
    recoveryRefreshToken.value += 1
}

/** The in-session refresh token; watch it to re-fetch a recovery surface. */
export function useManualOrderRecoveryRefreshToken() {
    return recoveryRefreshToken
}

// Re-review round-5 P2: a terminal repair/dismiss retires the journal-
// derived failure notice server-side. The notice feed gets a dedicated
// signal so the banner refreshes WITHOUT reloading the card — the card's
// local action-result display ('Resolved.') stays undisturbed until the
// operator's next explicit refresh.
const noticeRefreshToken = ref(0)

/** Signal the mounted manual-order notice feed to re-fetch. */
export function signalManualOrderNoticeRefresh(): void {
    noticeRefreshToken.value += 1
}

/** The in-session notice-refresh token; watch it to re-fetch the feed. */
export function useManualOrderNoticeRefreshToken() {
    return noticeRefreshToken
}

// Re-review round-6 P1: a terminal repair/dismiss result retires the
// operation — its retained registry id must never be reused for a fresh
// manual buy (the backend would silently dedup against the recovered order
// and the dialog would report a false placement success), and its awaiting
// receipt must stop nagging. The marks live module-side because the manual-
// buy registry is per-composable-instance while the recovery surfaces are
// separate instances.
const recoveredOperationIds = new Set<string>()

/**
 * Mark one operation id recovered after a terminal repair/dismiss result:
 * the id is never reused for a fresh submission, and its awaiting receipt
 * is dismissed so the receipt surface stops showing a resolved operation.
 */
export function markManualOrderOperationRecovered(operationId: string): void {
    recoveredOperationIds.add(operationId)
    manualOrderReceiptStore().dismiss(operationId)
}

/** Whether one operation id was terminally recovered this session. */
export function isManualOrderOperationRecovered(operationId: string): boolean {
    return recoveredOperationIds.has(operationId)
}