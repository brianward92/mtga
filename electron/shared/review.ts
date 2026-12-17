/** A local, completed game. No account, match or course IDs cross this boundary. */
export interface ReviewCard {
  grpId: number
  name: string
  land: boolean
}

export interface ReviewMove extends ReviewCard {
  action: 'To hand' | 'Returned' | 'Discard' | 'Surveil'
}

export interface ReviewPlay extends ReviewCard {
  from?: 'Graveyard' | 'Exile' | 'Library'
  /** Visible targets announced for this cast. Does not imply resolution. */
  targets?: string[]
}

export interface PlayerDamage {
  to: 'you' | 'opponent'
  source: string
  amount: number
}

/** A pool number compares lists within one report only. */
export interface ReviewDeck {
  pool: number
  cards: Array<{ grpId: number; name: string; count: number }>
}

export interface TurnReview {
  turn: number
  mine: boolean
  life: number | null
  opponentLife: number | null
  draws: ReviewCard[]
  lands: ReviewPlay[]
  moves: ReviewMove[]
  spells: ReviewPlay[]
  opponentSpells: ReviewPlay[]
  damage: PlayerDamage[]
}

export interface GameReview {
  event: string
  deck?: ReviewDeck
  result: 'Win' | 'Loss' | 'Draw'
  concededBy?: 'you' | 'opponent'
  onPlay: boolean | null
  partial: boolean
  opening: ReviewCard[]
  turns: TurnReview[]
}

export interface ReviewReport {
  games: GameReview[]
  unreadable: boolean
}
