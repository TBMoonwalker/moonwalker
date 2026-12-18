import { computed, onMounted, onUnmounted, ref, watch } from 'vue'

import { fetchJson } from '../api/client'
import {
    dismissManualOrderNotice,
    mapManualOrderNoticeWire,
    readDismissedManualOrderNoticeIds,
    type ManualOrderNotice,
    type ManualOrderNoticeWire,
} from '../helpers/manualOrderReceipts'
import {
    useManualOrderNoticeRefreshToken,
    useManualOrderRecoveryRefreshToken,
} from '../helpers/manualOrderRecoverySignal'

interface ManualOrderNoticesResponse {
    notices?: unknown
}

/**
 * Consume the per-symbol manual-order notice feed (journal-derived engine
 * cancels and fail-closed placements) for the given open-trade symbols.
 * Dismissals are recorded durably and filter the banner list across re-reads.
 */
export function useManualOrderNotices(symbols: () => string[]) {
    const notices = ref<ManualOrderNotice[]>([])
    const dismissedIds = ref<string[]>(readDismissedManualOrderNoticeIds())
    let requestSequence = 0
    // Scoped re-verification #5 P2 (T45): a failed refresh retains the
    // symbol's last successful result — blanking an active quarantine
    // banner on a transient failure hides it until some later signal
    // retries, and with the card's converged baseline a failed
    // convergence refresh could hide it indefinitely. The trading-safety
    // surface fails conservative: the retained banner stays until a
    // successful reload replaces it (the card's own load error remains
    // visible on its surface).
    const lastSuccessfulNotices = new Map<string, ManualOrderNotice[]>()
    // Scoped re-verification #5 P2 (T48): a failed read must not wait for
    // the next signal to be retried — the feed retries on its own bounded
    // delayed schedule, independent of card-list changes (with the card's
    // converged signature, a signal-driven retry might never come).
    const RETRY_DELAY_MS = 5000
    const MAX_RETRY_ATTEMPTS = 3
    let retryTimer: ReturnType<typeof setTimeout> | null = null
    let retryAttempts = 0

    function clearRetry(): void {
        if (retryTimer !== null) {
            clearTimeout(retryTimer)
            retryTimer = null
        }
    }

    function scheduleRetry(): void {
        if (retryTimer !== null || retryAttempts >= MAX_RETRY_ATTEMPTS) return
        retryTimer = setTimeout(() => {
            retryTimer = null
            retryAttempts += 1
            void reload()
        }, RETRY_DELAY_MS)
    }

    onUnmounted(() => {
        clearRetry()
    })

    const activeNotices = computed(() =>
        notices.value.filter(
            (notice) => !dismissedIds.value.includes(notice.id),
        ),
    )

    async function reload(): Promise<void> {
        const request = ++requestSequence
        const uniqueSymbols = [
            ...new Set(symbols().map((symbol) => String(symbol ?? '').trim()).filter(Boolean)),
        ]
        if (uniqueSymbols.length === 0) {
            notices.value = []
            return
        }
        // The feed degrades gracefully per symbol: one unreadable symbol
        // never blanks the banners of the others. A failed symbol retains
        // its last successful result (T45) instead of blanking.
        const pages = await Promise.allSettled(
            uniqueSymbols.map((symbol) =>
                fetchJson<ManualOrderNoticesResponse>(
                    `/orders/manual-order-notices/${encodeURIComponent(symbol)}`,
                ),
            ),
        )
        if (request !== requestSequence) return
        const records: ManualOrderNotice[] = []
        for (const [index, symbol] of uniqueSymbols.entries()) {
            const page = pages[index]
            if (page.status !== 'fulfilled') {
                const retained = lastSuccessfulNotices.get(symbol)
                if (retained) records.push(...retained)
                continue
            }
            const raw = Array.isArray(page.value?.notices)
                ? page.value.notices
                : []
            const mapped: ManualOrderNotice[] = []
            for (const entry of raw) {
                const notice = mapManualOrderNoticeWire(
                    entry as ManualOrderNoticeWire,
                )
                if (notice) mapped.push(notice)
            }
            lastSuccessfulNotices.set(symbol, mapped)
            records.push(...mapped)
        }
        records.sort((left, right) =>
            right.createdAt.localeCompare(left.createdAt),
        )
        notices.value = records
        // Failure tracking (T48): a failed page schedules the bounded
        // retry; a fully successful reload resets the attempt budget and
        // clears any pending timer (no stale timer fires after
        // convergence). The staleness guard above means only the winning
        // reload tracks.
        if (pages.some((page) => page.status !== 'fulfilled')) {
            scheduleRetry()
        } else {
            retryAttempts = 0
            clearRetry()
        }
    }

    function dismiss(notice: ManualOrderNotice): void {
        dismissManualOrderNotice(notice.id)
        dismissedIds.value = [...dismissedIds.value, notice.id]
    }

    onMounted(() => {
        void reload()
    })
    watch(
        () => symbols().join('|'),
        () => {
            void reload()
        },
    )
    // Re-review P1: an unconfirmed manual-limit arm quarantines the
    // placement; refresh the feed in place so the failure notice appears
    // without a page reload. Round-5 P2: the post-action notice signal
    // refreshes the feed after a terminal repair/dismiss so the banner
    // stops calling for action on a resolved placement.
    watch(
        [
            useManualOrderRecoveryRefreshToken(),
            useManualOrderNoticeRefreshToken(),
        ],
        () => {
            void reload()
        },
    )

    return {
        notices: activeNotices,
        reload,
        dismiss,
    }
}
