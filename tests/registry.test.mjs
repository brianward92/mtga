import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { runInNewContext } from 'node:vm'

const script = readFileSync(new URL('../app/script.js', import.meta.url), 'utf8')
function registry(localStorage) {
  const elements = {}
  const document = {
    createElement: () => ({}),
    getElementById(id) {
      return elements[id] ??= {
        value: id === 'colorFilter' ? 'ALL' : '', style: {}, appendChild() {}, removeAttribute() {},
        addEventListener(name, listener) { this[name] = listener }
      }
    }
  }
  const window = {
    confirm: () => true, addEventListener() {}, setTimeout() {},
    MTG_REGISTRY_BOOTSTRAP: {
      manifest: { sets: [{ setCode: 'TST' }] },
      defaultSet: { setCode: 'TST', cards: [{ id: 'a', name: 'First' }, { id: 'b', name: 'Second' }] }
    }
  }
  runInNewContext(script, { document, localStorage, window, console })
  return elements
}

test('unavailable or corrupt storage keeps the catalog usable without overwriting counts', () => {
  for (const raw of [null, '{', '[]', '{"a":"NaN"}']) {
    let writes = 0
    const ui = registry({
      getItem() { if (raw === null) throw Error('Blocked'); return raw },
      setItem() { writes++ }
    })
    assert.equal(ui.inventoryWarning.hidden, false)
    assert.equal(ui.addDelta.disabled, true)
    ui.deltaInput.valueAsNumber = 1
    ui.addDelta.click()
    assert.equal(writes, 0)
    ui.nextCard.click()
    assert.equal(ui.cardName.textContent, 'Second')
  }
})

test('negative counts survive failed writes and clear attempts, and recovery removes the warning', () => {
  let blocked = true
  let raw = '{"a":-3,"b":2}'
  const ui = registry({
    getItem() { return raw },
    setItem(_, value) { if (blocked) throw Error('Full'); raw = value },
    removeItem() { throw Error('Blocked') }
  })
  ui.deltaInput.valueAsNumber = 1
  ui.addDelta.click()
  assert.match(ui.inventoryWarning.textContent, /not saved/)
  assert.equal(ui.currentCount.textContent, -3)
  ui.clearRegistry.click()
  assert.match(ui.inventoryWarning.textContent, /Could not clear/)
  blocked = false
  ui.addDelta.click()
  assert.deepEqual(JSON.parse(raw), { a: -2, b: 2 })
  assert.equal(ui.inventoryWarning.hidden, true)
})
