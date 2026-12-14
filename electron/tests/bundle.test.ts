import { describe, expect, it } from 'vitest'
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, writeFileSync } from 'fs'
import { join } from 'path'
import { tmpdir } from 'os'
import { loadSetBundle, readAssetsIdentity, readBundleIndex } from '../main/data/bundle'
import { ModelManager } from '../main/model/manager'

const ROOT = join(__dirname, '..', 'resources', 'draftfm')
const DSK_ASSETS = join(ROOT, 'sets', 'DSK', 'assets.npz')
const have = existsSync(DSK_ASSETS)
const haveFra = existsSync(join(ROOT, 'sets', 'FRA', 'assets.npz'))

function writeJson(path: string, value: unknown): void {
  writeFileSync(path, JSON.stringify(value))
}

describe('set bundle', () => {
  it.skipIf(!haveFra)('uses the trained Premier Draft first-pick ratings for sealed', async () => {
    const m = new ModelManager(mkdtempSync(join(tmpdir(), 'fra-sealed-')), ROOT)
    await m.ensure('FRA', 'PremierDraft')
    const draftRating = m.intrinsic(106225)
    await m.ensure('FRA', 'Sealed')
    expect(m.status('FRA', 'Sealed').state).toBe('ready')
    expect(m.intrinsic(106225)).toEqual(draftRating)
    expect(draftRating).not.toBeNull()
  })

  it.skipIf(!haveFra)('scores a Reality Fracture pack using Arena card ids', async () => {
    const m = new ModelManager(mkdtempSync(join(tmpdir(), 'fra-p1p1-')), ROOT)
    const bundle = m.bundleFor('FRA')!
    expect(m.hasSet('FRA')).toBe(true)
    // 290 cards of the set and its Special Guests, then the five basic lands.
    expect(bundle.names).toHaveLength(295)
    expect(bundle.names.slice(290)).toEqual(['Forest', 'Island', 'Mountain', 'Plains', 'Swamp'])
    expect(bundle.cards.get(106225)?.name).toBe('Emrakul, the Exigent Doom')
    expect(bundle.cards.get(106261)?.name).toBe('Plan for All Outcomes')
    expect(bundle.cards.get(106566)?.name).toBe('Eye of Ugin')
    const pack = [106225, 106226, 106229, 106230, 106231, 106232,
      106233, 106234, 106235, 106236, 106237, 106261, 106566, 106575]
    expect(m.setForGrpIds(pack)).toBe('FRA')
    const result = await m.score('FRA', 'PremierDraft', pack, [], 0, 0)
    expect(result?.cards).toHaveLength(14)
    expect(result?.cards.every(card => card.ev !== null && card.grade !== null)).toBe(true)
    expect(m.status('FRA', 'PremierDraft').state).toBe('ready')
  }, 30000)

  it.skipIf(!have)('reads name order and grpId aliases from assets.npz', () => {
    const identity = readAssetsIdentity(DSK_ASSETS)
    expect(identity.names).toContain('Murder')
    expect(identity.grpIds.Murder).toEqual(expect.arrayContaining([92188, 67900]))
    // The raw Scryfall snapshot publishes the Arena front-face id; legacy
    // card-store-only aliases are intentionally absent.
    expect(identity.grpIds['Funeral Room // Awakening Hall']).toEqual([92176])
  })

  it.skipIf(!have)('fans name-keyed Scryfall identity across grpIds without ratings or art', () => {
    const root = mkdtempSync(join(tmpdir(), 'draftfm-bundle-'))
    const modelDir = join(root, 'model', 'v-test')
    const setDir = join(root, 'sets', 'DSK')
    mkdirSync(modelDir, { recursive: true })
    mkdirSync(setDir, { recursive: true })
    writeFileSync(join(modelDir, 'scorer.onnx'), '')
    writeJson(join(modelDir, 'meta.json'), { model_id: '_foundation/from-meta', manifest_hash: 'meta-hash' })
    copyFileSync(DSK_ASSETS, join(setDir, 'assets.npz'))
    writeJson(join(setDir, 'cards.json'), {
      set: 'DSK',
      scryfall_updated_at: '2026-08-15T12:34:56Z',
      built_at: '2026-08-15T13:00:00Z',
      cards: {
        Murder: { rarity: 'common', colors: 'B', colorIdentity: 'B', manaCost: '{1}{B}{B}', manaValue: 3, type: 'Instant', scryfallId: 'scry-murder' },
        'Funeral Room // Awakening Hall': { rarity: 'mythic', colors: 'B', colorIdentity: 'WB', manaCost: '{2}{B}', manaValue: 3, type: 'Enchantment — Room', scryfallId: 'scry-funeral-room' }
      }
    })
    // A stale file must have no effect on the Scryfall-only bundle contract.
    writeJson(join(setDir, 'ratings.json'), { attribution: 'stale', formats: { QuickDraft: { Murder: { gih_wr: 1 } } } })
    writeJson(join(root, 'sets', 'index.json'), {
      model_id: '_foundation/v-test',
      model_manifest_hash: 'manifest-hash',
      scryfall_updated_at: '2026-08-15T12:34:56Z',
      built_at: '2026-08-15T13:00:00Z',
      sets: { DSK: { picks_per_pack: 15, manifest_hash: 'set-hash', cards: 333, grp_ids: 1566, text_missing: 0 } }
    })

    const idx = readBundleIndex(root)!
    expect(idx).toMatchObject({
      modelTag: 'v-test',
      modelId: '_foundation/v-test',
      modelManifestHash: 'manifest-hash',
      scryfallUpdatedAt: '2026-08-15T12:34:56Z',
      builtAt: '2026-08-15T13:00:00Z'
    })
    expect(idx.sets.DSK).toMatchObject({ picks_per_pack: 15, cards: 333, grp_ids: 1566 })

    const bundle = loadSetBundle(root, 'DSK')!
    expect(bundle.picksPerPack).toBe(15)
    expect(bundle.manifestHash).toBe('set-hash')
    expect(bundle.scryfallUpdatedAt).toBe('2026-08-15T12:34:56Z')
    expect(bundle.names).toContain('Murder')
    expect(bundle.cards.get(92188)).toEqual({
      grpId: 92188,
      name: 'Murder',
      rarity: 'common',
      colors: 'B',
      colorIdentity: 'B',
      manaCost: '{1}{B}{B}',
      manaValue: 3,
      type: 'Instant',
      scryfallId: 'scry-murder', oracleText: '', faces: [], hasBackFace: false
    })
    expect(bundle.cards.get(67900)?.name).toBe('Murder')
    expect(bundle.cards.get(92176)).toMatchObject({ colors: 'B', colorIdentity: 'WB', scryfallId: 'scry-funeral-room' })
    expect(bundle.cards.get(92188)).not.toHaveProperty('imageSmall')
    expect(bundle.cards.get(92188)).not.toHaveProperty('setCode')
    expect(bundle).not.toHaveProperty('ratings')
    expect(bundle).not.toHaveProperty('attribution')
  })

  it.skipIf(!have)('warns loudly when a legacy per-grpId cards file is loaded', () => {
    const root = mkdtempSync(join(tmpdir(), 'draftfm-legacy-bundle-'))
    const modelDir = join(root, 'model', 'v-test')
    const setDir = join(root, 'sets', 'DSK')
    mkdirSync(modelDir, { recursive: true })
    mkdirSync(setDir, { recursive: true })
    writeFileSync(join(modelDir, 'scorer.onnx'), '')
    copyFileSync(DSK_ASSETS, join(setDir, 'assets.npz'))
    writeJson(join(setDir, 'cards.json'), [{ grpId: 92188, name: 'Murder', rarity: 'common' }])

    const previous = console.warn
    const warnings: string[] = []
    console.warn = (message?: unknown) => { warnings.push(String(message)) }
    try {
      loadSetBundle(root, 'DSK')
    } finally {
      console.warn = previous
    }
    expect(warnings).toEqual([
      '[Bundle] DSK cards.json is missing the name-keyed cards object; rebuild the shipped set bundles'
    ])
  })

  it.skipIf(!have)('ModelManager scores a real pack with grades and caches the P1P1 curve', async () => {
    const cache = mkdtempSync(join(tmpdir(), 'p1p1-'))
    const m = new ModelManager(cache, ROOT)
    expect(m.sets).toContain('DSK')
    const r = await m.score('DSK', 'QuickDraft', [92188, 92176, 92380], [], 0, 0)
    expect(r?.cards[0].grpId).toBe(92176)
    expect(r?.cards[0].grade).toMatch(/^[AB]/)
    expect(m.intrinsic(92176)?.percentile).toBeGreaterThan(0.75)
    expect(m.status('DSK', 'QuickDraft').state).toBe('ready')
    expect(m.status('XYZ', 'QuickDraft').state).toBe('no-set')
    // second manager reuses the on-disk curve
    const m2 = new ModelManager(cache, ROOT)
    const r2 = await m2.score('DSK', 'QuickDraft', [92188, 92176], [], 0, 0)
    expect(r2?.cards[0].grade).toBe(r?.cards[0].grade)
  }, 30000)
})
