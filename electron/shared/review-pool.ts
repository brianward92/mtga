import type { GameReview, PlayerDamage, ReviewDeck, TurnReview } from './review'

export function damageBySource(turns: TurnReview[], to: PlayerDamage['to']) {
  const totals = new Map<string, { total: number; peak: number; index: number }>()
  turns.forEach((turn, index) => {
    for (const hit of turn.damage) {
      if (hit.to !== to || hit.source === 'Unknown source') continue
      const entry = totals.get(hit.source) ?? { total: 0, peak: 0, index }
      entry.total += hit.amount
      if (hit.amount > entry.peak) Object.assign(entry, { peak: hit.amount, index })
      totals.set(hit.source, entry)
    }
  })
  return [...totals].sort((a, b) => b[1].total - a[1].total)
}

/** Display changes by name so a different basic land illustration is a no-op. */
function changes(before: ReviewDeck, after: ReviewDeck) {
  const delta = new Map<string, number>()
  for (const card of before.cards) delta.set(card.name, (delta.get(card.name) ?? 0) - card.count)
  for (const card of after.cards) delta.set(card.name, (delta.get(card.name) ?? 0) + card.count)
  return [...delta].filter(([, count]) => count !== 0).sort((a, b) => a[1] - b[1])
}

interface Revision {
  deck: ReviewDeck
  changes: Array<[string, number]>
  games: GameReview[]
}

/** Assign game numbers in play order, even when different pools interleave. */
export function poolGames(recent: GameReview[], selected: GameReview) {
  const pool = selected.deck?.pool
  if (pool === undefined) return []
  return recent.filter((g): g is GameReview & { deck: ReviewDeck } =>
    g.event === selected.event && g.deck?.pool === pool).reverse()
}

/** Input is newest first. A/B/A represents three observed stretches of play. */
export function comparePool(recent: GameReview[], selected: GameReview) {
  const games = poolGames(recent, selected)
  if (games.length < 2) return
  const revisions: Revision[] = []
  const sources = new Map<string, { game: GameReview; amount: number; turnIndex: number }[]>()
  for (const game of games) {
    const previous = revisions.at(-1)
    const deck = game.deck
    const delta = previous ? changes(previous.deck, deck) : []
    if (!previous || delta.length) revisions.push({ deck, changes: delta, games: [game] })
    else previous.games.push(game)
    if (game.partial) continue
    for (const [name, { total, index }] of damageBySource(game.turns, 'you')) {
      const hits = sources.get(name) ?? []
      hits.push({ game, amount: total, turnIndex: index })
      sources.set(name, hits)
    }
  }
  const repeated = [...sources].filter(([, hits]) => hits.length >= 2)
    .map(([name, hits]) => ({ name, hits, amount: hits.reduce((sum, hit) => sum + hit.amount, 0) }))
    .sort((a, b) => b.amount - a.amount)
  const counts = (result: GameReview['result']) => games.filter(g => g.result === result).length
  const record = [counts('Win'), counts('Loss')]
  if (counts('Draw')) record.push(counts('Draw'))
  return { games, record: record.join('–'), revisions, repeated }
}
