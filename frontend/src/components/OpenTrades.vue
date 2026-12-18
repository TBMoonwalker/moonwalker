<template>
    <AccumulationPendingEntries :context="accumulation" :open-symbols="open_trades.map(row => row.symbol)" />
    <p v-if="!dcaDataFresh" role="status">Live trade data is refreshing. New trade actions are unavailable until it is current.</p>
    <div
        class="open-trades-table-wrap"
        ref="tableWrapRef"
        :style="tableWidthStyle"
    >
    <n-data-table
        size="small"
        remote
        class="open-trades-table"
        ref="table"
        :columns="columns_open_trades"
        :data="displayed_open_trades || []"
        :loading="isTableLoading"
        :row-class-name="row_classes"
        :row-key="getOpenTradeRowKey"
        :row-props="getOpenTradeRowProps"
        v-model:expanded-row-keys="expandedTradeRowKeys"
        :locale="{ emptyText: tableEmptyText }"
        aria-label="Open trades table"
        @update:sorter="handleSorterChange"
    />
    </div>
    <n-modal
        v-if="isMobile"
        v-model:show="mobileTradeDetailsOpen"
        class="open-trade-mobile-details"
        preset="card"
        :title="mobileTradeDetailsTitle"
        :bordered="false"
        content-scrollable
        display-directive="show"
        :style="mobileTradeDetailsStyle"
        @after-leave="clearMobileTradeDetails"
    >
        <OpenTradeExpandedRow
            v-if="mobileTradeDetailsRow"
            :row-data="mobileTradeDetailsRow"
            :min-timeframe="configuredMinTimeframe"
            :on-add-order-manually="handleMobileAddOrderManually"
            :on-cancel-manual-limit="handleMobileCancelManualLimit"
            :manual-action-disabled="!dcaDataFresh"
            :accumulation-intent="accumulationIntent?.symbol === mobileTradeDetailsRow.symbol ? accumulationIntent : null"
        />
    </n-modal>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch, type CSSProperties } from 'vue'
import { useRoute } from 'vue-router'
import { useAccumulationPanel } from '../composables/useAccumulationPanel'
import AccumulationPendingEntries from './AccumulationPendingEntries.vue'
import {
    NDataTable,
    type DataTableRowKey,
} from 'naive-ui/es/data-table'
import { useDialog } from 'naive-ui/es/dialog'
import { useMessage } from 'naive-ui/es/message'
import { NModal } from 'naive-ui/es/modal'
import { useWebSocketDataStore } from '../stores/websocket'
import { useTradesStore } from '../stores/trades'
import { storeToRefs } from 'pinia'
import { useSharedConfigSnapshot } from '../control-center/configSnapshotStore'
import { useConfiguredMinTimeframe } from '../composables/useConfiguredMinTimeframe'
import { useMissionPauseActions } from '../composables/useMissionPauseActions'
import { useOpenTradeActions } from '../composables/useOpenTradeActions'
import { useOpenTradeColumns } from '../composables/useOpenTradeColumns'
import { useTradeTableFeed } from '../composables/useTradeTableFeed'
import { usePinnedTableWidth } from '../composables/usePinnedTableWidth'
import { useViewport } from '../composables/useViewport'
import {
    isSymbolDenied,
    getOpenTradeOpenedAt,
    toFiniteNonNegative,
    type OpenTradeRow,
} from '../helpers/openTrades'
import {
    resolveTradeTableSortState,
    sortTradeRows,
    type TradeTableSortState,
} from '../helpers/tradeTable'
import { createArmedSlotObserver } from '../helpers/manualOrderRecoverySignal'
import OpenTradeExpandedRow from './OpenTradeExpandedRow.vue'

const props = withDefaults(
    defineProps<{
        accumulationContext?: ReturnType<typeof useAccumulationPanel>
        globalTradingPaused?: boolean
    }>(),
    {
        globalTradingPaused: false,
    },
)

const statistics_store = useWebSocketDataStore("statistics")
const statistics_data = storeToRefs(statistics_store)
const openTradeSocket = useWebSocketDataStore('openTrades')
const trades_store = useTradesStore()

const dialog = useDialog()
const message = useMessage()

const { isMobile, isTablet } = useViewport()

// The table only re-lays out when the window stops moving; during a drag it
// keeps its last committed width so WebKit never flashes the table region
// while re-painting it on every drag frame.
const tableWrapRef = ref<HTMLElement | null>(null)
const { widthStyle: tableWidthStyle } = usePinnedTableWidth(
    computed(() => tableWrapRef.value?.parentElement ?? null),
)
const configSnapshotStore = useSharedConfigSnapshot()
const { configuredMinTimeframe, loadConfiguredMinTimeframe } =
    useConfiguredMinTimeframe()
const accumulation = props.accumulationContext ?? useAccumulationPanel()
const accumulationIntent = ref<{ symbol: string; action: string; id: number } | null>(null)
let nextAccumulationIntent = 0
const route = useRoute()
const sortState = ref<TradeTableSortState | null>(null)
const expandedTradeRowKeys = ref<DataTableRowKey[]>([])
const mobileTradeDetailsOpen = ref(false)
const mobileTradeDetailsRow = ref<OpenTradeRow | null>(null)
const mobileTradeDetailsTitle = computed(() =>
    mobileTradeDetailsRow.value
        ? `Trade details · ${mobileTradeDetailsRow.value.symbol}`
        : 'Trade details',
)
const mobileTradeDetailsStyle: CSSProperties = {
    width: 'calc(100vw - 24px)',
    maxWidth: '560px',
    maxHeight: 'calc(100dvh - 24px)',
}

// Re-review round-9 P1: the row feed is the observation surface for the
// armed slot — when the engine clears it (the watcher's quarantine,
// retire, or fill booking), the recovery surfaces refresh in place
// instead of leaving an open dashboard with an empty recovery list.
const observeArmedSlots = createArmedSlotObserver()
const {
    rows: open_trades,
    isTableLoading,
    tableEmptyText,
} = useTradeTableFeed<OpenTradeRow>({
    websocketId: 'openTrades',
    waitingText: 'Waiting for live open trades...',
    emptyText: 'No open trades',
    normalizeRows: (rawRows) => {
        trades_store.setOpenTrades(rawRows as any[])
        observeArmedSlots(trades_store.openTrades as OpenTradeRow[])
        return trades_store.openTrades as OpenTradeRow[]
    },
})
const displayed_open_trades = computed(() =>
    sortTradeRows(open_trades.value, sortState.value, {
        symbol: {
            kind: 'text',
            value: (row) => row.symbol,
        },
        cost: {
            kind: 'number',
            value: (row) => row.cost,
        },
        display_profit_percent: {
            kind: 'number',
            value: (row) => row.display_profit_percent ?? row.profit_percent,
        },
        so_count: {
            kind: 'number',
            value: (row) => row.so_count,
        },
        open_date: {
            kind: 'date',
            value: (row) => getOpenTradeOpenedAt(row),
        },
    }),
)

const availableFunds = computed(() => {
    const payload = statistics_data.data.value as Record<string, unknown> | null
    return toFiniteNonNegative(payload?.funds_available)
})
// The manual buy dialog sources its spendable figure from funds_tradable
// (spendable after reservations); a missing feed stays null so the dialog
// renders an explicit unknown state instead of inventing a figure.
const tradableFunds = computed<number | null>(() => {
    const payload = statistics_data.data.value as Record<string, unknown> | null
    if (
        !payload ||
        payload.funds_tradable === undefined ||
        payload.funds_tradable === null
    ) {
        return null
    }
    const reported = Number(payload.funds_tradable)
    if (!Number.isFinite(reported) || reported < 0) {
        return null
    }
    const available = toFiniteNonNegative(payload.funds_available)
    return Math.min(Math.max(0, available), reported)
})
const dcaDataFresh = computed(() => openTradeSocket.fresh && statistics_store.fresh)
const maxSafetyOrders = computed(() =>
    Math.trunc(toFiniteNonNegative(configSnapshotStore.snapshot.value?.mstc)),
)
const denylistValue = computed(() =>
    (configSnapshotStore.snapshot.value?.pair_denylist as
      | string
      | undefined) ?? null,
)
const {
    handleAddManualBuy,
    handleDealSell,
    handleDealStop,
    handleDealDeny,
    handleManualOrderBuy,
    handleCancelManualLimit,
    canRetry,
} = useOpenTradeActions({
    availableFunds,
    tradableFunds,
    dialog,
    message,
    isFresh: () => dcaDataFresh.value,
    generation: () => openTradeSocket.generation + statistics_store.generation,
    // Scoped-verification P1-A: the post-recovery-snapshot gate reads
    // the open-trades feed's last frame time (0 until the first frame —
    // fail closed).
    feedLastMessageAt: () => openTradeSocket.lastMessageAt ?? 0,
    currentTrade: (symbol) => open_trades.value.find(row => row.symbol === symbol),
    onAfterDeny: async () => {
        await configSnapshotStore.refresh()
        configSnapshotStore.emitLocalInvalidation('deny')
    },
})
const {
    handlePauseMission,
    handleResumeMission,
    isMissionActionLoading,
    missionActionErrors,
} = useMissionPauseActions({
    message,
})

const {
    columnsOpenTrades: columns_open_trades,
    rowClasses: row_classes,
} = useOpenTradeColumns({
    configuredMinTimeframe,
    globalTradingPaused: computed(() => Boolean(props.globalTradingPaused)),
    isMobile,
    isMissionActionLoading,
    isTablet,
    missionActionErrors,
    accumulationRows: accumulation.rows,
    accumulationFresh: accumulation.fresh,
    accumulationIntent,
    dcaDataFresh,
    canRetry,
    onAccumulationAction: (rowData, action) => {
        accumulationIntent.value = { symbol: rowData.symbol, action, id: ++nextAccumulationIntent }
        if (!isOpenTradeRowExpanded(rowData)) toggleOpenTradeRow(rowData, true)
    },
    onAddManualBuy: handleAddManualBuy,
    onManualOrderBuy: handleManualOrderBuy,
    onCancelManualLimit: handleCancelManualLimit,
    onDealSell: handleDealSell,
    onDealStop: handleDealStop,
    onDealDeny: handleDealDeny,
    onOpenTradeDetails: (rowData) => {
        if (!isOpenTradeRowExpanded(rowData)) toggleOpenTradeRow(rowData)
    },
    onPauseMission: (rowData) => { if (dcaDataFresh.value) return handlePauseMission(rowData.symbol) },
    onResumeMission: (rowData) => { if (dcaDataFresh.value) return handleResumeMission(rowData.symbol) },
    sortState,
    maxSafetyOrders,
    denylistValue,
    isDenied: isSymbolDenied,
})

let requestedSymbol: unknown
let requestedSymbolOpened = false
watch([() => route?.query.symbol, open_trades], ([symbol, rows]) => {
    if (symbol !== requestedSymbol) { requestedSymbol = symbol; requestedSymbolOpened = false }
    if (typeof symbol !== 'string' || requestedSymbolOpened) return
    const row = rows.find(row => row.symbol === symbol)
    if (row) {
        requestedSymbolOpened = true
        if (!isOpenTradeRowExpanded(row)) toggleOpenTradeRow(row)
    }
}, { immediate: true })

function handleSorterChange(sorter: unknown): void {
    sortState.value = resolveTradeTableSortState(sorter)
}

function getOpenTradeRowKey(rowData: OpenTradeRow): DataTableRowKey {
    return rowData.deal_id || rowData.id
}

function isInteractiveRowTarget(target: EventTarget | null): boolean {
    if (!(target instanceof Element)) {
        return false
    }
    return Boolean(
        target.closest(
            [
                'a',
                'button',
                'input',
                'select',
                'textarea',
                '[contenteditable="true"]',
                '[role="button"]',
                '[role="menuitem"]',
                '.n-button',
                '.n-base-selection',
                '.n-checkbox',
                '.n-dropdown',
                '.n-input',
                '.n-switch',
            ].join(','),
        ),
    )
}

function toggleOpenTradeRow(rowData: OpenTradeRow, preserveIntent = false): void {
    if (!preserveIntent && accumulationIntent.value?.symbol === rowData.symbol) accumulationIntent.value = null
    if (!rowData.symbol) {
        return
    }
    if (isMobile.value) {
        mobileTradeDetailsRow.value = rowData
        mobileTradeDetailsOpen.value = true
        return
    }
    const rowKey = getOpenTradeRowKey(rowData)
    expandedTradeRowKeys.value = expandedTradeRowKeys.value.includes(rowKey)
        ? expandedTradeRowKeys.value.filter((key) => key !== rowKey)
        : [...expandedTradeRowKeys.value, rowKey]
}

function isOpenTradeRowExpanded(rowData: OpenTradeRow): boolean {
    const rowKey = getOpenTradeRowKey(rowData)
    if (isMobile.value) {
        return (
            mobileTradeDetailsOpen.value &&
            mobileTradeDetailsRow.value !== null &&
            getOpenTradeRowKey(mobileTradeDetailsRow.value) === rowKey
        )
    }
    return expandedTradeRowKeys.value.includes(rowKey)
}

function clearMobileTradeDetails(): void {
    // The modal keeps its row mounted while hidden (display-directive
    // "show"), so the row's manual-order surfaces stay present after the
    // panel closes; only the accumulation intent is transient across
    // opens.
    accumulationIntent.value = null
}

function handleMobileAddOrderManually(): void {
    if (mobileTradeDetailsRow.value) {
        handleAddManualBuy(mobileTradeDetailsRow.value)
    }
}

function handleMobileCancelManualLimit(): void {
    if (mobileTradeDetailsRow.value) {
        void handleCancelManualLimit(mobileTradeDetailsRow.value)
    }
}

function getOpenTradeRowProps(rowData: OpenTradeRow) {
    return {
        class: 'trade-row-clickable',
        tabindex: 0,
        'aria-expanded': isOpenTradeRowExpanded(rowData),
        'aria-haspopup': isMobile.value ? 'dialog' as const : undefined,
        'aria-label': `Toggle trade details for ${rowData.symbol}`,
        onClick: (event: MouseEvent) => {
            if (!isInteractiveRowTarget(event.target)) {
                toggleOpenTradeRow(rowData)
            }
        },
        onKeydown: (event: KeyboardEvent) => {
            if (
                (event.key === 'Enter' || event.key === ' ') &&
                !isInteractiveRowTarget(event.target)
            ) {
                event.preventDefault()
                toggleOpenTradeRow(rowData)
            }
        },
    }
}

onMounted(async () => {
    await loadConfiguredMinTimeframe()
})

</script>

<style scoped>
.open-trades-table-wrap {
    min-width: 0;
}

:deep(.red .profit) {
    color: var(--mw-color-error) !important;
}

:deep(.green .profit) {
    color: #2E7D5B !important;
}

:deep(.trade-row-clickable) {
    cursor: pointer;
}

:deep(.trade-row-clickable:focus-visible) {
    outline: 2px solid var(--mw-color-primary);
    outline-offset: -2px;
}

:deep(.n-data-table-table) {
    table-layout: fixed;
    width: 100%;
}

:deep(.trade-hidden-expand-cell),
:deep(.n-data-table-td--expand) {
    width: 0 !important;
    min-width: 0 !important;
    max-width: 0 !important;
    padding: 0 !important;
    border: 0 !important;
    overflow: hidden;
}

:deep(.n-data-table-table colgroup col:first-child) {
    width: 0 !important;
    min-width: 0 !important;
    max-width: 0 !important;
}

:deep(.trade-hidden-expand-cell .n-data-table-expand-trigger),
:deep(.n-data-table-td--expand .n-data-table-expand-trigger) {
    display: none;
}

:deep(.open-trade-mobile-details .n-card-header__close) {
    min-height: 44px;
    min-width: 44px;
}
</style>
