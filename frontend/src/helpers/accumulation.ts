import type { AccumulationAction, AccumulationDetail } from '../types/accumulation'

/** Keep reviewed strategy assignments and their retries in trade-mode configuration. */
export function isAccumulationStrategyChange(command: { action: string; target_version_id?: number }): boolean {
  return command.action === 'switch_strategy' || command.target_version_id !== undefined
}

export const accumulationActionLabels: Record<AccumulationAction, string> = {
  pause: 'Pause accumulation', resume: 'Resume accumulation', close: 'Close holding',
  archive_dust: 'Archive remaining dust',
  retry_close: 'Retry remaining sale', sell_partial: 'Sell part', reactivate: 'Reactivate',
  retry_entry: 'Retry entry check', correct_import: 'Correct CSV', abandon_entry: 'Abandon entry',
  switch_strategy: 'Switch strategy',
  repair_order: 'Reconcile restored order',
  retire_command: 'Retire interrupted command',
  rebind_account: 'Revalidate rotated API key',
  adjust_inventory: 'Correct managed inventory',
  restore_inventory: 'Restore recorded inventory link',
  acknowledge_settlement: 'Acknowledge recorded sale settlement',
  declare_ownership: 'Declare ownership under changed credentials',
  reconcile_custody: 'Reconcile custody ledger',
  set_custody_tolerance: 'Set custody tolerance',
  attest_custody_key_scope: 'Attest exchange key scope',
  acknowledge_custody_cross_check: 'Acknowledge cross-check mismatch',
}

export function accumulationActions(row: AccumulationDetail): AccumulationAction[] {
  if (row.explicitly_paused && row.observations_initialized && row.account_matches !== false &&
      (row.holding_integrity === 'invalid' || row.inventory_restore_required === true) &&
      ['paused', 'blocked', 'closing'].includes(row.state)) return ['restore_inventory']
  if (row.settled_commands?.length && row.explicitly_paused) return ['acknowledge_settlement']
  if (row.account_matches === false) return row.holding_integrity !== 'invalid'
    ? [...(row.quarantined_orders?.some(order => order.has_lookup_identity) ? ['repair_order' as const] : []), 'rebind_account', 'declare_ownership'] : []
  if (row.quarantined_orders?.length) {
    return row.holding_integrity !== 'invalid' && row.explicitly_paused && row.quarantined_orders.some(order => order.has_lookup_identity) ? ['repair_order'] : []
  }
  if (row.quarantined_commands?.length) {
    return row.holding_integrity !== 'invalid' && row.explicitly_paused ? ['retire_command'] : []
  }
  const actions = regularActions(row)
  return actions
}

export function accumulationClosePredecessor(row: AccumulationDetail) {
  if (row.state !== 'closing') return undefined
  return [row.close_predecessor, ...row.operations].find(operation => operation &&
    ['close', 'retry_close'].includes(operation.action) && operation.result_revision === row.revision &&
    (['pending', 'reconciled'].includes(operation.status) ||
      (operation.status === 'cancelled' && operation.reason === 'restore_intent_retired')))
}

function regularActions(row: AccumulationDetail): AccumulationAction[] {
  if (row.holding_integrity === 'invalid') return []
  const pending = row.operations.find((operation) => operation.status === 'pending')
  if (!row.observations_initialized) {
    const entry = row.entry
    if (!entry || !['validating', 'paused', 'stopped'].includes(row.state) ||
      (!['pending', 'cancelled'].includes(entry.status) && !(entry.action === 'abandon_entry' && entry.status === 'applied'))) return []
    return [
      ...(!entry.declaration_invalid ? ['retry_entry' as const] : []),
      ...((entry.source === 'csv' || (row.state === 'stopped' && entry.declaration_invalid)) ? ['correct_import' as const] : []),
      ...(row.state !== 'stopped' ? ['abandon_entry' as const] : []),
    ]
  }
  if (row.state === 'closing') {
    const actions: AccumulationAction[] = []
    const previous = accumulationClosePredecessor(row)
    if (previous) {
      actions.push('retry_close')
      if (row.holding && row.holding_integrity === 'owned' &&
        row.holding.execution_history_complete && row.holding.fees?.pending_reports === 0 &&
        ['pending', 'reconciled'].includes(previous.status)) actions.push('archive_dust')
    }
    actions.push(...custodyRecoveryActions(row))
    return actions
  }
  if (row.state === 'selling_partial') {
    // The backend admits the review-based custody commands beside a pending
    // partial sale (they mutate only the custody row and never authorize a
    // sale; the pending sale's preflight re-checks the latch before
    // submission). The dashboard offers the same controls here, not only in
    // the closing branch.
    return custodyRecoveryActions(row)
  }
  if (pending) return []
  if (row.state === 'stopped' && !row.holding) return ['reactivate']
  if (!['enabled', 'paused', 'blocked'].includes(row.state)) return []
  const actions: AccumulationAction[] = row.state === 'paused' ? ['resume'] : ['pause']
  if (row.state !== 'blocked') actions.push('switch_strategy')
  if (!row.holding && row.holding_integrity === 'unlinked' && row.inventory_restore_required !== true) actions.push('close')
  if (row.holding) {
    if (row.state === 'paused' && row.explicitly_paused) actions.push('adjust_inventory')
    if (row.state !== 'blocked') actions.push('sell_partial')
    actions.push('close')
  }
  const custody = row.custody && 'latched' in row.custody ? row.custody : null
  if (custody) {
    if (custody.latched || custody.cross_check !== null) actions.push('reconcile_custody')
    if (custody.cross_check !== null) actions.push('acknowledge_custody_cross_check')
    if (!custody.key_scope_attested) actions.push('attest_custody_key_scope')
    actions.push('set_custody_tolerance')
  }
  return actions
}

/** The latch-release controls beside an in-flight close or partial sale:
 * they mutate only the custody row and never authorize a sale - the
 * sale's own preflight re-checks the latch before submission. */
function custodyRecoveryActions(row: AccumulationDetail): AccumulationAction[] {
  const custody = row.custody && 'latched' in row.custody ? row.custody : null
  if (!custody) return []
  const actions: AccumulationAction[] = []
  if (custody.latched || custody.cross_check !== null) actions.push('reconcile_custody')
  if (custody.cross_check !== null) actions.push('acknowledge_custody_cross_check')
  actions.push('set_custody_tolerance')
  return actions
}

export function accumulationActionCopy(action: AccumulationAction, symbol: string): string {
  const copy: Record<AccumulationAction, string> = {
    pause: 'Block new buys and settle any outstanding purchase.',
    resume: 'Revalidate the current strategy and allow new accumulation buys.',
    close: 'Block new buys and sell the managed quantity. Any unsellable remainder stays recorded in Closing.',
    archive_dust: 'Move only the unsellable remainder to Unsellable trades, preserving its exact quantity, cost and history. No coins are sold and no proceeds or loss are invented. The registration stops; you can explicitly reactivate it afterward. Sellable inventory and unsettled orders cannot be archived.',
    retry_close: 'Retry selling the remaining managed quantity after the previous sale is reconciled. No coins will be bought to meet a minimum.',
    sell_partial: 'Sell only the entered base-asset quantity. The remaining holding stays managed.',
    reactivate: 'Revalidate this stopped registration and allow new buys with its pinned strategy.',
    retry_entry: 'Recheck exchange access, inventory ownership, the strategy and market history. If all checks pass, enable strategy-driven buying. This check does not submit an order.',
    correct_import: 'Replace the staged declaration. It stays paused until you explicitly validate it.',
    abandon_entry: 'Leave these wallet coins unmanaged and keep a stopped registration. No coins will be sold. You can explicitly validate this declaration again later, or correct a CSV declaration before validation.',
    switch_strategy: 'Settle outstanding buys, validate the selected strategy version and start its observations from the current market. Previous purchase limits stay in force, and a paused holding stays paused.',
    repair_order: 'Look up the selected quarantined order in the configured exchange account. Apply only complete terminal evidence to the ledger. This cannot submit or cancel an order, enable buys, or sell a remainder. Missing evidence keeps the order quarantined.',
    retire_command: 'Retire only the selected interrupted command, which has no order attached. Coins, cost basis, strategy binding and purchase guards stay unchanged. Buying stays paused. A close remains in Closing and any sale needs a new explicit request. No exchange order is placed or cancelled.',
    rebind_account: 'Pause this holding and verify its historical order anchors and free inventory using the configured credentials. Rebind only if that evidence matches. This does not transfer coins, change inventory or enable buying. CSV-only holdings, missing order anchors and unresolved original-account work require separate repair.',
    restore_inventory: 'Restore recorded inventory link',
  acknowledge_settlement: 'Acknowledge a sale whose terminal fill and complete fees are already recorded. This updates only the interrupted command. It does not look up, place or cancel an order. Remaining coins stay in Closing after a full-close request and require an explicit retry. Buying remains paused.',
    declare_ownership: 'Explicitly declare that the recorded coins belong to you in the newly configured account. Fresh free wallet balance must cover the recorded quantity. This is an operator declaration, not proof of the original account. Buying remains paused, inventory and purchase guards are retained, and return history becomes unverified. No exchange order is submitted.',
    adjust_inventory: 'Record an inventory declaration after checking fresh free wallet balance. Add only the stated coins, or remove part using proportional remaining cost. No coins are traded, transferred or automatically adopted. Order history and purchase guards stay recorded; buying stays paused. Unknown acquisition cost stays unknown, and this correction is not an exchange fill.',
    reconcile_custody: 'Declare the exact base quantity that is off-exchange in your wallet. This is an operator statement, committed to the custody ledger as a reconciliation entry: the sell latch follows the declared total immediately, and the next balance cross-check re-detects any real mismatch. No coins are moved and no order is placed.',
    set_custody_tolerance: 'Set the residual threshold under which off-exchange quantities no longer block the sell leg. The derived venue-fee default applies until you override it; the change takes effect immediately and a credential change re-derives it. No coins are moved and no order is placed.',
    attest_custody_key_scope: 'Record your statement that the configured exchange API key carries no withdrawal permission. The custody path is read-only by construction; this stored statement never gates, enables or moves anything, and a credential change asks for it again. No coins are moved and no order is placed.',
    acknowledge_custody_cross_check: 'Record that the current exchange-balance mismatch is known and accepted. Use it when the difference is deliberate, for example a DCA or manually held position in the same base on this venue. It only stops the repeated alert while that exact mismatch stands; a different or a later mismatch alerts again. The sell latch, the ledger and the totals are untouched. No coins are moved and no order is placed.',
  }
  return `${symbol}: ${copy[action]}`
}

export function accumulationReason(reason: string | null): string {
  return reason ? reason.toLowerCase().replaceAll('_', ' ') : 'No additional wait reason'
}
