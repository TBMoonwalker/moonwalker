import { computed, onMounted, ref, watch } from 'vue'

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
        // never blanks the banners of the others.
        const pages = await Promise.allSettled(
            uniqueSymbols.map((symbol) =>
                fetchJson<ManualOrderNoticesResponse>(
                    `/orders/manual-order-notices/${encodeURIComponent(symbol)}`,
                ),
            ),
        )
        if (request !== requestSequence) return
        const records: ManualOrderNotice[] = []
        for (const page of pages) {
            if (page.status !== 'fulfilled') continue
            const raw = Array.isArray(page.value?.notices)
                ? page.value.notices
                : []
            for (const entry of raw) {
                const mapped = mapManualOrderNoticeWire(
                    entry as ManualOrderNoticeWire,
                )
                if (mapped) records.push(mapped)
            }
        }
        records.sort((left, right) =>
            right.createdAt.localeCompare(left.createdAt),
        )
        notices.value = records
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
