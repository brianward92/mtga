import type { GameReview, ReviewCard, ReviewPlay, ReviewReport, TurnReview } from '../../shared/review'
import { damageBySource, poolGames } from '../../shared/review-pool'
import { showDeck, showPool } from './pool'
import { el, tag } from './dom'

declare global {
  interface Window {
    readGameReview(): Promise<ReviewReport>
    saveGameReview(): Promise<boolean>
  }
}

const score = (t: TurnReview) => `${t.life ?? '–'} / ${t.opponentLife ?? '–'}`
function lifeChart(turns: TurnReview[]) {
  const svg = document.querySelector<SVGSVGElement>('#life')!
  svg.replaceChildren()
  function draw(type: string, attrs: Record<string, number | string>, text = '') {
    const node = document.createElementNS('http://www.w3.org/2000/svg', type)
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value))
    node.textContent = text
    svg.append(node)
    return node
  }
  const totals = turns.flatMap(t => [t.life ?? 0, t.opponentLife ?? 0])
  const min = Math.min(0, ...totals)
  const max = Math.max(1, ...totals)
  const x = (i: number) => 36 + 630 * i / Math.max(turns.length - 1, 1)
  const y = (v: number) => 10 + 104 * (max - v) / (max - min)
  for (const v of new Set([max, Math.round((max + min) / 2), min])) {
    draw('line', { x1: 36, x2: 666, y1: y(v), y2: y(v), class: 'rule' })
    draw('text', { x: 22, y: y(v) + 4, 'text-anchor': 'end' }, String(v))
  }
  for (const key of ['opponentLife', 'life'] as const) {
    let d = ''
    turns.forEach((t, i) => {
      const v = t[key]
      if (v === null) return
      d += (i && turns[i - 1][key] !== null ? 'L' : 'M') + x(i) + ',' + y(v)
      if (v !== turns[i - 1]?.[key] || i === turns.length - 1) {
        draw('circle', { cx: x(i), cy: y(v), r: 3.6, class: key })
      }
    })
    draw('path', { d, class: key })
  }
  const marker = draw('line', { y1: 3, y2: 120, class: 'marker' })
  let cursor = turns.length - 1
  let selected = cursor
  svg.setAttribute('aria-valuemin', String(turns[0].turn))
  svg.setAttribute('aria-valuemax', String(turns.at(-1)!.turn))
  const update = (i: number) => {
    cursor = i
    const t = turns[i]
    marker.setAttribute('x1', String(x(i)))
    marker.setAttribute('x2', String(x(i)))
    const text = `${t.mine ? 'You' : 'Opponent'}   ·   T${t.turn}   ·   ${score(t)}`
    el('#cursor').textContent = text
    svg.setAttribute('aria-valuenow', String(t.turn))
    svg.setAttribute('aria-valuetext', text)
  }
  const step = Math.ceil(turns.length / 8)
  turns.forEach((t, i) => {
    if (i % step === 0 || (i === turns.length - 1 && i % step >= step / 2)) {
      draw('text', { x: x(i), y: 139, 'text-anchor': 'middle' }, 'T' + t.turn)
    }
  })
  const locate = (e: MouseEvent) => {
    const box = svg.getBoundingClientRect()
    const fraction = ((e.clientX - box.left) / box.width * 680 - 36) / 630
    return Math.round(Math.min(1, Math.max(0, fraction)) * (turns.length - 1))
  }
  const jump = (i: number) => {
    selected = i
    update(i)
    const row = document.querySelectorAll<HTMLTableRowElement>('tr.turn')[i]
    row.focus({ preventScroll: true })
    row.scrollIntoView({ block: 'center' })
  }
  svg.onpointermove = e => update(locate(e))
  const sources = el('#sources')
  sources.replaceChildren()
  for (const to of ['opponent', 'you'] as const) {
    const top = damageBySource(turns, to)[0]
    if (!top) continue
    const [name, { total, index }] = top
    const b = tag('button')
    b.append(tag('b', String(total), to === 'you' ? 'opponent' : 'player'),
      tag('span', name), tag('small', `to ${to} ↗`))
    b.title = `Most damage to ${to} by card name. Go to its biggest hit on turn ${turns[index].turn}.`
    b.onclick = () => jump(index)
    sources.append(b)
  }
  svg.onpointerleave = () => update(selected)
  svg.onclick = e => jump(locate(e))
  svg.onkeydown = e => {
    switch (e.key) {
      case 'ArrowDown': case 'ArrowLeft': selected = Math.max(0, cursor - 1); break
      case 'ArrowUp': case 'ArrowRight': selected = Math.min(turns.length - 1, cursor + 1); break
      case 'Home': selected = 0; break
      case 'End': selected = turns.length - 1; break
      case 'Enter': jump(cursor); break
      default: return
    }
    e.preventDefault()
    update(selected)
  }
  update(selected)
  return jump
}

function card(c: ReviewCard, label?: string) {
  const node = tag('span', c.name, c.land ? 'land' : 'spell')
  if (label) node.prepend(tag('small', label))
  return node
}

function play(c: ReviewPlay) {
  const node = card(c, c.from && `From ${c.from.toLowerCase()}`)
  if (c.targets?.length) {
    const target = tag('small', '↳ ' + c.targets.join(', '), 'target')
    target.title = 'Announced targets. The spell may have been countered or redirected.'
    node.append(target)
  }
  return node
}

function select(game: GameReview, games: GameReview[], turnIndex?: number): void {
  const buttons = document.querySelectorAll<HTMLButtonElement>('nav button')
  buttons.forEach((b, i) => b.setAttribute('aria-pressed', String(games[i] === game)))
  buttons[games.indexOf(game)].scrollIntoView({ block: 'nearest' })
  const { turns, opening, result } = game
  const final = turns.at(-1)!
  el('article').hidden = false
  el('main').scrollTop = 0
  const position = game.onPlay === null ? '' : game.onPlay ? 'On the play' : 'On the draw'
  el('#event').textContent = [game.event, position, game.partial && 'Partial log'].filter(Boolean).join('   /   ')
  el('h1').textContent = `${result} in ${final.turn} ${final.turn === 1 ? 'turn' : 'turns'}`
  el('#reason').textContent = game.concededBy === 'you' ? 'You conceded' :
    game.concededBy === 'opponent' ? 'Opponent conceded' : ''
  el('#score').replaceChildren(tag('b', String(final.life ?? '–'), 'player'), tag('span', ' / '),
    tag('b', String(final.opponentLife ?? '–'), 'opponent'), tag('small', 'Final life'))
  showPool(games, game, (target, index) => select(target, games, index))
  const jump = lifeChart(turns)
  const draws = turns.flatMap(t => t.draws)
  const stats = el('#stats')
  stats.replaceChildren()
  for (const [label, value] of [
    ['Lands kept', opening.length ? opening.filter(c => c.land).length + ' / ' + opening.length : '–'],
    ['Lands drawn', draws.length ? draws.filter(c => c.land).length + ' / ' + draws.length : '–'],
    ['Lands played', turns.flatMap(t => t.lands).length],
    ['Spells cast', turns.flatMap(t => t.spells).length]
  ] as const) {
    const cell = tag('div')
    cell.append(tag('small', label), tag('b', String(value)))
    stats.append(cell)
  }
  el('#opening').replaceChildren(...opening.map(c => card(c)))
  el('#kept').hidden = !opening.length
  showDeck(game.deck)
  const body = el('tbody')
  body.replaceChildren()
  for (const t of turns) {
    const row = tag('tr')
    row.className = 'turn'
    row.tabIndex = -1
    row.append(tag('th', (t.mine ? 'You ' : 'Opp ') + t.turn, t.mine ? 'player' : 'opponent'))
    for (const nodes of [
      [...t.draws.map(c => card(c, 'Draw')), ...t.moves.map(c => card(c, c.action))],
      t.lands.map(play), t.spells.map(play), t.opponentSpells.map(play)
    ]) {
      const cell = tag('td')
      cell.append(...nodes)
      row.append(cell)
    }
    row.append(tag('td', score(t)))
    body.append(row)
    if (t.damage.length) {
      const hits = tag('tr', '', 'damage')
      const cell = tag('td')
      cell.colSpan = 5
      for (const { amount, source, to } of t.damage) {
        const hit = tag('span')
        hit.append(tag('b', String(amount), to === 'you' ? 'opponent' : 'player'),
          ` to ${to} · ${source}`)
        cell.append(hit)
      }
      hits.append(tag('th', 'Hits'), cell)
      body.append(hits)
    }
  }
  if (turnIndex !== undefined) jump(turnIndex)
}

const snapshot = document.querySelector('#snapshot')
const refreshButton = el<HTMLButtonElement>('#refresh')
const saveButton = el<HTMLButtonElement>('#save')
const note = el('footer small')
const origin = snapshot ? 'Offline snapshot' : 'From Arena logs on this Mac'
refreshButton.hidden = !!snapshot

async function refresh(): Promise<void> {
  const status = el('[role=status]')
  note.textContent = origin
  refreshButton.disabled = true
  saveButton.hidden = true
  try {
    const { games, unreadable }: ReviewReport = snapshot
      ? JSON.parse(snapshot.textContent!) : await window.readGameReview()
    const nav = el('nav')
    nav.replaceChildren()
    el('article').hidden = true
    status.textContent = unreadable ? 'One or more Arena log files could not be read.' :
      games.length ? '' : snapshot ? 'No games in this snapshot.' :
      'No completed Limited games found. Enable Detailed Logs in Arena, finish a game, then refresh.'
    games.forEach(g => {
      const button = tag('button')
      const label = tag('div')
      const pool = poolGames(games, g)
      const n = pool.findIndex(game => game === g) + 1
      const last = g.turns.at(-1)!
      const prefix = pool.length > 1 ? `G${n} · ` : ''
      const detail = `${prefix}T${last.turn} · ${score(last)} life`
      label.append(tag('strong', g.event), tag('small', detail))
      button.title = `${g.result} · ${g.event} · ${detail}`
      button.append(tag('b', g.result[0], g.result), label)
      button.onclick = () => select(g, games)
      nav.append(button)
    })
    if (games.length) {
      select(games[0], games)
      saveButton.textContent = games.length === 1 ? 'Save game…' : `Save all ${games.length} games…`
      saveButton.hidden = !!snapshot || location.protocol !== 'file:'
    }
  } catch {
    status.textContent = snapshot ? 'This snapshot could not be opened.' :
      'Could not load games. Check Arena log access and refresh.'
  } finally {
    refreshButton.disabled = false
  }
}
saveButton.onclick = async () => {
  saveButton.disabled = refreshButton.disabled = true
  try {
    note.textContent = await window.saveGameReview() ? 'Saved for offline review' : origin
  } catch {
    note.textContent = 'Could not save the review. Try again.'
  } finally {
    saveButton.disabled = refreshButton.disabled = false
  }
}
refreshButton.onclick = refresh
void refresh()
