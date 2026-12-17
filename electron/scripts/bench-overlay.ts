/** Offline. Supply a packaged Contents/Resources/draftfm to measure that data instead. */
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { once } from 'node:events'
import { DraftCoordinator } from '../main/draft/coordinator'
import { DraftHistory } from '../main/data/history'
import { ModelManager } from '../main/model/manager'
import { DraftParser } from '../main/parser/draft-parser'
import { buildChips } from '../renderer/overlay/chips'
import { arenaDisplayOrder } from '../shared/display-order'
import pack from '../tests/fixtures/trk-quick.json'

async function main() {
  const root = resolve(process.argv[2] ?? 'resources/draftfm')
  const dir = mkdtempSync(join(tmpdir(), 'overlay-bench-'))
  try {
    const models = new ModelManager(dir, root)
    const coordinator = new DraftCoordinator(models, new DraftHistory(join(dir, 'history.jsonl')))
    const parser = new DraftParser()
    parser.on('draft-start', s => coordinator.onDraftStart(s))
    parser.on('draft-pack', s => coordinator.onDraftPack(s))
    const start = performance.now()
    parser.handleLine('<== BotDraftDraftStatus(006528f2-67ab-4da5-b04a-88d36b803911)')
    parser.handleLine(JSON.stringify({ CurrentModule: 'BotDraft', Payload: JSON.stringify(pack) }))
    const syncMs = performance.now() - start
    while (coordinator.current.scoring) await once(coordinator, 'state')
    const { cards, set, model } = coordinator.current
    if (set !== 'TRK' || cards.length !== 14) throw new Error('TRK replay failed')
    const chips = buildChips(cards, false)
    const grid = arenaDisplayOrder(cards).map(i => cards[i].name)
    console.log({ root, set, status: model.state, identified: cards.filter(c => !c.unresolved).length,
      chips: chips.filter(c => c.chip).length, grid, syncMs, firstResultMs: performance.now() - start })
    if (model.state !== 'ready') return

    const ids = pack.DraftPack.map(Number)
    const samples: number[] = []
    for (let i = 0; i < 100; i++) {
      const t = performance.now()
      const result = await models.score('TRK', 'QuickDraft', ids, ids, 1, 0)
      samples.push(performance.now() - t)
      if (!result?.cards.every(c => c.grade && c.ev !== null)) throw new Error('Incomplete scores')
    }
    samples.sort((a, b) => a - b)
    const t = performance.now()
    const inferred = models.setForGrpIds(ids)
    console.log({ warmMedianMs: samples[49], warmP95Ms: samples[94], inferred, firstInferenceMs: performance.now() - t })
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
}
void main()
