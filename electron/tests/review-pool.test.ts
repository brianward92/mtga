import { describe, expect, it } from 'vitest'
import { comparePool, damageBySource } from '../shared/review-pool'
import type { GameReview, TurnReview } from '../shared/review'

function turn(n: number, ...amounts: number[]): TurnReview {
  return { turn: n, mine: false, opponentLife: 20, life: 20, draws: [], moves: [], lands: [],
    spells: [], opponentSpells: [], damage: amounts.map(amount => ({ source: 'Starship', amount, to: 'you' })) }
}
function game(result: GameReview['result'], ...names: string[]): GameReview {
  return { result, event: 'TRK', partial: false, onPlay: true, opening: [], turns: [turn(1)],
    deck: { pool: 1, cards: names.map((name, grpId) => ({ name, grpId, count: 1 })) } }
}

describe('pool comparison', () => {
  it('counts copies, suppresses reordering and records reversals in chronological order', () => {
    const a = game('Loss', 'Island', 'Telepath', 'Telepath')
    const b = game('Win', 'Telepath', 'Island', 'Telepath')
    const c = game('Draw', 'Perils', 'Island', 'Telepath')
    const d = game('Win', 'Island', 'Telepath', 'Telepath')
    const pool = comparePool([d, c, b, a], b)!
    expect(pool.record).toBe('2–1–1')
    expect(pool.games).toEqual([a, b, c, d])
    expect(pool.revisions.map(r => r.games.length)).toEqual([2, 1, 1])
    expect(pool.revisions[1].changes).toEqual([['Telepath', -1], ['Perils', 1]])
    expect(pool.revisions[2].changes).toEqual([['Perils', -1], ['Telepath', 1]])
  })

  it('never groups games by event label alone or merges unrelated formats', () => {
    const a = game('Win')
    const b = game('Loss')
    b.deck!.pool = 2
    const recent = [a, b, { ...a, event: 'Other' }, { ...a, deck: undefined }]
    expect(comparePool(recent, a)).toBeUndefined()
    expect(comparePool(recent, recent[3])).toBeUndefined()
  })

  it('ranks repeated sources by damage to us and links the biggest hit in each complete game', () => {
    const a = game('Loss')
    a.turns = [turn(1, 2, 2), turn(2, 9)]
    a.turns[0].damage.push({ source: 'Starship', amount: 5, to: 'opponent' },
      { source: 'Unknown source', amount: 9, to: 'you' }, { source: 'Officer', amount: 1, to: 'you' })
    const b = game('Loss')
    b.turns = [turn(1, 20)]
    const c = { ...a, partial: true }
    expect(damageBySource(a.turns, 'opponent')[0][1].total).toBe(5)
    expect(comparePool([c, b, a], b)?.repeated).toEqual([{
      name: 'Starship', amount: 33,
      hits: [{ game: a, amount: 13, turnIndex: 1 }, { game: b, amount: 20, turnIndex: 0 }]
    }])
    expect(comparePool([c, a], c)?.repeated).toEqual([])
  })
})
