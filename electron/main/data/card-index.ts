import type { ArenaCards } from './arena-cards'

export interface AssetIdentity {
  names: string[]
  grpIds: Record<string, number[]>
}

/** The display and scorer must join each Arena printing to the same feature row. */
export interface CardIndex {
  names: string[]
  rowByGrp: ReadonlyMap<number, number>
}

export function indexCards({ names, grpIds }: AssetIdentity, arena?: ArenaCards): CardIndex {
  const rowByGrp = new Map<number, number>()
  // Use feature order, matching Python, even if the JSON keys are sorted.
  names.forEach((name, row) => {
    for (const g of grpIds[name] ?? []) {
      if (Number.isSafeInteger(g) && g > 0 && !rowByGrp.has(g)) rowByGrp.set(g, row)
    }
  })
  // Exact Arena names correct aliases (e.g. LCI's shifted basic lands)
  // and add missing printings. Keep explicit split/meld aliases when the
  // client's single-face name has no corresponding row in this set.
  if (arena) names.forEach((name, row) => {
    for (const g of arena.printings(name)) rowByGrp.set(g, row)
  })
  return { names, rowByGrp }
}
