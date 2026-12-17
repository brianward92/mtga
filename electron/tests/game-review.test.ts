import { describe, expect, it } from 'vitest'
import { GameLog, reviewGames } from '../main/review/games'

function message(id: number, fields: object): string {
  return JSON.stringify({ greToClientEvent: { greToClientMessages: [{
    systemSeatIds: [2], gameStateMessage: { type: 'GameStateType_Diff', gameStateId: id, ...fields }
  }] } })
}
const gameInfo = { matchID: 'private-id', gameNumber: 1, superFormat: 'SuperFormat_Limited' }
const start = message(1, {
  type: 'GameStateType_Full', gameInfo,
  players: [{ systemSeatNumber: 1, teamId: 11, lifeTotal: 20 }, { systemSeatNumber: 2, teamId: 22, lifeTotal: 20 }],
  zones: [{ type: 'ZoneType_Hand', ownerSeatId: 2, objectInstanceIds: [120] }],
  gameObjects: [
    { instanceId: 120, ownerSeatId: 2, visibility: 'Visibility_Private', viewers: [2], grpId: 10, cardTypes: ['CardType_Land'] },
    { instanceId: 121, ownerSeatId: 1, visibility: 'Visibility_Private', viewers: [1], grpId: 99 },
    { instanceId: 122, ownerSeatId: 2, visibility: 'Visibility_Public', grpId: 14 }
  ]
})
const turn = message(2, { turnInfo: { turnNumber: 1, activePlayer: 1, phase: 'Phase_Beginning' } })
const transfer = (id: number, value: string) => ({
  type: ['AnnotationType_ZoneTransfer'], affectedIds: [id], details: [{ key: 'category', valueString: [value] }]
})
const end = {
  gameInfo: { ...gameInfo, stage: 'GameStage_GameOver', results: [
    { scope: 'MatchScope_Game', result: 'ResultType_WinLoss', winningTeamId: 22 },
    { scope: 'MatchScope_Match', result: 'ResultType_WinLoss', winningTeamId: 11 }
  ] },
  annotations: [{ type: ['AnnotationType_ModifiedLife'], affectedIds: [1], details: [{ key: 'life', valueInt32: [-20] }] }]
}

describe('Limited review', () => {
  it('labels damage from uncatalogued tokens using their public subtypes only', () => {
    const log = new GameLog(id => id === 44 ? 'Named token' : undefined)
    const token = { type: 'GameObjectType_Token', ownerSeatId: 1, visibility: 'Visibility_Public',
      subtypes: ['SubType_Klingon', 'SubType_Warrior'] }
    for (const line of [start, turn, message(3, {
      gameObjects: [{ ...token, instanceId: 130, grpId: 106906 }, { ...token, instanceId: 131, grpId: 44 }],
      annotations: [130, 131, 122].map(affectorId => ({
        type: ['AnnotationType_DamageDealt'], affectorId, affectedIds: [2],
        details: [{ key: 'damage', valueInt32: [2] }]
      }))
    }), message(4, end)]) log.readLine(line)
    expect(log.games[0].turns[0].damage.map(d => d.source)).toEqual([
      'Klingon Warrior token', 'Named token', 'Arena #14'
    ])
  })

  it('links later targets by stack instance and omits private, duplicate and undone selections', () => {
    const log = new GameLog(id => `Card ${id}`)
    const target = (affectorId: number, ...affectedIds: number[]) =>
      ({ type: ['AnnotationType_TargetSpec'], affectorId, affectedIds })
    for (const line of [start, turn, message(3, {
      gameObjects: [{ instanceId: 123, ownerSeatId: 1, visibility: 'Visibility_Public', grpId: 14 }],
      annotations: [transfer(122, 'CastSpell'), transfer(123, 'CastSpell')]
    }), message(4, { persistentAnnotations: [target(122, 123, 121), target(123, 2), target(122, 123)] }),
    message(5, { persistentAnnotations: [target(122, 2)] }),
    message(6, { update: 'GameStateUpdate_Undo', prevGameStateId: 4 }),
    message(7, { diffDeletedInstanceIds: [123], persistentAnnotations: [target(122, 1)] }),
    message(8, end)]) log.readLine(line)
    expect(log.games[0].turns[0].spells[0].targets).toEqual(['Card 14', 'Opponent'])
    expect(log.games[0].turns[0].opponentSpells[0].targets).toEqual(['You'])
    expect(JSON.stringify(log.games)).not.toMatch(/Card 99|instance|affectorId/)
  })

  it('uses individual hits for attribution and the aggregate life change only for totals', () => {
    const log = new GameLog(id => `Card ${id}`)
    const hit = (affectorId: number, amount: number, target = 1) => ({
      type: ['AnnotationType_DamageDealt'], affectorId, affectedIds: [target],
      details: [{ key: 'damage', valueInt32: [amount] }]
    })
    const hits = [hit(122, 3), hit(123, 4), hit(122, 0), hit(122, 8, 124)]
    for (const line of [start, turn, message(3, {
      gameObjects: [{ instanceId: 123, ownerSeatId: 2, visibility: 'Visibility_Public', grpId: 15 }],
      annotations: [...hits, {
        type: ['AnnotationType_ModifiedLife'], affectedIds: [1], affectorId: 122,
        details: [{ key: 'life', valueInt32: [-7] }]
      }]
    }), message(4, { annotations: [hit(122, 12)] }),
    message(5, { update: 'GameStateUpdate_Undo', prevGameStateId: 3, annotations: hits }),
    message(6, { gameInfo: end.gameInfo })]) log.readLine(line)
    expect(log.games[0].turns[0].opponentLife).toBe(13)
    expect(log.games[0].turns[0].damage).toEqual([
      { source: 'Card 14', amount: 3, to: 'opponent' },
      { source: 'Card 15', amount: 4, to: 'opponent' }
    ])
  })

  it('separates selected cards and discards from draws, and reports non-hand casts across turns', () => {
    const log = new GameLog(id => `Card ${id}`)
    const move = (id: number, category: string, src: number, dest: number) => ({
      ...transfer(id, category), details: [...transfer(id, category).details,
        { key: 'zone_src', valueInt32: [src] }, { key: 'zone_dest', valueInt32: [dest] }]
    })
    log.readLine(start)
    log.readLine(turn)
    log.readLine(message(3, {
      zones: ['Library', 'Hand', 'Graveyard', 'Stack', 'Exile', 'Battlefield']
        .map((zone, zoneId) => ({ type: 'ZoneType_' + zone, zoneId })),
      annotations: [move(122, 'Put', 0, 1), move(121, 'Put', 0, 1), move(122, 'Discard', 1, 2)]
    }))
    log.readLine(message(4, { turnInfo: { turnNumber: 2, activePlayer: 2 },
      annotations: [move(122, 'CastSpell', 2, 3), move(120, 'Surveil', 0, 2),
        move(122, 'BeamMeUp', 5, 1), move(122, 'CastSpell', 0, 3), move(122, 'CastSpell', 4, 3)] }))
    log.readLine(message(5, end))
    const [first, next] = log.games[0].turns
    expect(first.draws).toEqual([])
    expect(first.moves).toMatchObject([{ action: 'To hand', grpId: 14 }, { action: 'Discard', grpId: 14 }])
    expect(next.moves).toMatchObject([{ action: 'Surveil', grpId: 10 }, { action: 'Returned', grpId: 14 }])
    expect(next.spells.map(c => c.from)).toEqual(['Graveyard', 'Library', 'Exile'])
    expect(JSON.stringify(log.games)).not.toContain('Card 99')
  })

  it('does not guess the local seat from a broadcast or drop an entire game on a torn line', () => {
    const log = new GameLog(id => `Card ${id}`)
    const broadcast = start.replace('"systemSeatIds":[2]', '"systemSeatIds":[1,2]')
    for (const line of [broadcast, start, turn, '{"gameStateMessage":', message(3, end)]) log.readLine(line)
    expect(log.games[0]).toMatchObject({ partial: true, result: 'Win', opening: [{ grpId: 10 }] })
    expect(JSON.stringify(log.games)).not.toContain('Card 99')
  })

  it('matches our team, rolls back a cancelled cast and avoids replaying the prior land drop', () => {
    const log = new GameLog(id => `Card ${id}`)
    const lines = [start, turn, message(3, {
      turnInfo: { turnNumber: 2, activePlayer: 2 },
      annotations: [transfer(120, 'PlayLand'), transfer(121, 'Draw')]
    }), message(4, { annotations: [transfer(122, 'CastSpell')] }),
    message(5, { type: 'GameStateType_Full', prevGameStateId: 3, update: 'GameStateUpdate_Undo',
      annotations: [transfer(120, 'PlayLand')] }), message(6, end), message(7, end)]
    for (const line of [...lines, ...lines]) log.readLine(line)
    expect(log.games).toHaveLength(1)
    expect(log.games[0]).toMatchObject({
      onPlay: false, result: 'Win', partial: false, opening: [{ name: 'Card 10', land: true }]
    })
    expect(log.games[0].turns.at(-1)).toMatchObject({
      mine: true, life: 20, opponentLife: 0, spells: [], draws: [], lands: [{ grpId: 10 }]
    })
    expect(JSON.stringify(log.games)).not.toMatch(/private-id|Card 99/)
  })

  it('ignores torn lines, other formats and games without a final result', () => {
    const log = new GameLog(() => undefined)
    for (const line of ['{"gameStateMessage":', start.replace('Limited', 'Constructed'), turn,
      message(3, end).replace('Limited', 'Constructed'), start, turn]) log.readLine(line)
    expect(log.games).toEqual([])
  })

  it('uses the correct seat event, preserves separate games and trusts explicit life totals', () => {
    const log = new GameLog(() => undefined)
    log.readLine(JSON.stringify({ matchGameRoomStateChangedEvent: { gameRoomInfo: { gameRoomConfig: {
      matchId: 'private-id', reservedPlayers: [{ systemSeatId: 2, eventId: 'QuickDraft_TRK_20261208' }]
    } } } }))
    for (const line of [start, turn, message(3, end)]) log.readLine(line)
    log.readLine(start.replace('"gameNumber":1', '"gameNumber":2'))
    log.readLine(turn)
    log.readLine(message(3, {
      ...end, players: [{ systemSeatNumber: 1, lifeTotal: 2 }],
      gameInfo: { ...end.gameInfo, gameNumber: 2, results: [
        ...end.gameInfo.results, { scope: 'MatchScope_Game', result: 'ResultType_WinLoss', winningTeamId: 11 }
      ] }
    }))
    expect(log.games.map(g => g.result)).toEqual(['Loss', 'Win'])
    expect(log.games[0].event).toBe('TRK · QuickDraft')
    expect(log.games[0].turns[0].opponentLife).toBe(2)
  })

  it('reports a file that vanished while opening without rejecting the review', async () => {
    expect(await reviewGames(['./does-not-exist/Player.log'], () => undefined)).toEqual({ games: [], unreadable: true })
  })
})
