/**
 * On-demand review of two-player Limited games. This reducer stays off the
 * overlay's live tail. Use the engine's game result, never a life threshold.
 */
import { createReadStream } from 'node:fs'
import { createInterface } from 'node:readline'
import type { GameReview, ReviewCard, ReviewPlay, ReviewReport, TurnReview } from '../../shared/review'
import { parseDraftEventName } from '../utils/format-utils'
import { ReviewPools, type ConnectionDeck } from './decks'

type CardName = (grpId: number) => string | undefined
interface Entity {
  instanceId: number
  grpId: number
  type?: string
  subtypes?: string[]
  visibility: string
  viewers?: number[]
  ownerSeatId: number
  controllerSeatId?: number
  cardTypes?: string[]
}

/** Tokens often have no entry in the printing catalog. Use public types,
 * never the transient power/toughness, to group their hits by name. */
function fallbackName(o: Entity): string {
  if (o.type === 'GameObjectType_Token') {
    const types = o.subtypes?.flatMap(s => /^SubType_[A-Za-z0-9_]+$/.test(s)
      ? [s.slice('SubType_'.length).replaceAll('_', ' ')] : [])
    if (types?.length) return types.join(' ') + ' token'
  }
  return `Arena #${o.grpId}`
}

interface State {
  type: string
  gameStateId: number
  prevGameStateId?: number
  update?: string
  gameInfo?: {
    matchID?: string
    gameNumber?: number
    superFormat?: string
    stage?: string
    results?: Array<{ scope: string; result: string; winningTeamId?: number; reason?: string }>
  }
  players?: Array<{ systemSeatNumber: number; teamId?: number; lifeTotal?: number }>
  turnInfo?: { turnNumber?: number; activePlayer?: number; phase?: string }
  zones?: Array<{ type: string; zoneId?: number; ownerSeatId?: number; objectInstanceIds?: number[] }>
  gameObjects?: Entity[]
  diffDeletedInstanceIds?: number[]
  persistentAnnotations?: Array<{ type: string[]; affectorId?: number; affectedIds?: number[] }>
  annotations?: Array<{
    type: string[]
    affectorId?: number
    affectedIds?: number[]
    details?: Array<{ key: string; valueString?: string[]; valueInt32?: number[] }>
  }>
}

interface Message {
  systemSeatIds?: number[]
  connectResp?: { deckMessage?: ConnectionDeck }
  gameStateMessage?: State
}

class Game {
  private lastId = -1
  private cards = new Map<number, { card: ReviewCard; seat: number }>()
  private zones = new Map<number, string>()
  private hand: number[] = []
  private life = new Map<number, number>()
  private team?: number
  private opponent?: number
  private opening: ReviewCard[] = []
  private turns: TurnReview[] = []
  private partial = false
  private transfers: Array<{ id: number; list: unknown[] }> = []
  private casts: Array<{ instance: number; play: ReviewPlay; targets: Array<{ id: number; name: string }> }> = []

  constructor(readonly seat: number, private name: CardName) {}

  markPartial(): void {
    this.partial = true
  }

  private record<T>(list: T[], entry: T): void {
    list.push(entry)
    this.transfers.push({ id: this.lastId, list })
  }

  consume(g: State, gameNumber: number, event: string): GameReview | null {
    if (g.gameStateId <= this.lastId) return null
    // A cancelled target selection, for example, restores a full snapshot
    // and repeats the annotations of the state it rolled back to.
    const undo = g.update === 'GameStateUpdate_Undo' && g.prevGameStateId !== undefined
    const annotations = undo ? [] : g.annotations ?? []
    if (undo) {
      while (this.transfers.length && this.transfers.at(-1)!.id > g.prevGameStateId!) {
        this.transfers.pop()!.list.pop()
      }
    }
    if (g.type === 'GameStateType_Full') {
      if (!undo && (this.lastId >= 0 || (g.turnInfo?.turnNumber ?? 0) > 0)) this.partial = true
      this.cards.clear()
      this.zones.clear()
      this.hand = []
    }
    this.lastId = g.gameStateId

    for (const id of g.diffDeletedInstanceIds ?? []) this.cards.delete(id)
    for (const o of g.gameObjects ?? []) {
      const visible = o.visibility === 'Visibility_Public' ||
        (o.ownerSeatId === this.seat && o.viewers?.includes(this.seat))
      if (!visible || !Number.isInteger(o.grpId)) {
        this.cards.delete(o.instanceId)
        continue
      }
      const card = { grpId: o.grpId, name: this.name(o.grpId) ?? fallbackName(o),
        land: !!o.cardTypes?.includes('CardType_Land') }
      this.cards.set(o.instanceId, { card, seat: o.controllerSeatId ?? o.ownerSeatId })
    }
    for (const z of g.zones ?? []) {
      if (z.zoneId !== undefined) this.zones.set(z.zoneId, z.type)
      if (z.type === 'ZoneType_Hand' && z.ownerSeatId === this.seat) this.hand = z.objectInstanceIds ?? []
    }

    // Arena can omit a protobuf zero. Apply deltas first and give any
    // explicit total in this same state the last word.
    for (const a of annotations) {
      if (!a.type.includes('AnnotationType_ModifiedLife')) continue
      const delta = a.details?.find(d => d.key === 'life')?.valueInt32?.[0]
      for (const id of a.affectedIds ?? []) {
        const before = this.life.get(id)
        if (before !== undefined && delta !== undefined) this.life.set(id, before + delta)
      }
    }
    for (const p of g.players ?? []) {
      if (p.systemSeatNumber === this.seat) this.team = p.teamId ?? this.team
      else this.opponent = p.systemSeatNumber
      if (p.lifeTotal !== undefined) this.life.set(p.systemSeatNumber, p.lifeTotal)
    }

    const n = g.turnInfo?.turnNumber
    let turn = this.turns.at(-1)
    if (n && n !== turn?.turn && g.turnInfo?.activePlayer) {
      if (!turn && n === 1 && !this.partial && g.turnInfo.phase === 'Phase_Beginning') {
        this.opening = this.hand.flatMap(id => this.cards.get(id)?.card ?? [])
        if (this.opening.length !== this.hand.length) this.partial = true
      }
      if (n !== (turn?.turn ?? 0) + 1) this.partial = true
      turn = { turn: n, mine: g.turnInfo.activePlayer === this.seat,
        life: null, opponentLife: null, draws: [], lands: [], spells: [], opponentSpells: [], moves: [], damage: [] }
      this.turns.push(turn)
    }
    if (!turn) return null
    turn.life = this.life.get(this.seat) ?? null
    turn.opponentLife = this.opponent == null ? null : this.life.get(this.opponent) ?? null
    for (const a of annotations) {
      // ModifiedLife can combine several attackers under one affector.
      // DamageDealt names each source and can also target nonplayers.
      if (a.type.includes('AnnotationType_DamageDealt')) {
        const amount = a.details?.find(d => d.key === 'damage')?.valueInt32?.[0]
        if (!amount || amount < 0) continue
        const card = a.affectorId == null ? undefined : this.cards.get(a.affectorId)?.card
        for (const id of a.affectedIds ?? []) {
          if (id !== this.seat && id !== this.opponent) continue
          this.record(turn.damage, {
            to: id === this.seat ? 'you' : 'opponent', amount, source: card?.name ?? 'Unknown source'
          })
        }
        continue
      }
      if (!a.type.includes('AnnotationType_ZoneTransfer')) continue
      const category = a.details?.find(d => d.key === 'category')?.valueString?.[0]
      const zone = (key: string) => {
        const id = a.details?.find(d => d.key === key)?.valueInt32?.[0]
        return id === undefined ? undefined : this.zones.get(id)
      }
      const src = zone('zone_src')
      const dest = zone('zone_dest')
      for (const id of a.affectedIds ?? []) {
        const entry = this.cards.get(id)
        if (!entry) continue
        const mine = entry.seat === this.seat
        const { card } = entry
        if (category === 'CastSpell' || (category === 'PlayLand' && mine)) {
          const from: ReviewPlay['from'] = src === 'ZoneType_Library' ? 'Library' :
            src === 'ZoneType_Exile' ? 'Exile' : src === 'ZoneType_Graveyard' ? 'Graveyard' : undefined
          const list = category === 'PlayLand' ? turn.lands : mine ? turn.spells : turn.opponentSpells
          const play: ReviewPlay = from ? { ...card, from } : { ...card }
          this.record(list, play)
          if (category === 'CastSpell') this.record(this.casts, { instance: id, play, targets: [] })
        } else if (mine) {
          // A tutor or a returned permanent is not a draw. Keep the land
          // ratio tied to actual Draw annotations, even while looting.
          if (category === 'Draw') this.record(turn.draws, card)
          else if (dest === 'ZoneType_Hand') {
            const action = src === 'ZoneType_Graveyard' || src === 'ZoneType_Battlefield' ? 'Returned' : 'To hand'
            this.record(turn.moves, { ...card, action })
          } else if (category === 'Discard' || (category === 'Surveil' && dest === 'ZoneType_Graveyard')) {
            this.record(turn.moves, { ...card, action: category })
          }
        }
      }
    }

    // TargetSpec can arrive several diffs after CastSpell. Match the stack
    // object, never the card name or the most recent spell. Keep both lists
    // in the undo journal and snapshot names before a target leaves play.
    for (const a of undo ? [] : g.persistentAnnotations ?? []) {
      if (!a.type.includes('AnnotationType_TargetSpec')) continue
      const cast = this.casts.find(c => c.instance === a.affectorId)
      if (!cast) continue
      for (const id of a.affectedIds ?? []) {
        const name = id === this.seat ? 'You' : id === this.opponent ? 'Opponent' : this.cards.get(id)?.card.name
        if (name && !cast.targets.some(t => t.id === id)) this.record(cast.targets, { id, name })
      }
    }

    const info = g.gameInfo
    if (info?.stage !== 'GameStage_GameOver') return null
    const results = info.results?.filter(r => r.scope === 'MatchScope_Game') ?? []
    const result = results[gameNumber - 1] ?? results.at(-1)
    if (!result || (result.result !== 'ResultType_Draw' && (!result.winningTeamId || !this.team))) return null
    for (const { play, targets } of this.casts) {
      if (targets.length) play.targets = targets.map(t => t.name)
    }
    const first = this.turns[0]
    return { event, partial: this.partial, opening: this.opening, turns: this.turns,
      onPlay: first?.turn === 1 ? first.mine : null,
      ...(result.reason === 'ResultReason_Concede' && result.result !== 'ResultType_Draw'
        ? { concededBy: result.winningTeamId === this.team ? 'opponent' : 'you' } : {}),
      result: result.result === 'ResultType_Draw' ? 'Draw' : result.winningTeamId === this.team ? 'Win' : 'Loss' }
  }
}

/** A match can span log rotation. Deduplicate game results across both files. */
export class GameLog {
  private match = ''
  private number = 1
  private seat = 0
  private game?: Game
  private limited = false
  private rooms = new Map<string, Map<number, string>>()
  private finished = new Set<string>()
  private pools: ReviewPools
  private connecting?: { seat: number; deck: ConnectionDeck }
  private submitted?: ConnectionDeck
  readonly games: GameReview[] = []

  constructor(private name: CardName) {
    this.pools = new ReviewPools(name)
  }

  readLine(line: string): void {
    const room = line.includes('"matchGameRoomStateChangedEvent"')
    if (!room && !line.includes('"gameStateMessage"') && !line.includes('"connectResp"')) return
    try {
      const payload = JSON.parse(line.slice(line.indexOf('{')))
      if (room) {
        const config = payload.matchGameRoomStateChangedEvent?.gameRoomInfo?.gameRoomConfig
        if (config?.matchId) {
          const events = new Map<number, string>()
          for (const player of config.reservedPlayers ?? []) {
            const parsed = parseDraftEventName(player.eventId ?? '')
            if (parsed) events.set(player.systemSeatId, `${parsed.set} · ${parsed.format}`)
          }
          if (events.size) this.rooms.set(config.matchId, events)
        }
      }
      for (const msg of payload.greToClientEvent?.greToClientMessages ?? []) this.readMessage(msg)
    } catch {
      // A torn final line, a schema change or a truncated log cannot abort a report.
      this.connecting = undefined
      this.game?.markPartial()
    }
  }

  private readMessage(msg: Message): void {
    const localSeat = msg.systemSeatIds?.length === 1 ? msg.systemSeatIds[0] : undefined
    if (msg.connectResp) {
      const deck = msg.connectResp.deckMessage
      this.connecting = localSeat && deck ? { seat: localSeat, deck } : undefined
    }
    const g = msg.gameStateMessage
    if (!g || !Number.isInteger(g.gameStateId)) return
    // A connection may arrive before the room or in the same batch as
    // the initial snapshot. Never reuse its list after sideboarding.
    const initial = this.connecting
    this.connecting = undefined
    const info = g.gameInfo
    const match = info?.matchID ?? this.match
    const number = info?.gameNumber ?? (match === this.match ? this.number : 1)
    if (!match) return
    if (match !== this.match || number !== this.number) {
      this.game = undefined
      this.limited = false
      this.seat = 0
      this.match = match
      this.number = number
      this.submitted = initial && initial.seat === localSeat && number === 1 &&
        info?.stage === 'GameStage_Start' && g.type === 'GameStateType_Full'
        ? initial.deck : undefined
    }
    // A broadcast addressed to both seats cannot identify the local player.
    if (localSeat && !this.seat) this.seat = localSeat
    const event = this.rooms.get(match)?.get(this.seat)
    if (info?.superFormat) this.limited = info.superFormat === 'SuperFormat_Limited'
    const key = `${match}/${number}`
    if (!this.seat || (!this.limited && !event) || this.finished.has(key)) return
    this.game ??= new Game(this.seat, this.name)
    const record = this.game.consume(g, number, event ?? 'Limited')
    if (record) {
      if (event && this.submitted) {
        const deck = this.pools.identify(event, this.submitted)
        if (deck) record.deck = deck
      }
      this.finished.add(key)
      this.games.unshift(record)
      if (this.games.length > 12) this.games.pop()
      this.game = undefined
    }
  }
}

/** Files in chronological order. The overlay's log watcher returns newest first. */
export async function reviewGames(files: string[], name: CardName): Promise<ReviewReport> {
  const log = new GameLog(name)
  let unreadable = false
  for (const file of files) {
    const lines = createInterface({ input: createReadStream(file), crlfDelay: Infinity })
    try {
      for await (const line of lines) log.readLine(line)
    } catch {
      unreadable = true
    } finally {
      lines.close()
    }
  }
  return { games: log.games, unreadable }
}
