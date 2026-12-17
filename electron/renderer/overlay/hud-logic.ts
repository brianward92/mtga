/**
 * HUD view-model helpers (pure logic — unit tested).
 *
 * Everything the HUD shows that is more than a field lookup: pool colour
 * summary + lane lean, the recommendation "why" line, pick progress, the
 * agreement rate and the end-of-draft summary, event naming, corner cycling.
 */
import type { CardRow, DraftState, Grade, HudCorner, PickRecord } from '../../shared/state'
import { bandConviction, dominanceFromEvs, formatDominancePct, type Conviction } from './conviction'
import { isFiniteNumber } from './shared'
import { rankOrder } from './chips'
import { POOL_COLORS, COLOR_NAMES, poolSummary, type PoolColor, type PoolSummary } from '../../shared/cards'

export { POOL_COLORS, COLOR_NAMES, poolSummary, type PoolColor, type PoolSummary }


/** Dominant one- or two-color lane inferred from pool color pips. */
export interface LaneLean {
  colors: PoolColor[]
  /** 'W/U' or 'G' */
  label: string
  /** Share of colour pips the lane owns (0..1). */
  share: number
}

/**
 * Lane lean: the two colours that dominate the pool's colour pips, or a lone
 * dominant colour. Null while the pool is too small (< 4 coloured pips) or
 * the colours are still spread. Two colours "dominate" when they own at
 * least 60% of the pips and the second colour clearly beats the third; one
 * colour dominates when it owns at least half and doubles the runner-up.
 */
export function laneLean(summary: PoolSummary): LaneLean | null {
  const entries = (Object.entries(summary.counts) as Array<[PoolColor, number]>).sort((a, b) => b[1] - a[1])
  const total = entries.reduce((s, [, n]) => s + n, 0)
  if (total < 4) return null
  const [a, b, c] = entries
  if (b[1] > 0 && (a[1] + b[1]) / total >= 0.6 && b[1] > c[1]) {
    return { colors: [a[0], b[0]], label: `${a[0]}/${b[0]}`, share: (a[1] + b[1]) / total }
  }
  if (a[1] / total >= 0.5 && a[1] >= 2 * b[1]) {
    return { colors: [a[0]], label: a[0], share: a[1] / total }
  }
  return null
}

/** The event name and card names can be available without any scoring data. */
export function packMessage(state: DraftState, badges: boolean): string {
  const { model, cards, set } = state
  if (model.state === 'no-set') return `No ${set} scores · update the app`
  if (model.state === 'no-bundle') return 'Scoring data missing · reinstall the app'
  if (model.state === 'error') return model.message || 'Scoring failed'
  if (model.state === 'loading') return 'Loading DraftFM…'
  if (!cards.length) return ''
  if (!set) return 'Waiting for Arena to identify the set'
  if (!badges) return 'Badges off · ⌘⇧B to show'
  const unknown = cards.find(c => c.unresolved)
  if (unknown) return `Badges hidden · unknown card #${unknown.grpId}`
  if (state.scoring) return ''
  const n = cards.filter(c => isFiniteNumber(c.ev)).length
  if (!n) return 'No scores for this pack'
  if (n < cards.length) return `Only ${n} of ${cards.length} cards scored`
  return ''
}

/** Cards in the pack ordered by the model (state order → ranked). */
export function rankedCards(cards: ReadonlyArray<CardRow>): CardRow[] {
  return rankOrder(cards).map(i => cards[i])
}

/** Rows in the HUD's ranked table (always exactly this many). */
export const RANKED_ROWS = 5

/** One row of the HUD's fixed-height ranked table. Blank rows keep name '' and nulls. */
export interface RankedRow {
  /** 1-based table position (#1..#5), independent of whether a card fills it. */
  rank: number
  name: string
  /** Pool grade; null while scoring / unscored / blank. */
  grade: Grade | null
  /** Raw set grade, only when it differs from the pool grade (else null). */
  setGrade: Grade | null
  /** Math.round(prob * 100) — the same number the chips show; null while scoring / unknown. */
  pct: number | null
}

/**
 * Row model for the ranked table: exactly RANKED_ROWS entries so the block
 * never changes height. Scored packs list the model's ranking; while scoring
 * (or before scores exist) the names appear in log order with no grade/%.
 */
export function rankedRows(cards: ReadonlyArray<CardRow>, scoring = false): RankedRow[] {
  const scored = !scoring && cards.some(c => c.rank !== null || isFiniteNumber(c.ev))
  const ordered = scored ? rankedCards(cards) : [...cards]
  return Array.from({ length: RANKED_ROWS }, (_, i) => {
    const c = ordered[i]
    if (!c) return { rank: i + 1, name: '', grade: null, setGrade: null, pct: null }
    const grade = scored ? c.grade : null
    return {
      rank: i + 1,
      name: c.name,
      grade,
      setGrade: scored && grade && c.setGrade && c.setGrade !== grade ? c.setGrade : null,
      pct: scored && isFiniteNumber(c.prob) ? Math.round(c.prob * 100) : null
    }
  })
}

/** Conviction band for the pack (null before scores / with <2 scored cards). */
export function packConviction(cards: ReadonlyArray<CardRow>): Conviction | null {
  const dominance = dominanceFromEvs(cards.map(c => c.ev))
  if (dominance === null) return null
  const top = rankedCards(cards)[0]
  if (!top || top.ev === null) return null
  return bandConviction(dominance, top.percentile)
}

/**
 * The recommendation's one-line "why": head-to-head % over the runner-up,
 * plus the raw set grade when it differs. Empty when nothing is known.
 */
export function whyLine(top: CardRow, runnerUp: CardRow | null, conviction: Conviction | null): string {
  const parts: string[] = []
  if (conviction && runnerUp) {
    parts.push(`${formatDominancePct(conviction.dominance)} over #2`)
  }
  if (top.setGrade && top.grade && top.setGrade !== top.grade) parts.push(`set ${top.setGrade}`)
  return parts.join(' · ')
}

/** Detail line for a hovered card: rank, raw set grade, probability and EV. */
export function detailLine(card: CardRow): string {
  const parts: string[] = []
  if (card.rank !== null) parts.push(`#${card.rank}`)
  if (card.setGrade && card.grade && card.setGrade !== card.grade) parts.push(`set ${card.setGrade}`)
  if (isFiniteNumber(card.prob)) parts.push(`p ${Math.round(card.prob * 100)}%`)
  if (isFiniteNumber(card.ev)) parts.push(`ev ${card.ev >= 0 ? '+' : ''}${card.ev.toFixed(2)}`)
  return parts.join(' · ')
}

/** "P2P7" (empty between packs). */
export function pickPosition(state: Pick<DraftState, 'pack' | 'pick'>): string {
  return state.pack !== null && state.pick !== null ? `P${state.pack}P${state.pick}` : ''
}

/** Progress dots for the current pack: 'done' | 'current' | 'todo' per pick. */
export function progressDots(state: Pick<DraftState, 'pick' | 'picksPerPack'>): Array<'done' | 'current' | 'todo'> {
  const n = Math.max(1, Math.min(20, state.picksPerPack || 14))
  const pick = state.pick ?? 0
  return Array.from({ length: n }, (_, i) => (i + 1 < pick ? 'done' : i + 1 === pick ? 'current' : 'todo'))
}

/** "SOS · Premier Draft" — format's trailing "Draft" gets a space. */
export function eventTitle(state: Pick<DraftState, 'set' | 'format'>): string {
  const set = state.set ?? '?'
  const format = state.format ? state.format.replace(/([a-z])(Draft|Sealed)$/, '$1 $2').trim() : 'Draft'
  return `${set} · ${format}`
}

/** Model-agreement counts for scored picks. */
export interface Agreement {
  agreed: number
  scored: number
  /** 0..1, null when nothing was scored. */
  rate: number | null
}

/** Picks that matched the model's #1 out of the picks the model had scored. */
export function agreement(picks: ReadonlyArray<PickRecord>): Agreement {
  const scored = picks.filter(p => p.takenRank !== null)
  const agreed = scored.filter(p => p.takenRank === 1)
  return { agreed: agreed.length, scored: scored.length, rate: scored.length ? agreed.length / scored.length : null }
}

/** The pool's strongest card by set-relative percentile (null when unknown). */
export function bestPick(pool: ReadonlyArray<CardRow>): CardRow | null {
  let best: CardRow | null = null
  for (const card of pool) {
    if (!isFiniteNumber(card.percentile)) continue
    if (!best || (card.percentile > (best.percentile ?? -1))) best = card
  }
  return best
}

const HUD_CORNERS: readonly HudCorner[] = ['tl', 'tr', 'br', 'bl']

/** tl → tr → br → bl → tl */
export function nextCorner(corner: HudCorner): HudCorner {
  const i = HUD_CORNERS.indexOf(corner)
  return HUD_CORNERS[(i + 1) % HUD_CORNERS.length]
}

/** Which side the sheet slides in from for a HUD corner. */
export function sheetSide(corner: HudCorner): 'left' | 'right' {
  return corner === 'tl' || corner === 'bl' ? 'left' : 'right'
}
