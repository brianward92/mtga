/**
 * DraftFM zero-shot pick model, served in-process (onnxruntime-node).
 *
 * Port of mtga/models/draftfm.py (OnnxDraftFMModel) — the paper's foundation
 * model exported as ONNX: card_encoder.onnx (features → card_emb) run ONCE per
 * set to build a table, then scorer.onnx per pick over gathered rows.
 *
 * Bundle layout (electron resources/draftfm/):
 *   model/<tag>/{card_encoder.onnx,card_encoder.onnx.data,scorer.onnx,
 *                scorer.onnx.data,constants.npz,meta.json}
 *   sets/<SET>/assets.npz   per-set assets from scripts/build_set_assets.py
 *
 * Numeric contract (kept identical to Python so fixtures cross-check):
 *   features float32 [N,775] (fp16 in assets, widened) → card_emb [N,d]
 *   scorer inputs: pool_emb f32 [1,P,d], pool_counts i64 [1,P],
 *     pool_mask bool [1,P], pack_emb f32 [1,K,d], pack_mask bool [1,K],
 *     wr_id/games_id/format_id i64 [1], position f32 [1,7],
 *     set_scalars f32 [1,4] (+ set_summary when the export has one)
 *   → logits f32 [1,K]; probs = softmax over known cards.
 */
import { readFileSync, existsSync } from 'fs'
import { join } from 'path'
import * as ort from 'onnxruntime-node'
import { parseNpz, halfArrayToFloat32, type NpyData } from './npz'
import { indexCards, type CardIndex } from '../data/card-index'
import { loadArenaCards } from '../data/arena-cards'

const POOL_COUNT_CAP = 8
const FORMAT_IDS: Record<string, number> = { PremierDraft: 0, TradDraft: 1 }
const OTHER_FORMAT_ID = 2
const DEFAULT_PICKS_PER_PACK = 14

/** One pack card's raw model score, probability, and stable rank. */
export interface CardScore {
  grpId: number
  /** Model logit; null when the card is unknown to the set assets. */
  ev: number | null
  /** Softmax over the pack's known cards; null when unknown. */
  prob: number | null
  /** 1-based rank (unknown cards sort last, keeping input order). */
  rank: number
}

/** Metadata embedded alongside an exported DraftFM model. */
interface DraftFMMeta {
  model_id: string
  kind: string
  manifest_hash?: string
  serving?: { wr_id?: number; games_id?: number }
  feat_dim?: number
  d_model?: number
  [k: string]: unknown
}

/** Decoded per-set feature matrix and Arena-id aliases. */
interface SetAssets {
  set: string
  features: Float32Array // [N, featDim] row-major
  n: number
  featDim: number
  rarityIds: Uint8Array
  names: string[]
  /** name -> grpIds */
  grpIds: Record<string, number[]>
  manifestHash: string
  picksPerPack: number
}

/** Numpy twin of mtga.foundation.model.position_features for one pick. */
export function positionFeatures(pack0: number, pick0: number, picksPerPack: number): Float32Array {
  const ppp = picksPerPack
  const poolSize = pack0 * ppp + pick0
  return Float32Array.from([
    pack0 === 0 ? 1 : 0,
    pack0 === 1 ? 1 : 0,
    pack0 === 2 ? 1 : 0,
    pick0 / ppp,
    Math.max(ppp - 1 - pick0, 0) / ppp,
    poolSize / 45,
    Math.min(poolSize / (3 * ppp), 1)
  ])
}

function scalarString(a: NpyData | undefined): string {
  if (!a) return ''
  if (a.kind === 'str') return a.data[0] ?? ''
  return String((a.data as ArrayLike<number | bigint>)[0] ?? '')
}

/** Load per-set assets from a build_set_assets.py npz. */
function loadSetAssets(path: string): SetAssets {
  if (!existsSync(path)) throw new Error(`no DraftFM set assets at ${path}`)
  const z = parseNpz(readFileSync(path))
  const f = z.features
  if (!f || f.shape.length !== 2) throw new Error('set assets: features must be [N, F]')
  const features = f.kind === 'f16' ? halfArrayToFloat32(f.data)
    : f.kind === 'f32' ? f.data
    : f.kind === 'f64' ? Float32Array.from(f.data)
    : null
  if (!features) throw new Error(`set assets: unsupported features dtype ${f.kind}`)
  const rar = z.rarity_ids
  const rarityIds = rar && rar.kind === 'u8' ? rar.data : Uint8Array.from((rar?.data as ArrayLike<number>) ?? [])
  const names = z.names?.kind === 'str' ? z.names.data : []
  const grpIds = JSON.parse(scalarString(z.grp_ids) || '{}') as Record<string, number[]>
  const ppp = Number(scalarString(z.picks_per_pack)) || DEFAULT_PICKS_PER_PACK
  return {
    set: scalarString(z.set),
    features,
    n: f.shape[0],
    featDim: f.shape[1],
    rarityIds,
    names,
    grpIds,
    manifestHash: scalarString(z.manifest_hash),
    picksPerPack: ppp
  }
}

/** Shared ranking helper: mirrors mtga.models.base.rank_scores. */
/** Session options: CPU, fully optimised, two intra-op threads. */
function opts(): ort.InferenceSession.SessionOptions {
  return { executionProviders: ['cpu'], graphOptimizationLevel: 'all', intraOpNumThreads: 2 }
}

export function rankScores(grpIds: number[], evs: Array<number | null>): CardScore[] {
  const known = grpIds.map((g, i) => [g, evs[i]] as const).filter(([, e]) => e !== null) as Array<[number, number]>
  // Softmax over known EVs keyed by grpId (a duplicated grpId contributes
  // once, matching the Python dict comprehension).
  let exps: Map<number, number> | null = null
  let total = 0
  if (known.length) {
    const peak = Math.max(...known.map(([, e]) => e))
    exps = new Map()
    for (const [g, e] of known) exps.set(g, Math.exp(e - peak))
    for (const v of exps.values()) total += v
  }
  const ordered = grpIds.map((g, i) => ({ g, e: evs[i], i }))
    .sort((a, b) => {
      const an = a.e === null ? 1 : 0, bn = b.e === null ? 1 : 0
      if (an !== bn) return an - bn
      const d = -((a.e ?? 0) - (b.e ?? 0))
      if (d !== 0) return d
      return a.i - b.i
    })
  return ordered.map((o, idx) => ({
    grpId: o.g,
    ev: o.e,
    prob: o.e !== null && exps ? (exps.get(o.g)! / total) : null,
    rank: idx + 1
  }))
}

/** In-process ONNX scorer with one pre-encoded table per set. */
export class DraftFM {
  private readonly meta: DraftFMMeta
  /** Identifier embedded in the loaded model bundle. */
  readonly modelId: string
  private readonly format: string
  private scorer!: ort.InferenceSession
  private table!: Float32Array // [N, d]
  private d!: number
  private setSummary: Float32Array | null = null
  private poolNull!: Float32Array
  private readonly grpToRow: ReadonlyMap<number, number>
  private wrId = 33
  private gamesId = 6
  private formatId = OTHER_FORMAT_ID
  private picksPerPack = DEFAULT_PICKS_PER_PACK
  private setScalars!: Float32Array
  private ready: Promise<void>

  private constructor(versionDir: string, setCode: string, format: string, private assets: SetAssets, index: CardIndex) {
    this.meta = JSON.parse(readFileSync(join(versionDir, 'meta.json'), 'utf8')) as DraftFMMeta
    this.modelId = this.meta.model_id
    this.format = format
    const expected = this.meta.manifest_hash
    if (expected && assets.manifestHash && expected !== assets.manifestHash) {
      throw new Error(`featurizer manifest mismatch for ${setCode}: model ${expected.slice(0, 12)} vs assets ${assets.manifestHash.slice(0, 12)}`)
    }
    if (assets.set !== setCode || assets.n !== index.names.length ||
        assets.names.length !== assets.n || assets.names.some((name, row) => index.names[row] !== name)) {
      throw new Error(`Card index does not match the ${setCode} feature rows`)
    }
    this.grpToRow = index.rowByGrp
    this.ready = this.init(versionDir)
  }

  /** Production passes the display index. Bare assets preserve Python fixture parity. */
  static async load(versionDir: string, setCode: string, format: string, assetsPath: string, source?: CardIndex | string): Promise<DraftFM> {
    const assets = loadSetAssets(assetsPath)
    const index = typeof source === 'string' ? indexCards(assets, loadArenaCards(source)) : source ?? indexCards(assets)
    const m = new DraftFM(versionDir, setCode, format, assets, index)
    await m.ready
    return m
  }

  private async init(versionDir: string): Promise<void> {
    const a = this.assets
    const featDim = this.meta.feat_dim
    let features = a.features
    let width = a.featDim
    if (featDim && a.featDim > featDim) {
      // No-text exports use 391 of the 775 dims: slice each row.
      features = new Float32Array(a.n * featDim)
      for (let r = 0; r < a.n; r++) features.set(a.features.subarray(r * a.featDim, r * a.featDim + featDim), r * featDim)
      width = featDim
    }
    // Each session is a native handle. Released in `finally`, or a failure
    // anywhere below leaked one per attempt — and a load that fails is likely
    // to be attempted again.
    const encoder = await ort.InferenceSession.create(join(versionDir, 'card_encoder.onnx'), opts())
    try {
      const enc = await encoder.run({ features: new ort.Tensor('float32', features, [a.n, width]) })
      const emb = enc.card_emb
      this.d = emb.dims[1]
      this.table = new Float32Array(emb.data as Float32Array)
    } finally {
      await encoder.release()
    }

    this.scorer = await ort.InferenceSession.create(join(versionDir, 'scorer.onnx'), opts())
    try {
      await this.initFromAssets(versionDir)
    } catch (err) {
      // The scorer is this object's own field, so nothing else frees it if the
      // rest of init throws.
      await this.scorer.release()
      throw err
    }
  }

  /** Everything after the sessions exist; separated so init can clean up. */
  private async initFromAssets(versionDir: string): Promise<void> {
    const a = this.assets
    const setEncPath = join(versionDir, 'set_encoder.onnx')
    if (existsSync(setEncPath)) {
      const setEnc = await ort.InferenceSession.create(setEncPath, opts())
      try {
        const out = await setEnc.run({
          card_emb: new ort.Tensor('float32', this.table, [a.n, this.d]),
          rarity_ids: new ort.Tensor('int64', BigInt64Array.from(Array.from(a.rarityIds, v => BigInt(v))), [a.n])
        })
        this.setSummary = new Float32Array(out.set_summary.data as Float32Array)
      } finally {
        await setEnc.release()
      }
    }
    const consts = parseNpz(readFileSync(join(versionDir, 'constants.npz')))
    const pn = consts.pool_null_input
    this.poolNull = pn.kind === 'f32' ? pn.data : pn.kind === 'f16' ? halfArrayToFloat32(pn.data) : Float32Array.from(pn.data as ArrayLike<number>)

    this.wrId = Number(this.meta.serving?.wr_id ?? 33)
    this.gamesId = Number(this.meta.serving?.games_id ?? 6)
    this.formatId = FORMAT_IDS[this.format] ?? OTHER_FORMAT_ID
    this.picksPerPack = a.picksPerPack || DEFAULT_PICKS_PER_PACK
    const ppp = this.picksPerPack
    this.setScalars = Float32Array.from([a.names.length / 400, ppp === 13 ? 1 : 0, ppp === 14 ? 1 : 0, ppp === 15 ? 1 : 0])
  }

  private gather(rows: number[]): Float32Array {
    const out = new Float32Array(rows.length * this.d)
    rows.forEach((r, i) => out.set(this.table.subarray(r * this.d, (r + 1) * this.d), i * this.d))
    return out
  }

  private poolInputs(poolGrpIds: number[]): { emb: Float32Array; counts: BigInt64Array; p: number } {
    const rows = poolGrpIds.map(g => this.grpToRow.get(g)).filter((r): r is number => r !== undefined)
    if (!rows.length) return { emb: this.poolNull, counts: BigInt64Array.from([0n]), p: 1 }
    const counts = new Map<number, number>()
    for (const r of rows) counts.set(r, (counts.get(r) ?? 0) + 1)
    const uniq = [...counts.keys()].sort((x, y) => x - y)
    return {
      emb: this.gather(uniq),
      counts: BigInt64Array.from(uniq.map(r => BigInt(Math.min(counts.get(r)!, POOL_COUNT_CAP)))),
      p: uniq.length
    }
  }

  private feedsFor(pool: { emb: Float32Array; counts: BigInt64Array; p: number }, packRows: number[] | null, position: Float32Array): Record<string, ort.Tensor> {
    const k = packRows?.length ?? this.setSize
    const feeds: Record<string, ort.Tensor> = {
      pool_emb: new ort.Tensor('float32', pool.emb, [1, pool.p, this.d]),
      pool_counts: new ort.Tensor('int64', pool.counts, [1, pool.p]),
      pool_mask: new ort.Tensor('bool', new Uint8Array(pool.p), [1, pool.p]),
      pack_emb: new ort.Tensor('float32', packRows ? this.gather(packRows) : this.table, [1, k, this.d]),
      pack_mask: new ort.Tensor('bool', new Uint8Array(k), [1, k]),
      wr_id: new ort.Tensor('int64', BigInt64Array.from([BigInt(this.wrId)]), [1]),
      games_id: new ort.Tensor('int64', BigInt64Array.from([BigInt(this.gamesId)]), [1]),
      format_id: new ort.Tensor('int64', BigInt64Array.from([BigInt(this.formatId)]), [1]),
      position: new ort.Tensor('float32', position, [1, 7]),
      set_scalars: new ort.Tensor('float32', this.setScalars, [1, 4])
    }
    if (this.setSummary) feeds.set_summary = new ort.Tensor('float32', this.setSummary, [this.setSummary.length])
    return feeds
  }

  /** Score one pack at a 0-based draft position, inferring position if omitted. */
  async scorePack(packGrpIds: number[], poolGrpIds: number[], pack0?: number, pick0?: number, picksPerPack?: number): Promise<CardScore[]> {
    const rows = packGrpIds.map(g => this.grpToRow.get(g) ?? null)
    const known = [...new Set(rows.filter((r): r is number => r !== null))].sort((x, y) => x - y)
    if (!known.length) return rankScores(packGrpIds, packGrpIds.map(() => null))

    const pool = this.poolInputs(poolGrpIds)
    // The caller may know the real pack size, learned from the pack Arena dealt.
    // The assets' value is a build-time guess and was wrong for LCI, which deals
    // 15: at P1p15 the position feature became pick/ppp = 14/14 = 1.0, so the
    // last two picks of every pack looked identical and saturated to the model.
    const ppp = picksPerPack && picksPerPack > 0 ? picksPerPack : this.picksPerPack
    if (pack0 === undefined || pick0 === undefined) {
      const poolSize = poolGrpIds.length
      pack0 = Math.floor(poolSize / ppp)
      pick0 = poolSize % ppp
    }
    const out = await this.scorer.run(this.feedsFor(pool, known, positionFeatures(pack0, pick0, ppp)))
    const logits = out.logits.data as Float32Array
    const byRow = new Map<number, number>()
    known.forEach((r, i) => byRow.set(r, logits[i]))
    return rankScores(packGrpIds, rows.map(r => (r === null ? null : byRow.get(r)!)))
  }

  /**
   * Whole-set logits (one per asset row, unsorted): every card scored as if it
   * were in one giant pack, conditioned on `pool` and the pick position. With
   * an empty pool at P1P1 this is the paper's forecast recipe (the set-relative
   * "raw" grade); with the live pool it is the "for your pool" scale.
   */
  async setLogits(poolGrpIds: number[] = [], pack0 = 0, pick0 = 0, picksPerPack?: number): Promise<Float32Array> {
    const ppp = picksPerPack && picksPerPack > 0 ? picksPerPack : this.picksPerPack
    const res = await this.scorer.run(this.feedsFor(this.poolInputs(poolGrpIds), null, positionFeatures(pack0, pick0, ppp)))
    const logits = res.logits.data as Float32Array
    if (logits.length !== this.setSize || !logits.every(Number.isFinite)) throw new Error('Invalid DraftFM logits')
    return logits
  }

  get defaultPackSize(): number { return this.picksPerPack }

  /** The assets build this model is scoring against; part of any cache key. */
  get manifestHash(): string | null { return this.assets.manifestHash ?? null }

  /** Number of asset rows (unique card names). */
  get setSize(): number { return this.assets.n }

  /** grpId -> asset row, for every alias the set knows. */
  grpRows(): IterableIterator<[number, number]> { return this.grpToRow.entries() }

  /** Release native ONNX resources. */
  async release(): Promise<void> {
    await this.scorer.release()
  }
}
