import { describe, expect, it } from 'vitest'
import { existsSync, mkdtempSync, rmSync } from 'fs'
import { join } from 'path'
import { tmpdir } from 'os'
import { readAssetsIdentity } from '../main/data/bundle'
import { ModelManager } from '../main/model/manager'

const ROOT = join(__dirname, '..', 'resources', 'draftfm')
const haveTrk = existsSync(join(ROOT, 'sets', 'TRK', 'assets.npz'))
const haveEcl = existsSync(join(ROOT, 'sets', 'ECL', 'assets.npz'))

/**
 * TRK packs carry one card from the 30-card Stardates sheet (Scryfall set
 * sds). The bundle has a row for each of them, keyed by the Arena id from the
 * installed Arena card database. Arena and the 17Lands draft files spell one
 * TRK card "All Good Things . . .", and the row uses that spelling. The five
 * basic lands follow, as in the TRK evaluation: 306 + 30 + 5 = 341 rows.
 */
describe('TRK bundle', () => {
  it.skipIf(!haveTrk)('has rows for the Stardates sheet and the draft spelling', () => {
    const identity = readAssetsIdentity(join(ROOT, 'sets', 'TRK', 'assets.npz'))
    expect(identity.names).toHaveLength(341)
    expect(identity.names.slice(336)).toEqual(['Forest', 'Island', 'Mountain', 'Plains', 'Swamp'])
    expect(identity.names).toContain('All Good Things . . .')
    expect(identity.names).not.toContain('All Good Things...')
    expect(identity.grpIds['All Good Things . . .']).toEqual([106803])
    expect(identity.grpIds['Sheoldred, the Apocalypse']).toContain(106941)
    // Arena numbers the Stardates sheet 106931 to 106960, one id per card.
    const sheet = new Set<number>()
    for (const ids of Object.values(identity.grpIds)) for (const g of ids) if (g >= 106931 && g <= 106960) sheet.add(g)
    expect(sheet.size).toBe(30)
  })

  it.skipIf(!haveTrk)('scores a TRK pack that holds a Stardates card and a basic land', async () => {
    const cache = mkdtempSync(join(tmpdir(), 'trk-'))
    try {
      const m = new ModelManager(cache, ROOT)
      const bundle = m.bundleFor('TRK')!
      expect(bundle.cards.get(106941)?.name).toBe('Sheoldred, the Apocalypse')
      expect(bundle.cards.get(106803)?.name).toBe('All Good Things . . .')
      // A TRK Forest. Its id comes from Arena's table, matched by name.
      expect(bundle.cards.get(106888)?.name).toBe('Forest')
      const pack = [106578, 106579, 106580, 106581, 106582, 106583, 106584,
        106585, 106586, 106587, 106588, 106803, 106888, 106941]
      expect(m.setForGrpIds(pack)).toBe('TRK')
      const result = await m.score('TRK', 'PremierDraft', pack, [], 0, 0)
      expect(result?.cards).toHaveLength(14)
      expect(result?.cards.every(card => card.ev !== null && card.grade !== null)).toBe(true)
      // A basic land in the pool is a pool input too: the pack scores change.
      const withForest = await m.score('TRK', 'PremierDraft', pack, [106888], 0, 1)
      const withoutForest = await m.score('TRK', 'PremierDraft', pack, [], 0, 1)
      expect(withForest?.cards.map(c => c.ev)).not.toEqual(withoutForest?.cards.map(c => c.ev))
    } finally {
      rmSync(cache, { recursive: true, force: true })
    }
  }, 120_000)
})

describe('ECL bundle', () => {
  it.skipIf(!haveEcl)('uses 13 picks per pack, as the ECL draft data shows', () => {
    const cache = mkdtempSync(join(tmpdir(), 'ecl-'))
    try {
      expect(new ModelManager(cache, ROOT).bundleFor('ECL')?.picksPerPack).toBe(13)
    } finally {
      rmSync(cache, { recursive: true, force: true })
    }
  })
})
