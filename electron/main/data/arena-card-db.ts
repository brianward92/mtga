/**
 * Live fallback to Arena's own card database, for grpIds nothing else knows.
 *
 * `arena-cards.json` (arena-cards.ts) ships with the app and covers everything
 * Arena knew when it was generated. A set released after that is exactly the
 * case DraftFM exists for: the client knows the cards on day zero, our bundle
 * does not. Rather than render an unidentified pack — which the badge layer now
 * refuses to draw at all — ask the client's own database.
 *
 * Shape borrowed from FirstPick's ArenaBasicLandResolver, which solves the same
 * problem: newest database by mtime, cache hits *and* misses keyed on the file's
 * identity so a client patch invalidates them, a bounded timeout, and silence
 * when Arena is not installed.
 *
 * sqlite3 is shelled out to because the app ships no SQLite binding and this is
 * a rare, small query. Batch the entire pack into one read-only query.
 */

import { execFileSync } from 'child_process'
import { existsSync, readdirSync, statSync } from 'fs'
import { homedir } from 'os'
import { join } from 'path'

const RAW_DIR = join(homedir(), 'Library', 'Application Support', 'com.wizards.mtga', 'Downloads', 'Raw')
const SQLITE = '/usr/bin/sqlite3'
const TIMEOUT_MS = 250
// A plain ASCII delimiter rather than a control byte: control characters do
// not survive every source transform and tooling layer intact, and no card name
// or type line contains this sequence.
const SEP = '|~|'

/** Arena's Order_Title: lowercase, alphanumerics only, truncated to 17. */
const ARENA_TITLE_KEY_LENGTH = 17
function arenaTitleKey(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]/g, '').slice(0, ARENA_TITLE_KEY_LENGTH)
}

/** Arena's colour enum; Colors/ColorIdentity are numeric code lists, not letters. */
const COLOR: Record<string, string> = { '1': 'W', '2': 'U', '3': 'B', '4': 'R', '5': 'G' }
const RARITY: Record<string, string> = {
  '0': 'token', '1': 'land', '2': 'common', '3': 'uncommon', '4': 'rare', '5': 'mythic'
}

export interface ArenaDbCard {
  name: string
  type: string
  rarity: string
  colors: string
  colorIdentity: string
  /** Arena's sort keys, or null when this printing carries none. */
  order: readonly [number, number, string] | null
}

interface Snapshot { path: string; key: string }

const hits = new Map<number, ArenaDbCard>()
const misses = new Set<number>()
let snapshotKey: string | undefined

/** Newest Raw_CardDatabase_*.mtga, identified by path+mtime+size. */
function newestDatabase(): Snapshot | null {
  try {
    if (!existsSync(RAW_DIR) || !existsSync(SQLITE)) return null
    let best: Snapshot | null = null
    let bestMtime = -1
    for (const name of readdirSync(RAW_DIR)) {
      if (!name.startsWith('Raw_CardDatabase') || !name.endsWith('.mtga')) continue
      const path = join(RAW_DIR, name)
      const st = statSync(path)
      if (st.mtimeMs > bestMtime) {
        bestMtime = st.mtimeMs
        best = { path, key: `${path}:${st.mtimeMs}:${st.size}` }
      }
    }
    return best
  } catch {
    return null
  }
}

function letters(codes: string): string {
  const set = new Set(codes.split(',').map(c => COLOR[c.trim()]).filter(Boolean))
  return 'WUBRG'.split('').filter(c => set.has(c)).join('')
}

/** Query only uncached IDs. Recheck the database generation once per batch. */
export function arenaCardsFor(grpIds: number[]): ReadonlyMap<number, ArenaDbCard> {
  const db = newestDatabase()
  if (db?.key !== snapshotKey) {
    clearArenaDbCache()
    snapshotKey = db?.key
  }
  if (!db) return hits
  const pending = [...new Set(grpIds)].filter(g => Number.isSafeInteger(g) && g > 0 && !hits.has(g) && !misses.has(g))
  if (!pending.length) return hits
  try {
    const sql = `SELECT c.GrpId || '|~|' || t.Loc || '|~|' || IFNULL(ty.Loc,'') || '|~|' || c.Rarity || '|~|'`
      + ` || IFNULL(c.Colors,'') || '|~|' || IFNULL(c.ColorIdentity,'') || '|~|'`
      // Every column needs IFNULL: in SQLite `NULL || 'x'` is NULL, so one null
      // sort column collapsed the WHOLE row to an empty string. The card was
      // then recorded as a miss and the entire pack refused to draw, over two
      // ordering columns, while its name, type, rarity and colours sat right
      // there. 1118 names in the shipped database have null order columns.
      + ` || IFNULL(c.Order_MythicToCommon,'') || '|~|' || IFNULL(c.Order_ColorOrder,'') || '|~|' || IFNULL(c.Order_Title,'')`
      + ` FROM Cards c`
      + ` JOIN Localizations_enUS t ON t.LocId = c.TitleId AND t.Formatted = 1`
      + ` LEFT JOIN Localizations_enUS ty ON ty.LocId = c.TypeTextId AND ty.Formatted = 1`
      + ` WHERE c.GrpId IN (${pending.join(',')});`
    const out = execFileSync(SQLITE, ['-readonly', '-noheader', db.path, sql], {
      encoding: 'utf-8',
      timeout: TIMEOUT_MS,
      stdio: ['ignore', 'pipe', 'ignore']
    }).trim()
    for (const line of out.split('\n')) {
      if (!line) continue
      const [id, ...fields] = line.split(SEP)
      const grpId = Number(id)
      if (!pending.includes(grpId) || fields.length !== 8) continue
      const card = parseCard(fields)
      if (card) hits.set(grpId, card)
    }
    for (const g of pending) if (!hits.has(g)) misses.add(g)
  } catch {
    // A timeout or a locked database is not a permanent miss.
  }
  return hits
}

export function resolveFromArenaDb(grpId: number): ArenaDbCard | null {
  return arenaCardsFor([grpId]).get(grpId) ?? null
}

function parseCard(fields: string[]): ArenaDbCard | null {
  const [rawName, rawType, rarity, colors, identity, oRarity, oColor, oTitle] = fields
  // Arena wraps hyphenated names in presentation markup: "<nobr>Cat-Gator</nobr>".
  const name = rawName.replace(/<[^>]*>/g, '').trim()
  if (!name) return null
  return {
    name,
    type: (rawType || '').replace(/<[^>]*>/g, '').trim(),
    rarity: RARITY[rarity] ?? 'common',
    colors: letters(colors || ''),
    colorIdentity: letters(identity || ''),
    // Only a complete pair of ranks is usable; a partial tuple would sort
    // ahead of every mythic. The title is normalised the way Arena's own
    // Order_Title is, or it is not comparable with the shipped keys.
    order: Number.isFinite(Number(oRarity)) && oRarity !== '' && Number.isFinite(Number(oColor)) && oColor !== ''
      ? [Number(oRarity), Number(oColor), oTitle || arenaTitleKey(name)]
      : null
  }
}

/** Test seam. */
export function clearArenaDbCache(): void {
  snapshotKey = undefined
  hits.clear()
  misses.clear()
}
