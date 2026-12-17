import { DraftParser } from '../main/parser/draft-parser'
import { describe, expect, it, vi } from 'vitest'
import { DraftCoordinator } from '../main/draft/coordinator'
import type { DraftSessionSnapshot } from '../main/parser/draft-session'
import type { DraftState } from '../shared/state'

// A stub ModelManager: knows two cards, prefers grpId 2, and grades them.
function stubModels() {
  const bundle = {
    set: 'DSK', dir: '', assetsPath: '', picksPerPack: 14, manifestHash: 'x',
    cards: new Map([
      [1, { grpId: 1, name: 'Murder', rarity: 'common', colors: 'B', colorIdentity: 'B', manaCost: '{1}{B}{B}', manaValue: 3, type: 'Instant', scryfallId: 'scry-murder' }],
      [2, { grpId: 2, name: 'Funeral Room', rarity: 'mythic', colors: 'B', colorIdentity: 'WB', manaCost: '{2}{B}', manaValue: 3, type: 'Enchantment — Room', scryfallId: 'scry-funeral-room' }]
    ]),
    scryfallUpdatedAt: '2026-08-15',
    names: ['Murder', 'Funeral Room']
  }
  const calls: unknown[] = []
  return {
    calls,
    bundleFor: () => bundle,
    ensure: vi.fn(async () => ({})),
    modelTag: 'v',
    status: () => ({ state: 'ready' as const, modelId: '_foundation/v', modelTag: 'v', set: 'DSK', format: 'QuickDraft', message: null, sets: ['DSK'] }),
    intrinsic: (g: number) => (g === 2 ? { percentile: 0.97, grade: 'A' as const } : g === 1 ? { percentile: 0.4, grade: 'C' as const } : null),
    score: vi.fn(async (set: string, format: string, pack: number[], pool: number[], pack0: number, pick0: number) => {
      calls.push({ set, format, pack, pool, pack0, pick0 })
      const cards = pack.map(g => ({ grpId: g, ev: g === 2 ? 2.5 : g === 1 ? 0.3 : null, prob: g === 2 ? 0.9 : g === 1 ? 0.1 : null, rank: g === 2 ? 1 : g === 1 ? 2 : 3, percentile: g === 2 ? 0.97 : g === 1 ? 0.4 : null, grade: g === 2 ? 'A' as const : g === 1 ? 'C' as const : null }))
      return { modelId: '_foundation/v', cards }
    })
  }
}

function snap(over: Partial<DraftSessionSnapshot>): DraftSessionSnapshot {
  return { draftId: 'd1', eventName: 'QuickDraft_DSK_20260811', set: 'DSK', format: 'QuickDraft', state: 'active', isBotDraft: true, currentPack: null, picks: [], pool: [], ...over }
}

const flush = () => new Promise(r => setTimeout(r, 0))

describe('DraftCoordinator', () => {
  it('restores a sealed pool from a course listing and grades it without draft picks', async () => {
    const models = stubModels()
    const c = new DraftCoordinator(models as never, { append() {} } as never)
    const parser = new DraftParser()
    parser.on('draft-start', s => c.onDraftStart(s))
    parser.on('draft-end', s => c.onDraftEnd(s))
    c.setReplaying(true)
    parser.handleLine('<== EventGetCoursesV2(abc)')
    parser.handleLine(JSON.stringify({ Courses: [{ CourseId: 'sealed-restart',
      InternalEventName: 'Sealed_DSK_20260929', CurrentModule: 'DeckSelect', CardPool: [1, 2, 2] }] }))
    c.resumeAfterReplay()
    await flush()
    expect(c.current.phase).toBe('complete')
    expect(c.current.format).toBe('Sealed')
    expect(c.current.pool.map(card => card.setPercentile)).toEqual([0.4, 0.97, 0.97])
    expect(c.current.picks).toEqual([])
    expect(models.score).not.toHaveBeenCalled()
    c.idle()
  })

  it('keeps the completed pool available until explicitly dismissed', () => {
    vi.useFakeTimers()
    const c = new DraftCoordinator(stubModels() as never, { append() {} } as never)
    try {
      c.setReplaying(true)
      c.onDraftStart(snap({ pool: [1] }))
      c.onDraftEnd(snap({ state: 'complete', pool: [1, 2] }))

      expect(c.current.phase).toBe('complete')
      expect(c.current.pool.map(card => card.name)).toEqual(['Murder', 'Funeral Room'])

      vi.advanceTimersByTime(60 * 60_000)
      expect(c.current.phase).toBe('complete')
      expect(c.current.pool).toHaveLength(2)

      c.idle()
      expect(c.current.phase).toBe('idle')
      expect(c.current.pool).toEqual([])
    } finally {
      c.idle()
      vi.useRealTimers()
    }
  })

  it('start → pack → scores → pick → end, with 0-based model indexing', async () => {
    const models = stubModels()
    const history = { append: vi.fn() }
    const c = new DraftCoordinator(models as never, history as never)
    const states: DraftState[] = []
    c.on('state', s => states.push(s))

    c.onDraftStart(snap({}))
    expect(c.current.phase).toBe('active')
    expect(c.current.picksPerPack).toBe(14)
    expect(c.current.snapshot.model).toBe('v')
    expect(c.current.snapshot.scryfall).toBe('2026-08-15')

    c.onDraftPack(snap({ currentPack: { pack: 1, pick: 1, grpIds: [1, 2, 999] } }))
    expect(c.current.scoring).toBe(true)
    expect(c.current.cards.map(r => r.name)).toEqual(['Murder', 'Funeral Room', 'Card #999'])
    await flush(); await flush()
    expect(models.calls[0]).toMatchObject({ pack0: 0, pick0: 0, pool: [] })
    expect(c.current.scoring).toBe(false)
    const fr = c.current.cards.find(r => r.grpId === 2)!
    expect(fr.rank).toBe(1); expect(fr.grade).toBe('A'); expect(fr.ev).toBe(2.5)
    expect(fr.colors).toBe('B')
    expect(fr.colorIdentity).toBe('WB')
    expect(fr.scryfallId).toBe('scry-funeral-room')
    expect(fr.imageUrl).toBeNull()
    expect(c.current.cards.find(r => r.grpId === 999)?.scryfallId).toBe('')
    // A card with no bundle entry must be flagged, not just given placeholder
    // fields: the badge grid and the picker both refuse on it, because one
    // unidentified card shifts every cell after it.
    expect(c.current.cards.find(r => r.grpId === 999)?.unresolved).toBe(true)
    expect(c.current.cards.find(r => r.grpId === 2)?.unresolved).toBeUndefined()

    c.onDraftPick(snap({ currentPack: { pack: 1, pick: 1, grpIds: [1, 2, 999] }, pool: [1] }), { pack: 1, pick: 1, grpIds: [1], packGrpIds: [1, 2, 999] })
    expect(c.current.picks).toHaveLength(1)
    expect(c.current.picks[0]).toMatchObject({ grpId: 1, name: 'Murder', recommendedGrpId: 2, recommendedName: 'Funeral Room', takenRank: 2 })
    expect(c.current.cards).toEqual([]) // stale pack dropped until the next lands
    expect(c.current.pool.map(r => r.grpId)).toEqual([1])
    expect(history.append).toHaveBeenCalledWith(expect.objectContaining({ type: 'pick', grpId: 1, recommendedGrpId: 2 }))

    c.onDraftPack(snap({ currentPack: { pack: 2, pick: 3, grpIds: [2] }, pool: [1] }))
    await flush(); await flush()
    expect(models.calls[1]).toMatchObject({ pack0: 1, pick0: 2, pool: [1] })

    c.onDraftEnd(snap({ state: 'complete', pool: [1, 2] }))
    expect(c.current.phase).toBe('complete')
    expect(history.append).toHaveBeenCalledWith(expect.objectContaining({ type: 'draft-end' }))
    c.idle()
    expect(c.current.phase).toBe('idle')
    expect(states.every((s, i) => i === 0 || s.seq > states[i - 1].seq)).toBe(true)
  })

  it('ignores stale score results when a newer pack landed', async () => {
    const models = stubModels()
    let release: (() => void) | null = null
    models.score = vi.fn(async (_s, _f, pack: number[]) => {
      if (pack[0] === 1) await new Promise<void>(r => { release = r })
      return { modelId: 'm', cards: pack.map(g => ({ grpId: g, ev: 1, prob: 1, rank: 1, percentile: 0.5, grade: 'C' as const })) }
    }) as never
    const c = new DraftCoordinator(models as never, { append() {} } as never)
    c.onDraftStart(snap({}))
    c.onDraftPack(snap({ currentPack: { pack: 1, pick: 1, grpIds: [1] } }))
    c.onDraftPack(snap({ currentPack: { pack: 1, pick: 2, grpIds: [2] } }))
    await flush()
    release!()
    await flush(); await flush()
    expect(c.current.pick).toBe(2)
    expect(c.current.cards[0].grpId).toBe(2)
    expect(c.current.cards[0].ev).toBe(1) // second pack scored
  })

  it('does not score while replaying, but does persist, then resumes', async () => {
    const models = stubModels()
    const history = { append: vi.fn() }
    const c = new DraftCoordinator(models as never, history as never)
    c.setReplaying(true)
    c.onDraftStart(snap({}))
    c.onDraftPack(snap({ currentPack: { pack: 1, pick: 1, grpIds: [1, 2] } }))
    await flush()
    expect(models.score).not.toHaveBeenCalled()
    // Persisted even during replay: Arena keeps one backup log, so a draft's
    // picks survive exactly one restart of the game and this file is where
    // they live afterwards. DraftHistory rejects duplicates by identity.
    expect(history.append).toHaveBeenCalled()
    c.resumeAfterReplay()
    await flush(); await flush()
    expect(models.score).toHaveBeenCalledTimes(1)
    expect(c.current.cards.find(r => r.grpId === 2)!.rank).toBe(1)
  })

  it('backfills model comparisons for replayed picks after resume', async () => {
    const models = stubModels()
    const history = { append: vi.fn() }
    const c = new DraftCoordinator(models as never, history as never)
    c.setReplaying(true)
    c.onDraftStart(snap({}))
    const picks = [
      { pack: 1, pick: 1, grpIds: [1], packGrpIds: [1, 2, 999] },
      { pack: 1, pick: 2, grpIds: [2], packGrpIds: [2, 999] },
      { pack: 1, pick: 3, grpIds: [999], packGrpIds: [999, 2] }
    ]
    const live = snap({ picks, pool: [1, 2, 999], currentPack: { pack: 1, pick: 4, grpIds: [1] } })
    for (const p of picks) c.onDraftPick(live, p)
    expect(c.current.picks).toHaveLength(3)
    expect(c.current.picks.every(p => p.recommendedGrpId === null && p.takenRank === null)).toBe(true)
    expect(models.score).not.toHaveBeenCalled()

    const before = c.current.seq
    c.resumeAfterReplay()
    await flush(); await flush(); await flush(); await flush()

    // Live pack + three historical packs, each against the pool at the time.
    expect(models.calls).toContainEqual({ set: 'DSK', format: 'QuickDraft', pack: [1, 2, 999], pool: [], pack0: 0, pick0: 0 })
    expect(models.calls).toContainEqual({ set: 'DSK', format: 'QuickDraft', pack: [2, 999], pool: [1], pack0: 0, pick0: 1 })
    expect(models.calls).toContainEqual({ set: 'DSK', format: 'QuickDraft', pack: [999, 2], pool: [1, 2], pack0: 0, pick0: 2 })
    expect(c.current.picks[0]).toMatchObject({ grpId: 1, recommendedGrpId: 2, recommendedName: 'Funeral Room', takenRank: 2, ev: 0.3 })
    expect(c.current.picks[1]).toMatchObject({ grpId: 2, recommendedGrpId: null, recommendedName: null, takenRank: null, ev: null })
    expect(c.current.picks[2]).toMatchObject({ grpId: 999, recommendedGrpId: null, recommendedName: null, takenRank: null, ev: null })
    expect(c.current.seq).toBeGreaterThan(before)
    // The three replayed picks were persisted as they arrived; the backfill
    // itself writes nothing further, since those rows already exist.
    expect(history.append.mock.calls.filter(c => c[0].type === 'pick')).toHaveLength(3)
  })

  it('abandons a backfill when a newer draft starts mid-way', async () => {
    const models = stubModels()
    let release: (() => void) | null = null
    const inner = models.score
    models.score = vi.fn(async (...args: Parameters<typeof inner>) => {
      if (args[2].length === 3) await new Promise<void>(r => { release = r })
      return inner(...args)
    }) as never
    const c = new DraftCoordinator(models as never, { append() {} } as never)
    c.setReplaying(true)
    c.onDraftStart(snap({}))
    const picks = [
      { pack: 1, pick: 1, grpIds: [1], packGrpIds: [1, 2, 999] },
      { pack: 1, pick: 2, grpIds: [2], packGrpIds: [2, 999] }
    ]
    const old = snap({ picks, pool: [1, 2] })
    for (const p of picks) c.onDraftPick(old, p)
    c.resumeAfterReplay()
    await flush()
    // A fresh draft lands while the first historical pack is still scoring.
    c.onDraftStart(snap({ draftId: 'd2' }))
    release!()
    await flush(); await flush(); await flush()
    expect(c.current.picks).toEqual([])
    expect(models.calls.filter(x => (x as { pack: number[] }).pack.length === 2)).toHaveLength(0) // never reached pick 2
  })
})

describe('DraftCoordinator — set inference when the log replay lost the event name', () => {
  it('adopts the set whose bundle knows the pack cards, then names cards and scores', async () => {
    const models = stubModels()
    const inferred: number[][] = []
    ;(models as unknown as { setForGrpIds: (g: number[]) => string | null }).setForGrpIds = g => { inferred.push(g); return g.includes(2) ? 'DSK' : null }
    const c = new DraftCoordinator(models as never, { append() {} } as never)
    c.setReplaying(true)
    // A session reconstructed from Draft.Notify alone: no set, no format, human draft.
    const nameless = snap({ eventName: null, set: null, format: null, isBotDraft: false, currentPack: { pack: 1, pick: 3, grpIds: [1, 2] } })
    c.onDraftStart(nameless)
    c.onDraftPack(nameless)
    c.setReplaying(false)
    c.resumeAfterReplay()
    await flush(); await flush()

    expect(inferred.length).toBeGreaterThan(0)
    expect(c.current.set).toBe('DSK')
    expect(c.current.format).toBe('PremierDraft')
    expect(c.current.cards.map(card => card.name).sort()).toEqual(['Funeral Room', 'Murder'])
    expect(c.current.cards.find(card => card.grpId === 2)?.rank).toBe(1)
  })

  it('leaves the state untouched when no bundle matches', () => {
    const models = stubModels()
    ;(models as unknown as { setForGrpIds: (g: number[]) => string | null }).setForGrpIds = () => null
    const c = new DraftCoordinator(models as never, { append() {} } as never)
    const nameless = snap({ eventName: null, set: null, format: null, isBotDraft: false, currentPack: { pack: 1, pick: 3, grpIds: [99] } })
    c.onDraftStart(nameless)
    c.onDraftPack(nameless)
    expect(c.current.set).toBeNull()
    expect(c.current.cards.map(card => card.name)).toEqual(['Card #99'])
  })
})

describe('picks per pack is learned from the pack Arena dealt', () => {
  it('replaces the bundle guess with the size of a complete pack, and never shrinks mid-pack', () => {
    // LCI ships picks_per_pack 14 and deals 15. Nothing caught that: the HUD
    // drew 14 dots and read x/42 for a 45-pick draft, start to finish. The
    // pack on screen is the truth, and it is there on the very first pick.
    const c = new DraftCoordinator(stubModels() as never, { append() {} } as never)
    try {
      c.setReplaying(true)
      const pack = (pick: number, n: number) =>
        snap({ currentPack: { pack: 1, pick, grpIds: Array.from({ length: n }, (_, i) => i + 1) }, pool: [] })

      c.onDraftStart(snap({ pool: [] }))
      expect(c.current.picksPerPack).toBe(14)   // the bundle's guess, before any pack

      c.onDraftPack(pack(1, 15))
      expect(c.current.picksPerPack).toBe(15)
      expect(c.current.totalPicks).toBe(45)

      // Mid-pack the count is only a lower bound: taken cards are gone.
      c.onDraftPack(pack(8, 8))
      expect(c.current.picksPerPack).toBe(15)
    } finally {
      c.idle()
    }
  })

  it('does not mistake pack size for picks per pack in a Pick-Two event', () => {
    // Two cards leave the pack per pick, so a 14-card pack is 7 picks. Adopting
    // the pack size would reproduce the very defect this replaced: a HUD
    // counting to 42 for a 21-pick draft.
    const c = new DraftCoordinator(stubModels() as never, { append() {} } as never)
    try {
      c.setReplaying(true)
      c.onDraftStart(snap({ pool: [] }))
      const live = snap({ currentPack: { pack: 1, pick: 1, grpIds: [1, 2] }, pool: [] })
      c.onDraftPick(live, { pack: 1, pick: 1, grpIds: [1, 2], packGrpIds: [1, 2] })
      c.onDraftPack(snap({ currentPack: { pack: 1, pick: 2, grpIds: Array.from({ length: 12 }, (_, i) => i + 1) }, pool: [] }))
      expect(c.current.picksPerPack).toBe(14)   // the bundle's value, not 13
    } finally { c.idle() }
  })
})

describe('restoring a draft from our own history', () => {
  const recorded = {
    eventName: 'QuickDraft_DSK_20260811', draftId: null, set: 'DSK', format: 'QuickDraft',
    pool: [1, 2], picks: [{ pack: 1, pick: 1, grpId: 1, name: 'Murder' }],
    complete: true, at: new Date().toISOString()
  }
  const historyWith = (draft: unknown) => ({ append: vi.fn(), lastDraft: vi.fn(() => draft) })

  it('rebuilds the pool when replay found nothing at all', () => {
    // Arena has rotated past the draft and its servers no longer serve the pool
    // because the deck was submitted. This file is all that is left.
    const history = historyWith(recorded)
    const c = new DraftCoordinator(stubModels() as never, history as never)
    try {
      c.setReplaying(true)
      c.resumeAfterReplay()
      expect(c.current.phase).toBe('complete')
      expect(c.current.set).toBe('DSK')
      expect(c.current.pool.map(r => r.name)).toEqual(['Murder', 'Funeral Room'])
      expect(c.current.picks).toHaveLength(1)
      expect(c.current.restoredFromHistory).toBe(true)
    } finally { c.idle() }
  })

  it('grades a restored pool once the model loads', async () => {
    // There is no parser snapshot behind a restored draft, and the model
    // refresh used to require one: the model stayed on "loading" forever and
    // the pool stayed ungraded, so the deckbuild advisor fell back to
    // heuristics and cut the best card in the pool.
    const history = historyWith(recorded)
    const c = new DraftCoordinator(stubModels() as never, history as never)
    try {
      c.setReplaying(true)
      c.resumeAfterReplay()
      await flush(); await flush()
      expect(c.current.model.state).toBe('ready')
      expect(c.current.pool.find(r => r.grpId === 2)!.grade).toBe('A')
    } finally { c.idle() }
  })

  it('never overwrites a draft the log already supplied', () => {
    const history = historyWith(recorded)
    const c = new DraftCoordinator(stubModels() as never, history as never)
    try {
      c.setReplaying(true)
      c.onDraftStart(snap({ pool: [2] }))
      c.resumeAfterReplay()
      expect(history.lastDraft).not.toHaveBeenCalled()
      expect(c.current.restoredFromHistory).toBeFalsy()
    } finally { c.idle() }
  })

  it('stays idle when there is nothing recorded, or no set to score it with', () => {
    for (const draft of [null, { ...recorded, set: null }]) {
      const c = new DraftCoordinator(stubModels() as never, historyWith(draft) as never)
      try {
        c.setReplaying(true)
        c.resumeAfterReplay()
        expect(c.current.phase).toBe('idle')
      } finally { c.idle() }
    }
  })
})

describe('restore is bounded in age', () => {
  const old = {
    eventName: 'QuickDraft_DSK_20260811', draftId: 'c1', set: 'DSK', format: 'QuickDraft',
    pool: [1, 2], picks: [], complete: true, at: new Date(Date.now() - 30 * 86400_000).toISOString()
  }
  it('does not resurrect a draft from months ago', () => {
    // A restored draft is published as complete with a live pool. Unbounded,
    // opening the app long after the last draft handed the deckbuild advisor a
    // stale pool to build, confidently, for half an hour.
    const c = new DraftCoordinator(stubModels() as never, { append: vi.fn(), lastDraft: () => old } as never)
    try {
      c.setReplaying(true)
      c.resumeAfterReplay()
      expect(c.current.phase).toBe('idle')
    } finally { c.idle() }
  })
  it('still restores one from this evening', () => {
    const fresh = { ...old, at: new Date().toISOString() }
    const c = new DraftCoordinator(stubModels() as never, { append: vi.fn(), lastDraft: () => fresh } as never)
    try {
      c.setReplaying(true)
      c.resumeAfterReplay()
      expect(c.current.phase).toBe('complete')
    } finally { c.idle() }
  })
})

describe('what the model is told, and what it is credited with', () => {
  it('scores at the learned pack size, not the bundle guess', async () => {
    // The display fix learned that LCI deals 15 and left scoring on the
    // bundle's 14, so at P1p15 the position feature was pick/ppp = 14/14 = 1.0
    // and the last two picks of every pack looked identical to the model.
    const models = stubModels()
    const c = new DraftCoordinator(models as never, { append() {} } as never)
    try {
      c.onDraftStart(snap({ pool: [] }))
      c.onDraftPack(snap({ currentPack: { pack: 1, pick: 1, grpIds: Array.from({ length: 15 }, (_, i) => i + 1) }, pool: [] }))
      await flush(); await flush()
      expect(c.current.picksPerPack).toBe(15)
      expect(models.score).toHaveBeenCalledWith('DSK', 'QuickDraft', expect.anything(), [], 0, 0, 15)
    } finally { c.idle() }
  })

  it('records no recommendation for a pack the model could not score', async () => {
    // An unscored pack still ranks its cards, in log order. Taking rank 1
    // regardless recorded the pack's first card as "what the model wanted" and
    // wrote it to history, permanently polluting the agreement stats.
    const models = stubModels()
    models.score = vi.fn(async (_s: string, _f: string, pack: number[]) => ({
      modelId: 'm',
      cards: pack.map((g, i) => ({ grpId: g, ev: null, prob: null, rank: i + 1, percentile: null, grade: null }))
    })) as never
    const history = { append: vi.fn() }
    const c = new DraftCoordinator(models as never, history as never)
    try {
      c.onDraftStart(snap({ pool: [] }))
      const live = snap({ currentPack: { pack: 1, pick: 1, grpIds: [1, 2] }, pool: [] })
      c.onDraftPack(live)
      await flush(); await flush()
      c.onDraftPick(live, { pack: 1, pick: 1, grpIds: [1], packGrpIds: [1, 2] })
      expect(c.current.picks[0].recommendedGrpId).toBeNull()
      const row = history.append.mock.calls.map(a => a[0]).find(e => e.type === 'pick')
      expect(row.recommendedGrpId).toBeNull()
    } finally { c.idle() }
  })
})

it('replays silently, then grades a forced pick without claiming agreement', async () => {
  const models = stubModels()
  models.score = vi.fn(async () => ({ modelId: 'm', cards: [
    { grpId: 2, rank: 1, ev: 1, prob: 1, grade: 'A', percentile: .98 }
  ] })) as never
  const c = new DraftCoordinator(models as never, { append() {} } as never)
  const onState = vi.fn()
  c.on('state', onState)
  const live = snap({ currentPack: { pack: 2, pick: 14, grpIds: [2] } })
  c.setReplaying(true)
  c.onDraftStart(live)
  c.onDraftPack(live)
  expect(onState).not.toHaveBeenCalled()
  c.resumeAfterReplay()
  await flush()
  expect(c.current.cards[0]).toMatchObject({ grade: 'A', rank: null, prob: null })
  c.onDraftPick(live, { pack: 2, pick: 14, grpIds: [2], packGrpIds: [2] })
  expect(c.current.picks[0]).toMatchObject({ recommendedGrpId: null, takenRank: null })
})

it('ends a failed score, then recovers on the next pack', async () => {
  const models = stubModels()
  models.score.mockRejectedValueOnce(new Error('inference failed'))
  const c = new DraftCoordinator(models as never, { append() {} } as never)
  const log = vi.spyOn(console, 'error').mockImplementation(() => {})
  try {
    c.onDraftPack(snap({ currentPack: { pack: 1, pick: 1, grpIds: [1, 2] } }))
    await flush()
    expect(c.current).toMatchObject({ scoring: false, model: { state: 'error' } })
    c.onDraftPack(snap({ currentPack: { pack: 1, pick: 2, grpIds: [1, 2] } }))
    await flush()
    expect(c.current).toMatchObject({ scoring: false, model: { state: 'ready' } })
  } finally { log.mockRestore() }
})
