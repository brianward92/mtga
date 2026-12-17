import { describe, expect, it } from 'vitest'
import { join } from 'node:path'
import { ModelManager } from '../main/model/manager'
import { indexCards } from '../main/data/card-index'
import { readAssetsIdentity } from '../main/data/bundle'

const root = join(__dirname, '../resources/draftfm')

describe('printing to feature row', () => {
  it('uses model order for conflicting aliases and ignores invalid IDs', () => {
    const index = indexCards({ names: ['Later', 'Earlier'], grpIds: { Earlier: [5], Later: [5, 0, 1.5, -2] } })
    expect([...index.rowByGrp]).toEqual([[5, 0]])
  })

  it('uses the corrected LCI row for display and scoring and refuses ambiguous inference', () => {
    const manager = new ModelManager(__dirname, root)
    const bundle = manager.bundleFor('LCI')!
    for (const g of [87455, 87453]) {
      expect(bundle.names[bundle.rowByGrp.get(g)!]).toBe(bundle.cards.get(g)?.name)
    }
    expect(manager.setForGrpIds([87455, 87453])).toBeNull()
    expect(manager.setForGrpIds([87190, 87199, 87455])).toBe('LCI')
  })

  it('keeps every shipped feature row addressable and every mapped ID displayable', () => {
    const manager = new ModelManager(__dirname, root)
    for (const set of manager.sets) {
      const bundle = manager.bundleFor(set)!
      const { names } = readAssetsIdentity(bundle.assetsPath)
      const mapped = new Set(bundle.rowByGrp.values())
      expect(names.filter((_, i) => !mapped.has(i)), set).toEqual([])
      expect([...bundle.rowByGrp].filter(([g, r]) => bundle.cards.get(g)?.name !== names[r]), set).toEqual([])
    }
  })
})
