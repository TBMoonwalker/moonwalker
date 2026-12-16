import { readFileSync, readdirSync } from 'node:fs'
import { join, resolve } from 'node:path'

import { describe, expect, it } from 'vitest'

const srcDir = resolve(import.meta.dirname, '../src')
const LEDGER_CONSEQUENCE_COPY =
    'No order is placed. This records an outside purchase against this deal.'

function collectSourceFiles(dir: string): string[] {
    const files: string[] = []
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
        const fullPath = join(dir, entry.name)
        if (entry.isDirectory()) {
            files.push(...collectSourceFiles(fullPath))
        } else {
            files.push(fullPath)
        }
    }
    return files
}

describe('record buy wording guard', () => {
    it('leaves no Add manual buy string anywhere under frontend/src', () => {
        const files = collectSourceFiles(srcDir)
        // Completeness: the scan must enumerate the real source tree so a
        // renamed leftover in any file fails the guard instead of passing it
        // vacuously.
        for (const relative of [
            'composables/useOpenTradeColumns.ts',
            'composables/useOpenTradeActions.ts',
            'components/OpenTrades.vue',
            'components/OpenTradeExpandedRow.vue',
            'components/ClosedTradeExpandedRow.vue',
        ]) {
            expect(files, `the scan must enumerate ${relative}`).toContain(
                join(srcDir, relative),
            )
        }
        const leftovers = files
            .filter((file) =>
                readFileSync(file, 'utf8').includes('Add manual buy'),
            )
            .map((file) => file.slice(srcDir.length + 1))
        expect(leftovers).toEqual([])
    })

    it('keeps the ledger dialog copy additions-only', () => {
        const actionsSource = readFileSync(
            join(srcDir, 'composables/useOpenTradeActions.ts'),
            'utf8',
        )
        expect(actionsSource).toContain(LEDGER_CONSEQUENCE_COPY)
    })
})
