export type AccumulationAction = 'pause' | 'resume' | 'close' | 'retry_close' | 'archive_dust' | 'sell_partial' | 'reactivate' | 'retry_entry' | 'correct_import' | 'abandon_entry' | 'switch_strategy' | 'repair_order' | 'retire_command' | 'rebind_account' | 'adjust_inventory' | 'declare_ownership' | 'acknowledge_settlement' | 'restore_inventory' | 'reconcile_custody' | 'set_custody_tolerance' | 'attest_custody_key_scope' | 'acknowledge_custody_cross_check'

export interface AccumulationOperation {
  operation_id: string
  action: string
  status: string
  result_state: string
  result_revision: number
  reason: string | null
  created_at?: string
  adjustment?: { direction: 'add' | 'remove'; quantity: string; note: string; before_quantity: string; after_quantity: string; before_cost: string | null; after_cost: string | null }
  declared_off_exchange_base?: string | null
  dust_tolerance?: string | null
}

export interface AccumulationStatus {
  wait_condition?: AccumulationWaitCondition | null
  account_matches?: boolean | null
  activation_id: string
  symbol: string
  state: string
  explicitly_paused: boolean
  revision: number
  reason: string | null
  runtime_wait_reason: string | null
  observations_initialized: boolean
  strategy_version_id: number | null
  strategy_slug: string | null
  strategy_version: number | null
  inventory_restore_required?: boolean
  holding_integrity: 'unlinked' | 'owned' | 'invalid'
  custody?: AccumulationCustody | AccumulationCustodyDisabled | null
  holding: null | {
    deal_id: string | null
    net_quantity: string | null
    remaining_cost: string | null
    contributed_quote: string | null
    disposal_proceeds: string | null
    basis_provenance: string | null
    execution_history_complete: boolean
    fees: null | { totals: Record<string, string>; pending_reports: number }
  }
}

export interface AccumulationCustody {
  venue: string
  state: 'none' | 'active' | 'returning' | 'dust_pending'
  // The row revision this view was taken from; review-based custody
  // commands send it back and are rejected if the row moved on.
  revision: number
  latched: boolean
  off_exchange_base: string | null
  custody_fee_base: string | null
  dust_tolerance: string | null
  dust_tolerance_source: 'derived' | 'operator'
  key_scope_attested: boolean
  latched_since_ms: number | null
  cross_check: 'venue_surplus' | 'venue_deficit' | null
  cross_check_ms: number | null
  cross_check_acknowledged_ms?: number | null
  disabled?: 'dry_run'
}

/** The dry-run status surface: no row exists, detection is off by design. */
export interface AccumulationCustodyDisabled {
  disabled: 'dry_run'
}

export interface AccumulationCustodyMovement {
  movement_id: string
  txid: string | null
  direction: 'in' | 'out' | null
  status: string | null
  amount: string | null
  fee: string | null
  internal: boolean
  counted: boolean
  cleared: boolean
  reconciliation: boolean
  observed_ms: number | null
}

export interface AccumulationDetail extends AccumulationStatus {
  custody_movements?: AccumulationCustodyMovement[]
  older_custody_movements?: boolean
  quarantined_orders?: Array<{ placement_operation_id: string; side: 'buy' | 'sell'; has_lookup_identity: boolean }>
  settled_commands?: AccumulationOperation[]
  quarantined_commands?: AccumulationOperation[]
  close_predecessor?: AccumulationOperation | null
  portfolio?: AccumulationPortfolio
  orders?: AccumulationOrderCheckpoint[]
  older_orders_available?: boolean
  entry: null | (AccumulationOperation & {
    source: 'asap' | 'csv' | null
    declaration_invalid: boolean
    declaration: null | {
      net_quantity: string
      acquisition_cost: string
      row_count: number
      historical_fees_known: boolean
      fees?: Record<string, string>
      fee_values_known?: boolean
    }
  })
  operations: AccumulationOperation[]
  older_operations_available: boolean
}

export interface AccumulationCommand {
  symbol: string
  action: AccumulationAction
  operation_id: string
  expected_revision: number
  previous_operation_id?: string
  quantity?: string
  off_exchange_base?: string
  dust_tolerance?: string
  // The custody row revision the operator reviewed (reconcile, tolerance
  // and the cross-check acknowledgment are review-based).
  custody_revision?: number
  // The exact mismatch the acknowledgment confirms.
  cross_check?: 'venue_surplus' | 'venue_deficit'
  cross_check_ms?: number
  csv_content?: string
  target_version_id?: number
  placement_operation_id?: string
  direction?: 'add' | 'remove'
  acquisition_cost?: string | null
  confirmation?: string
  note?: string
}

export interface AccumulationCommandResult {
  operation: {
    operation_id: string
    activation_id: string
    status: string
    state: string
    revision: number
    reason: string | null
  }
}

export interface AccumulationPage {
  stream_available?: boolean
  activations: AccumulationStatus[]
  next_after: string | null
  portfolio?: AccumulationPortfolio
}

export interface AccumulationPortfolio {
  holding_count: number
  unverified_holding_count: number
  valuation_available: false
  by_quote: Array<{ quote: string; holding_count: number; known_remaining_cost: string; remaining_cost: string | null; unknown_cost_count: number }>
}

export interface AccumulationWaitCondition {
  reason: string
  timeframe: string
  observed_close_ms: number
  observed_price: string
  price_basis?: 'ask'
  next_close_ms: number
  levels: AccumulationPriceLevel[]
  strategy_conditions?: AccumulationConditionNode
  indicative?: { level: AccumulationPriceLevel; conditions_match: boolean }
}

export interface AccumulationConditionNode {
  label: string
  kind: string
  matched: boolean | null
  children?: AccumulationConditionNode[]
  comparison?: string
  value1?: { label: string; value: number | null }
  value2?: { label: string; value: number | null }
}

export interface AccumulationPriceLevel {
  kind: string
  direction: 'below' | 'at_or_below' | 'at_or_above'
  target_price: string
  change_percent: string
}

export interface AccumulationOrderCheckpoint {
  checkpoint_id: number
  placement_operation_id?: string
  deal_id: string | null
  side: 'buy' | 'sell'
  filled_quantity: string | null
  quote_cost: string | null
  fees: Record<string, string> | null
  fees_complete: boolean
  terminal: boolean
  updated_at: string
  inventory_at_update: null | {
    net_quantity: string | null
    remaining_cost: string | null
    contributed_quote: string | null
    disposal_proceeds: string | null
    fees: Record<string, string> | null
    pending_fee_reports: number
    basis_provenance: string
  }
}

export interface AccumulationParameters {
  timeframe: string
  peak_length: number
  atr_length: number
  entry_atr: string
  spacing_atr: string
  recovery_atr: string
  min_fraction: string
  slope: string
  max_fraction: string
}

export interface AccumulationStrategy {
  id: number
  slug: string
  name: string
  version: number
  parameters: AccumulationParameters
  required_history_candles: number
}

export interface AccumulationStrategyPage {
  versions: AccumulationStrategy[]
  next_after_id: number | null
  defaults: AccumulationParameters
  timeframes: string[]
}
