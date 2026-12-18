// The open-trade row projection: the single normalization basis the row
// feed and the post-recovery snapshot proof share. Extracted from the
// trades store so the dialog's authoritative-snapshot gate and the feed
// cannot drift in how a raw server row becomes an OpenTradeRow.

function isFloat(val: any): boolean {
  return typeof val === 'number' && Number.isFinite(val) && !Number.isInteger(val)
}

export function decimalDigits(value: any, fallback = 0): number {
  if (!isFloat(value)) {
    return fallback
  }
  const [mantissa, exponent] = value.toString().split('e')
  if (exponent === undefined) {
    const fractional = mantissa.split('.')[1]
    return fractional ? fractional.length : fallback
  }
  // Exponent notation (for example 1e-7): the decimal digit count is the
  // mantissa's fractional digits shifted by the negative exponent.
  const mantissaFractional = mantissa.split('.')[1] ?? ''
  return Math.max(0, -parseInt(exponent, 10) + mantissaFractional.length)
}

export function normalizeOpenTradeRow(val: any) {
  const amountPrecision = decimalDigits(val.amount)
  const costPrecision = decimalDigits(val.cost)
  const tpPrecision = decimalDigits(val.tp_price)
  const avgPrecision = decimalDigits(val.avg_price)
  const currentPrecision = decimalDigits(val.current_price)

  return {
    ...val,
    cost: Number(val.cost ?? 0).toFixed(costPrecision),
    profit: Number(val.profit ?? 0).toFixed(2),
    amount: Number(val.amount ?? 0).toFixed(amountPrecision),
    current_price: Number(val.current_price ?? 0).toFixed(currentPrecision),
    tp_price: Number(val.tp_price ?? 0).toFixed(tpPrecision),
    avg_price: Number(val.avg_price ?? 0).toFixed(avgPrecision),
    so_count: Array.isArray(val.safetyorders) ? val.safetyorders.length : Number(val.so_count ?? 0),
    key: Number(val.id ?? 0),
    open_date: String(val.open_date ?? ''),
    deal_id: val.deal_id ?? null,
     lifecycle_mode: val.lifecycle_mode ?? null,
     exposure_state: val.exposure_state ?? null,
     automation_paused: Boolean(val.automation_paused ?? false),
     automation_paused_at: val.automation_paused_at ?? null,
     automation_pause_source: val.automation_pause_source ?? null,
    dca_sizing_mode: val.dca_sizing_mode ?? 'legacy_factors',
    dca_reference_price: Number(val.dca_reference_price ?? 0),
    dca_reference_atr_percent: Number(
      val.dca_reference_atr_percent ?? 0
    ),
    dca_next_trigger_price: Number(val.dca_next_trigger_price ?? 0),
    dca_last_decision_json: val.dca_last_decision_json ?? null,
    execution_history_complete: Boolean(val.execution_history_complete ?? true),
    safetyorder: Array.isArray(val.safetyorders) ? val.safetyorders : [],
    precision: currentPrecision,
    unsellable_amount: Number(val.unsellable_amount ?? 0),
    unsellable_reason: val.unsellable_reason ?? null,
    unsellable_min_notional:
      val.unsellable_min_notional === null || val.unsellable_min_notional === undefined
        ? null
        : Number(val.unsellable_min_notional),
    unsellable_estimated_notional:
      val.unsellable_estimated_notional === null || val.unsellable_estimated_notional === undefined
        ? null
        : Number(val.unsellable_estimated_notional),
    unsellable_since: val.unsellable_since ?? null,
     display_profit: Number(val.display_profit ?? Number(val.profit ?? 0)),
     display_profit_percent: Number(
       val.display_profit_percent ?? Number(val.profit_percent ?? 0)
     ),
    }
}
