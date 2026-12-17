#!/usr/bin/env node
/**
 * E2E harness: drives a complete synthetic Quick Draft through the REAL app,
 * with no Arena and no human, and checks the overlay at each state.
 *
 *   1. Sandbox HOME (fresh prefs / history), an empty fake Player.log, a fake
 *      Arena rect (MTGA_FAKE_ARENA_FILE) and the repo's model bundle.
 *   2. Launch the built app (dist/) with electron + --remote-debugging-port,
 *      connect puppeteer-core over CDP, find the overlay page.
 *   3. Stream tests/e2e/gen-draft-log.mjs output into the fake log with
 *      pacing, waiting for DOM signals at each checkpoint. Also drives
 *      hover-to-detail (CDP mouse), the sheet, and calibration through the
 *      HUD's interactive controls.
 *   4. Fails on missing steps or renderer console errors.
 *
 * Headless (the default) shows nothing: headless-main.cjs, passed with
 * `electron --require`, keeps every window hidden, transparent and off every
 * display, with no Dock icon, tray item or focus change. Electron gets a stub
 * app that starts the real app only through that preload, and the run stops
 * if the preload has not started it within 5 seconds. The run then also
 * asserts on the window state the app asked for, the main-process log and the
 * files written under the sandbox home. At the end, pass or fail, it removes
 * the LaunchServices records of its Electron clone. --visual shows the overlay
 * and saves screenshots to tests/e2e/shots/<step>.png for a person to look at.
 *
 * Usage: npm run e2e [-- --keep-tmp --port 9333 --speed 8]
 *        npm run e2e:visual [-- --offscreen]
 */
import { spawn, spawnSync } from 'child_process'
import { mkdtempSync, mkdirSync, writeFileSync, appendFileSync, rmSync, existsSync, readFileSync, readdirSync, realpathSync } from 'fs'
import { tmpdir } from 'os'
import { join, dirname } from 'path'
import { fileURLToPath } from 'url'
import puppeteer from 'puppeteer-core'

const here = dirname(fileURLToPath(import.meta.url))
const ROOT = join(here, '..', '..')
const args = process.argv.slice(2)
const opt = (n, d) => { const i = args.indexOf(n); return i >= 0 ? args[i + 1] : d }
const PORT = Number(opt('--port', '9333'))
const SPEED = Number(opt('--speed', '10'))
const KEEP = args.includes('--keep-tmp')
const VISUAL = args.includes('--visual')
const HEADLESS = !VISUAL
const OUT = opt('--out', join(here, 'shots'))
mkdirSync(OUT, { recursive: true })

// Selectors the renderer exposes for tests (data-testid attributes).
const SEL = {
  root: '[data-testid="overlay-root"]',
  badges: '#badges',
  cell: '[data-testid="badge-cell"]',
  chipScored: '[data-testid="badge-cell"][data-scored="true"]',
  rail: '[data-testid="draft-rail"]',
  railPanel: '.draft-rail-panel',
  hud: '[data-testid="hud"]',
  hudPool: '#hudPool',
  hudIdle: '#hudIdle',
  hudIdleText: '.hud-idle-text',
  hudMain: '#hudMain',
  hudWarning: '#hudWarning',
  hudPick: '[data-testid="hud-pick"]',
  hudPickImage: '#recImage',
  hudRank: '#recRank',
  hudRankedTable: '#hudRunners',
  hudRunners: '#hudRunners .hud-runner',
  hudProvenance: '[data-testid="hud-provenance"]',
  hudCalBtn: '[data-testid="hud-btn-calibrate"]',
  hudDismiss: '#btnDismiss',
  hudFooter: '.hud-foot',
  sheetRoot: '#sheet',
  sheetBody: '.sheet-body',
  sheetPool: '#sheetPool',
  sheetRating: '#sheetRating',
  sheet: '[data-testid="sheet"]',
  calPanel: '[data-testid="calibrate-panel"]',
  calCancel: '[data-testid="calibrate-cancel"]'
}

// Keep the strict DOM assertions aligned with renderer/overlay/sidebar.ts.
// Arena scales this 1512:949 content box by height and centres it horizontally.
const SIDEBAR_GEOMETRY = { contentAspect: 1512 / 949, leftFraction: 0.74, topFraction: 0.115, inset: 6 }

const tmp = mkdtempSync(join(tmpdir(), 'mtga-e2e-'))
const home = join(tmp, 'home'); mkdirSync(home, { recursive: true })
const logPath = join(tmp, 'Player.log'); writeFileSync(logPath, '')
// Headless always parks the fake Arena window off every display.
const offscreen = HEADLESS || args.includes('--offscreen')
const arenaRect = { x: offscreen ? 10000 : 0, y: offscreen ? 10000 : 33, width: 1512, height: 949 }
const arenaFile = join(tmp, 'arena.json')
const setArenaRect = rect => writeFileSync(arenaFile, JSON.stringify(rect))
setArenaRect(arenaRect)
const fixture = spawnSync('node', [join(here, 'gen-draft-log.mjs'), '--picks', '42', '--seed', '11'], { encoding: 'utf8' }).stdout.split('\n')

if (!existsSync(join(ROOT, 'dist', 'main', 'index.js'))) { console.error('build first: npm run build'); process.exit(2) }

/**
 * The bare Electron.app registers with macOS as a regular app, with a Dock
 * icon, before any JavaScript runs. Headless runs a copy-on-write clone of it
 * in the sandbox, marked LSUIElement like the packaged app, which never gets a
 * Dock icon. The Electron executable is only linker-signed, so editing
 * Info.plist leaves its signature valid.
 */
let clone = null
function headlessElectron() {
  const source = join(ROOT, 'node_modules', 'electron', 'dist', 'Electron.app')
  const bundle = join(tmp, 'Electron.app')
  let copy = spawnSync('cp', ['-c', '-R', source, bundle])
  if (copy.status !== 0) copy = spawnSync('cp', ['-R', source, bundle])
  const plist = join(bundle, 'Contents', 'Info.plist')
  spawnSync('/usr/libexec/PlistBuddy', ['-c', 'Delete :LSUIElement', plist])
  spawnSync('/usr/libexec/PlistBuddy', ['-c', 'Add :LSUIElement bool true', plist])
  const check = spawnSync('/usr/libexec/PlistBuddy', ['-c', 'Print :LSUIElement', plist], { encoding: 'utf8' })
  if (copy.status !== 0 || check.stdout.trim() !== 'true') {
    console.error('could not prepare a UI-element copy of Electron.app for the headless run')
    rmSync(tmp, { recursive: true, force: true })
    process.exit(2)
  }
  clone = bundle
  return join(bundle, 'Contents', 'MacOS', 'Electron')
}

/**
 * macOS keeps a LaunchServices record of each app bundle that runs, and the
 * record stays after the bundle is deleted. The clone and its GPU helper both
 * get one. Remove the records of the clone and of every helper app in it.
 */
const LSREGISTER = '/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister'
function unregisterClone() {
  if (!clone || !existsSync(clone)) return
  const frameworks = join(clone, 'Contents', 'Frameworks')
  const helpers = readdirSync(frameworks).filter(name => name.endsWith('.app')).map(name => join(frameworks, name))
  for (const bundle of [clone, ...helpers]) {
    const result = spawnSync(LSREGISTER, ['-u', realpathSync(bundle)], { encoding: 'utf8' })
    const output = `${result.error ?? ''}${result.stdout ?? ''}${result.stderr ?? ''}`.trim()
    // -10814 means the bundle had no record, as for a helper that never ran.
    if (result.status !== 0 && !output.includes('-10814')) console.error(`  lsregister -u ${bundle}: ${output}`)
  }
}

/**
 * The stub app Electron loads in a headless run. Its main script starts the
 * real app through headless-main.cjs, and exits at once when that preload did
 * not load. So no app code can run without the preload, and no window or
 * menu-bar item can appear. Electron takes the app name and version from this
 * package.json, so they are the real app's.
 */
function headlessGate() {
  const gate = join(tmp, 'gate')
  mkdirSync(gate)
  const pkg = JSON.parse(readFileSync(join(ROOT, 'package.json'), 'utf8'))
  writeFileSync(join(gate, 'package.json'), JSON.stringify({ ...pkg, main: 'gate.cjs' }, null, 1))
  writeFileSync(join(gate, 'gate.cjs'), [
    "'use strict'",
    "if (typeof globalThis.__mtgaE2eStartApp === 'function') globalThis.__mtgaE2eStartApp()",
    'else process.exit(78)',
    ''
  ].join('\n'))
  return gate
}

const electronBin = HEADLESS ? headlessElectron() : join(ROOT, 'node_modules', '.bin', 'electron')
const userData = join(home, 'userData')
const headlessLog = join(tmp, 'headless.jsonl')
const stateFile = join(home, 'state.json')
const env = { ...process.env, HOME: home, MTGA_USER_DATA: userData, MTGA_LOG_PATH: logPath, MTGA_FAKE_ARENA_FILE: arenaFile, MTGA_BUNDLE_DIR: join(ROOT, 'resources', 'draftfm'), MTGA_E2E: '1', ELECTRON_ENABLE_LOGGING: '1' }
const electronArgs = [HEADLESS ? headlessGate() : ROOT, `--remote-debugging-port=${PORT}`]
if (HEADLESS) {
  Object.assign(env, { MTGA_E2E_HEADLESS_LOG: headlessLog, MTGA_E2E_APP_ROOT: ROOT, MTGA_STATE_FILE: stateFile })
  // --require must come before the app path. The switches keep a hidden
  // renderer running at full speed.
  electronArgs.unshift('--require', join(here, 'headless-main.cjs'))
  electronArgs.push('--disable-renderer-backgrounding', '--disable-background-timer-throttling', '--disable-backgrounding-occluded-windows')
}
console.log(HEADLESS ? 'headless run: no window is shown' : 'visual run: the overlay is shown on screen')
const app = spawn(electronBin, electronArgs, { env, stdio: ['ignore', 'pipe', 'pipe'] })
const launchedAt = Date.now()
console.log('  electron pid', app.pid)
let mainLog = ''
app.stdout.on('data', d => { mainLog += d })
app.stderr.on('data', d => { mainLog += d })

const sleep = ms => new Promise(r => setTimeout(r, ms))
const failures = []
const consoleErrors = []

const running = () => app.exitCode === null && app.signalCode === null
let appStopped = null
/** Stops the Electron process this run started and waits for it to exit. */
function stopApp() {
  appStopped ??= (async () => {
    const exited = new Promise(resolve => running() ? app.once('exit', resolve) : resolve())
    app.kill('SIGTERM')
    if (!await Promise.race([exited.then(() => true), sleep(5000).then(() => false)])) {
      app.kill('SIGKILL')
      await Promise.race([exited, sleep(2000)])
    }
    await sleep(200)
  })()
  return appStopped
}

let sandboxRemoved = false
/** Removes the clone's LaunchServices records, then the sandbox unless --keep-tmp. */
function removeSandbox() {
  if (sandboxRemoved) return
  sandboxRemoved = true
  if (HEADLESS) unregisterClone()
  if (!KEEP) rmSync(tmp, { recursive: true, force: true })
}

// An interrupted run cleans up too. A second Ctrl-C exits at once.
for (const [signal, code] of [['SIGINT', 130], ['SIGTERM', 143]]) {
  process.once(signal, async () => {
    console.error(`  ${signal}: stopping the app and removing the sandbox`)
    await stopApp()
    removeSandbox()
    process.exit(code)
  })
}

/**
 * Headless: the app starts only when headless-main.cjs runs it from the stub
 * app. Wait for its 'app-start' record. Otherwise the run stops here, before
 * any app code has run.
 */
const START_TIMEOUT = 5000
async function waitForAppStart() {
  const started = () => existsSync(headlessLog) && readFileSync(headlessLog, 'utf8').includes('"ev":"app-start"')
  while (Date.now() - launchedAt < START_TIMEOUT && running()) {
    if (started()) return Date.now() - launchedAt
    await sleep(25)
  }
  if (started()) return Date.now() - launchedAt
  const how = running() ? `no app-start record after ${START_TIMEOUT} ms` : `Electron exited with ${app.exitCode ?? app.signalCode}`
  const failed = existsSync(headlessLog) ? readFileSync(headlessLog, 'utf8').split('\n').find(line => line.includes('"ev":"preload-failed"')) : null
  throw new Error(`headless-main.cjs did not start the app (${how})${failed ? `: ${failed}` : ''}. The app code never ran.`)
}

async function connect() {
  for (let i = 0; i < 60; i++) {
    try {
      const browser = await puppeteer.connect({ browserURL: `http://127.0.0.1:${PORT}`, defaultViewport: null })
      const pages = await browser.pages()
      const page = pages.find(p => p.url().includes('overlay')) ?? pages[0]
      if (page) return { browser, page }
    } catch { /* not up yet */ }
    await sleep(500)
  }
  throw new Error('could not connect to the app over CDP')
}

// A checkpoint record of what a person would look for in the picture.
async function checkpointState(page) {
  return page.evaluate(S => {
    const rect = sel => { const r = document.querySelector(sel)?.getBoundingClientRect(); return r ? { x: r.x, y: r.y, width: r.width, height: r.height } : null }
    const text = sel => document.querySelector(sel)?.textContent?.trim().replace(/\s+/g, ' ') ?? null
    return {
      visibilityState: document.visibilityState,
      viewport: { width: window.innerWidth, height: window.innerHeight },
      railClasses: document.querySelector(S.rail)?.className ?? null,
      hudClasses: document.querySelector(S.hud)?.className ?? null,
      rail: rect(S.rail),
      cells: document.querySelectorAll(S.cell).length,
      scoredCells: document.querySelectorAll(S.chipScored).length,
      rank: text(S.hudRank),
      runners: [...document.querySelectorAll(S.hudRunners)].filter(r => !r.hidden).map(r => r.textContent.trim().replace(/\s+/g, ' ')),
      provenance: text(S.hudProvenance),
      rating: text(S.sheetRating),
      calibrating: !!document.querySelector(S.calPanel),
      guide: text('.guide-overview')
    }
  }, SEL)
}

// Headless: page screenshots are kept only while they can be captured from
// the hidden window. The first capture that fails or stalls turns them off.
let screenshots = true
async function shot(page, name) {
  if (HEADLESS) {
    const state = await checkpointState(page)
    writeFileSync(join(OUT, `${name}.json`), JSON.stringify({ ...state, window: overlayWindowState() }, null, 1) + '\n')
    if (screenshots) {
      const capture = page.screenshot({ path: join(OUT, `${name}.png`), omitBackground: false }).then(() => true, () => false)
      screenshots = await Promise.race([capture, sleep(5000).then(() => false)])
      if (!screenshots) console.log('  page screenshots unavailable from the hidden window, checkpoint state only')
    }
    console.log('  checkpoint', name, screenshots ? '(json + png)' : '(json)')
    return
  }
  await page.screenshot({ path: join(OUT, `${name}.png`), omitBackground: false })
  console.log('  shot', name)
}

// ---------------------------------------------------------------------------
// Headless state: records written by headless-main.cjs
// ---------------------------------------------------------------------------

function headlessRecords() {
  if (!existsSync(headlessLog)) return []
  return readFileSync(headlessLog, 'utf8').split('\n').filter(Boolean).map(line => JSON.parse(line))
}

/** Latest requested state of the overlay window: visibility, bounds, on-top, click-through. */
function overlayWindowState() {
  return headlessRecords().filter(r => 'requested' in r).at(-1) ?? null
}

const sameRect = (a, b) => !!a && !!b && a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height

async function expectWindow(label, pred, timeout = 3000) {
  const t = Date.now()
  let state = null
  while (Date.now() - t < timeout) {
    state = overlayWindowState()
    if (state && pred(state)) return true
    await sleep(100)
  }
  failures.push(`${label}: ${JSON.stringify(state)}`)
  console.error('  FAIL', label)
  return false
}

const trayMenus = () => headlessRecords().filter(r => r.ev === 'tray-menu').map(r => r.items.map(i => i.label).filter(Boolean))

/** After exit: nothing was shown, focused or put in the Dock, for the whole run. */
function checkHeadlessRun() {
  const records = headlessRecords()
  const fail = message => { failures.push(message); console.error('  FAIL', message) }
  const of = ev => records.filter(r => r.ev === ev)
  if (!of('preload').length) return fail('headless preload did not run')

  const created = of('window-created')
  if (created.length !== 1) fail(`expected one overlay window, got ${created.length}`)
  for (const w of created) {
    if (!(w.type === 'panel' && w.transparent && w.frame === false && w.alwaysOnTop && w.focusable === false && w.skipTaskbar)) {
      fail(`overlay window options: ${JSON.stringify(w)}`)
    }
  }
  for (const ev of ['native-show', 'native-focus', 'bounds-refused', 'app-focus-blocked', 'window-focus-blocked',
    'window-move-top-blocked', 'dock-show-blocked', 'dock-bounce-blocked', 'shell-blocked', 'clipboard-blocked']) {
    if (of(ev).length) fail(`${ev} happened ${of(ev).length} time(s): ${JSON.stringify(of(ev)[0])}`)
  }

  // Native state, sampled every 50 ms in the main process from app ready.
  const ready = of('ready')[0]
  if (!ready || ready.dockVisible) fail(`Dock icon at app ready: ${JSON.stringify(ready)}`)
  const native = of('native')
  const bad = native.filter(r => r.dockVisible || r.wins.some(w => w.nativeVisible || w.focused || w.onDisplay || w.nativeOpacity !== 0))
  if (!native.length) fail('no native window samples')
  if (bad.length) fail(`native window state broke headless: ${JSON.stringify(bad[0])}`)
  const counts = of('counts').at(-1)
  if (!counts || counts.samples < 100 || counts.nativeVisible || counts.focused || counts.dockVisible || counts.onDisplay) {
    fail(`native sample counts: ${JSON.stringify(counts)}`)
  }

  // The app's other surfaces, captured instead of shown.
  if (of('tray-created').length !== 1) fail(`expected one tray item, got ${of('tray-created').length}`)
  const shortcuts = of('shortcut-registered').map(r => r.accelerator).sort()
  if (JSON.stringify(shortcuts) !== JSON.stringify(['CommandOrControl+Shift+B', 'CommandOrControl+Shift+O'])) {
    fail(`global shortcuts: ${JSON.stringify(shortcuts)}`)
  }
  const transitions = records.filter(r => /^(show-inactive|show|hide)-requested$/.test(r.ev)).length

  // No network: only card art was asked for, and it got the local placeholder.
  const art = of('network-stubbed')
  const artUrl = /^https:\/\/cards\.scryfall\.io\/normal\/front\/[0-9a-f]\/[0-9a-f]\/[0-9a-f-]+\.jpg(\?\d+)?$/
  if (!art.length) fail('no card art was requested')
  if (art.some(r => !artUrl.test(r.url))) fail(`unexpected card art URL: ${art.find(r => !artUrl.test(r.url)).url}`)
  if (of('network-blocked').length) fail(`blocked web requests: ${JSON.stringify(of('network-blocked').map(r => r.url))}`)

  checkMainLog(fail)
  checkSandboxFiles(fail)
  console.log(`  headless: ${counts?.samples ?? 0} native samples (visible ${counts?.nativeVisible}, focused ${counts?.focused}, ` +
    `Dock ${counts?.dockVisible}, on a display ${counts?.onDisplay}), ${transitions} show/hide requests, ${art.length} art requests stubbed`)
}

/** The main-process log has the expected milestones and no error lines. */
function checkMainLog(fail) {
  const lines = mainLog.split('\n')
  const expected = [
    /^\[Watcher\] replay complete, tailing live$/,
    /^\[Bundle\] DSK: /,
    /^\[Model\] DSK: /,
    /^\[Bundle\] FRA: /,
    /^\[Model\] FRA: /,
    /^\[LogArchive\] kept \d+ Arena log/
  ]
  for (const pattern of expected) if (!lines.some(line => pattern.test(line))) fail(`main log lacks ${pattern}`)
  const errors = lines.filter(line =>
    /^\[(Main|Overlay|IPC|History|LoginItem)\]/.test(line) || /:(ERROR|FATAL):/.test(line) ||
    /unhandled rejection|uncaught exception|Uncaught|TypeError|ReferenceError/i.test(line))
  if (errors.length) fail(`main log error lines:\n${errors.join('\n')}`)
}

/** Files the app wrote under the sandbox home. */
function checkSandboxFiles(fail) {
  const readJson = file => { try { return JSON.parse(readFileSync(file, 'utf8')) } catch { return null } }
  const prefs = readJson(join(home, '.mtga-tracker', 'prefs.json'))
  if (!prefs || prefs.hud !== true || prefs.draftSidebarSide !== 'right' || prefs.deckbuildingSide !== 'right') {
    fail(`prefs.json after Move twice and toggle: ${JSON.stringify(prefs && { hud: prefs.hud, draftSidebarSide: prefs.draftSidebarSide, deckbuildingSide: prefs.deckbuildingSide })}`)
  }
  const historyFile = join(userData, 'draft-history.jsonl')
  const history = existsSync(historyFile) ? readFileSync(historyFile, 'utf8').split('\n').filter(Boolean).map(line => JSON.parse(line)) : []
  const picks = history.filter(ev => ev.type === 'pick')
  if (picks.length !== 42) fail(`draft history holds ${picks.length} picks, expected 42 (${history.length} events)`)
  const cache = existsSync(join(userData, 'model-cache')) ? readdirSync(join(userData, 'model-cache')) : []
  if (!cache.some(name => /^p1p1-.+-DSK-.+-[0-9a-f]{16}\.json$/.test(name))) fail(`no DSK grade curve in model-cache: ${JSON.stringify(cache)}`)
  const archive = existsSync(join(userData, 'arena-logs')) ? readdirSync(join(userData, 'arena-logs')) : []
  if (!archive.some(name => name.endsWith('.log'))) fail('no Arena log archived under userData/arena-logs')
  const mirror = readJson(stateFile)
  if (!mirror || mirror.phase !== 'complete' || !sameRect(mirror.arena, arenaRect) || mirror.pool?.length !== 90 ||
    mirror.deckEditing?.status !== 'saved' || mirror.deckEditing.total !== 40) {
    fail(`state mirror at exit: ${JSON.stringify(mirror && { phase: mirror.phase, arena: mirror.arena, pool: mirror.pool?.length, deckEditing: mirror.deckEditing && { status: mirror.deckEditing.status, total: mirror.deckEditing.total } })}`)
  }
}

async function waitFor(page, fn, label, timeout = 8000) {
  const t = Date.now()
  while (Date.now() - t < timeout) {
    if (await page.evaluate(fn, SEL)) return true
    await sleep(100)
  }
  failures.push(`timeout waiting for ${label}`)
  console.error('  FAIL', label)
  return false
}

async function expectPage(page, fn, label) {
  if (await page.evaluate(fn, SEL)) return true
  failures.push(label)
  console.error('  FAIL', label)
  return false
}

async function observeDeck(page, entries) {
  const total = entries.reduce((n, [, count]) => n + count, 0)
  const line = (text, x, y, width = .16) => ({text, x, y, width, height: .02, confidence: 1})
  const observation = {at: Date.now(), width: 1512, height: 949, status: 'ok', lines: [line(`${total}/40 Cards`, .83, .16), ...entries.flatMap(([name, count], i) => [line(`${count}x`, .79, .23 + i * .04, .02), line(name, .816, .23 + i * .04)])]}
  await page.evaluate(o => { window.overlay.action('e2e-deck-screen', o); window.overlay.action('e2e-deck-screen', {...o, at: o.at + 500}) }, observation)
}

async function expectDeckbuildingGeometry(page) {
  const result = await page.evaluate(() => {
    const rail = document.querySelector('#draftRail').getBoundingClientRect()
    const header = document.querySelector('#hud').getBoundingClientRect()
    const body = document.querySelector('.sheet-body')
    const row = document.querySelector('.guide-actions:not([hidden]) [data-guide-card]')?.getBoundingClientRect()
    const overview = document.querySelector('.guide-overview').getBoundingClientRect()
    const firstOffset = row ? row.top - rail.top : null
    const before = overview.top
    body.scrollTop = body.scrollHeight
    const sticky = document.querySelector('.guide-overview').getBoundingClientRect().top
    body.scrollTop = 0
    return {ok: !!row && firstOffset <= 205 && row.width > 180 && header.bottom <= overview.top + 1 && Math.abs(before-sticky) <= 1, firstOffset, rail: rail.toJSON(), header: header.toJSON(), overview: overview.toJSON(), sticky}
  })
  if (!result.ok) failures.push(`compact deckbuilding geometry: ${JSON.stringify(result)}`)
}

async function expectSheetContained(page, label, requireScroll = false) {
  const result = await page.evaluate((S, geometry, shouldScroll) => {
    const railRoot = document.querySelector(S.rail)
    const panel = document.querySelector(S.railPanel)
    const sheet = document.querySelector(S.sheetRoot)
    const body = document.querySelector(S.sheetBody)
    const footer = document.querySelector(S.hudFooter)
    if (!railRoot || !panel || !sheet || !body || !footer) return { ok: false, reason: 'missing rail/panel/sheet/body/footer' }
    const rail = railRoot.getBoundingClientRect()
    const panelRect = panel.getBoundingClientRect()
    const sheetRect = sheet.getBoundingClientRect()
    const content = body.getBoundingClientRect()
    const footerRect = footer.getBoundingClientRect()
    const overflowY = getComputedStyle(body).overflowY
    if (shouldScroll) body.scrollTop = body.scrollHeight
    const scrollTop = body.scrollTop
    const contentWidth = window.innerHeight * geometry.contentAspect
    const contentLeft = (window.innerWidth - contentWidth) / 2
    const expectedLeft = Math.round(Math.max(0, Math.min(window.innerWidth, contentLeft + contentWidth * geometry.leftFraction)))
    const expectedTop = Math.round(window.innerHeight * geometry.topFraction)
    const rootContained = Math.abs(rail.left - expectedLeft) <= 1 && rail.right <= window.innerWidth + 1 &&
      Math.abs(rail.top - expectedTop) <= 1 && rail.bottom <= window.innerHeight + 1 && rail.height > 0
    const bodyContained = sheetRect.top >= panelRect.top - 1 && sheetRect.bottom <= footerRect.top + 1 &&
      content.top >= sheetRect.top - 1 && content.bottom <= sheetRect.bottom + 1 &&
      sheet.scrollHeight <= sheet.clientHeight + 1
    const scrollReady = overflowY === 'auto' || overflowY === 'scroll'
    const scrolls = body.scrollHeight > body.clientHeight && scrollTop > 0
    return {
      ok: rootContained && bodyContained && scrollReady && (!shouldScroll || scrolls),
      view: { width: window.innerWidth, height: window.innerHeight },
      rail: { left: rail.left, right: rail.right, top: rail.top, bottom: rail.bottom, height: rail.height },
      panel: { top: panelRect.top, bottom: panelRect.bottom },
      sheet: { top: sheetRect.top, bottom: sheetRect.bottom, clientHeight: sheet.clientHeight, scrollHeight: sheet.scrollHeight },
      footer: { top: footerRect.top, bottom: footerRect.bottom },
      body: { top: content.top, bottom: content.bottom, clientHeight: body.clientHeight, scrollHeight: body.scrollHeight, scrollTop, overflowY },
      requireScroll: shouldScroll
    }
  }, SEL, SIDEBAR_GEOMETRY, requireScroll)
  if (result.ok) return true
  failures.push(`${label}: ${JSON.stringify(result)}`)
  console.error('  FAIL', label, result)
  return false
}

async function expectLongPoolScroll(page, label, side = 'right') {
  const result = await page.evaluate((S, geometry, side) => {
    const rail = document.querySelector(S.rail)
    const panel = document.querySelector(S.railPanel)
    const sheet = document.querySelector(S.sheetRoot)
    const body = document.querySelector(S.sheetBody)
    const footer = document.querySelector(S.hudFooter)
    if (!rail || !panel || !sheet || !body || !footer) return { ok: false, reason: 'missing rail/panel/sheet/body/footer' }
    const railRect = rail.getBoundingClientRect()
    const panelRect = panel.getBoundingClientRect()
    const sheetRect = sheet.getBoundingClientRect()
    const bodyRect = body.getBoundingClientRect()
    const footerBefore = footer.getBoundingClientRect()
    // The deterministic fixture deliberately repeats one 14-card reference
    // pack three times, so grouping can make all 42 copies fit. Add a
    // reversible long-pool probe to exercise the same real overflow surface.
    const probe = document.createElement('div')
    probe.setAttribute('aria-hidden', 'true')
    probe.style.flex = `0 0 ${body.clientHeight + 100}px`
    body.appendChild(probe)
    body.scrollTop = body.scrollHeight
    const scrollTop = body.scrollTop
    const footerAfter = footer.getBoundingClientRect()
    const contentWidth = window.innerHeight * geometry.contentAspect
    const contentLeft = (window.innerWidth - contentWidth) / 2
    const expectedLeft = side === 'left' ? 0 : Math.round(Math.max(0, Math.min(window.innerWidth, contentLeft + contentWidth * geometry.leftFraction)))
    const expectedTop = Math.round(window.innerHeight * geometry.topFraction)
    const contained = Math.abs(railRect.left - expectedLeft) <= 1 && railRect.right <= window.innerWidth + 1 &&
      Math.abs(railRect.top - expectedTop) <= 1 && railRect.bottom <= window.innerHeight + 1 &&
      sheetRect.top >= panelRect.top - 1 && bodyRect.top >= sheetRect.top - 1 &&
      bodyRect.bottom <= sheetRect.bottom + 1 && sheetRect.bottom <= footerBefore.top + 1
    const ok = body.scrollHeight > body.clientHeight && scrollTop > 0 &&
      contained &&
      Math.abs(footerBefore.top - footerAfter.top) <= 1 && Math.abs(footerBefore.bottom - footerAfter.bottom) <= 1
    const details = {
      ok,
      contained,
      rail: { left: railRect.left, right: railRect.right, top: railRect.top, bottom: railRect.bottom },
      sheet: { top: sheetRect.top, bottom: sheetRect.bottom },
      body: { clientHeight: body.clientHeight, scrollHeight: body.scrollHeight, scrollTop },
      footerBefore: { top: footerBefore.top, bottom: footerBefore.bottom },
      footerAfter: { top: footerAfter.top, bottom: footerAfter.bottom }
    }
    probe.remove()
    body.scrollTop = 0
    return details
  }, SEL, SIDEBAR_GEOMETRY, side)
  if (result.ok) return true
  failures.push(`${label}: ${JSON.stringify(result)}`)
  console.error('  FAIL', label, result)
  return false
}

async function expectDraftSidebarGeometry(page, label, side = 'right') {
  const result = await page.evaluate((S, geometry, side) => {
    const rail = document.querySelector(S.rail)
    const panel = document.querySelector(S.railPanel)
    const hud = document.querySelector(S.hud)
    const sheet = document.querySelector(S.sheetRoot)
    const header = hud?.querySelector('.hud-head')
    const rating = document.querySelector(S.sheetRating)
    const rec = document.querySelector(S.hudPick)
    const ranked = document.querySelector(S.hudRankedTable)
    const pool = document.querySelector(S.hudPool)
    const body = document.querySelector(S.sheetBody)
    const footer = document.querySelector(S.hudFooter)
    if (!rail || !panel || !hud || !sheet || !header || !rating || !rec || !ranked || !pool || !body || !footer) {
      return { ok: false, reason: 'missing sidebar hierarchy node' }
    }

    const r = rail.getBoundingClientRect()
    const p = panel.getBoundingClientRect()
    const h = hud.getBoundingClientRect()
    const s = sheet.getBoundingClientRect()
    const head = header.getBoundingClientRect()
    const rate = rating.getBoundingClientRect()
    const recommendation = rec.getBoundingClientRect()
    const table = ranked.getBoundingClientRect()
    const summary = pool.getBoundingClientRect()
    const content = body.getBoundingClientRect()
    const f = footer.getBoundingClientRect()
    const view = { width: window.innerWidth, height: window.innerHeight }
    const contentWidth = view.height * geometry.contentAspect
    const contentLeft = (view.width - contentWidth) / 2
    const shellLeft = side === 'left' ? 0 : Math.round(Math.max(0, Math.min(view.width, contentLeft + contentWidth * geometry.leftFraction)))
    const shellRight = side === 'left'
      ? Math.round(Math.max(0, Math.min(view.width, contentLeft + contentWidth * (1 - geometry.leftFraction))))
      : view.width
    const shellTop = Math.round(view.height * geometry.topFraction)
    const expected = {
      left: shellLeft,
      right: shellRight,
      top: shellTop,
      bottom: view.height,
      panelLeft: shellLeft + geometry.inset,
      panelRight: shellRight - geometry.inset,
      panelTop: shellTop + geometry.inset,
      panelBottom: view.height - geometry.inset
    }
    const alpha = color => {
      const match = color.match(/^rgba?\(([^)]+)\)$/)
      if (!match) return Number.NaN
      const parts = match[1].split(',').map(part => Number.parseFloat(part.trim()))
      return parts.length === 4 ? parts[3] : 1
    }
    const railStyle = getComputedStyle(rail)
    const panelStyle = getComputedStyle(panel)
    const hudStyle = getComputedStyle(hud)
    const sheetStyle = getComputedStyle(sheet)
    const railAlpha = alpha(railStyle.backgroundColor)
    const panelAlpha = alpha(panelStyle.backgroundColor)
    const hudAlpha = alpha(hudStyle.backgroundColor)
    const sheetAlpha = alpha(sheetStyle.backgroundColor)
    const close = (actual, wanted, tolerance = 1) => Math.abs(actual - wanted) <= tolerance
    const opened = rail.classList.contains('open') && rail.classList.contains('interactive') &&
      sheet.classList.contains('open')
    const fixedBounds = close(r.left, expected.left) && close(r.right, expected.right) &&
      close(r.top, expected.top) && close(r.bottom, expected.bottom) &&
      close(p.left, expected.panelLeft) && close(p.right, expected.panelRight) &&
      close(p.top, expected.panelTop) && close(p.bottom, expected.panelBottom)
    const activeBlocks = recommendation.height > 0 && table.height > 0
    const upperHierarchy = activeBlocks
      ? head.bottom <= recommendation.top + 1 && recommendation.bottom <= table.top + 1 && table.bottom <= summary.top + 1
      : recommendation.height === 0 && table.height === 0 && head.bottom <= summary.top + 1
    const hierarchy = head.top >= p.top - 1 && rate.top >= head.top - 1 && rate.bottom <= head.bottom + 1 &&
      upperHierarchy && summary.bottom <= s.top + 1 &&
      s.bottom <= f.top + 1 && close(f.bottom, p.bottom) &&
      content.top >= s.top - 1 && content.bottom <= s.bottom + 1
    const oneSurface = close(railAlpha, 1, 0.005) && close(Number.parseFloat(railStyle.opacity), 1, 0.005) &&
      close(panelAlpha, 0, 0.005) && close(hudAlpha, 0, 0.005) && close(sheetAlpha, 0, 0.005) &&
      panelStyle.borderTopWidth === '1px' && panelStyle.borderTopLeftRadius !== '0px' &&
      hudStyle.borderTopWidth === '0px' && sheetStyle.borderTopWidth === '0px' &&
      hudStyle.boxShadow === 'none' && sheetStyle.boxShadow === 'none'
    const edgePoints = [
      [expected.left + 1, expected.top + 1],
      [expected.right - 1, expected.top + 1],
      [expected.left + 1, expected.bottom - 1],
      [expected.right - 1, expected.bottom - 1]
    ]
    const edgeOwnership = railStyle.pointerEvents === 'auto' && edgePoints.every(([x, y]) =>
      document.elementFromPoint(x, y)?.closest(S.rail) === rail)
    return {
      ok: opened && fixedBounds && hierarchy && oneSurface && edgeOwnership,
      view,
      expected,
      rail: { left: r.left, right: r.right, top: r.top, bottom: r.bottom, alpha: railAlpha, opacity: railStyle.opacity, classes: rail.className },
      panel: { left: p.left, right: p.right, top: p.top, bottom: p.bottom, alpha: panelAlpha, radius: panelStyle.borderTopLeftRadius },
      hud: { left: h.left, right: h.right, top: h.top, bottom: h.bottom, alpha: hudAlpha, border: hudStyle.borderTopWidth, classes: hud.className },
      order: { header: [head.top, head.bottom], rating: [rate.top, rate.bottom], rec: [recommendation.top, recommendation.bottom], table: [table.top, table.bottom], pool: [summary.top, summary.bottom], sheet: [s.top, s.bottom], body: [content.top, content.bottom], footer: [f.top, f.bottom] },
      sheet: { left: s.left, right: s.right, top: s.top, bottom: s.bottom, alpha: sheetAlpha, border: sheetStyle.borderTopWidth, classes: sheet.className },
      checks: { opened, fixedBounds, hierarchy, activeBlocks, oneSurface, edgeOwnership }
    }
  }, SEL, SIDEBAR_GEOMETRY, side)
  if (result.ok) return true
  failures.push(`${label}: ${JSON.stringify(result)}`)
  console.error('  FAIL', label, result)
  return false
}

let fed = 0
async function feedUntil(pred) {
  while (fed < fixture.length) {
    const line = fixture[fed++]
    appendFileSync(logPath, line + '\n')
    if (pred(line)) break
    if (SPEED > 0 && fed % SPEED === 0) await sleep(15)
  }
  await sleep(250)
}

const nthPickNext = (n) => { let seen = 0; return l => (l.includes('"DraftStatus\\":\\"PickNext') && ++seen === n) }

let appStarted = !HEADLESS
try {
  if (HEADLESS) {
    const ms = await waitForAppStart()
    appStarted = true
    console.log(`  headless-main.cjs started the app ${ms} ms after launch`)
  }
  const { browser, page } = await connect()
  page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text()) })
  page.on('pageerror', e => consoleErrors.push(String(e)))
  await waitFor(page, S => !!document.querySelector(S.root), 'overlay root')
  // Park the (real) cursor: the layer detector predicts hover previews from it.
  await page.mouse.move(2, 2)
  await sleep(1500)
  await expectPage(page, S => {
    const visible = selector => {
      const el = document.querySelector(selector)
      if (!el || el.hidden) return false
      const style = getComputedStyle(el)
      const rect = el.getBoundingClientRect()
      return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0
    }
    const rail = document.querySelector(S.rail)
    const hud = document.querySelector(S.hud)
    const sheet = document.querySelector(S.sheetRoot)
    const badges = document.querySelector(S.badges)
    return !!rail && !rail.classList.contains('open') && rail.getAttribute('aria-hidden') === 'false' &&
      !!hud && hud.classList.contains('idle') &&
      hud.classList.contains('hud-tr') && !hud.classList.contains('interactive') &&
      visible(S.hudIdle) && !visible(S.hudMain) &&
      !visible(S.hudWarning) && document.querySelectorAll(S.cell).length === 0 &&
      !!badges && !visible(S.badges) && !!sheet && !sheet.classList.contains('open') &&
      !visible(S.sheetRoot) && !document.querySelector(S.sheet)
  }, 'idle renders only the click-through top-right pill')
  if (HEADLESS) {
    await expectWindow('idle overlay is asked to show over the fake Arena rect, floating on top and click-through with forwarding',
      s => s.requested && sameRect(s.bounds, arenaRect) && s.alwaysOnTop?.flag === true && s.alwaysOnTop.level === 'floating' &&
        s.ignore?.ignore === true && s.ignore.forward === true)
    const moved = { ...arenaRect, x: arenaRect.x + 400, y: arenaRect.y + 200 }
    setArenaRect(moved)
    await expectWindow('overlay bounds follow a moved Arena window', s => s.requested && sameRect(s.bounds, moved), 4000)
    setArenaRect(arenaRect)
    await expectWindow('overlay bounds follow Arena back', s => s.requested && sameRect(s.bounds, arenaRect), 4000)
    await waitFor(page, () => window.innerWidth === 1512 && window.innerHeight === 949, 'renderer viewport equals the Arena rect')
  }
  await shot(page, '00-idle')

  await feedUntil(nthPickNext(1))
  await waitFor(page, S => document.querySelectorAll(S.cell).length === 14, '14 badge cells')
  await waitFor(page, S => !!document.querySelector(S.sheet), 'pool list pinned in the draft sidebar')
  await waitFor(page, S => {
    const provenance = document.querySelector(S.hudProvenance)
    const text = provenance?.textContent?.trim() ?? ''
    return !!provenance && !provenance.hidden && /^DraftFM \S+ · Scryfall \d{4}-\d{2}-\d{2}/.test(text)
  }, 'model and Scryfall snapshot provenance')
  await expectPage(page, S => {
    const chips = [...document.querySelectorAll(`${S.hudPool} .hud-pool-counts .pc`)]
    return chips.map(chip => [...chip.classList].find(name => /^[WUBRGC]$/.test(name))).join('') === 'WUBRGC' &&
      chips.every(chip => /^\d+$/.test(chip.querySelector('b')?.textContent ?? ''))
  }, 'single WUBRGC pool summary in the sidebar')
  await expectDraftSidebarGeometry(page, 'P1P1 full right-column sidebar geometry, hierarchy, and ownership')
  await page.click('#btnDeckbuildingSide')
  await waitFor(page, () => document.querySelector('#draftRail')?.getBoundingClientRect().x === 0,
    'active draft Move control places the sidebar on the left')
  await page.click('#btnDeckbuildingSide')
  await waitFor(page, () => document.querySelector('#draftRail')?.getBoundingClientRect().x > window.innerWidth / 2,
    'active draft Move control restores the right sidebar')
  await expectPage(page, S => {
    const footer = document.querySelector(S.hudFooter)
    const buttonIds = footer ? [...footer.querySelectorAll('button')].map(button => button.id) : []
    return buttonIds.join(',') === 'btnBadges,btnCalibrate' &&
      !document.querySelector('#btnCorner, #btnSheet, [title*="Precise layering"], [aria-label*="Precise layering"]')
  }, 'sidebar footer has badges and calibrate only; corner and precise-layering controls stay out')
  await expectPage(page, () => {
    const text = document.body.textContent?.toLowerCase() ?? ''
    return !text.includes('data from 17lands') && !text.includes('gih wr') && !text.includes('alsa')
  }, 'no legacy card-stat attribution')
  await shot(page, '01-p1p1-pack')
  await waitFor(page, S => document.querySelectorAll(S.chipScored).length >= 10, 'scored chips')
  await expectPage(page, S => {
    const rank = document.querySelector(S.hudRank)?.textContent?.trim()
    const runners = [...document.querySelectorAll(S.hudRunners)].filter(row => !row.hidden)
    const meta = document.querySelector(`${S.hudPick} .hud-rec-meta`)
    const why = document.querySelector(`${S.hudPick} .hud-rec-why`)
    const hero = document.querySelector(S.hudPick)
    const art = document.querySelector(S.hudPickImage)
    const pool = document.querySelector(`${S.hudPool} .hud-pool-bar`)
    const heroRect = hero?.getBoundingClientRect()
    const artRect = art?.getBoundingClientRect()
    const csp = document.querySelector('meta[http-equiv="Content-Security-Policy"]')?.content ?? ''
    return rank === '#1' && runners.length === 5 &&
      runners.map(row => row.querySelector('.hud-runner-rank')?.textContent?.trim()).join('') === '#1#2#3#4#5' &&
      runners.every(row => !!row.querySelector('.hud-runner-name')?.textContent?.trim() &&
        !!row.querySelector('.hud-runner-grade')?.textContent?.trim() &&
        /^\d+%$/.test(row.querySelector('.hud-runner-pct')?.textContent?.trim() ?? '')) &&
      !!meta?.textContent?.trim() && !!why?.textContent?.includes('#1') && !!why?.textContent?.includes('#2') &&
      art instanceof HTMLImageElement && art.loading === 'lazy' &&
      /^https:\/\/cards\.scryfall\.io\/normal\/front\/[0-9a-f]\/[0-9a-f]\/[0-9a-f-]+\.jpg$/.test(art.src) &&
      !!heroRect && !!artRect && heroRect.height >= 120 && document.querySelector('#inspectRules')?.textContent?.trim().length > 20 && artRect.width / heroRect.width > 0.28 && artRect.width / heroRect.width < 0.38 &&
      csp.includes('img-src') && csp.includes('https://cards.scryfall.io') && !!pool
  }, 'ranked top five, card art, honest why, metadata, grades, and pool bar')
  await shot(page, '02-p1p1-scored')

  const railBeforeHover = await page.evaluate(S => {
    const rec = document.querySelector(S.hudPick).getBoundingClientRect()
    const pool = document.querySelector(S.hudPool).getBoundingClientRect()
    const sheet = document.querySelector(S.sheetRoot).getBoundingClientRect()
    const art = document.querySelector(S.hudPickImage)
    return { recHeight: rec.height, poolTop: pool.top, sheetTop: sheet.top, artSrc: art?.getAttribute('src') ?? '' }
  }, SEL)

  // Hover-to-detail: move the mouse over the 3rd cell.
  const rect = await page.evaluate(S => { const c = document.querySelectorAll(S.cell)[2]; const r = c.getBoundingClientRect(); return { x: r.x + r.width / 2, y: r.y + r.height / 2 } }, SEL)
  await page.mouse.move(rect.x, rect.y)
  await sleep(300)
  const railWhileHovering = await page.evaluate(S => {
    const rec = document.querySelector(S.hudPick).getBoundingClientRect()
    const pool = document.querySelector(S.hudPool).getBoundingClientRect()
    const sheet = document.querySelector(S.sheetRoot).getBoundingClientRect()
    const art = document.querySelector(S.hudPickImage)
    return { recHeight: rec.height, poolTop: pool.top, sheetTop: sheet.top, artSrc: art?.getAttribute('src') ?? '' }
  }, SEL)
  if (['recHeight', 'poolTop', 'sheetTop'].some(key => Math.abs(railBeforeHover[key] - railWhileHovering[key]) > 1)) {
    failures.push(`hover reflowed rail: ${JSON.stringify({ before: railBeforeHover, hovering: railWhileHovering })}`)
  }
  if (!railWhileHovering.artSrc || railWhileHovering.artSrc === railBeforeHover.artSrc) {
    failures.push(`hover did not swap recommendation art: ${JSON.stringify({ before: railBeforeHover.artSrc, hovering: railWhileHovering.artSrc })}`)
  }
  await shot(page, '03-hover-detail')
  await page.mouse.move(5, 5)
  await page.waitForFunction((selector, src) => document.querySelector(selector)?.getAttribute('src') === src,
    { timeout: 2000 }, SEL.hudPickImage, railBeforeHover.artSrc)
  await page.mouse.move(rect.x, rect.y)
  await sleep(100)

  // The sidebar owns the whole column: body dwell must never yield it or make
  // Arena behind it interactive.
  const sheetBodyPoint = await page.evaluate(S => {
    const r = document.querySelector(S.sheetBody).getBoundingClientRect()
    return { x: r.x + r.width / 2, y: r.y + Math.min(40, r.height / 2) }
  }, SEL)
  // Cross another card without stopping to inspect it.
  await page.mouse.move(rect.x + 130, rect.y)
  await page.mouse.move(sheetBodyPoint.x, sheetBodyPoint.y)
  await sleep(400)
  const artOnRail = await page.$eval(SEL.hudPickImage, img => img.getAttribute('src'))
  if (artOnRail !== railWhileHovering.artSrc) failures.push('moving onto the sidebar lost inspector detail')
  await expectPage(page, S => {
    const rail = document.querySelector(S.rail)
    const hud = document.querySelector(S.hud)
    const sheet = document.querySelector(S.sheetRoot)
    if (!rail || !hud || !sheet) return false
    const style = getComputedStyle(rail)
    return rail.classList.contains('open') && rail.classList.contains('interactive') &&
      !hud.classList.contains('yield') &&
      !sheet.classList.contains('yield') && Math.abs(Number.parseFloat(style.opacity) - 1) < 0.005 &&
      style.pointerEvents === 'auto'
  }, '400ms sidebar dwell never fades, yields, or releases pointer ownership')
  if (HEADLESS) await expectWindow('pointer on the sidebar makes the overlay take clicks', s => s.ignore?.ignore === false)

  // Clean test-only injection proves the production path: an Arena preview
  // leaves the sidebar opaque, while badge lifting stays intact.
  await page.evaluate(layer => {
    document.dispatchEvent(new CustomEvent('mtga:e2e-layer', { detail: layer }))
  }, { cells: [1], regions: [{ x: 1120, y: 200, width: 160, height: 300 }], covered: false })
  await waitFor(page, S => {
    const rail = document.querySelector(S.rail)
    const cells = [...document.querySelectorAll(S.cell)]
    if (!rail || cells.length < 2) return false
    const style = getComputedStyle(rail)
    return !rail.classList.contains('yield') && Number.parseFloat(style.opacity) === 1 &&
      cells[1].classList.contains('behind')
  }, 'sidebar stays opaque during an intersecting preview while the covered badge lifts')
  await page.evaluate(() => {
    document.dispatchEvent(new CustomEvent('mtga:e2e-layer', {
      detail: { cells: [], regions: [], covered: false }
    }))
  })
  await waitFor(page, S => {
    const rail = document.querySelector(S.rail)
    if (!rail) return false
    const style = getComputedStyle(rail)
    const colorParts = style.backgroundColor.match(/^rgba?\(([^)]+)\)$/)?.[1]
      .split(',').map(part => Number.parseFloat(part.trim())) ?? []
    const alpha = colorParts.length === 4 ? colorParts[3] : 1
    return Math.abs(Number.parseFloat(style.opacity) - 1) < 0.005 && Math.abs(alpha - 1) < 0.005
  }, 'sidebar returns to full opacity and stays opaque once the preview is gone')

  await expectDraftSidebarGeometry(page, '04-sheet full sidebar remains restored and pointer-owning')
  await shot(page, '04-sheet')

  await feedUntil(nthPickNext(6)) // 6 more PickNext after P1P1 → P1P7 (8 cards)
  await waitFor(page, S => document.querySelectorAll(S.cell).length === 8, '8 cells at p1p7')
  await sleep(600)
  await expectSheetContained(page, 'P1P7 sheet stays inside the Arena rail')
  await shot(page, '05-p1p7')

  await feedUntil(nthPickNext(13)) // → P2P6
  await sleep(700)
  await expectSheetContained(page, 'P2P6 grouped pool stays in its internal-scroll viewport')
  await expectDraftSidebarGeometry(page, 'P2P6 sidebar pins the live 1512×949 right-column bounds')
  await shot(page, '06-p2p6')

  // Calibration mode through the HUD.
  await page.click(SEL.hudCalBtn).catch(e => failures.push(`calibrate button: ${e.message}`))
  await waitFor(page, S => {
    const rail = document.querySelector(S.rail)
    const panel = document.querySelector(S.calPanel)
    return !!rail && !rail.classList.contains('open') && rail.getAttribute('aria-hidden') === 'true' &&
      getComputedStyle(rail).pointerEvents === 'none' && !!panel && getComputedStyle(panel).pointerEvents === 'auto'
  }, 'calibration panel replaces the closed/noninteractive sidebar owner', 3000)
  await shot(page, '07-calibrate')
  await page.click(SEL.calCancel).catch(() => {})
  await waitFor(page, S => {
    const rail = document.querySelector(S.rail)
    return !document.querySelector(S.calPanel) && !!rail && rail.classList.contains('open') && !!document.querySelector(S.sheet)
  }, 'calibration closes back to the pinned sidebar', 3000)

  await feedUntil(() => false) // rest of the draft incl. Completed
  await waitFor(page, S => {
    const rail = document.querySelector(S.rail)
    const hud = document.querySelector(S.hud)
    const main = document.querySelector(S.hudMain)
    const sheet = document.querySelector(S.sheetRoot)
    const sheetBody = document.querySelector(S.sheetBody)
    const poolCards = [...document.querySelectorAll(`${S.sheetPool} .s-card`)]
    const poolCopies = poolCards.reduce((total, card) => {
      const copies = card.querySelector('.s-copy-count')?.textContent?.match(/\d+/)?.[0]
      return total + (copies ? Number(copies) : 1)
    }, 0)
    const visiblePoolCards = poolCards.filter(card => {
      const cardRect = card.getBoundingClientRect()
      const bodyRect = sheetBody?.getBoundingClientRect()
      return !!bodyRect && cardRect.bottom > bodyRect.top && cardRect.top < bodyRect.bottom
    })
    const gradeOrder = ['F', 'D-', 'D', 'D+', 'C-', 'C', 'C+', 'B-', 'B', 'B+', 'A-', 'A', 'A+']
    const nonLandGrades = poolCards.filter(card => !card.classList.contains('basic-land'))
      .map(card => gradeOrder.indexOf(card.querySelector('.s-grade')?.textContent?.trim() ?? ''))
    const bestToWorst = nonLandGrades.every((grade, index) => index === 0 || nonLandGrades[index - 1] >= grade)
    const pickLabels = [...document.querySelectorAll(`${S.sheetPool} .s-pick-labels`)]
      .flatMap(label => label.textContent?.match(/P\d+p\d+/g) ?? [])
    const lands = document.querySelector(`${S.sheetPool} [data-pool-section="lands"]`)
    const firstLand = document.querySelector(`${S.sheetPool} .s-card.basic-land`)
    const landsOrdered = (!lands && !firstLand) || (!!lands && !!firstLand && !!(lands.compareDocumentPosition(firstLand) & Node.DOCUMENT_POSITION_FOLLOWING))
    return !!rail && rail.classList.contains('open') && rail.classList.contains('interactive') &&
      !!hud && hud.classList.contains('complete') && hud.classList.contains('interactive') &&
      !hud.classList.contains('idle') && !!main && !main.hidden &&
      (hud.textContent ?? '').toLowerCase().includes('draft complete') &&
      !!sheet && sheet.classList.contains('open') && !!document.querySelector(S.sheet) &&
      document.querySelector(S.sheetRating)?.textContent?.startsWith('Pool rating ') &&
      poolCopies === 42 && pickLabels.length === 42 && bestToWorst && landsOrdered &&
      !document.querySelector('.sheet-picks') && !!document.querySelector('[data-testid="deck-guide"]') && sheetBody?.scrollTop === 0 &&
      document.querySelectorAll(S.cell).length === 0
  }, 'completion sidebar leads with checklist and retains grouped pool details', 6000)
  await sleep(500)
  await expectDeckbuildingGeometry(page)
  if (HEADLESS) {
    for (const [width, height] of [[480, 327], [960, 568]]) {
      const small = { ...arenaRect, width, height }
      setArenaRect(small)
      await expectWindow('follows small Arena window', s => sameRect(s.bounds, small), 4000)
      await sleep(260)
      const issues = await page.evaluate(() => {
        const panel = document.querySelector('.draft-rail-panel').getBoundingClientRect()
        const controls = ['#btnDeckbuildingSide', '#btnDismiss', '#guide-tab-add', '#guide-tab-cut', '.guide-arena-count',
          '.guide-actions:not([hidden]) .guide-name', '.guide-actions:not([hidden]) .guide-delta']
        const clipped = controls.filter(s => {
          const el = document.querySelector(s)
          const r = el.getBoundingClientRect()
          return !r.width || r.top < panel.top || r.left < panel.left || r.right > panel.right || r.bottom > panel.bottom ||
            !el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))
        })
        const heading = document.querySelector('.guide-build').getBoundingClientRect()
        const count = document.querySelector('.guide-arena-count').getBoundingClientRect()
        if (heading.bottom > count.top && heading.right > count.left) clipped.push('deck heading')
        return clipped
      })
      if (issues.length) failures.push(`deck controls clipped at ${width} × ${height}: ${issues.join(', ')}`)
    }
    setArenaRect(arenaRect)
    await expectWindow('restores full deck guide', s => sameRect(s.bounds, arenaRect), 4000)
    await sleep(260)
  }
  await page.click('[data-detail-key="builds"] > summary')
  const alternativeDraftLane = await page.$eval('[data-sealed-build="1"]', el => el.textContent.split(' · ')[1])
  await page.click('[data-sealed-build="1"]')
  await waitFor(page, () => document.querySelector('[data-sealed-build="1"]')?.getAttribute('aria-pressed') === 'true',
    'draft color-count alternative becomes selected')
  const actualDraftLane = await page.$eval('.deck-lane', el => el.textContent)
  if (actualDraftLane !== alternativeDraftLane) failures.push('draft alternative updates the proposed deck lane')
  await page.click('[data-sealed-build="0"]')
  await waitFor(page, () => document.querySelector('[data-sealed-build="0"]')?.getAttribute('aria-pressed') === 'true',
    'draft returns to the recommended color combination')
  await shot(page, '08-complete')

  // Hiding is reversible and retains the completed pool.
  const completedPool = await page.evaluate(async () => (await window.overlay.getState()).pool.length)
  await page.click(SEL.hudDismiss)
  const hiddenPool = await page.evaluate(async () => (await window.overlay.getState()).pool.length)
  if (hiddenPool !== completedPool) failures.push('hiding cleared the completed pool')
  if (HEADLESS) {
    await expectWindow('Hide asks to hide the overlay window', s => !s.requested)
    const menu = trayMenus().at(-1) ?? []
    if (!menu.includes('Show Overlay')) failures.push(`tray menu offers Show Overlay after Hide: ${JSON.stringify(menu)}`)
  }
  await page.evaluate(() => window.overlay.action('toggle-overlay'))
  await waitFor(page, () => document.querySelector('#draftRail')?.classList.contains('open') &&
    !!document.querySelector('.deck-guide'), 'toggle restores completion advice', 3000)
  if (HEADLESS) {
    await expectWindow('toggle asks to show the overlay window again at the Arena rect', s => s.requested && sameRect(s.bounds, arenaRect))
    const menu = trayMenus().at(-1) ?? []
    if (!menu.includes('Hide Overlay')) failures.push(`tray menu offers Hide Overlay after toggle: ${JSON.stringify(menu)}`)
  }

  // Real FRA ids in a synthetic 90-card sealed pool, delivered through the
  // same log watcher/parser/model path as a joined Arena event.
  appendFileSync(logPath, readFileSync(join(here, '..', 'fixtures', 'sealed-fra.log'), 'utf8'))
  await waitFor(page, () => document.querySelectorAll('[data-sealed-build]').length === 3 &&
    !!document.querySelector('.deck-guide') &&
    document.querySelector('.hud-done-title')?.textContent === 'Sealed pool ready',
    'sealed pool produces three scored builds', 15000)
  await observeDeck(page, [])
  await waitFor(page, () => document.querySelector('.guide-progress')?.getAttribute('aria-valuemax') === '40' &&
    !document.querySelector('[data-sealed-copy]')?.disabled,
    'sealed recommendation has forty cards and can be exported')
  await waitFor(page, () => document.querySelector('#draftRail')?.getBoundingClientRect().x > window.innerWidth / 2,
    'sealed panel leaves the pool available for adding cards')
  await page.click('#btnDeckbuildingSide')
  await waitFor(page, () => document.querySelector('#draftRail')?.getBoundingClientRect().x === 0,
    'switching sides uncovers the deck for cuts')
  await page.click('#btnDeckbuildingSide')
  await waitFor(page, () => document.querySelector('#draftRail')?.getBoundingClientRect().x > window.innerWidth / 2,
    'switching back uncovers the pool')
  await waitFor(page, () => document.querySelector('[data-guide-tab="add"]')?.textContent.includes('40'), 'live empty deck needs forty cards')
  const firstGuideName = await page.$eval('[data-guide-card]', el => el.dataset.guideCard)
  await observeDeck(page, [[firstGuideName, 1]])
  await waitFor(page, () => document.querySelector('[data-guide-tab="add"]')?.textContent.includes('39'), 'observed addition reduces the queue')
  const extraName = await page.evaluate(async () => {
    const names = new Set([...document.querySelectorAll('[data-guide-card]')].map(el => el.dataset.guideCard))
    return (await window.overlay.getState()).pool.find(c => !names.has(c.name))?.name
  })
  if (!extraName) throw new Error('fixture needs an off-plan card')
  await observeDeck(page, [[firstGuideName, 1], [extraName, 1]])
  await waitFor(page, () => document.querySelector('[data-guide-tab="cut"]')?.textContent.includes('1'), 'off-plan addition appears in cuts')
  await page.click('[data-guide-tab="cut"]')
  await waitFor(page, () => document.querySelector('#draftRail').getBoundingClientRect().x === 0, 'cut tab uncovers Arena deck')
  await observeDeck(page, [[firstGuideName, 1]])
  await waitFor(page, () => document.querySelector('[data-guide-tab="cut"]')?.textContent.includes('0'), 'observed removal clears cut')
  await page.click('[data-guide-tab="add"]')
  await expectDeckbuildingGeometry(page)
  await shot(page, '09-sealed')
  await page.click('[data-detail-key="swaps"] > summary')
  const swapName = await page.$eval('[data-swap="0"] strong', el => el.textContent)
  await page.click('[data-swap="0"]')
  await waitFor(page, () => {
    const name = document.querySelector('.swap-applied strong')?.textContent.slice(2)
    return document.querySelector('.undo-swap')?.textContent.includes(name) &&
      [...document.querySelectorAll('[data-guide-card]')].some(el => el.dataset.guideCard === name)
  }, 'one-card preview updates the guide', 3000)
  await observeDeck(page, [[swapName, 1]])
  await waitFor(page, () => {
    const name = document.querySelector('.swap-applied strong')?.textContent.slice(2)
    return [...document.querySelectorAll('.guide-in-place [data-guide-card]')].some(el => el.dataset.guideCard === name) &&
      document.querySelector('[data-guide-tab="cut"]')?.textContent.includes('0')
  }, 'preview survives a deck scan')
  await page.click('[data-detail-key="swap-cut"] > summary')
  await page.click('[data-cut-name]:not([data-cut-name=""])')
  await waitFor(page, () => !document.querySelector('[data-detail-key="swap-cut"]').open &&
    document.querySelector('[data-swap="0"]'), 'specific cut produces new options')
  await page.click('[data-swap="0"]')
  await waitFor(page, () => document.querySelectorAll('.swap-applied').length === 2, 'preview stacks a second swap')
  await page.click('.undo-swap')
  await waitFor(page, () => document.querySelectorAll('.swap-applied').length === 1, 'undo restores the previous preview')
  await page.click('.undo-swap')
  await waitFor(page, () => !document.querySelector('.undo-swap') &&
    document.querySelector('[data-guide-tab="cut"]')?.textContent.includes('1'), 'restoring the original list also restores its diff')
  await observeDeck(page, [[firstGuideName, 1]])
  await waitFor(page, () => document.querySelector('[data-guide-tab="cut"]')?.textContent.includes('0'),
    'the original card is back in Arena before choosing another build')
  await page.click('[data-detail-key="swaps"] > summary')
  const firstLane = await page.$eval('.deck-lane', el => el.textContent)
  await page.click('[data-detail-key="builds"] > summary')
  await page.click('[data-sealed-build="1"]')
  const alternative = await page.$eval('.deck-lane', el => el.textContent)
  if (firstLane === alternative) failures.push('sealed alternative did not change deck')
  await waitFor(page, () => document.querySelector('[data-sealed-build="1"]')?.getAttribute('aria-pressed') === 'true',
    'sealed alternative selection is visible')
  await shot(page, '10-sealed-alternative')
  await page.click('[data-sealed-build="0"]')

  // A fresh submission is authoritative even when its list is identical to an
  // earlier save. Exercise the actual log/parser/coordinator/main wiring after
  // reopening and editing, with the restored rows outside the OCR viewport.
  const submitBody = await page.evaluate(async () => {
    const state = await window.overlay.getState()
    const quantities = new Map()
    for (const card of state.pool.slice(0, 40)) quantities.set(card.grpId, (quantities.get(card.grpId) ?? 0) + 1)
    return { EventName: state.eventName, Deck: {
      MainDeck: [...quantities].map(([cardId, quantity]) => ({ cardId, quantity })), Sideboard: []
    } }
  })
  const sceneLine = toSceneName => `Client.SceneChange ${JSON.stringify({ toSceneName })}\n`
  const submitLine = `==> EventSetDeckV3 ${JSON.stringify({ request: JSON.stringify(submitBody) })}\n`
  appendFileSync(logPath, sceneLine('DeckBuilder') + submitLine)
  await waitFor(page, async () => {
    const state = await window.overlay.getState()
    return state.deckEditing?.status === 'saved' && state.deckEditing.total === 40
  }, 'first submission verifies the saved deck')
  const savedCounts = await page.evaluate(async () => (await window.overlay.getState()).deckEditing.counts)
  appendFileSync(logPath, sceneLine('Home') + sceneLine('DeckBuilder'))
  await waitFor(page, async () => {
    const state = await window.overlay.getState()
    return state.arenaScene === 'DeckBuilder' && state.deckEditing?.status === 'uncertain'
  }, 'reopening invalidates the earlier saved observation')
  await observeDeck(page, [[firstGuideName, 1]])
  await waitFor(page, async () => {
    const state = await window.overlay.getState()
    return state.deckEditing?.status === 'live' && state.deckEditing.total === 1
  }, 'editing replaces the saved observation instead of replaying it')
  appendFileSync(logPath, sceneLine('Home'))
  await waitFor(page, async () => (await window.overlay.getState()).deckEditing?.status === 'uncertain',
    'leaving the edited deck invalidates live tracking')
  appendFileSync(logPath, submitLine)
  await waitFor(page, async () => {
    const state = await window.overlay.getState()
    return state.deckEditing?.status === 'saved' && state.deckEditing.total === 40
  }, 'an identical resubmission restores saved verification after edits')
  const resavedCounts = await page.evaluate(async () => (await window.overlay.getState()).deckEditing.counts)
  if (JSON.stringify(resavedCounts) !== JSON.stringify(savedCounts)) failures.push('identical resubmission did not restore every saved copy')
  if (HEADLESS) {
    const resized = { x: arenaRect.x, y: arenaRect.y, width: 1280, height: 800 }
    setArenaRect(resized)
    // The last scene is Home, so the app keeps the overlay hidden here. Its
    // bounds and the renderer's viewport still follow Arena.
    await expectWindow('overlay bounds follow a resized Arena window', s => sameRect(s.bounds, resized), 4000)
    await waitFor(page, () => window.innerWidth === 1280 && window.innerHeight === 800, 'renderer viewport follows the resized window', 4000)
    setArenaRect(arenaRect)
    await expectWindow('overlay bounds follow Arena back to its first size', s => sameRect(s.bounds, arenaRect), 4000)
  }
  await browser.disconnect()
} catch (err) {
  failures.push(err?.stack ?? String(err))
} finally {
  await stopApp()
  try {
    writeFileSync(join(OUT, 'console_main.log'), mainLog)
    writeFileSync(join(OUT, 'console_renderer.log'), consoleErrors.join('\n'))
    if (HEADLESS) {
      writeFileSync(join(OUT, 'headless.jsonl'), existsSync(headlessLog) ? readFileSync(headlessLog) : '')
      if (appStarted) checkHeadlessRun()
    }
  } finally {
    removeSandbox()
  }
}
if (consoleErrors.length) { console.error('renderer console errors:\n' + consoleErrors.join('\n')); failures.push('renderer console errors') }
if (failures.length) { console.error('E2E FAILED:\n - ' + failures.join('\n - ')); process.exit(1) }
console.log('E2E OK — shots in', OUT)
