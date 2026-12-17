/**
 * Owns the bundled DraftFM model: one loaded scorer per (set, format), the
 * per-set P1P1 curve for percentile grades (computed once, cached on disk),
 * and a status the UI can show. All local — no network.
 */
import { existsSync, mkdirSync, readdirSync, readFileSync, unlinkSync, writeFileSync } from 'fs'
import { join } from 'path'
import { DraftFM, rankScores, type CardScore } from './draftfm'
import { curveDigest, modelDigest } from './files'
import { indexCards } from '../data/card-index'
import { loadArenaCards } from '../data/arena-cards'
import { findBundleRoot, readAssetsIdentity, readBundleIndex, loadSetBundle, type BundleIndex, type SetBundle } from '../data/bundle'
import { gradeForPercentile, percentileOf, type Grade } from '../../shared/grades'

/** Model availability shown by the draft UI. */
type ModelState = 'ready' | 'loading' | 'no-bundle' | 'no-set' | 'error'

/** Load/status metadata for the currently requested set and format. */
interface ModelStatus {
  state: ModelState
  modelId: string | null
  modelTag: string | null
  set: string | null
  format: string | null
  message: string | null
  /** Sets the bundle can score. */
  sets: string[]
}

/** One scored card enriched with pool-relative and set-relative grades. */
export interface ScoredCard extends CardScore {
  /** "For your pool": set-relative percentile of the card's pool-conditioned score. */
  percentile: number | null
  grade: Grade | null
  /** Raw set rating: P1P1 / empty-pool percentile (the paper's forecast scale). */
  setPercentile: number | null
  setGrade: Grade | null
}

interface Loaded {
  key: string
  model: DraftFM
  curve: Float32Array
  baseline: Float32Array
  inFlight: Set<Promise<Float32Array>>
  /** grpId -> asset row */
  rowByGrp: ReadonlyMap<number, number>
}

/** Loads and caches the one local DraftFM scorer needed by the live draft. */
export class ModelManager {
  private root: string | null
  private index: BundleIndex | null
  private loaded: Loaded | null = null
  private loading: Promise<Loaded | null> | null = null
  private modelHash?: Promise<string>
  private lastError: string | null = null
  /** A key whose load failed permanently; retrying it costs a full reload. */
  private failedKey: string | null = null

  constructor(private cacheDir: string, rootOverride?: string) {
    this.root = rootOverride ?? findBundleRoot()
    this.index = this.root ? readBundleIndex(this.root) : null
  }

  /** Shipped model version tag, or null when no bundle is available. */
  get modelTag(): string | null { return this.index?.modelTag ?? null }
  /** Shipped set codes in stable display order. */
  get sets(): string[] { return this.index ? Object.keys(this.index.sets).sort() : [] }
  /** Whether a set has both index metadata and model assets. */
  hasSet(set: string): boolean { return !!this.index && !!this.index.sets[set] && !!this.root && existsSync(join(this.root, 'sets', set, 'assets.npz')) }
  /** Load static card metadata for a set without loading ONNX sessions. */
  bundleFor(set: string): SetBundle | null { return this.root ? loadSetBundle(this.root, set) : null }

  private candidates: Map<number, string[]> | null = null

  /** Require one unambiguous majority. Shared reprints alone cannot identify a set. */
  setForGrpIds(grpIds: number[]): string | null {
    if (!this.root || !grpIds.length) return null
    if (!this.candidates) {
      const arena = loadArenaCards(this.root)
      this.candidates = new Map()
      for (const set of this.sets) {
        if (!this.hasSet(set)) continue
        try {
          const identity = readAssetsIdentity(join(this.root, 'sets', set, 'assets.npz'))
          for (const g of indexCards(identity, arena).rowByGrp.keys()) {
            const candidates = this.candidates.get(g)
            if (candidates) candidates.push(set)
            else this.candidates.set(g, [set])
          }
        } catch (error) { console.warn(`[Model] Cannot infer ${set}`, error) }
      }
    }
    const hits = new Map<string, number>()
    for (const g of grpIds) {
      for (const set of this.candidates.get(g) ?? []) hits.set(set, (hits.get(set) ?? 0) + 1)
    }
    const [first, second] = [...hits].sort((a, b) => b[1] - a[1])
    return first && first[1] * 2 > grpIds.length && first[1] !== second?.[1] ? first[0] : null
  }

  private key(set: string, format: string | null): string {
    return `${set}:${format && /sealed/i.test(format) ? 'PremierDraft' : format ?? 'PremierDraft'}`
  }

  /** Report model readiness for a requested set and format. */
  status(set: string | null, format: string | null): ModelStatus {
    const key = set && this.key(set, format)
    const base = { modelId: this.loaded?.key === key ? this.loaded.model.modelId : null, modelTag: this.index?.modelTag ?? null, set, format, sets: this.sets, message: null as string | null }
    if (!this.index) return { ...base, state: 'no-bundle', message: 'model bundle missing' }
    if (!set) return { ...base, state: 'ready' }
    if (!this.hasSet(set)) return { ...base, state: 'no-set', message: `${set} not in bundle` }
    if (this.loaded?.key === key) return { ...base, state: 'ready' }
    if (this.failedKey === key && this.lastError) return { ...base, state: 'error', message: this.lastError }
    return { ...base, state: 'loading' }
  }

  /**
   * Load (or reuse) the scorer for a set/format. Null when not scoreable.
   *
   * A load that fails is not retried for the same key. The failures here are
   * permanent — a manifest-hash mismatch, a corrupt npz — and retrying meant
   * re-running the full asset decode and card-encoder forward pass on EVERY
   * pack, for the rest of the draft, each attempt leaking another native
   * session. The error is reported once and stands until the key changes.
   */
  async ensure(set: string, format: string): Promise<Loaded | null> {
    format = /sealed/i.test(format) ? 'PremierDraft' : format
    const key = `${set}:${format}`
    if (this.loaded?.key === key) return this.loaded
    if (this.failedKey === key) return null
    // Await an in-flight load whatever its key: starting a second concurrent
    // load let the winner release a model the loser (or a live scorePack) was
    // still using, and onnxruntime does not survive that.
    while (this.loading) {
      const l = await this.loading
      if (l?.key === key) return l
      if (this.loaded?.key === key) return this.loaded
      if (this.failedKey === key) return null
    }
    if (!this.root || !this.index || !this.hasSet(set)) return null
    const bundle = loadSetBundle(this.root, set)
    if (!bundle) return null
    this.loading = (async () => {
      let model: DraftFM | undefined
      try {
        const start = performance.now()
        const old = this.loaded
        // Read cache inputs in parallel with session initialization. A failed
        // cache read must never block scoring or admit an unverified curve.
        this.modelHash ??= modelDigest(this.index!.modelDir)
        const digest = curveDigest(bundle.assetsPath, this.modelHash).catch(err => {
          console.warn('[Model] Skipping grade cache:', err)
          return null
        })
        model = await DraftFM.load(this.index!.modelDir, set, format, bundle.assetsPath, bundle)
        const baseline = await this.curveFor(model, set, format, await digest)
        this.loaded = { key, model, baseline, curve: baseline.slice().sort(), inFlight: new Set(), rowByGrp: bundle.rowByGrp }
        console.log(`[Model] ${set}: ${model.modelId} ${format} ready in ${(performance.now() - start).toFixed(1)} ms`)
        this.lastError = null
        this.failedKey = null
        // Retire the previous model only after the new one is in place, and
        // only once nothing is still scoring against it.
        if (old && old !== this.loaded) void this.retire(old)
        return this.loaded
      } catch (err) {
        if (model) await model.release().catch(e => console.error('[Model] release failed:', e))
        this.lastError = err instanceof Error ? err.message : String(err)
        this.failedKey = key
        console.error('[Model] load failed:', this.lastError)
        return null
      } finally {
        this.loading = null
      }
    })()
    return this.loading
  }

  /** Release a superseded model once its in-flight scores have finished. */
  private async retire(old: Loaded): Promise<void> {
    await Promise.allSettled(old.inFlight)
    try { await old.model.release() } catch (err) { console.error('[Model] release failed:', err) }
  }

  /**
   * P1P1 curve: every card in the set scored at pack 1 pick 1 with an empty
   * pool (the paper's forecast recipe). Keyed by set, format, model and assets.
   */
  private async curveFor(model: DraftFM, set: string, format: string, digest: string | null): Promise<Float32Array> {
    if (!digest) return model.setLogits([], 0, 0)
    const tag = this.index!.modelTag
    // The key holds a digest of the set's assets.npz, so any change to the
    // bundle computes a new curve. The feature manifest hash used before is
    // the same for every build under one model: ECL's picks-per-pack fix kept
    // its 293 rows, and the only other check is on row COUNT, so 0.2.0's curve
    // would have been reused.
    const prefix = `p1p1-${tag}-${set}-${format}-`
    const name = `${prefix}${digest}.json`
    const file = join(this.cacheDir, name)
    let logits: number[] | null = null
    if (existsSync(file)) {
      try { logits = JSON.parse(readFileSync(file, 'utf8')) as number[] } catch { logits = null }
    }
    if (!Array.isArray(logits) || logits.length !== model.setSize || !logits.every(Number.isFinite)) {
      const raw = await model.setLogits([], 0, 0)
      logits = Array.from(raw)
      try {
        mkdirSync(this.cacheDir, { recursive: true })
        writeFileSync(file, JSON.stringify(logits))
        // Curves of earlier builds of this set can never be read again.
        for (const old of readdirSync(this.cacheDir)) {
          if (old !== name && old.startsWith(prefix) && /^[0-9a-f]+\.json$/.test(old.slice(prefix.length))) unlinkSync(join(this.cacheDir, old))
        }
      } catch { /* cache is best-effort */ }
    }
    return Float32Array.from(logits)
  }

  /** Score a pack; pack/pick numbers are 0-based (model convention). */
  async score(set: string, format: string, pack: number[], pool: number[], pack0: number, pick0: number, picksPerPack?: number): Promise<{ modelId: string; cards: ScoredCard[] } | null> {
    let l = await this.ensure(set, format)
    // Another load can finish between ensure resolving and this continuation.
    while (l && l !== this.loaded) l = await this.ensure(set, format)
    if (!l) return null

    // DraftFM scores each candidate independently given pool and context.
    // Use the same logits for the grade and the pack softmax. Only the
    // latter is normalized over the actual pack. See draftfm.test.ts.
    const { baseline, curve, model, rowByGrp, inFlight } = l
    let logits = baseline
    if (pool.length || pack0 || pick0 || (picksPerPack && picksPerPack !== model.defaultPackSize)) {
      const running = model.setLogits(pool, pack0, pick0, picksPerPack)
      inFlight.add(running)
      try { logits = await running } finally { inFlight.delete(running) }
    }
    const sorted = logits === baseline ? curve : logits.slice().sort()
    const scores = rankScores(pack, pack.map(g => {
      const row = rowByGrp.get(g)
      return row === undefined ? null : logits[row]
    }))
    return {
      modelId: model.modelId,
      cards: scores.map(s => {
        const row = rowByGrp.get(s.grpId)
        const setPercentile = row === undefined ? null : percentileOf(baseline[row], curve)
        const percentile = s.ev === null ? null : percentileOf(s.ev, sorted)
        return { ...s, percentile, grade: percentile === null ? null : gradeForPercentile(percentile),
          setPercentile, setGrade: setPercentile === null ? null : gradeForPercentile(setPercentile) }
      })
    }
  }

  /** Intrinsic (P1P1) grade for a card, if the set is loaded. */
  intrinsic(grpId: number, set?: string | null, format: string | null = null): { percentile: number; grade: Grade } | null {
    const l = this.loaded
    if (!l || (set !== undefined && (!set || this.key(set, format) !== l.key))) return null
    const row = l.rowByGrp.get(grpId)
    if (row === undefined) return null
    const percentile = percentileOf(l.baseline[row], l.curve)
    return { percentile, grade: gradeForPercentile(percentile) }
  }
}
