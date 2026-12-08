import { describe, expect, it } from 'vitest'
import { formatTradingViewDate } from '../src/helpers/date'
import {
  formatAssetAmount,
  formatPercent,
  formatQuoteAmount,
  formatTimestamp,
  toNumberOrZero,
} from '../src/helpers/tradeTable'

describe('trade row formatters', () => {
  it('coerces unreadable values to zero', () => {
    expect(toNumberOrZero('5')).toBe(5)
    expect(toNumberOrZero(2.5)).toBe(2.5)
    expect(toNumberOrZero('abc')).toBe(0)
    expect(toNumberOrZero(null)).toBe(0)
    expect(toNumberOrZero(undefined)).toBe(0)
  })

  it('formats quote amounts with two decimals', () => {
    expect(formatQuoteAmount('12.3456')).toBe('12.35')
    expect(formatQuoteAmount('abc')).toBe('0.00')
  })

  it('formats percentages with a unit suffix', () => {
    expect(formatPercent('3.14159')).toBe('3.14 %')
    expect(formatPercent('abc')).toBe('0.00 %')
  })

  it('formats asset amounts without trailing zeros', () => {
    expect(formatAssetAmount('1.10000000')).toBe('1.1')
    expect(formatAssetAmount('abc')).toBe('0')
  })

  // Value: protects=trade rows delegate to the shared date formatter and reject non-finite input;
  // fails_when=the wrapper diverges from the delegate or stops guarding;
  // why_new=the logic moved out of two components into a shared helper; seam=none;
  // no_claim=sub-minute truncation: the delegate renders hour:minute, so a
  // fixture at a minute boundary cannot observe Math.trunc either way.
  it('formats millisecond timestamps in the trading-view shape', () => {
    const ms = Date.parse('2026-01-15T12:30:00Z')
    expect(formatTimestamp(ms)).toBe(formatTradingViewDate(ms))
    expect(formatTimestamp('not-a-number')).toBe('')
  })
})