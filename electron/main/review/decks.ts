import { BASIC_LAND_COLOR } from '../../shared/cards'
import type { ReviewDeck } from '../../shared/review'

export interface ConnectionDeck {
  deckCards?: number[]
  sideboardCards?: number[]
}

/**
 * A format can contain many drafts. Compare complete pools by printing and
 * multiplicity, allowing the five free basics to change. Keep the main deck
 * as submitted, including its lands. No room identifiers or sideboard leave
 * the reader.
 */
export class ReviewPools {
  private pools = new Map<string, number>()

  constructor(private name: (id: number) => string | undefined) {}

  identify(event: string, { deckCards, sideboardCards }: ConnectionDeck): ReviewDeck | undefined {
    if (!Array.isArray(deckCards) || !deckCards.length || !Array.isArray(sideboardCards)) return
    const all = [...deckCards, ...sideboardCards]
    if (all.some(id => !Number.isSafeInteger(id) || id <= 0)) return
    const pool = all.filter(id => !Object.hasOwn(BASIC_LAND_COLOR, this.name(id) ?? ''))
    if (!pool.length) return
    const key = event + '/' + pool.sort((a, b) => a - b).join(',')
    const number = this.pools.get(key) ?? this.pools.size + 1
    this.pools.set(key, number)
    const counts = new Map<number, number>()
    for (const id of deckCards) counts.set(id, (counts.get(id) ?? 0) + 1)
    return {
      pool: number,
      cards: Array.from(counts, ([grpId, count]) =>
        ({ grpId, count, name: this.name(grpId) ?? `Arena #${grpId}` }))
    }
  }
}
