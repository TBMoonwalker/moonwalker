import { computed, h, type Ref } from 'vue'
import { NButton } from 'naive-ui/es/button'
import { NDropdown } from 'naive-ui/es/dropdown'
import { NIcon } from 'naive-ui/es/icon'
import { NTag } from 'naive-ui/es/tag'
import { NTooltip } from 'naive-ui/es/tooltip'
import { type DataTableColumns } from 'naive-ui/es/data-table'
import {
    CashOutline,
    EllipsisHorizontal,
    StopCircleOutline,
} from '@vicons/ionicons5'

import AccumulationOrderStatus from '../components/AccumulationOrderStatus.vue'
import type { AccumulationStatus } from '../types/accumulation'
import ManualOrderReceipt from '../components/ManualOrderReceipt.vue'
import OpenTradeExpandedRow from '../components/OpenTradeExpandedRow.vue'
import { fetchJson } from '../api/client'
import { manualOrderReceiptStore } from '../helpers/manualOrderReceipts'
import {
    OPEN_TRADES_MOBILE_COLUMN_KEYS,
    OPEN_TRADES_TABLET_COLUMN_KEYS,
    formatAssetAmount,
    formatFixed,
    resolveTradeTableColumnOrder,
    resolveTradeDateTime,
    shouldShowTradeTableColumn,
    type TradeTableSortState,
} from '../helpers/tradeTable'
import {
    getOpenTradeOpenedAt,
    getSafetyOrderCount,
    getUnsellableMessage,
    isUnsellableRemainder,
    splitTradeSymbol,
    type OpenTradeRow,
    type TimeframeChoice,
} from '../helpers/openTrades'

interface UseOpenTradeColumnsOptions {
    configuredMinTimeframe: Ref<TimeframeChoice>
    globalTradingPaused: Ref<boolean>
    isMobile: Ref<boolean>
    isMissionActionLoading: (
        symbol: string,
        action: 'pause' | 'resume',
    ) => boolean
    isTablet: Ref<boolean>
    missionActionErrors: Record<string, string | null>
    onAddManualBuy: (rowData: OpenTradeRow) => void
    onManualOrderBuy: (rowData: OpenTradeRow) => void
    onManualLimitCancel: (rowData: OpenTradeRow) => void
    onDealSell: (rowData: OpenTradeRow) => void
    onDealStop: (rowData: OpenTradeRow) => void
    onDealDeny: (rowData: OpenTradeRow) => void
    onOpenTradeDetails?: (rowData: OpenTradeRow) => void
    onAccumulationAction?: (rowData: OpenTradeRow, action: string) => void
    accumulationRows?: Ref<AccumulationStatus[]>
    accumulationFresh?: Ref<boolean>
    accumulationIntent?: Ref<{ symbol: string; action: string; id: number } | null>
    onPauseMission: (rowData: OpenTradeRow) => void | Promise<void>
    onResumeMission: (rowData: OpenTradeRow) => void | Promise<void>
    sortState: Ref<TradeTableSortState | null>
    maxSafetyOrders: Ref<number>
    denylistValue: Ref<string | null | undefined>
    dcaDataFresh?: Ref<boolean>
    canRetry?: (row: OpenTradeRow, action: 'manual_sell' | 'manual_buy') => boolean
    isDenied: (symbol: string, denylistValue: string | null | undefined) => boolean
}

const tradeActionButtonStyle = {
    minHeight: '36px',
    minWidth: '48px',
    padding: '0 11px',
}
const OPEN_TRADES_MOBILE_COLUMN_WIDTHS: Record<string, number> = {
    symbol: 104,
    display_profit_percent: 72,
    open_date: 85,
    action: 64,
}
const TPSO_PRICE_PADDING_PERCENT = 0.7
const MIN_TPSO_STATUS_FILL_PERCENT = 3

function clampPercent(value: number): number {
    if (!Number.isFinite(value)) {
        return 0
    }
    return Math.max(0, Math.min(100, value))
}

function resolveRangePercent(value: number, min: number, max: number): number {
    const range = max - min
    if (!Number.isFinite(range) || range <= 0) {
        return 0
    }
    return clampPercent(((value - min) / range) * 100)
}

export function useOpenTradeColumns(options: UseOpenTradeColumnsOptions) {
    function resolveActionError(rowData: OpenTradeRow): string | null {
        return options.missionActionErrors[String(rowData.symbol)] ?? null
    }

    function isBuyBlocked(rowData: OpenTradeRow): boolean {
        return (
            Boolean(rowData.automation_paused) ||
            Boolean(rowData.delisting_warning) ||
            Boolean(rowData.delisting_check_unavailable) ||
            Boolean(options.globalTradingPaused.value)
        )
    }

    function hasArmedManualLimit(rowData: OpenTradeRow): boolean {
        return Boolean(
            String(rowData.manual_limit_order_id ?? '').trim(),
        )
    }

    function renderMenuRow(label: string, hint: string) {
        return h(
            'div',
            { style: 'display:flex; flex-direction:column; gap:2px; padding:2px 0;' },
            [
                h('span', { style: 'font-size:14px;' }, label),
                h(
                    'span',
                    {
                        style: 'font-size:12px; color:var(--mw-color-text-muted);',
                    },
                    hint,
                ),
            ],
        )
    }

    function renderManualLimitSurfaces(
        rowData: OpenTradeRow,
        armed: boolean,
    ): Array<ReturnType<typeof h>> {
        const surfaces: Array<ReturnType<typeof h>> = []
        const [symbol, currency] = splitTradeSymbol(
            String(rowData.symbol ?? '').toLowerCase(),
        )
        const receipts = manualOrderReceiptStore.forSymbol(rowData.symbol)
        for (const receipt of receipts) {
            surfaces.push(
                h(ManualOrderReceipt, {
                    receipt,
                    style: 'margin-top:8px; max-width:340px;',
                    onDismiss: () =>
                        manualOrderReceiptStore.dismiss(
                            receipt.symbol,
                            receipt.operationId,
                        ),
                    onCancelRemainder: () =>
                        options.onManualLimitCancel(rowData),
                    onCheckStatus: () => {
                        void fetchJson<{ armed: boolean }>(
                            `/orders/manual-limit/${encodeURIComponent(symbol)}-${currency}/status`,
                        )
                            .then((status) => {
                                if (!status.armed) {
                                    manualOrderReceiptStore.update(
                                        receipt.symbol,
                                        { state: 'filled' },
                                    )
                                }
                            })
                            .catch(() => undefined)
                    },
                }),
            )
        }
        if (armed && receipts.length === 0) {
            // Derived armed indicator: persisted state, survives reload and
            // restart (design P2-d). Filled/reserved figures arrive through
            // the receipt once the order was submitted from this session.
            surfaces.push(
                h(
                    'div',
                    {
                        style: 'margin-top:8px; max-width:340px; display:flex; flex-direction:column; gap:6px; font-size:12px; color:var(--mw-color-text-secondary);',
                        'aria-live': 'polite',
                    },
                    [
                        h(
                            'span',
                            {},
                            `Monitoring manual limit${rowData.manual_limit_order_price ? ` @ ${formatFixed(Number(rowData.manual_limit_order_price), rowData.precision ?? 8)}` : ''} · quote reserved`,
                        ),
                        h(
                            NButton,
                            {
                                size: 'tiny',
                                style: 'min-height:32px;',
                                onClick: () => options.onManualLimitCancel(rowData),
                            },
                            { default: () => 'Cancel remainder' },
                        ),
                    ],
                ),
            )
        }
        return surfaces
    }

    function renderOverflowActions(rowData: OpenTradeRow) {
        const automationAction = rowData.automation_paused ? 'resume' : 'pause'
        const armed = hasArmedManualLimit(rowData)
        const overflowOptions = [
            {
                key: automationAction,
                label: rowData.automation_paused
                    ? 'Resume automation'
                    : 'Pause automation',
                disabled: options.isMissionActionLoading(
                    rowData.symbol,
                    automationAction,
                ) || options.dcaDataFresh?.value === false,
            },
            {
                key: 'manual-order',
                label: renderMenuRow('Manual buy', 'places a real order'),
                disabled: isBuyBlocked(rowData) || options.dcaDataFresh?.value === false,
            },
            {
                key: 'manual-buy',
                label: renderMenuRow('Record buy', 'ledger only, no order'),
                disabled: isBuyBlocked(rowData) || options.dcaDataFresh?.value === false,
            },
            ...(armed
                ? [
                      {
                          key: 'manual-limit-cancel',
                          label: renderMenuRow(
                              'Cancel remainder',
                              'cancel the armed manual limit',
                          ),
                          disabled: options.dcaDataFresh?.value === false,
                      },
                  ]
                : []),
              {
                key: 'deny',
                label: 'Deny from new entries',
                disabled: options.dcaDataFresh?.value === false,
              },
          ]
        if (options.isMobile.value) {
            overflowOptions.unshift({
                key: 'stop',
                label: 'Stop trade',
                disabled: options.dcaDataFresh?.value === false,
             })
          }
        return h(
            NDropdown,
            {
                trigger: 'click',
                options: overflowOptions,
                 onSelect: (key: string | number) => {
                     if (key === 'stop') {
                         options.onDealStop(rowData)
                         return
                      }
                     if (key === 'deny') {
                         options.onDealDeny(rowData)
                         return
                      }
                     if (key === 'resume') {
                        void options.onResumeMission(rowData)
                        return
                    }
                    if (key === 'pause') {
                        void options.onPauseMission(rowData)
                        return
                    }
                    if (key === 'manual-order') {
                        options.onManualOrderBuy(rowData)
                        return
                    }
                    if (key === 'manual-limit-cancel') {
                        options.onManualLimitCancel(rowData)
                        return
                    }
                    if (key === 'manual-buy') {
                        options.onAddManualBuy(rowData)
                        return
                    }
                },
            },
            {
                default: () =>
                    h(
                        NButton,
                        {
                            class: 'trade-action-button trade-action-more',
                            'aria-label': 'More trade actions',
                            size: 'medium',
                            ghost: true,
                            style: tradeActionButtonStyle,
                        },
                        {
                            icon: () =>
                                h(
                                    NIcon,
                                    { size: 18 },
                                    {
                                        default: () => h(EllipsisHorizontal),
                                    },
                                ),
                            default: () =>
                                h(
                                    'span',
                                    { class: 'trade-action-label' },
                                    'More',
                                ),
                        },
                    ),
            },
        )
    }

    function getDisplayedProfit(rowData: OpenTradeRow): number {
        return Number(rowData.display_profit ?? rowData.profit ?? 0)
    }

    function getDisplayedProfitPercent(rowData: OpenTradeRow): number {
        return Number(
            rowData.display_profit_percent ?? rowData.profit_percent ?? 0,
        )
    }

    function rowClasses(row: OpenTradeRow): string {
        if (Math.sign(getDisplayedProfitPercent(row)) >= 0) {
            return 'green'
        }
        return 'red'
    }

     function renderCellStack(
        main: string,
        secondary?: string,
        mainClass = 'trade-cell-main',
    ) {
        return h('div', { class: 'trade-cell-stack' }, [
            h('span', { class: mainClass }, main),
            secondary
                ? h('span', { class: 'trade-cell-sub' }, secondary)
                : null,
        ])
    }

     function renderSymbolCell(rowData: OpenTradeRow, index: number) {
        const [symbol, currency] = splitTradeSymbol(rowData.symbol)
        const tags = []
        if (rowData.automation_paused) {
            tags.push(
                h(
                    NTag,
                    {
                        size: 'small',
                        bordered: false,
                        type: 'warning',
                    },
                    { default: () => 'Automation paused' },
                ),
            )
        }
        if (rowData.delisting_warning) {
            tags.push(
                h(
                    NTooltip,
                      {},
                      {
                        trigger: () =>
                             h(
                                 NTag,
                                   {
                                    size: 'small',
                                    bordered: false,
                                    type: 'error',
                                  },
                                   { default: () => 'Delisting risk' },
                              ),
                        default: () =>
                             rowData.delisting_at
                                    ? `Scheduled for delisting at ${rowData.delisting_at}`
                                    : 'The exchange marks this market inactive',
                      },
                   ),
               )
           }
        if (options.isDenied(rowData.symbol, options.denylistValue.value)) {
            tags.push(
                h(
                    NTag,
                      {
                        size: 'small',
                        bordered: false,
                        type: 'info',
                       },
                       { default: () => 'Denylisted' },
                   ),
               )
           }
        return h('div', { class: 'trade-symbol-cell' }, [
            h('span', { class: 'trade-symbol-main' }, `${symbol}/${currency}`),
            h('div', { class: 'trade-symbol-meta' }, [
                h('span', { class: 'trade-cell-sub' }, `#${index + 1}`),
                tags.length
                    ? h('div', { class: 'trade-cell-tags' }, tags)
                    : null,
            ]),
        ])
    }

    function renderTpSoCell(rowData: OpenTradeRow) {
        const safetyOrderCount = getSafetyOrderCount(rowData)
        const maxSafetyOrders = Math.max(
            safetyOrderCount,
            Math.trunc(Number(options.maxSafetyOrders.value) || 0),
        )
        const avgPrice = Number(rowData.avg_price)
        const tpPrice = Number(rowData.tp_price)
        const currentPrice = Number(rowData.current_price)
        const hasPriceStatus =
            avgPrice > 0 && tpPrice > 0 && currentPrice > 0
        const minPrice =
            avgPrice - (avgPrice / 100) * TPSO_PRICE_PADDING_PERCENT
        const maxPrice =
            tpPrice + (tpPrice / 100) * TPSO_PRICE_PADDING_PERCENT
        const avgPercent = resolveRangePercent(avgPrice, minPrice, maxPrice)
        const currentPercent = resolveRangePercent(
            currentPrice,
            minPrice,
            maxPrice,
        )
        const fillStart = hasPriceStatus
            ? Math.min(avgPercent, currentPercent)
            : 0
        const fillWidth = hasPriceStatus
            ? Math.max(
                  Math.abs(currentPercent - avgPercent),
                  MIN_TPSO_STATUS_FILL_PERCENT,
              )
            : 0
        const toneClass = !hasPriceStatus
            ? 'is-idle'
            : getDisplayedProfitPercent(rowData) < 0
              ? 'is-negative'
              : 'is-active'
        const label = maxSafetyOrders
            ? `SO ${safetyOrderCount} / ${maxSafetyOrders}`
            : `SO ${safetyOrderCount}`

        return h('div', { class: ['trade-tpso-cell', toneClass] }, [
            h('div', { class: 'trade-tpso-track' }, [
                h('span', {
                    class: 'trade-tpso-fill',
                    style: {
                        left: `${fillStart}%`,
                        width: `${fillWidth}%`,
                    },
                }),
            ]),
            h('span', { class: 'trade-progress-label' }, label),
        ])
    }

    function columnsTrades(): DataTableColumns<OpenTradeRow> {
        const columns: DataTableColumns<OpenTradeRow> = [
            {
                type: 'expand',
                width: 0,
                minWidth: 0,
                maxWidth: 0,
                className: 'trade-hidden-expand-cell',
                expandable: (rowData) => rowData.symbol != '',
                renderExpand: (rowData) =>
                    h(OpenTradeExpandedRow, {
                        rowData,
                        minTimeframe: options.configuredMinTimeframe.value,
                        onAddOrderManually: () => options.onAddManualBuy(rowData),
                        manualActionDisabled: options.dcaDataFresh?.value === false,
                        accumulationIntent: options.accumulationIntent?.value?.symbol === rowData.symbol ? options.accumulationIntent.value : null,
                    }),
            },
            {
                title: 'Symbol',
                key: 'symbol',
                render: (rowData, index) => renderSymbolCell(rowData, index),
                sorter: true,
                sortOrder: resolveTradeTableColumnOrder(
                    options.sortState.value,
                    'symbol',
                ),
            },
            {
                title: 'Cost',
                key: 'cost',
                render: (rowData) => {
                    const [symbol, currency] = splitTradeSymbol(rowData.symbol)
                    const amount = `${formatAssetAmount(rowData.amount)} ${symbol}`
                    const cost = `${formatFixed(rowData.cost)} ${currency}`
                    return renderCellStack(amount, cost)
                },
                sorter: true,
                sortOrder: resolveTradeTableColumnOrder(
                    options.sortState.value,
                    'cost',
                ),
            },
            {
                title: 'PNL',
                key: 'display_profit_percent',
                render: (rowData) => {
                    if (rowData.lifecycle_mode === 'accumulation') return 'See trade details'
                    const [, currency] = splitTradeSymbol(rowData.symbol)
                    const profitPercent =
                        `${formatFixed(getDisplayedProfitPercent(rowData))}%`
                    const pnl = `${formatFixed(getDisplayedProfit(rowData))} ${currency}`
                    return renderCellStack(
                        profitPercent,
                        pnl,
                        'trade-cell-main profit',
                    )
                },
                sorter: true,
                sortOrder: resolveTradeTableColumnOrder(
                    options.sortState.value,
                    'display_profit_percent',
                ),
            },
            {
                title: 'Order status',
                key: 'so_count',
                render: (rowData) => rowData.lifecycle_mode === 'accumulation' ? h(AccumulationOrderStatus, { status: options.accumulationRows?.value.find(row => row.symbol === rowData.symbol), fresh: options.accumulationFresh?.value ?? false }) : renderTpSoCell(rowData),
                align: 'center',
                sorter: true,
                sortOrder: resolveTradeTableColumnOrder(
                    options.sortState.value,
                    'so_count',
                ),
            },
            {
                title: 'Action',
                key: 'action',
                render: (rowData) => {
                    if (rowData.lifecycle_mode === 'accumulation') {
                        const registration = options.accumulationRows?.value.find(row => row.symbol === rowData.symbol)
                        const paused = registration ? registration.explicitly_paused : rowData.automation_paused
                        const act = (action: string) => options.onAccumulationAction?.(rowData, action)
                        return h('div', { class: 'trade-row-actions' }, [
                            h(NButton, {
                                class: 'trade-action-button trade-action-sell', size: 'medium', ghost: true, type: 'primary',
                                style: tradeActionButtonStyle, 'aria-label': `Sell ${rowData.symbol}`,
                                onClick: (event: MouseEvent) => { event.stopPropagation(); act(registration?.state === 'closing' ? 'retry_close' : 'close') },
                            }, { icon: () => h(NIcon, { size: 18 }, () => h(CashOutline)), default: () => h('span', { class: 'trade-action-label' }, 'Sell') }),
                            h(NDropdown, {
                                trigger: 'click',
                                options: [
                                    { key: 'details', label: 'Trade details' },
                                    ...(registration?.state === 'closing' ? [{ key: 'archive_dust', label: 'Archive remaining dust' }] : []),
                                    { key: paused ? 'resume' : 'pause', label: paused ? 'Resume automation' : 'Pause automation' },
                                    { key: 'sell_partial', label: 'Sell part' },
                                    { key: 'adjust_inventory', label: 'Inventory correction' },
                                ],
                                onSelect: (key: string) => key === 'details' ? options.onOpenTradeDetails?.(rowData) : act(key),
                            }, { default: () => h(NButton, {
                                class: 'trade-action-button trade-action-more', 'aria-label': 'More trade actions',
                                size: 'medium', ghost: true, style: tradeActionButtonStyle,
                            }, { icon: () => h(NIcon, { size: 18 }, () => h(EllipsisHorizontal)), default: () => h('span', { class: 'trade-action-label' }, 'More') }) }),
                        ])
                    }
                    if (isUnsellableRemainder(rowData)) {
                        return [
                            h(NTooltip, {}, {
                                trigger: () =>
                                    h(
                                        NButton,
                                        {
                                            class: 'trade-action-button trade-action-stop',
                                            'aria-label':
                                                'Stop unsellable trade',
                                            type: 'error',
                                            size: 'medium',
                                            ghost: true,
                                            style: tradeActionButtonStyle,
                                            disabled: options.dcaDataFresh?.value === false,
                                            onClick: () =>
                                                options.onDealStop(rowData),
                                        },
                                        {
                                            icon: () =>
                                                h(
                                                    NIcon,
                                                    { size: 18 },
                                                    {
                                                        default: () =>
                                                            h(StopCircleOutline),
                                                    },
                                                ),
                                            default: () =>
                                                h(
                                                    'span',
                                                    {
                                                        class: 'trade-action-label',
                                                    },
                                                    'Stop',
                                                ),
                                        },
                                    ),
                                default: () => getUnsellableMessage(rowData),
                            }),
                        ]
                    }
                    const actionError = resolveActionError(rowData)
                    const manualLimitArmed = hasArmedManualLimit(rowData)
                    const sellAction = h(
                        NTooltip,
                        manualLimitArmed
                            ? { trigger: 'hover', placement: 'top' }
                            : {},
                        {
                            trigger: () =>
                                h(
                                    NButton,
                                    {
                                        class: 'trade-action-button trade-action-sell',
                                        'aria-label': manualLimitArmed
                                            ? `Sell blocked: cancel armed manual limit first`
                                            : `Sell ${rowData.symbol}`,
                                        primary: true,
                                        size: 'medium',
                                        ghost: true,
                                        color: '#2E7D5B',
                                        style: tradeActionButtonStyle,
                                        disabled:
                                            (options.dcaDataFresh?.value === false &&
                                                !options.canRetry?.(rowData, 'manual_sell')) ||
                                            manualLimitArmed,
                                        onClick: () => options.onDealSell(rowData),
                                    },
                                    {
                                        icon: () =>
                                            h(
                                                NIcon,
                                                { size: 18 },
                                                { default: () => h(CashOutline) },
                                            ),
                                        default: () =>
                                            h(
                                                'span',
                                                { class: 'trade-action-label' },
                                                'Sell',
                                            ),
                                    },
                                ),
                            default: manualLimitArmed
                                ? () => 'Cancel armed manual limit first'
                                : undefined,
                        },
                    )
                    const stopAction = h(
                        NButton,
                        {
                            class: 'trade-action-button trade-action-stop',
                            'aria-label': manualLimitArmed
                                ? 'Stop blocked: cancel armed manual limit first'
                                : `Stop ${rowData.symbol}`,
                            type: 'error',
                            size: 'medium',
                            ghost: true,
                            style: tradeActionButtonStyle,
                            disabled:
                                options.dcaDataFresh?.value === false ||
                                manualLimitArmed,
                            onClick: () => options.onDealStop(rowData),
                        },
                        {
                            icon: () =>
                                h(
                                    NIcon,
                                    { size: 18 },
                                    {
                                        default: () => h(StopCircleOutline),
                                    },
                                ),
                            default: () =>
                                h(
                                    'span',
                                    { class: 'trade-action-label' },
                                    'Stop',
                                ),
                        },
                    )
                    const compactActions = h(
                        'div',
                        { class: 'trade-row-actions' },
                        options.isMobile.value
                            ? [sellAction, renderOverflowActions(rowData)]
                            : [
                                  sellAction,
                                  stopAction,
                                  renderOverflowActions(rowData),
                              ],
                    )
                    const manualLimitSurfaces = renderManualLimitSurfaces(
                        rowData,
                        manualLimitArmed,
                    )
                    return [
                        compactActions,
                        actionError
                            ? h(
                                  'div',
                                  {
                                      style: 'margin-top:8px; max-width:220px; font-size:12px; color:var(--mw-color-error); text-wrap:pretty;',
                                  },
                                  actionError,
                              )
                            : null,
                        ...manualLimitSurfaces,
                    ]
                },
                align: 'center',
            },
            {
                title: options.isMobile.value ? 'Open' : 'Opened',
                key: 'open_date',
                align: 'center',
                render: (rowData) => {
                    const { date, time } = resolveTradeDateTime(
                        getOpenTradeOpenedAt(rowData),
                    )
                    return renderCellStack(date, time)
                },
                sorter: true,
                sortOrder: resolveTradeTableColumnOrder(
                    options.sortState.value,
                    'open_date',
                ),
            },
        ]

        if (options.isMobile.value) {
            return columns.flatMap((column) => {
                if (!('key' in column)) {
                    return []
                }
                if (
                    !shouldShowTradeTableColumn(
                        column.key,
                        OPEN_TRADES_MOBILE_COLUMN_KEYS,
                    )
                ) {
                    return []
                }
                const mobileWidth =
                    OPEN_TRADES_MOBILE_COLUMN_WIDTHS[String(column.key)]
                return [
                    mobileWidth
                        ? {
                              ...column,
                              width: mobileWidth,
                              minWidth: mobileWidth,
                              maxWidth: mobileWidth,
                          }
                        : column,
                ]
            })
        }

        if (options.isTablet.value) {
            return columns.filter((column) => {
                if (!('key' in column)) {
                    return true
                }
                return shouldShowTradeTableColumn(
                    column.key,
                    OPEN_TRADES_TABLET_COLUMN_KEYS,
                )
            })
        }

        return columns
    }

    const columnsOpenTrades = computed(() => columnsTrades())

    return {
        columnsOpenTrades,
        rowClasses,
    }
}
