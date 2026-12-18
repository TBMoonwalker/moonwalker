import { ref } from 'vue'

import {
    manualLimitArmedStateFromRow,
    manualOrderReceiptStore,
} from './manualOrderReceipts'
import type { ManualLimitOrderProjection } from './manualOrderReceipts'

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

// Scoped-verification P1-A: a position-changing recovery ('completed' —
// the confirmed exchange effect was applied; a booked fill moves the deal)
// must not let the stale pre-recovery row authorize a fresh-id mint. The
// mark records the flag + the wall-clock time; the dialog gates the mint
// until a post-recovery feed frame lands (lastMessageAt past the mark).
interface ManualOrderRecoveryMark {
    positionMayHaveChanged: boolean
    markedAt: number
}
const recoveryMarks = new Map<string, ManualOrderRecoveryMark>()

/**
 * Mark one operation id recovered after a terminal repair/dismiss result:
 * the id is never reused for a fresh submission, and its awaiting receipt
 * is dismissed so the receipt surface stops showing a resolved operation.
 * A position-changing recovery records the flag + mark time for the
 * dialog's post-recovery-snapshot gate.
 */
export function markManualOrderOperationRecovered(
    operationId: string,
    options?: { positionMayHaveChanged?: boolean },
): void {
    recoveredOperationIds.add(operationId)
    recoveryMarks.set(operationId, {
        positionMayHaveChanged: options?.positionMayHaveChanged === true,
        markedAt: Date.now(),
    })
    manualOrderReceiptStore().dismiss(operationId)
}

/** Whether one operation id was terminally recovered this session. */
export function isManualOrderOperationRecovered(operationId: string): boolean {
    return recoveredOperationIds.has(operationId)
}

/**
 * Whether the recovery that resolved one operation id could have changed
 * the deal's position (a 'completed' repair applied the confirmed exchange
 * effect). The dialog's fresh-id mint gates on this flag.
 */
export function manualOrderRecoveryPositionChanged(
    operationId: string,
): boolean {
    return recoveryMarks.get(operationId)?.positionMayHaveChanged === true
}

/** The wall-clock time one operation id was marked recovered (0 when absent). */
export function manualOrderRecoveryMarkedAt(operationId: string): number {
    return recoveryMarks.get(operationId)?.markedAt ?? 0
}

// Re-review round-9 P1: the watcher's quarantine (or a retire/fill
// booking) clears the armed slot engine-side, but the recovery surfaces
// fetch on mount / refresh signal only — an open dashboard kept an empty
// recovery list while the engine was blocked. The row feed is the
// observation surface: the observer tracks the armed slot across row
// refreshes and signals when a previously armed slot clears. The
// first observation only establishes the baseline (the mount stays
// quiet); each factory instance carries its own baseline, so scopes
// never leak state into each other.
type ObservedRow = ManualLimitOrderProjection & {
    deal_id?: unknown
    id?: unknown
}

/** Create the armed-slot observer for one dashboard row feed. */
export function createArmedSlotObserver(): (
    rows: readonly ObservedRow[],
) => void {
    let observedArmedKeys: Set<string> | null = null
    return (rows) => {
        const armedKeys = new Set<string>()
        for (const row of rows) {
            if (manualLimitArmedStateFromRow(row) !== null) {
                armedKeys.add(String(row.deal_id ?? row.id ?? ''))
            }
        }
        if (observedArmedKeys !== null) {
            for (const key of observedArmedKeys) {
                if (!armedKeys.has(key)) {
                    // One signal per observed clear: the re-fetch shows
                    // the current recovery state either way.
                    signalManualOrderRecoveryRefresh()
                    break
                }
            }
        }
        observedArmedKeys = armedKeys
    }
}