import { describe, expect, it } from 'vitest'
import { deckProfile } from '../shared/deck-profile'
import { guideHtml, type DeckObservation } from '../renderer/overlay/sheet'
import type { CardRow } from '../shared/state'
import type { DeckPlan } from '../shared/deck-plan'

const card = (name: string, colors: string, manaValue = 2): CardRow => ({ name, colors, manaValue, type: 'Creature', manaCost: `{${manaValue - 1}}{${colors}}`, setGrade: 'B' } as CardRow)
const pool = [card('White first', 'W', 1), card('White first', 'W', 1), card('Blue card', 'U'), card('Red extra', 'R')]
const plan = { lane: ['W', 'U'], laneLabel: 'W/U', spells: [{ name: 'Blue card', count: 1, manaCost: '{1}{U}' }, { name: 'White first', count: 2, manaCost: '{W}' }], nonbasicLands: [], basics: [{ color: 'W', count: 1 }], spellCount: 3, landCount: 1, total: 4 } as unknown as DeckPlan
const observation = (counts: Record<string, number>, status: DeckObservation['status'] = 'live'): DeckObservation => ({ counts, total: Object.values(counts).reduce((a, b) => a + b, 0), status, message: '', observedAt: 1 })

describe('live deck guide rendering', () => {
  it('leads with the selected deck, groups Arena browsing order, and counts missing copies', () => {
    const obs = observation({ 'White first': 1 })
    const html = guideHtml(plan, pool, obs.counts, obs)
    expect(html).toContain('1/4 matched')
    expect(html).toContain('Add <b>3</b>')
    expect(html).toContain('Cut <b>0</b>')
    expect(html.indexOf('data-guide-group="White"')).toBeLessThan(html.indexOf('data-guide-group="Blue"'))
    expect(html.indexOf('data-guide-group="Blue"')).toBeLessThan(html.indexOf('data-guide-group="Lands"'))
    expect(html).toContain('aria-label="1 of 2 copies in deck"')
    expect(html).not.toContain('data-guide-name=')
    expect(html).not.toContain('Checked by you')
  })

  it('removes completed additions automatically, but still shows extra copies as cuts', () => {
    const obs = observation({ 'White first': 3, 'Blue card': 1, Plains: 1, 'Red extra': 1 })
    const html = guideHtml(plan, pool, obs.counts, obs, 'cut')
    expect(html).toContain('Cut 2 extra cards')
    expect(html).not.toContain('4/4 matched')
    expect(html).toContain('Cut <b>2</b>')
    expect(html).toContain('Add <b>0</b>')
    expect(html).toContain('aria-label="3 of 2 copies in deck"')
    expect(html).not.toContain('Deck matches ✓')
    expect(html).toContain('id="guide-tab-cut" data-guide-tab="cut" aria-controls="guide-panel-cut" aria-selected="true"')
  })

  it('only confirms completion with a trustworthy observation and an exact deck total', () => {
    const counts = { 'White first': 2, 'Blue card': 1, Plains: 1 }
    for (const status of ['live', 'saved'] as const) expect(guideHtml(plan, pool, counts, observation(counts, status))).toContain('Deck matches ✓')
    for (const status of ['scanning', 'uncertain', 'permission'] as const) expect(guideHtml(plan, pool, counts, observation(counts, status))).not.toContain('Deck matches ✓')
    expect(guideHtml(plan, pool, counts, { ...observation(counts), total: 6 })).not.toContain('Deck matches ✓')
    expect(guideHtml(plan, pool, counts, { ...observation(counts), total: 6 })).toContain('Verify deck total')
    const over = { ...counts, 'Red extra': 1 }
    expect(guideHtml(plan, pool, over, observation(over, 'saved'))).toContain('Cut 1 extra card</strong>')
  })

  it('shows concrete sync instructions while counts are uncertain and escapes names/messages', () => {
    const obs = { ...observation({}, 'uncertain'), message: '<script>unsafe</script>' }
    const html = guideHtml(plan, pool, {}, obs)
    expect(html).toContain('Sync needed')
    expect(html).toContain('&lt;script&gt;unsafe&lt;/script&gt;')
    expect(html).not.toContain('<script>')
    expect(guideHtml(plan, pool, {}, undefined)).toContain('Switch Arena to list view and scroll through the deck to sync.')
  })
})

it('shows targets until the entire rail is verified and prioritises cuts for oversized decks', () => {
  const counts = { 'White first': 2, 'Blue card': 1, 'Red extra': 2 }
  const partial = guideHtml(plan, pool, counts, { ...observation(counts, 'uncertain'), total: 8 })
  expect(partial).toContain('Target <b>4</b>')
  expect(partial).not.toContain('Add <b>')
  expect(partial).toContain('Review <b>2</b>')
  const live = guideHtml(plan, pool, counts, observation(counts))
  expect(live).toContain('aria-selected="true">Cut <b>2</b>')
  expect(guideHtml(plan, pool, counts, observation(counts), 'add')).toContain('aria-selected="true">Add <b>1</b>')
})

it('counts actual suggested copies for the curve, including six-plus spells and known gaps', () => {
  const big = card('Top end', 'U', 8)
  const suggestion = { ...plan, spells: [...plan.spells, { ...plan.spells[0], name: big.name }] }
  expect(deckProfile(suggestion, [...pool, big])).toEqual({ curve: [2, 1, 0, 0, 0, 1], creatures: 4, unknown: 0 })
  expect(deckProfile(suggestion, pool).unknown).toBe(1)
  expect(guideHtml(plan, pool, {})).toContain('3 creatures')
})

it('does not recommend cutting stale copies after rapid edits invalidate the previous scan', () => {
  const counts = { 'White first': 2, 'Blue card': 1, 'Red extra': 2 }
  const partial = guideHtml(plan, pool, counts, { ...observation(counts, 'uncertain'), scannedCounts: { 'Blue card': 1 } })
  expect(partial).not.toContain('Red extra')
  expect(partial).toContain('Review <b>0</b>')
})
