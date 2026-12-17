/** Offline coverage of the exact printing index used by badges and scoring. */
import { readFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { loadArenaCards, type ArenaCards } from '../main/data/arena-cards'
import { readAssetsIdentity, readBundleIndex } from '../main/data/bundle'
import { indexCards, type AssetIdentity } from '../main/data/card-index'

export function auditRows(identity: AssetIdentity, arena: ArenaCards) {
  const { names, grpIds } = identity
  const raw = indexCards(identity).rowByGrp
  const joined = indexCards(identity, arena).rowByGrp
  const rows = new Set(joined.values())
  const conflicts = new Set<number>()
  for (const [i, name] of names.entries()) {
    for (const id of grpIds[name] ?? []) {
      if (raw.has(id) && raw.get(id) !== i) conflicts.add(id)
    }
  }
  const overrides = [...raw].flatMap(([id, row]) => {
    const actual = joined.get(id)
    return actual !== undefined && actual !== row ? [{ id, from: names[row], to: names[actual] }] : []
  })
  return {
    rows: names.length, printings: joined.size, addedByArena: joined.size - raw.size,
    unreachable: names.filter((_, i) => !rows.has(i)),
    collisions: [...conflicts].map(id => ({ id, resolved: names[joined.get(id)!] })),
    overrides
  }
}

export function auditCards(root: string) {
  const index = readBundleIndex(root)
  if (!index) throw new Error('No model found for card audit')
  const arena = loadArenaCards(root)
  if (!arena.size) throw new Error('Arena printing catalog is empty')
  const sets = Object.keys(index.sets).sort().map(set => {
    const dir = join(root, 'sets', set)
    const identity = readAssetsIdentity(join(dir, 'assets.npz'))
    const result = auditRows(identity, arena)
    const meta = index.sets[set]
    const { cards } = JSON.parse(readFileSync(join(dir, 'cards.json'), 'utf8'))
    const missingTypes = identity.names.filter(n => !cards?.[n]?.type && !cards?.[n]?.faces?.[0]?.type)
    const problems: string[] = []
    if (!result.rows || result.rows !== meta.cards) problems.push(`index has ${meta.cards} rows, features have ${result.rows}`)
    if (result.unreachable.length) problems.push(`unreachable rows ${result.unreachable.join(', ')}`)
    if (missingTypes.length) problems.push(`missing card types ${missingTypes.join(', ')}`)
    return { set, ...result, textMissing: meta.text_missing ?? null, missingTypes, problems }
  })
  const problems = sets.flatMap(s => s.problems.map(p => `${s.set} ${p}`))
  return { modelId: index.modelId, manifest: index.modelManifestHash, sets, problems }
}

if (require.main === module) {
  const report = auditCards(resolve(process.argv[2] ?? 'resources/draftfm'))
  console.log(JSON.stringify(report, null, 2))
  if (report.problems.length) process.exitCode = 1
}
