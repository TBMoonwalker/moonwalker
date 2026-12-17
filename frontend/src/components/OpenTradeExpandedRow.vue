<template>
  <div class="expanded-trade-container">
    <n-flex class="expanded-trade-layout">
        <n-card class="expanded-order-card">
            <ManualLimitMonitor
                v-if="armedState"
                class="expanded-manual-limit-monitor"
                :armed="armedState"
                @cancel="emitCancelManualLimit"
            />
            <ManualOrderReceipt
                v-for="receipt in dealReceipts"
                :key="receipt.operationId"
                class="expanded-manual-receipt"
                :receipt="receipt"
                @check-status="checkOrderStatus"
                @dismiss="dismissDealReceipt"
            />
            <AccumulationOutlook v-if="accumulation?.detail.value" :detail="accumulation.detail.value" :fresh="accumulation.fresh.value" compact />
            <RecoveryDcaStatus :trade="rowData" v-else-if="!accumulation" />
            <p v-if="!executionHistoryResolved" role="status">Loading order history…</p>
            <p v-else-if="executionHistoryFailed" role="status">Execution history could not be loaded.</p>
            <AccumulationOrderTimeline v-if="accumulation" :detail="accumulation.detail.value" :executions="executions" :declarations="declarations" :declaration-unavailable="declarationUnavailable" :deal-id="rowData.deal_id" :fallback="timelineItems">
              <template #base-order>
                <AccumulationTradeStatus :key="rowData.symbol" :symbol="rowData.symbol" :context="accumulation" hide-outlook :intent="accumulationIntent" />
              </template>
            </AccumulationOrderTimeline>
            <n-timeline v-else :horizontal="false">
                <n-timeline-item
                    v-for="item in timelineItems"
                    :key="item.key"
                    :title="item.title"
                    :content="item.content"
                    :type="item.type"
                    :time="formatTimestamp(item.timestamp)"
                />
            </n-timeline>
            <div v-if="rowData.lifecycle_mode !== 'accumulation'" class="manual-order-actions">
                <n-button
                    class="manual-order-button"
                    secondary
                    size="small"
                    type="primary"
                    :disabled="manualActionDisabled"
                    @click="emitAddOrderManually"
                >
                    Record buy
                </n-button>
            </div>
        </n-card>
        <TradeReplayChart
            v-if="chartReady"
            class="expanded-replay-chart"
            :symbol="props.rowData.symbol"
            :precision="Number(props.rowData.precision ?? 0)"
            :start-timestamp="replayStartTimestamp"
            :deal-id="props.rowData.deal_id"
            :min-timeframe="props.minTimeframe"
            :markers="chartMarkers"
            :price-lines="chartPriceLines"
        />
    </n-flex>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { NButton } from 'naive-ui/es/button'

import { fetchJson } from '../api/client'
import TradeReplayChart from './TradeReplayChart.vue'
import RecoveryDcaStatus from './RecoveryDcaStatus.vue'
import AccumulationTradeStatus from './AccumulationTradeStatus.vue'
import AccumulationOrderTimeline from './AccumulationOrderTimeline.vue'
import AccumulationOutlook from './AccumulationOutlook.vue'
import ManualLimitMonitor from './ManualLimitMonitor.vue'
import ManualOrderReceipt from './ManualOrderReceipt.vue'
import { useAccumulationPanel } from '../composables/useAccumulationPanel'
import {
    manualLimitArmedStateFromRow,
    manualOrderReceiptStore,
    type ManualLimitArmedState,
    type ManualOrderReceipt as ManualOrderReceiptRecord,
} from '../helpers/manualOrderReceipts'
import {
    formatAssetAmount,
    formatPercent,
    formatQuoteAmount,
    formatTimestamp,
    toNumberOrZero,
} from '../helpers/tradeTable'
import type { TimeframeChoice } from '../helpers/openTrades'
import type { DeclaredPurchase } from '../helpers/accumulationOrders'
import type { TradeExecutionRow } from '../stores/trades'

type OrderData = {
    id: number
    timestamp: string
    ordersize: number
    amount: number
    symbol: string
    price: number
    so_percentage?: number
}

 type RowData = {
    symbol: string
    lifecycle_mode?: string | null
     deal_id?: string | null
     tp_price: number
    precision: number
    current_price?: number
    automation_paused?: boolean
    so_count?: number
    dca_policy_json?: string | null
    dca_sizing_mode?: string | null
    dca_reference_price?: number
    dca_reference_atr_percent?: number
    dca_next_trigger_price?: number
    dca_last_decision_json?: string | null
    baseorder?: OrderData
    safetyorder?: OrderData[]
    // The durable armed-limit projection rides the row payload: the armed
    // indicator renders from it on load, without any submission.
    manual_limit_order_id?: string | null
    manual_limit_order_price?: number | null
    manual_limit_order_amount?: number | null
    manual_limit_order_armed_at?: string | null
    manual_limit_order_filled?: number | null
}

const props = defineProps<{
    rowData: RowData
    minTimeframe: TimeframeChoice
    accumulationIntent?: { action: string; id: number } | null
    onAddOrderManually?: (rowData: RowData) => void
    onCancelManualLimit?: (rowData: RowData) => void
    manualActionDisabled?: boolean
}>()

const accumulation = props.rowData.lifecycle_mode === 'accumulation' ? useAccumulationPanel(props.rowData.symbol) : null

// The armed indicator derives from the durable row projection on load: the
// surface renders after a reload/restart without firing any submission.
const armedState = computed<ManualLimitArmedState | null>(() =>
    manualLimitArmedStateFromRow(props.rowData),
)

// The persisted receipt re-renders inside the expanded row so it is always
// re-readable: the store singleton feeds the row, filtered to its own deal.
const receiptStore = manualOrderReceiptStore()
const receiptRevision = ref(0)
let unsubscribeReceipts: (() => void) | null = null
onMounted(() => {
    unsubscribeReceipts = receiptStore.subscribe(() => {
        receiptRevision.value += 1
    })
})
onBeforeUnmount(() => {
    unsubscribeReceipts?.()
    unsubscribeReceipts = null
})
const dealReceipts = computed<ManualOrderReceiptRecord[]>(() => {
    void receiptRevision.value
    const dealId = props.rowData.deal_id ?? null
    if (!dealId) return []
    return receiptStore.list().filter((receipt) => receipt.dealId === dealId)
})

function dismissDealReceipt(receipt: ManualOrderReceiptRecord): void {
    // One dismissal rule: the explicit dismissal removes the receipt for
    // good (the store records it across reloads and tabs).
    receiptStore.dismiss(receipt.operationId)
}

function checkOrderStatus(): void {
    // The status check routes to the placement journal: scroll to the
    // recovery panel while a placement is unresolved, and refresh this
    // row's order history so the newest journal state is readable.
    const recovery = document.querySelector('[aria-label="Placement recovery"]')
    if (recovery instanceof HTMLElement) {
        recovery.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }
    void loadExecutions()
}

function emitCancelManualLimit(): void {
    if (typeof props.onCancelManualLimit === 'function') {
        props.onCancelManualLimit(props.rowData)
    }
}

const BUY_MARKER_COLOR = '#2E7D5B'
const BUY_LINE_COLOR = '#1D5C49'
const SELL_MARKER_COLOR = '#B4443F'
const TP_LINE_COLOR = '#B78A2E'

type TimelineItem = {
    key: string
    title: string
    content: string
    type: 'info' | 'success' | 'warning'
    timestamp: string | number
}

const executions = ref<TradeExecutionRow[]>([])
const declarations = ref<DeclaredPurchase[]>([])
const declarationUnavailable = ref(false)

const safetyOrders = computed(() =>
    Array.isArray(props.rowData.safetyorder) ? props.rowData.safetyorder : [],
)
const requiresExecutionHistory = computed(() => Boolean(props.rowData.deal_id))
const executionHistoryResolved = ref(!requiresExecutionHistory.value)
const executionHistoryFailed = ref(false)
const sortedExecutions = computed(() =>
      [...executions.value].sort(
          (left, right) => Number(left.timestamp) - Number(right.timestamp),
       ),
)
const useExecutionHistory = computed(() => sortedExecutions.value.length > 0)
const replayStartTimestamp = computed(() =>
    [...declarations.value.map(row => row.timestamp), ...sortedExecutions.value.map(row => row.timestamp)].sort((a, b) => Number(a) - Number(b))[0] ?? props.rowData.baseorder?.timestamp ?? '',
)
const chartReady = computed(
    () => (!requiresExecutionHistory.value || executionHistoryResolved.value) && Boolean(replayStartTimestamp.value),
)
const timelineItems = computed<TimelineItem[]>(() => {
    if (!useExecutionHistory.value) {
        if (!props.rowData.baseorder) return []
        return [
            {
                 key: `base-${props.rowData.baseorder.id ?? 0}`,
                title: 'Base order',
                content: `Order size: ${formatQuoteAmount(props.rowData.baseorder.ordersize)} | Amount: ${formatAssetAmount(props.rowData.baseorder.amount)} | Price: ${formatPrice(props.rowData.baseorder.price)}`,
                type: 'info',
                timestamp: props.rowData.baseorder.timestamp,
            },
            ...safetyOrders.value.map((order, index) => ({
                key: String(order.id ?? index),
                title: `Safety order ${index + 1}`,
                content: getSafetyOrderContent(order),
                type: 'success' as const,
                timestamp: order.timestamp,
            })),
        ]
    }

    return sortedExecutions.value.map((execution, index) => {
        const isBuy = execution.side === 'buy'
        const buyIndex = countExecutionsUntil(
            sortedExecutions.value,
            index,
            (candidate) => candidate.side === 'buy',
        )
        const baseOrderIndex = countExecutionsUntil(
            sortedExecutions.value,
            index,
            (candidate) =>
                candidate.side === 'buy' && candidate.role === 'base_order',
        )
        const sellIndex = countExecutionsUntil(
            sortedExecutions.value,
            index,
            (candidate) => candidate.side === 'sell',
        )
        const recoveryFill = getRecoveryFillDiagnostics(execution)
        return {
            key: `${execution.id ?? index}-${execution.role}-${execution.timestamp}`,
            title: isBuy
                ? getBuyTitle(execution, buyIndex, baseOrderIndex)
                : getSellTitle(execution, sellIndex),
            content: [
                `Order size: ${formatQuoteAmount(execution.ordersize)}`,
                `Amount: ${formatAssetAmount(execution.amount)}`,
                `Price: ${formatPrice(execution.price)}`,
                ...(isBuy &&
                execution.so_percentage !== null &&
                execution.so_percentage !== undefined
                    ? [
                          `${recoveryFill ? 'Trigger P&L' : 'Percentage'}: ${formatPercent(execution.so_percentage)}`,
                      ]
                    : []),
                ...(recoveryFill?.fillDeviationPercent !== null &&
                recoveryFill?.fillDeviationPercent !== undefined
                    ? [
                          `Fill deviation: ${formatPercent(recoveryFill.fillDeviationPercent)}`,
                      ]
                    : []),
            ].join(' | '),
            type: isBuy
                ? execution.role === 'base_order'
                    ? 'info'
                    : 'success'
                : 'warning',
            timestamp: execution.timestamp,
        }
    })
})

const declaredMarkers = computed(() => declarations.value.map(row => ({
    timestamp: row.timestamp, position: 'belowBar' as const, color: BUY_MARKER_COLOR,
    shape: 'arrowUp' as const, text: 'Buy · CSV',
})))
const chartMarkers = computed(() => {
    if (!useExecutionHistory.value) {
        if (declarations.value.length || declarationUnavailable.value) return declaredMarkers.value
        if (!props.rowData.baseorder) return declaredMarkers.value
        return [
            ...declaredMarkers.value,
            {
                timestamp: props.rowData.baseorder.timestamp,
                position: 'belowBar' as const,
                 color: BUY_MARKER_COLOR,
                shape: 'arrowUp' as const,
                text: 'Buy',
             },
            ...safetyOrders.value.map((order) => ({
                timestamp: order.timestamp,
                position: 'belowBar' as const,
                color: BUY_MARKER_COLOR,
                shape: 'arrowUp' as const,
                text: 'Buy',
            })),
        ]
    }

    return [...declaredMarkers.value, ...sortedExecutions.value.map((execution, index) => {
        if (execution.side === 'buy') {
            const baseOrderIndex = countExecutionsUntil(
                sortedExecutions.value,
                index,
                (candidate) =>
                    candidate.side === 'buy' && candidate.role === 'base_order',
            )
            return {
                timestamp: execution.timestamp,
                position: 'belowBar' as const,
                color: BUY_MARKER_COLOR,
                shape: 'arrowUp' as const,
                text:
                    execution.role === 'base_order' && baseOrderIndex > 1
                        ? 'Re-entry'
                        : 'Buy',
            }
        }

        const sellPrice = Number(execution.price)
        const hasExactSellPrice = Number.isFinite(sellPrice) && sellPrice > 0
        return {
            timestamp: execution.timestamp,
            position: hasExactSellPrice
                ? ('atPriceMiddle' as const)
                : ('aboveBar' as const),
            ...(hasExactSellPrice
                ? { price: sellPrice }
                : {}),
            color: SELL_MARKER_COLOR,
            shape: 'arrowDown' as const,
            text: 'Exit',
        }
    })]
})

const chartPriceLines = computed(() => {
    const lines: Array<{
        price: number
        color: string
        lineStyle: 0 | 1 | 2 | 3 | 4
        title: string
    }> = [
        {
            price: Number(props.rowData.tp_price),
            color: TP_LINE_COLOR,
            lineStyle: 0 as const,
            title: 'TP',
        },
    ]

    if (props.rowData.lifecycle_mode === 'accumulation') lines.length = 0

    if (!useExecutionHistory.value) {
        if (!props.rowData.baseorder) return lines
        lines.push({
            price: Number(props.rowData.baseorder.price),
            color: BUY_LINE_COLOR,
            lineStyle: 2 as const,
            title: 'BO',
        })
        safetyOrders.value.forEach((order, index) => {
            lines.push({
                price: Number(order.price),
                color: BUY_LINE_COLOR,
                lineStyle: 2 as const,
                title: `SO${index + 1}`,
            })
        })
        return lines
    }

    sortedExecutions.value.forEach((execution, index) => {
        const price = Number(execution.price)
        if (!Number.isFinite(price) || price <= 0) {
            return
        }
        if (execution.side === 'buy') {
            const buyIndex = countExecutionsUntil(
                sortedExecutions.value,
                index,
                (candidate) => candidate.side === 'buy',
            )
            const baseOrderIndex = countExecutionsUntil(
                sortedExecutions.value,
                index,
                (candidate) =>
                    candidate.side === 'buy' && candidate.role === 'base_order',
            )
            lines.push({
                price,
                color: BUY_LINE_COLOR,
                lineStyle: 2 as const,
                title: getBuyLineTitle(execution, buyIndex, baseOrderIndex),
            })
            return
        }
        lines.push({
            price,
            color: SELL_MARKER_COLOR,
            lineStyle: 3 as const,
            title: `EXIT${countExecutionsUntil(
                sortedExecutions.value,
                index,
                (candidate) => candidate.side === 'sell',
            )}`,
        })
    })
    return lines
})

function countExecutionsUntil(
    executionsToCount: TradeExecutionRow[],
    endIndex: number,
    matcher: (execution: TradeExecutionRow) => boolean,
): number {
    let count = 0
    for (let index = 0; index <= endIndex; index += 1) {
        if (matcher(executionsToCount[index])) {
            count += 1
        }
    }
    return count
}

function getBuyTitle(
    execution: TradeExecutionRow,
    buyIndex: number,
    baseOrderIndex: number,
): string {
    if (execution.role === 'accumulation_buy') {
        return buyIndex === 1 ? 'Initial buy' : `Accumulation buy ${buyIndex - 1}`
    }
    if (execution.role === 'manual_order') {
        // A real manual order, named by its order type — distinguishable
        // from the 'Recorded buy' ledger record and from strategy safety
        // orders.
        const orderType = String(execution.order_type ?? '').trim()
        const typeSuffix = orderType ? ` (${orderType})` : ''
        return `Manual buy${typeSuffix}`
    }
    if (execution.role === 'manual_buy') {
        return 'Recorded buy'
    }
    if (execution.role === 'base_order') {
        return baseOrderIndex <= 1
            ? 'Base order'
            : `Re-entry buy ${baseOrderIndex - 1}`
    }
    const orderCount = Number(execution.order_count)
    if (Number.isFinite(orderCount) && orderCount > 0) {
        return `Safety order ${orderCount}`
    }
    return `Safety order ${Math.max(1, buyIndex - 1)}`
}

 function getSellTitle(execution: TradeExecutionRow, sellIndex: number): string {
     if (execution.role === 'partial_sell') {
         return 'Partial sell'
       }
    return `Exit ${sellIndex}`
}

function getBuyLineTitle(
    execution: TradeExecutionRow,
    buyIndex: number,
    baseOrderIndex: number,
): string {
    if (execution.role === 'accumulation_buy') {
        return buyIndex === 1 ? 'INITIAL' : `ACC${buyIndex - 1}`
    }
    if (execution.role === 'manual_order' || execution.role === 'manual_buy') {
        return 'MANUAL'
    }
    if (execution.role === 'base_order') {
        return baseOrderIndex <= 1 ? 'BO' : `RE${baseOrderIndex - 1}`
    }
    const orderCount = Number(execution.order_count)
    if (Number.isFinite(orderCount) && orderCount > 0) {
        return `SO${orderCount}`
    }
    return `SO${Math.max(1, buyIndex - 1)}`
}

function getSafetyOrderContent(order: OrderData): string {
    return `Order size: ${formatQuoteAmount(order.ordersize)} | Amount: ${formatAssetAmount(order.amount)} | Price: ${formatPrice(order.price)} | Percentage: ${formatPercent(order.so_percentage)}`
}

function getRecoveryFillDiagnostics(execution: TradeExecutionRow): {
    fillDeviationPercent: number | null
} | null {
    if (!execution.metadata_json) {
        return null
    }
    try {
        const metadata = JSON.parse(execution.metadata_json)
        const recoverySo = metadata?.recovery_so
        if (!recoverySo || typeof recoverySo !== 'object') {
            return null
        }
        const fillDeviation = Number(recoverySo.fill_deviation_percent)
        return {
            fillDeviationPercent: Number.isFinite(fillDeviation)
                ? fillDeviation
                : null,
        }
    } catch {
        return null
    }
}

function formatPrice(value: unknown): string {
    const decimals = Math.max(0, Number(props.rowData.precision ?? 0))
    return toNumberOrZero(value).toFixed(decimals)
}

function emitAddOrderManually(): void {
    if (typeof props.onAddOrderManually === 'function') {
        props.onAddOrderManually(props.rowData)
    }
}

let executionHistoryRequest = 0
async function loadExecutions(): Promise<void> {
    const request = ++executionHistoryRequest
    const dealId = props.rowData.deal_id
    executions.value = []
    declarations.value = []
    declarationUnavailable.value = false
    executionHistoryFailed.value = false
    executionHistoryResolved.value = !dealId
    if (!dealId) return
    try {
        const response = await fetchJson<{ result: TradeExecutionRow[]; declared_purchases?: DeclaredPurchase[]; declaration_status?: string }>(
            `/trades/executions/${dealId}`,
        )
        if (request !== executionHistoryRequest || props.rowData.deal_id !== dealId) return
        executions.value = Array.isArray(response.result) ? response.result.filter(row => row.deal_id === dealId) : []
        declarations.value = accumulation && Array.isArray(response.declared_purchases) ? response.declared_purchases.filter(row => row.deal_id === dealId && row.provenance === 'csv_declaration') : []
        declarationUnavailable.value = response.declaration_status === 'unavailable'
        if (declarationUnavailable.value) executionHistoryFailed.value = true
    } catch (_error) {
        if (request !== executionHistoryRequest || props.rowData.deal_id !== dealId) return
        executionHistoryFailed.value = true
    } finally {
        if (request === executionHistoryRequest && props.rowData.deal_id === dealId) executionHistoryResolved.value = true
    }
}

watch([
    () => props.rowData.deal_id,
    () => accumulation?.detail.value?.orders
        ?.filter(order => order.deal_id === props.rowData.deal_id)
        .map(order => `${order.checkpoint_id}:${order.updated_at}`).join('|') ?? '',
], () => { void loadExecutions() }, { immediate: true })

</script>

<style scoped>
.expanded-trade-container { display: grid; gap: 16px; min-width: 0; width: 100%; }
.expanded-trade-layout {
    align-items: stretch;
    flex-wrap: nowrap;
    gap: 16px;
    min-width: 0;
    width: 100%;
}

.expanded-order-card {
    flex: 0 0 340px;
    max-width: 360px;
    min-width: 280px;
}

.expanded-replay-chart {
    align-self: stretch;
    display: flex;
    flex: 1 1 0;
    flex-direction: column;
    min-width: 0;
}

.manual-order-actions {
    display: flex;
    justify-content: flex-end;
    margin-top: 10px;
}

.expanded-manual-limit-monitor,
.expanded-manual-receipt {
    margin-bottom: 12px;
}

.manual-order-actions :deep(.manual-order-button) {
    --n-color: var(--mw-color-primary-soft) !important;
    --n-color-hover: color-mix(
        in srgb,
        var(--mw-color-primary-soft) 84%,
        var(--mw-color-text-primary)
    ) !important;
    --n-color-pressed: color-mix(
        in srgb,
        var(--mw-color-primary-soft) 74%,
        var(--mw-color-text-primary)
    ) !important;
    --n-border: 1px solid var(--mw-color-border-strong) !important;
    --n-border-hover: 1px solid var(--mw-color-primary) !important;
    --n-border-pressed: 1px solid var(--mw-color-primary-strong) !important;
    --n-text-color: var(--mw-color-text-primary) !important;
    --n-text-color-hover: var(--mw-color-text-primary) !important;
    --n-text-color-pressed: var(--mw-color-text-primary) !important;
    font-weight: 450;
}

@media (max-width: 900px) {
    .expanded-trade-layout {
        flex-direction: column;
    }

    .expanded-order-card,
    .expanded-replay-chart {
        flex-basis: auto;
        max-width: none;
        width: 100%;
    }
}
</style>
