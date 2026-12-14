import { describe, expect, it } from 'vitest'
import { existsSync, readFileSync, readdirSync } from 'fs'
import { join } from 'path'
import { readAssetsIdentity } from '../main/data/bundle'

const SETS = join(__dirname, '..', 'resources', 'draftfm', 'sets')
const BASICS = ['Forest', 'Island', 'Mountain', 'Plains', 'Swamp']
const shipped = existsSync(SETS)
  ? readdirSync(SETS).filter(set => existsSync(join(SETS, set, 'assets.npz'))).sort()
  : []

/**
 * Packs and pools hold basic lands, and the model was trained and evaluated
 * with a row for each of the five. A set without them scores no basic in a
 * pack and drops basics from the pool, and its set-size input is five rows
 * short. HOB, FRA and TRK lacked them until 2026-12-13.
 */
describe('shipped set bundles', () => {
  it.skipIf(!shipped.length)('every set has a row, Arena ids and a card entry for each basic land', () => {
    const index = JSON.parse(readFileSync(join(SETS, 'index.json'), 'utf8')) as { sets: Record<string, { cards: number }> }
    expect(shipped.length).toBe(Object.keys(index.sets).length)
    for (const set of shipped) {
      const { names, grpIds } = readAssetsIdentity(join(SETS, set, 'assets.npz'))
      const cards = (JSON.parse(readFileSync(join(SETS, set, 'cards.json'), 'utf8')) as { cards: Record<string, { type?: string }> }).cards
      for (const basic of BASICS) {
        expect(names, `${set} ${basic}`).toContain(basic)
        expect(grpIds[basic]?.length ?? 0, `${set} ${basic} ids`).toBeGreaterThan(0)
        expect(cards[basic]?.type, `${set} ${basic} card`).toBe(`Basic Land — ${basic}`)
      }
      expect(index.sets[set].cards, `${set} index rows`).toBe(names.length)
    }
  })
})
