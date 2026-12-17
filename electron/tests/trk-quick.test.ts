import { it, expect } from 'vitest'
import { once } from 'node:events'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { DraftCoordinator } from '../main/draft/coordinator'
import { loadSetBundle } from '../main/data/bundle'
import { DraftHistory } from '../main/data/history'
import { ModelManager } from '../main/model/manager'
import { DraftParser } from '../main/parser/draft-parser'
import { buildChips } from '../renderer/overlay/chips'
import { arenaDisplayOrder } from '../shared/display-order'
import pack from './fixtures/trk-quick.json'

// Row-major order transcribed from Arena. Only public card IDs and event
// metadata are needed to reproduce this pack. Do not skip if a set is missing.
it('maps the Quick Draft TRK opening pack to all 14 visible cells', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'trk-quick-'))
  try {
    const manager = new ModelManager(dir, join(__dirname, '../resources/draftfm'))
    const coordinator = new DraftCoordinator(manager, new DraftHistory(join(dir, 'history.jsonl')))
    const parser = new DraftParser()
    parser.on('draft-start', s => coordinator.onDraftStart(s))
    parser.on('draft-pack', s => coordinator.onDraftPack(s))
    parser.handleLine('<== BotDraftDraftStatus(006528f2-67ab-4da5-b04a-88d36b803911)')
    parser.handleLine(JSON.stringify({ CurrentModule: 'BotDraft', Payload: JSON.stringify(pack) }))
    while (coordinator.current.scoring) await once(coordinator, 'state')
    const { set, cards, model } = coordinator.current
    expect(set).toBe('TRK')
    expect(model.state).toBe('ready')
    expect(cards.some(c => c.unresolved)).toBe(false)
    const chips = buildChips(cards, false)
    expect(chips.filter(c => c.chip && c.grade && c.pct)).toHaveLength(14)
    const order = arenaDisplayOrder(cards)
    expect(order.map(i => cards[i].name)).toEqual([
      'Seven of Nine, Unassimilated', "There's Coffee in that Nebula", 'Munitions Enthusiast',
      'U.S.S. Voyager, Lone Wanderer', 'Artificial Anomaly',
      'Andromedan Automatons', 'Shuttle Ace', 'Melkotian Adjudicator', 'Open Communications', 'Relentless Drednok',
      'Dahar Master', 'Perils of the Past', 'Saurian Explorer', 'Mountain'
    ])
    expect(chips[order[0]]).toMatchObject({ top: true, rank: 1, grade: 'A-', pct: '95%' })
    expect(chips[order[2]].rank).toBe(3)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

it('keeps Hoshi Sato on the first cell and the uncommon land on the third at P2P7', () => {
  const set = loadSetBundle(join(__dirname, '../resources/draftfm'), 'TRK')!
  const ids = [106688, 106851, 106627, 106589, 106641, 106877, 106816, 106882]
  const cards = ids.map(g => set.cards.get(g)!)
  expect(arenaDisplayOrder(cards).map(i => ids[i])).toEqual([
    106641, 106816, 106877, 106589, 106627, 106688, 106851, 106882
  ])
})
