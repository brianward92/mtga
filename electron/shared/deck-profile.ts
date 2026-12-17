import type { CardRow } from './state'
import type { DeckPlan } from './deck-plan'
import { front } from './sealed'

/** Count copies in the proposed deck, using the spell face and X = 0. */
export function deckProfile(plan: DeckPlan, pool: readonly CardRow[]) {
  const cards = new Map(pool.map(c => [c.name, c]))
  const curve = [0, 0, 0, 0, 0, 0]
  let creatures = 0, unknown = 0
  for (const spell of plan.spells) {
    const card = cards.get(spell.name)
    if (!card) { unknown += spell.count; continue }
    const { type, manaValue } = front(card)
    if (/\bCreature\b/.test(type)) creatures += spell.count
    if (manaValue === null || !Number.isFinite(manaValue)) { unknown += spell.count; continue }
    curve[Math.max(0, Math.min(5, Math.floor(manaValue) - 1))] += spell.count
  }
  return { curve, creatures, unknown }
}
