import { ref } from 'vue'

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