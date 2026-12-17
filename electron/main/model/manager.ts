/**
 * Owns the bundled DraftFM model: one loaded scorer per (set, format), the
 * per-set P1P1 curve for percentile grades (computed once, cached on disk),
 * and a status the UI can show. All local — no network.
 */
import { createHash } from 'crypto'
import { existsSync, mkdirSync, readdirSync, readFileSync, unlinkSync, writeFileSync } from 'fs'
import { join } from 'path'
import { DraftFM, type CardScore } from './draftfm'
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
  /** grpId -> P1P1 logit, for per-card percentile lookups */
  p1p1ByGrp: Map<number, number>
  /** grpId -> asset row */
  rowByGrp: ReadonlyMap<number, number>
}

/** First 16 hex digits of the sha256 of a set's assets.npz: its curve cache key. */
export function assetsDigest(assetsPath: string): string {
  return createHash('sha256').update(readFileSync(assetsPath)).digest('hex').slice(0, 16)
}

/** Loads and caches the one local DraftFM scorer needed by the live draft. */
export class ModelManager {
  private root: string | null
  private index: BundleIndex | null
  private loaded: Loaded | null = null
  private loading: Promise<Loaded | null> | null = null
  private lastError: string | null = null
  /** A key whose load failed permanently; retrying it costs a full reload. */
  private failedKey: string | null = null
  /** Resolves when the most recent scorePack has settled. */
  private inFlight: Promise<void> = Promise.resolve()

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

  /** Report model readiness for a requested set and format. */
  status(set: string | null, format: string | null): ModelStatus {
    const base = { modelId: this.loaded?.model.modelId ?? null, modelTag: this.index?.modelTag ?? null, set, format, sets: this.sets, message: null as string | null }
    if (!this.index) return { ...base, state: 'no-bundle', message: 'model bundle missing' }
    if (!set) return { ...base, state: 'ready' }
    if (!this.hasSet(set)) return { ...base, state: 'no-set', message: `${set} not in bundle` }
    if (this.loaded && this.loaded.key === `${set}:${format && /sealed/i.test(format) ? 'PremierDraft' : format}`) return { ...base, state: 'ready' }
    if (this.lastError) return { ...base, state: 'error', message: this.lastError }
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
    if (this.loading) {
      const l = await this.loading
      if (l?.key === key) return l
      if (this.loaded?.key === key) return this.loaded
      if (this.failedKey === key) return null
    }
    if (!this.root || !this.index || !this.hasSet(set)) return null
    const bundle = loadSetBundle(this.root, set)
    if (!bundle) return null
    this.loading = (async () => {
      try {
        const old = this.loaded
        const model = await DraftFM.load(this.index!.modelDir, set, format, bundle.assetsPath, bundle)
        const curveInfo = await this.curveFor(model, set, format, assetsDigest(bundle.assetsPath))
        this.loaded = { key, model, curve: curveInfo.curve, p1p1ByGrp: curveInfo.byGrp, rowByGrp: bundle.rowByGrp }
        this.lastError = null
        this.failedKey = null
        // Retire the previous model only after the new one is in place, and
        // only once nothing is still scoring against it.
        if (old && old !== this.loaded) void this.retire(old)
        return this.loaded
      } catch (err) {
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
    try { await this.inFlight } catch { /* a failed score still frees the model */ }
    try { await old.model.release() } catch (err) { console.error('[Model] release failed:', err) }
  }

  /**
   * P1P1 curve: every card in the set scored at pack 1 pick 1 with an empty
   * pool (the paper's forecast recipe). Cached per (model tag, set, format,
   * assets digest).
   */
  private async curveFor(model: DraftFM, set: string, format: string, digest: string): Promise<{ curve: Float32Array; byGrp: Map<number, number> }> {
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
    if (!logits || logits.length !== model.setSize) {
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
    const byGrp = new Map<number, number>()
    for (const [grpId, row] of model.grpRows()) byGrp.set(grpId, logits[row])
    return { curve: Float32Array.from(logits).sort(), byGrp }
  }

  /** Score a pack; pack/pick numbers are 0-based (model convention). */
  async score(set: string, format: string, pack: number[], pool: number[], pack0: number, pick0: number, picksPerPack?: number): Promise<{ modelId: string; cards: ScoredCard[] } | null> {
    const l = await this.ensure(set, format)
    if (!l) return null
    // Tracked so a model is never released out from under a running score.
    const running = l.model.scorePack(pack, pool, pack0, pick0, picksPerPack)
    this.inFlight = running.then(() => undefined, () => undefined)
    const scores = await running
    // "For your pool": the whole set scored under the live pool/position, so a
    // card's letter reflects what it is worth to THIS draft; the raw set
    // grade (empty pool, P1P1) is kept alongside for reference.
    const poolCurve = pool.length ? await l.model.setLogits(pool, pack0, pick0) : null
    const poolByRow = poolCurve ? poolCurve : null
    const poolSorted = poolCurve ? Float32Array.from(poolCurve).sort() : null
    return {
      modelId: l.model.modelId,
      cards: scores.map(s => {
        const p1 = l.p1p1ByGrp.get(s.grpId)
        const setPercentile = p1 === undefined ? null : percentileOf(p1, l.curve)
        const setGrade = setPercentile === null ? null : gradeForPercentile(setPercentile)
        let percentile = setPercentile
        let grade = setGrade
        const row = l.rowByGrp.get(s.grpId)
        if (poolByRow && poolSorted && row !== undefined) {
          percentile = percentileOf(poolByRow[row], poolSorted)
          grade = gradeForPercentile(percentile)
        }
        return { ...s, percentile, grade, setPercentile, setGrade }
      })
    }
  }

  /** Intrinsic (P1P1) grade for a card, if the set is loaded. */
  intrinsic(grpId: number): { percentile: number; grade: Grade } | null {
    const l = this.loaded
    if (!l) return null
    const p1 = l.p1p1ByGrp.get(grpId)
    if (p1 === undefined) return null
    const percentile = percentileOf(p1, l.curve)
    return { percentile, grade: gradeForPercentile(percentile) }
  }
}
