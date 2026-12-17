import type { GameReview, ReviewDeck } from '../../shared/review'
import { comparePool } from '../../shared/review-pool'
import { el, tag } from './dom'

export function showDeck(deck?: ReviewDeck): void {
  el('#list').hidden = !deck
  if (!deck) return
  const size = deck.cards.reduce((n, card) => n + card.count, 0)
  el('#list summary').textContent = `Submitted deck · ${size} cards`
  const cards = [...deck.cards].sort((a, b) => a.name.localeCompare(b.name))
  el('#submitted').replaceChildren(...cards.map(card => {
    const row = tag('div')
    row.append(tag('b', String(card.count)), card.name)
    row.title = `Arena #${card.grpId}`
    return row
  }))
}

export function showPool(recent: GameReview[], selected: GameReview,
  select: (game: GameReview, turnIndex?: number) => void): void {
  const pool = comparePool(recent, selected)
  el('#pool').hidden = !pool
  if (!pool) return
  const { games, record, revisions, repeated } = pool
  const number = (g: GameReview) => games.findIndex(game => game === g) + 1
  el('#record').textContent = record
  el('#trail').replaceChildren(...games.map(game => {
    const mark = tag('i', '', game.result)
    mark.title = `Game ${number(game)} · ${game.result}`
    if (game === selected) mark.classList.add('current')
    return mark
  }))

  function link(game: GameReview, index?: number, amount?: number) {
    const n = number(game)
    const button = tag('button', `G${n} ${game.result[0]}`, game.result)
    if (index !== undefined) button.append(tag('b', `${amount} ↗`))
    const hint = index === undefined ? '' : `, ${amount} damage, go to turn ${game.turns[index].turn}`
    button.title = `Game ${n}, ${game.result}${hint}`
    button.setAttribute('aria-label', button.title)
    if (game === selected && index === undefined) button.setAttribute('aria-current', 'true')
    button.onclick = () => {
      select(game, index)
      if (index === undefined) el('#revisions [aria-current]').focus({ preventScroll: true })
    }
    return button
  }

  el('#revisions').replaceChildren(...revisions.map(revision => {
    const row = tag('div', '', 'comparison-row')
    const changes = tag('div')
    if (!revision.changes.length) changes.textContent = 'First recorded list'
    for (const [name, count] of revision.changes) {
      changes.append(tag('span', `${count > 0 ? '+' : '−'}${Math.abs(count)} ${name}`,
        count > 0 ? 'player' : 'opponent'))
    }
    const links = tag('div')
    links.append(...revision.games.map(g => link(g)))
    row.append(changes, links)
    return row
  }))
  el('#repeated').replaceChildren(...repeated.map(source => {
    const row = tag('div', '', 'comparison-row')
    const name = tag('div')
    name.append(tag('b', String(source.amount), 'opponent'), source.name)
    const links = tag('div')
    links.append(...source.hits.map(hit => link(hit.game, hit.turnIndex, hit.amount)))
    row.append(name, links)
    return row
  }))
  if (!repeated.length) el('#repeated').textContent = 'No known source dealt damage to you in multiple complete games.'
}
