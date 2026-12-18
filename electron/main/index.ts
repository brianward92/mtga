/**
 * MTGA Draft Assistant — main process.
 *
 * A menu-bar app with ONE overlay window glued to Arena. During a draft the
 * overlay draws per-card badges on the pack grid and a corner HUD; the pack is
 * scored locally by the bundled DraftFM model.
 *
 * The main process talks to no server. The renderer does make one outbound
 * request: card art for the top recommendation is an <img> from Scryfall's CDN
 * (renderer/overlay/card-art.ts), which tells that CDN the user's address, the
 * card and the time — enough to follow a draft as it happens.
 *
 * Wiring: LogWatcher → DraftParser (draft events) → DraftCoordinator (state)
 *         ArenaGeometryPoller (native helper) → overlay bounds + LayerDetector
 *         prefs/tray/shortcuts → user intent
 */
import { app, BrowserWindow, clipboard, globalShortcut, ipcMain, screen, shell } from 'electron'
import { join } from 'path'
import { writeFileSync } from 'fs'
import { LogWatcher } from './parser/watcher'
import { startDraftLogPipeline } from './parser/pipeline'
import { ArenaGeometryPoller, parseDeckScreenLine, type ArenaRect } from './arena-geometry'
import { ModelManager } from './model/manager'
import { DraftHistory } from './data/history'
import { LiveDeckTracker } from './deck/live-deck'
import { DraftCoordinator } from './draft/coordinator'
import { sheetOpenForPhaseTransition } from './draft/completion'
import { createOverlayWindow, setOverlayRect, showOverlay, hideOverlay, setOverlayInteractive } from './overlay/window'
import { LayerDetector } from './overlay/layer'
import { Calibration } from './overlay/calibration'
import { StandAside } from './overlay/stand-aside'
import { hoveredCardIndex } from '../shared/hover'
import { SidebarPointer, pointOnSidebar } from './overlay/sidebar-pointer'
import { screenCaptureGranted } from './overlay/occlusion'
import { OverlayGeometrySync } from './overlay/geometry-sync'
import { badgesAreLive, isDraftScene, wantsOverlayContent, type OverlayActivity } from './overlay/activity-policy'
import { loadPrefs, savePrefs } from './prefs'
import { StatusTray } from './status-tray'
import { openGameReview } from './review/window'
import type { DraftState, Prefs } from '../shared/state'
import { calibrationFor, packLayout, sidebarSide, type CalibrationOp } from '../shared/layout'
import { arenaDisplayOrder } from '../shared/display-order'
import { DeckAdvisor } from '../shared/deck-advisor'

// ---------------------------------------------------------------------------
// Singletons
// ---------------------------------------------------------------------------

let overlay: BrowserWindow | null = null
let tray: StatusTray | null = null
let logWatcher: LogWatcher | null = null
let models: ModelManager
let coordinator: DraftCoordinator
let layer: LayerDetector
const calibration = new Calibration()
const standAside = new StandAside()
const sidebarPointer = new SidebarPointer()
let pointerTimer: NodeJS.Timeout | null = null
const poller = new ArenaGeometryPoller()
let quitCommitted = false
let quitTimer: NodeJS.Timeout | null = null
/** Pool & picks section of the rail: open by default during a draft. */
const deckTracker = new LiveDeckTracker()
const mirrorAdvisor = new DeckAdvisor()
let lastSubmittedDeck: DraftState['submittedDeck'] = null
let lastTrackedPool = ''
let latestDeckScreen: unknown = null
let sheetOpen = true
/** Explicit user toggle, independent of Arena menus and scene changes. */
let overlayHidden = false
/**
 * Test seam: the e2e harness fakes the Arena window over the whole screen and
 * drives a synthetic mouse, so the real cursor must not claim the strip or
 * pull activation away from the test runner.
 */
const E2E = process.env.MTGA_E2E === '1'

// ---------------------------------------------------------------------------
// Overlay visibility policy
// ---------------------------------------------------------------------------

/** Snapshot the inputs shared by overlay visibility and capture policy. */
function currentOverlayActivity(): OverlayActivity {
  const prefs = loadPrefs()
  const draft = coordinator.current
  return {
    arenaFound: poller.lastKnown !== null && poller.isFound(),
    arenaFrontmost: poller.arenaFrontmost,
    overlayAvailable: !!overlay && !overlay.isDestroyed(),
    calibrating: calibration.active,
    phase: draft.phase,
    cardCount: draft.cards.length,
    badgesEnabled: prefs.badges,
    hudEnabled: prefs.hud,
    standAside: standAside.active,
    manuallyHidden: overlayHidden,
    inDraftScene: isDraftScene(draft.arenaScene)
  }
}

/**
 * Whether the sidebar is currently painted, and so owns its strip of the
 * window. Mirrors `sidebarPresentation` in the renderer.
 */
function sidebarOpen(): boolean {
  const phase = coordinator.current.phase
  return loadPrefs().hud && !calibration.active && (phase === 'active' || phase === 'complete')
}

/**
 * The sidebar strip is a dead zone for Arena (main/overlay/sidebar-pointer.ts):
 * while the pointer is on it the overlay takes the mouse and becomes the
 * active application, so Arena sees neither clicks nor hover there. Both go
 * back the moment the pointer leaves. Decided here, straight off the cursor
 * poll and the renderer's forwarded moves, before Arena's own hover preview
 * has time to open under the strip.
 */
let sidebarFocusTimer: NodeJS.Timeout | null = null
function syncSidebarPointer(local: { x: number; y: number }): void {
  if (!overlay || overlay.isDestroyed()) return
  const rect = poller.lastKnown
  const onStrip = !!rect && sidebarOpen() && !standAside.active && !calibration.active &&
    poller.isFound() && overlay.isVisible() &&
    pointOnSidebar(local, rect, sidebarSide(coordinator.current.phase, loadPrefs().deckbuildingSide,
      /sealed/i.test(coordinator.current.eventName ?? ''), loadPrefs().draftSidebarSide), coordinator.current.phase)
  const action = sidebarPointer.update(onStrip)
  if (!action) return
  if (sidebarFocusTimer) clearTimeout(sidebarFocusTimer)
  sidebarFocusTimer = null
  setOverlayInteractive(overlay, action === 'claim')
  if (E2E) return
  if (action === 'claim') {
    send('overlay:command', { name: 'read-sidebar' })
    // Windowed Unity can freeze its last preview when it loses focus. Give
    // Arena a hover-exit move first, without warping the physical pointer.
    poller.dismissHover()
    sidebarFocusTimer = setTimeout(() => {
      sidebarFocusTimer = null
      if (sidebarPointer.active && overlay && !overlay.isDestroyed()) app.focus({ steal: true })
    }, 100)
  }
  else poller.activateArena()
}

/** Poll the cursor while the overlay is up, so the strip can claim it. */
let lastHoverCell: number | null = -1
function pointerTick(): void {
  const rect = poller.lastKnown
  if (!rect || E2E || !overlay || overlay.isDestroyed() || (!sidebarPointer.active && !overlay.isVisible())) return
  const cursor = screen.getCursorScreenPoint()
  const local = { x: cursor.x - rect.x, y: cursor.y - rect.y }
  syncSidebarPointer(local)
  if (sidebarPointer.active) {
    // Resend the first cell (including -1) after leaving the reading area.
    lastHoverCell = null
    return
  }
  if (!poller.arenaFrontmost || coordinator.current.phase !== 'active' || calibration.active || !isOverlayContentWanted()) return
  const layout = layer.layout(rect, coordinator.current.cards.length)
  const cell = hoveredCardIndex(local, layout.cells)
  if (cell !== lastHoverCell) {
    lastHoverCell = cell
    send('overlay:command', { name: 'hover-card', data: { cell } })
  }
}

/**
 * A real click into Arena's top menu bar (Options, Packs, Store…) makes the
 * overlay stand aside: Arena draws those menus inside its own window, so
 * stepping out of the way is the only way to let them win. Clicking anywhere
 * else — back on the draft screen — brings us straight back.
 */
function noteGlobalClick(point: { x: number; y: number }): void {
  const rect = poller.lastKnown
  if (!rect || calibration.active) return
  // The helper reports every mouse-down on the machine, whatever owns it. Only
  // Arena's own clicks mean anything here: a click in another app that happened
  // to land inside Arena's remembered rectangle used to hide the overlay until
  // the next pack arrived, and one outside the menu band released stand-aside
  // while Arena's own Options panel was still open.
  if (!poller.arenaFrontmost) return
  if (point.x < rect.x || point.y < rect.y || point.x > rect.x + rect.width || point.y > rect.y + rect.height) return
  const local = { x: point.x - rect.x, y: point.y - rect.y }
  if (standAside.noteClick(local, rect, Date.now(), sidebarSide(coordinator.current.phase, loadPrefs().deckbuildingSide, /sealed/i.test(coordinator.current.eventName ?? ''), loadPrefs().draftSidebarSide), coordinator.current.phase)) syncOverlay()
}

/** The draft moved on (or the user asked for it back): show the overlay again. */
function releaseStandAside(): void {
  if (standAside.release()) syncOverlay()
}

function isOverlayContentWanted(): boolean { return wantsOverlayContent(currentOverlayActivity()) }

function areBadgesLive(): boolean { return badgesAreLive(currentOverlayActivity()) }

let lastOverlayActivity = ''
function syncOverlay(): void {
  const activity = currentOverlayActivity()
  const visible = activity.overlayAvailable && overlay?.isVisible()
  const snapshot = JSON.stringify({ ...activity, visible })
  if (snapshot !== lastOverlayActivity) {
    lastOverlayActivity = snapshot
    console.log('[DBG] activity', snapshot)
  }
  overlayGeometrySync.sync()
}

const overlayGeometrySync = new OverlayGeometrySync({
  targetAvailable: () => !!overlay && !overlay.isDestroyed(),
  arenaFound: () => poller.isFound(),
  arenaRect: () => poller.lastKnown,
  arenaFrontmost: () => poller.arenaFrontmost,
  contentWanted: isOverlayContentWanted,
  setRect: rect => { if (overlay) setOverlayRect(overlay, rect) },
  show: () => { if (overlay) showOverlay(overlay) },
  hide: () => { if (overlay) hideOverlay(overlay) },
  afterSync: () => {
    // A hidden or stood-aside overlay no longer holds the strip.
    if (sidebarPointer.active) pointerTick()
    // Cursor polling is useful only while badge geometry is live.
    layer?.syncActivity()
    // Deck OCR is independent of badge layering and keeps following edits
    // while the panel is hidden. It captures only the Arena window.
    poller.setDeckScan(coordinator.current.phase === 'complete' &&
      (coordinator.current.arenaScene === 'DeckBuilder' || coordinator.current.arenaScene == null))
    // Window capture only while badges need layer awareness.
    poller.setCapture(loadPrefs().layerDetection && areBadgesLive())
  }
})

// ---------------------------------------------------------------------------
// Pushes to the renderer
// ---------------------------------------------------------------------------

function send(channel: string, payload: unknown): void {
  if (!overlay || overlay.isDestroyed()) return
  overlay.webContents.send(channel, payload)
}

let lastPickKey = ''
let lastArenaScene: string | null | undefined = null

function pushState(state: DraftState): void {
  // A new pack or pick means the drafter is back at the table.
  const pickKey = `${state.phase}:${state.pack}:${state.pick}`
  if (pickKey !== lastPickKey) { lastPickKey = pickKey; lastHoverCell = -1; releaseStandAside() }
  const deckSceneChanged = state.arenaScene !== lastArenaScene &&
    (lastArenaScene === 'DeckBuilder' || state.arenaScene === 'DeckBuilder')
  if (state.arenaScene !== lastArenaScene) {
    lastArenaScene = state.arenaScene
    if (isDraftScene(state.arenaScene)) releaseStandAside()
  }
  if (state.phase === 'complete') {
    const key = `${state.eventName}:${state.pool.map(c => c.grpId).sort((a, b) => a - b).join('.')}`
    if (key !== lastTrackedPool) { lastTrackedPool = key; lastSubmittedDeck = null }
    deckTracker.setPool(key, state.pool)
    // Leaving this scene disables OCR before it can report an unreadable
    // frame. Never reuse unseen rows as evidence on the next visit.
    const staleDeck = deckSceneChanged ? deckTracker.invalidate() : null
    if (state.submittedDeck) {
      // The coordinator creates a new object for each submission. An identical
      // list saved again still verifies edits made since the previous save;
      // ordinary state pushes retain the same object and must not replay it.
      if (state.submittedDeck !== lastSubmittedDeck) {
        lastSubmittedDeck = state.submittedDeck
        const counts: Record<string, number> = {}
        for (const e of state.submittedDeck.main) {
          const name = e.name ?? state.pool.find(c => c.grpId === e.grpId)?.name ?? `Unknown card ${e.grpId}`
          counts[name] = (counts[name] ?? 0) + e.quantity
        }
        coordinator.setDeckEditing(deckTracker.saved(counts))
        return
      }
    }
    if (staleDeck && state.deckEditing &&
      (state.arenaScene === 'DeckBuilder' || state.deckEditing.status !== 'saved')) {
      coordinator.setDeckEditing(staleDeck)
      return
    }
  }
  send('overlay:state', state)
  syncOverlay()
  refreshTray()
  mirrorState(state)
}

/**
 * MTGA_STATE_FILE=path mirrors every DraftState push to disk, with the Arena
 * rect the overlay is using, the pack slots and the deck plan, for tools that
 * read the overlay's view of the draft.
 */
function mirrorState(state: DraftState): void {
  const file = process.env.MTGA_STATE_FILE
  if (!file) return
  try {
    const arena = poller.lastKnown
    const ordered = arenaDisplayOrder(state.cards).map(i => state.cards[i])
    const layout = arena
      ? packLayout(arena, ordered.length, calibrationFor(loadPrefs().calibrations, arena))
      : null
    const packSlots = layout
      ? ordered.map((card, i) => ({ grpId: card.grpId, rect: layout.cards[i]?.card })).filter(slot => slot.rect)
      : []
    const plan = mirrorAdvisor.suggestions(state)?.builds[0]?.plan ?? null
    writeFileSync(file, JSON.stringify({ ...state, arena, standAside: standAside.active, packSlots, plan, deckScreen: latestDeckScreen }))
  } catch { /* the mirror is best-effort */ }
}

function pushPrefs(prefs: Prefs): void {
  send('overlay:prefs', prefs)
  syncOverlay()
  refreshTray()
}

function pushCalibrate(): void {
  send('overlay:calibrate', calibration.state(poller.lastKnown, poller.isFound()))
  syncOverlay()
}

function refreshTray(): void {
  tray?.update({
    draft: coordinator.current,
    prefs: loadPrefs(),
    layerDetectionAvailable: poller.captureOn || screenCaptureGranted(),
    overlayHidden,
    arenaFound: poller.isFound() && poller.lastKnown !== null
  })
}

// ---------------------------------------------------------------------------
// Setup
// ---------------------------------------------------------------------------

function setupModelAndDraft(): void {
  const userData = app.getPath('userData')
  models = new ModelManager(join(userData, 'model-cache'), process.env.MTGA_BUNDLE_DIR || undefined)
  coordinator = new DraftCoordinator(models, new DraftHistory(join(userData, 'draft-history.jsonl')))
  let previousPhase = coordinator.current.phase
  coordinator.on('state', (state: DraftState) => {
    const completionSheetOpen = sheetOpenForPhaseTransition(previousPhase, state.phase, sheetOpen)
    previousPhase = state.phase
    if (completionSheetOpen !== sheetOpen) setSheetOpen(completionSheetOpen)
    pushState(state)
    if (state.phase !== 'active') layer?.resetBaseline()
  })
  coordinator.on('state', (() => {
    let lastPackKey = ''
    return (state: DraftState) => {
      const key = `${state.pack}-${state.pick}-${state.cards.length}`
      if (key !== lastPackKey) { lastPackKey = key; layer?.resetBaseline() }
    }
  })())
}

function setupGeometry(): void {
  poller.on('geometry', () => {
    // Dragging or resizing Arena must never leave the overlay hidden: grabbing
    // the title bar puts the cursor near Arena's menu band.
    standAside.noteWindowMoved(Date.now())
    if (layer) send('overlay:layer', { ...layer.state, titleBarHeight: poller.lastKnown?.titleBarHeight })
    syncOverlay()
    refreshTray()
  })
  poller.on('lost', () => { syncOverlay(); refreshTray() })
  poller.on('frontmost', () => syncOverlay())
  poller.on('capture', () => refreshTray())
  poller.on('click', (point: { x: number; y: number }) => {
    const r = poller.lastKnown
    if (r && coordinator.current.phase === 'complete' && poller.arenaFrontmost && !sidebarPointer.active) {
      deckTracker.noteClick((point.x - r.x) / r.width, (point.y - r.y) / r.height)
    }
    noteGlobalClick(point)
  })
  poller.on('deck-screen', observation => {
    if (coordinator.current.phase !== 'complete') return
    latestDeckScreen = observation
    coordinator.setDeckEditing(deckTracker.observe(observation))
    mirrorState(coordinator.current)
  })
  poller.on('escape', () => {
    if (!poller.arenaFrontmost) return
    if (calibration.active) return
    const changed = standAside.noteEscape()
    if (changed) syncOverlay()
  })
  pointerTimer = setInterval(pointerTick, 16)
  poller.on('helper-missing', () => coordinator.setWarning('Window helper missing from the app bundle — overlay cannot locate Arena'))
  layer = new LayerDetector({
    poller,
    packCount: () => coordinator.current.cards.length,
    names: () => {
      const cards = coordinator.current.cards
      return arenaDisplayOrder(cards).map(i => cards[i].name)
    },
    doubleFaced: () => arenaDisplayOrder(coordinator.current.cards).map(i => coordinator.current.cards[i].hasBackFace === true),
    config: (rect: ArenaRect) => calibration.configFor(rect),
    active: () => areBadgesLive() && !calibration.active,
    pointerCaptured: () => sidebarPointer.active
  })
  layer.on('change', state => send('overlay:layer', state))
  layer.syncActivity()

  // Only now. start() emits 'helper-missing' SYNCHRONOUSLY when the native
  // helper is absent, and that warning publishes state, which reaches listeners
  // above that use `layer`. Starting the poller before this point threw inside
  // app.whenReady() with nothing to catch it, so the app died silently — no
  // tray, no overlay, and not even the warning — on exactly the checkout that
  // needed the warning most.
  poller.start()
  calibration.on('change', () => { layer.resetBaseline(); pushCalibrate() })
}

function setupIpc(): void {
  ipcMain.handle('overlay:copy-deck', (event, text: unknown) => {
    if (event.sender !== overlay?.webContents || typeof text !== 'string' ||
      !text.startsWith('Deck\n') || text.length > 20000) return false
    clipboard.writeText(text)
    return true
  })
  ipcMain.handle('overlay:get-state', () => coordinator.current)
  ipcMain.handle('overlay:get-prefs', () => loadPrefs())
  ipcMain.handle('overlay:get-layer', () => ({ ...layer.state, titleBarHeight: poller.lastKnown?.titleBarHeight }))
  ipcMain.on('overlay:interactive', (_e, on: boolean) => {
    // The renderer's forwarded move is the fastest word that the pointer has
    // reached the strip; the cursor poll stays authoritative for leaving it,
    // so a stale renderer "false" cannot hand the mouse back to Arena.
    if (!E2E) pointerTick()
    if (sidebarPointer.active) return
    if (overlay) setOverlayInteractive(overlay, !!on)
  })
  ipcMain.on('overlay:action', (_e, msg: { name?: string; data?: unknown }) => {
    switch (msg?.name) {
      case 'toggle-badges': pushPrefs(savePrefs({ badges: !loadPrefs().badges })); break
      case 'toggle-hud': pushPrefs(savePrefs({ hud: !loadPrefs().hud })); break
      case 'set-hud-corner': {
        const c = (msg.data as { corner?: Prefs['hudCorner'] })?.corner
        if (c) pushPrefs(savePrefs({ hudCorner: c }))
        break
      }
      case 'set-deckbuilding-side': {
        const side = (msg.data as { side?: unknown })?.side
        if (side === 'left' || side === 'right') { pushPrefs(savePrefs({ deckbuildingSide: side })); pointerTick() }
        break
      }
      case 'switch-deckbuilding-side': {
        const side = sidebarSide(coordinator.current.phase, loadPrefs().deckbuildingSide, /sealed/i.test(coordinator.current.eventName ?? ''), loadPrefs().draftSidebarSide)
        pushPrefs(savePrefs({ [coordinator.current.phase === 'complete' ? 'deckbuildingSide' : 'draftSidebarSide']: side === 'left' ? 'right' : 'left' }))
        pointerTick()
        break
      }
      case 'e2e-deck-screen': {
        if (!E2E) break
        const observation = parseDeckScreenLine(`D ${JSON.stringify(msg.data)}`)
        if (observation) coordinator.setDeckEditing(deckTracker.observe(observation))
        break
      }
      case 'dismiss': hideRequestedOverlay(); break
      case 'toggle-overlay': toggleRequestedOverlay(); break
      case 'calibrate-start': calibration.start(poller.lastKnown); break
      case 'calibrate-op': calibration.adjust(msg.data as CalibrationOp, poller.lastKnown); break
      case 'calibrate-count': calibration.setCount(Number((msg.data as { count?: number })?.count)); break
      case 'calibrate-finish': calibration.finish(!!(msg.data as { save?: boolean })?.save, poller.lastKnown); break
      case 'open-screen-recording': openScreenRecordingSettings(); break
      case 'quit': app.quit(); break
      default: console.warn('[IPC] unknown action', msg?.name)
    }
  })
}

function setSheetOpen(open: boolean): void {
  sheetOpen = open
  send('overlay:command', { name: 'toggle-sheet', data: { open: sheetOpen } })
}

/**
 * Keep the macOS login item in step with the pref. Reapplied on every launch so
 * a fresh install (or a moved .app) registers the right bundle path — Arena is
 * usually opened long after login, and the assistant has to already be there.
 */
function syncLoginItem(): void {
  if (process.platform !== 'darwin' || !app.isPackaged) return
  const want = loadPrefs().openAtLogin
  try {
    const current = app.getLoginItemSettings()
    if (current.openAtLogin !== want) app.setLoginItemSettings({ openAtLogin: want, openAsHidden: true })
  } catch (err) {
    console.error('[LoginItem] sync failed:', err)
  }
}

function openScreenRecordingSettings(): void {
  void shell.openExternal('x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture')
}

function setupTray(): void {
  tray = new StatusTray({
    reviewGames: () => openGameReview(() => logWatcher?.logFiles().reverse() ?? []),
    toggleOverlay: toggleRequestedOverlay,
    toggleBadges: () => pushPrefs(savePrefs({ badges: !loadPrefs().badges })),
    toggleHud: () => pushPrefs(savePrefs({ hud: !loadPrefs().hud })),
    toggleLayerDetection: () => pushPrefs(savePrefs({ layerDetection: !loadPrefs().layerDetection })),
    toggleOpenAtLogin: () => { pushPrefs(savePrefs({ openAtLogin: !loadPrefs().openAtLogin })); syncLoginItem() },
    calibrate: () => calibration.start(poller.lastKnown),
    openScreenRecordingSettings
  })
  refreshTray()
}

function hideRequestedOverlay(): void {
  overlayHidden = true
  syncOverlay()
  refreshTray()
}

function toggleRequestedOverlay(): void {
  if (!overlayHidden && overlay?.isVisible()) {
    hideRequestedOverlay()
    return
  }
  overlayHidden = false
  releaseStandAside()
  pushPrefs(savePrefs({ hud: true }))
  setSheetOpen(true)
  poller.activateArena()
}

function setupShortcuts(): void {
  globalShortcut.register('CommandOrControl+Shift+O', toggleRequestedOverlay)
  // The overlay is never focused; these are global by necessity.
  globalShortcut.register('CommandOrControl+Shift+B', () => {
    releaseStandAside()
    pushPrefs(savePrefs({ badges: !loadPrefs().badges }))
  })
}

async function createOverlay(): Promise<void> {
  overlayGeometrySync.reset()
  overlay = createOverlayWindow()
  overlay.webContents.on('did-finish-load', () => {
    send('overlay:state', coordinator.current)
    send('overlay:prefs', loadPrefs())
    send('overlay:layer', { ...layer.state, titleBarHeight: poller.lastKnown?.titleBarHeight })
    send('overlay:command', { name: 'toggle-sheet', data: { open: sheetOpen } })
    pushCalibrate()
    syncOverlay()
  })
  overlay.on('closed', () => {
    overlayGeometrySync.reset()
    overlay = null
    layer?.syncActivity()
    poller.setCapture(false)
  })

  // A renderer that dies leaves a transparent, always-on-top, click-through
  // window sitting over Arena for the rest of the session, while the tray
  // reports that everything is fine. Nothing watched for it. Rebuild it once;
  // repeating that on a crash loop would be worse than staying down.
  overlay.webContents.on('render-process-gone', (_e, details) => {
    console.error('[Overlay] renderer gone:', details.reason)
    coordinator.setWarning('The overlay crashed and is restarting')
    void rebuildOverlay()
  })
  overlay.webContents.on('did-fail-load', (_e, code, description, url, isMainFrame) => {
    if (!isMainFrame || code === -3) return   // -3 is an aborted navigation
    console.error(`[Overlay] failed to load (${code} ${description}) ${url}`)
    coordinator.setWarning(`The overlay failed to load: ${description}`)
  })
}

/** Tear the overlay down and build it again, at most once per crash. */
let rebuilding = false
async function rebuildOverlay(): Promise<void> {
  if (rebuilding) return
  rebuilding = true
  try {
    const dead = overlay
    overlay = null
    overlayGeometrySync.reset()
    if (dead && !dead.isDestroyed()) dead.destroy()
    await createOverlay()
    coordinator.setWarning(null)
    syncOverlay()
  } catch (err) {
    console.error('[Overlay] could not be rebuilt:', err)
  } finally {
    rebuilding = false
  }
}

// ---------------------------------------------------------------------------
// App lifecycle
// ---------------------------------------------------------------------------

// Nothing else catches these. An unhandled rejection during startup used to
// take the whole app down silently: no tray, no overlay, no message anywhere.
process.on('unhandledRejection', reason => console.error('[Main] unhandled rejection:', reason))
process.on('uncaughtException', err => console.error('[Main] uncaught exception:', err))

// Test seam: an isolated userData (the single-instance lock lives there too).
if (process.env.MTGA_USER_DATA) app.setPath('userData', process.env.MTGA_USER_DATA)

if (!app.requestSingleInstanceLock()) {
  app.quit()
} else {
  app.whenReady().then(async () => {
    if (process.platform === 'darwin') app.dock?.hide() // menu-bar app; the overlay never wants a Dock presence
    syncLoginItem()
    setupModelAndDraft()
    setupGeometry()
    setupIpc()
    await createOverlay()
    setupTray()
    setupShortcuts()
    logWatcher = startDraftLogPipeline(coordinator, { archiveDir: join(app.getPath('userData'), 'arena-logs') })
  })
}

app.on('window-all-closed', () => { /* the tray keeps us alive */ })

app.on('before-quit', event => {
  if (quitCommitted) { cleanup(); return }
  event.preventDefault()
  if (quitTimer) return
  // Let the transparent overlay commit an invisible frame before teardown.
  if (overlay && !overlay.isDestroyed()) { overlay.setOpacity(0); overlay.hide() }
  quitTimer = setTimeout(() => { quitCommitted = true; app.quit() }, 120)
})

function cleanup(): void {
  if (pointerTimer) { clearInterval(pointerTimer); pointerTimer = null }
  overlayGeometrySync.dispose()
  globalShortcut.unregisterAll()
  layer?.dispose()
  // Stop event sources BEFORE tearing down their consumers (tray) so a final
  // helper 'exit' cannot land on a destroyed Tray.
  poller.removeAllListeners()
  poller.stop()
  logWatcher?.stop()
  tray?.destroy()
  tray = null
}
