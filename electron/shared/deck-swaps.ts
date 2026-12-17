import { isLand } from './cards'
import { buildDeck, type DeckEntry } from './deck-plan'
import { draftManaBase } from './draft-builds'
import { castable, facts, front, value, type SealedBuild } from './sealed'
import type { CardRow } from './state'

export interface DeckSwap {
  incoming: CardRow
  outgoing: CardRow
  build: SealedBuild
}

/** Resolve the exact number of physical copies without consuming the original pool. */
function copies(cards: CardRow[], entries: DeckEntry[]): CardRow[] {
  const remaining = new Map(entries.map(e => [e.name, e.count]))
  return cards.filter(c => {
    const n = remaining.get(c.name) ?? 0
    if (!n) return false
    remaining.set(c.name, n - 1)
    return true
  })
}

/**
 * One more swap from the displayed list. Preserve previous additions and the color lane,
 * re-evaluate curve and creatures for each possible cut, then recompute mana
 * once for the best cut. This uses the builder's heuristic, with no new grade.
 */
export function deckSwaps(pool: readonly CardRow[], base: SealedBuild, draft: boolean,
  history: readonly DeckSwap[] = [], preferredCut?: string): DeckSwap[] {
  const { plan } = base
  if (plan.short) return []
  const cards = pool.map(c => front(draft ? { ...c, setPercentile: c.percentile ?? c.setPercentile,
    setGrade: c.grade ?? c.setGrade } : c))
  const available = cards.filter(c => !isLand(c) && c.manaValue !== null && Number.isFinite(c.percentile) && castable(c, plan.lane))
    .sort((a, b) => b.percentile! - a.percentile! || a.name.localeCompare(b.name))
  const spells = copies(available, plan.spells)
  const lands = copies(cards.filter(isLand), plan.nonbasicLands)
  if (spells.length !== plan.spellCount || lands.length + plan.basics.reduce((n, b) => n + b.count, 0) !== plan.landCount) return []
  const alternatives: DeckSwap[] = []
  const locked = new Set(history.map(s => s.incoming.name))
  const excluded = new Set(history.map(s => s.outgoing.name))
  for (const incoming of available) {
    if (excluded.has(incoming.name) || spells.includes(incoming)) continue
    excluded.add(incoming.name)
    let best = -Infinity
    let outgoing: CardRow | undefined
    let chosen: CardRow[] = []
    for (const cut of spells) {
      if (preferredCut && cut.name !== preferredCut) continue
      if (cut.name === incoming.name || locked.has(cut.name)) continue
      const next = spells.filter(c => c !== cut).concat(incoming)
      const score = value(next)
      if (score <= best + 1e-8) continue
      if (draft && plan.lane.some(color => next.every(c => castable(c, plan.lane.filter(other => other !== color))))) continue
      best = score
      outgoing = cut
      chosen = next
    }
    if (!outgoing) continue
    chosen.sort((a, b) => b.percentile! - a.percentile! || a.name.localeCompare(b.name))
    const swapped = buildDeck(cards, { lane: plan.lane, spells: chosen, nonbasicLands: lands, available })
    if (draft) {
      const mana = draftManaBase(chosen, plan.lane, lands)
      swapped.basics = mana.basics
      best -= mana.penalty
    }
    alternatives.push({ incoming, outgoing, build: { plan: swapped, ...facts(chosen), score: best } })
  }
  return alternatives
}
