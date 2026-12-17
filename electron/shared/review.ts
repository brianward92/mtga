/** A local, completed game. No account, match or course IDs cross this boundary. */
export interface ReviewCard {
  grpId: number
  name: string
  land: boolean
}

export interface TurnReview {
  turn: number
  mine: boolean
  life: number | null
  opponentLife: number | null
  draws: ReviewCard[]
  lands: ReviewCard[]
  spells: ReviewCard[]
  opponentSpells: ReviewCard[]
}

export interface GameReview {
  event: string
  result: 'Win' | 'Loss' | 'Draw'
  onPlay: boolean | null
  partial: boolean
  opening: ReviewCard[]
  turns: TurnReview[]
}

export interface ReviewReport {
  games: GameReview[]
  unreadable: boolean
}
