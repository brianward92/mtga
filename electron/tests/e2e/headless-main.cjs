/**
 * Main-process preload for the headless e2e run. drive.mjs passes it with
 * `electron --require` ahead of the app, so the shipped app code is unchanged.
 *
 * It keeps every window of the test app off the screen and out of the Dock,
 * and it records the window state the app asks for, so the driver can assert
 * on state instead of pictures:
 *
 *   - The process becomes an accessory app before it finishes launching (no
 *     Dock icon), and app.focus / app.dock.show are recorded but not run.
 *   - Each BrowserWindow is created hidden, at 0 opacity and parked at the
 *     off-screen fake Arena rectangle. show/showInactive/focus/moveTop only
 *     record the request. isVisible() answers with the requested state, as the
 *     visual run would, while the native state is sampled separately.
 *   - Bounds that would touch any display are refused and recorded.
 *   - The menu-bar Tray, global shortcuts, shell.openExternal and clipboard
 *     writes are replaced by recorders.
 *   - Card art from cards.scryfall.io is answered with a local placeholder
 *     image, and every other web request with a 404, so the run uses no
 *     network.
 *   - The app starts only from here. drive.mjs launches Electron with a stub
 *     app whose main script calls globalThis.__mtgaE2eStartApp and exits when
 *     it is missing, so without this file no app code runs.
 *
 * Every record is a JSON line in MTGA_E2E_HEADLESS_LOG.
 */
'use strict'
const Module = require('module')
const fs = require('fs')
const path = require('path')

// An error while this file loads would reach Electron's default handler, which
// shows an error dialog. Record it and exit instead. Removed once loaded.
function failedToLoad(err) {
  try {
    fs.appendFileSync(process.env.MTGA_E2E_HEADLESS_LOG, JSON.stringify({ ev: 'preload-failed', error: String(err?.stack ?? err) }) + '\n')
  } catch { /* no log to write to */ }
  console.error('[e2e] headless-main.cjs failed to load:', err)
  process.exit(70)
}
process.on('uncaughtException', failedToLoad)

const LOG = process.env.MTGA_E2E_HEADLESS_LOG
const APP_ROOT = process.env.MTGA_E2E_APP_ROOT
if (!LOG || !APP_ROOT) throw new Error('headless-main.cjs needs MTGA_E2E_HEADLESS_LOG and MTGA_E2E_APP_ROOT')
const PARK = { x: 10000, y: 10000 }

const real = require('electron')
const { app } = real
const t0 = Date.now()
const record = ev => fs.appendFileSync(LOG, JSON.stringify({ t: Date.now() - t0, ...ev }) + '\n')

// 1. No Dock icon and no activation. This runs before NSApplication finishes
// launching, so the bare Electron binary never registers as a regular app.
app.setActivationPolicy('accessory')
app.focus = opts => record({ ev: 'app-focus-blocked', opts })
if (app.dock) {
  app.dock.show = async () => record({ ev: 'dock-show-blocked' })
  app.dock.bounce = () => { record({ ev: 'dock-bounce-blocked' }); return 0 }
}

// 2. Bounds guard: nothing may touch a display, whatever the app asks for.
function touchesDisplay(b) {
  if (!app.isReady()) return false
  return real.screen.getAllDisplays().some(({ bounds: d }) =>
    b.x < d.x + d.width && b.x + b.width > d.x && b.y < d.y + d.height && b.y + b.height > d.y)
}

const windows = new Set()
// Requested state per window. Lazy, because Electron's own constructor calls
// some of the methods below before the subclass constructor body runs.
const requestedState = new WeakMap()
function stateOf(win) {
  let s = requestedState.get(win)
  if (!s) { s = { requested: false, ignore: null, alwaysOnTop: null, opacity: 1 }; requestedState.set(win, s) }
  return s
}
const NativeWindow = real.BrowserWindow
const nativeIsVisible = NativeWindow.prototype.isVisible

class HeadlessWindow extends NativeWindow {
  constructor(options = {}) {
    super({
      ...options,
      show: false,
      x: PARK.x,
      y: PARK.y,
      focusable: false,
      paintWhenInitiallyHidden: true,
      webPreferences: { ...options.webPreferences, backgroundThrottling: false }
    })
    super.setOpacity(0)
    windows.add(this)
    const id = this.id
    record({ ev: 'window-created', id, type: options.type ?? null, transparent: !!options.transparent, frame: options.frame ?? true,
      alwaysOnTop: !!options.alwaysOnTop, focusable: options.focusable ?? true, skipTaskbar: !!options.skipTaskbar })
    // Never expected. Any of these is a failure the driver reports.
    for (const name of ['show', 'focus']) this.on(name, () => record({ ev: `native-${name}`, id }))
    this.on('closed', () => { windows.delete(this); record({ ev: 'window-closed', id }) })
  }

  get e2e() { return stateOf(this) }

  state(ev) {
    record({ ev, id: this.id, requested: this.e2e.requested, ignore: this.e2e.ignore, alwaysOnTop: this.e2e.alwaysOnTop,
      opacity: this.e2e.opacity, bounds: this.isDestroyed() ? null : super.getBounds() })
  }

  show() { this.e2e.requested = true; this.state('show-requested') }
  showInactive() { this.e2e.requested = true; this.state('show-inactive-requested') }
  hide() { this.e2e.requested = false; this.state('hide-requested') }
  isVisible() { return this.e2e.requested }
  focus() { record({ ev: 'window-focus-blocked', id: this.id }) }
  moveTop() { record({ ev: 'window-move-top-blocked', id: this.id }) }
  setOpacity(value) { this.e2e.opacity = value; this.state('opacity-requested') }
  getOpacity() { return this.e2e.opacity }

  setBounds(bounds, animate) {
    const current = super.getBounds()
    const next = { ...current, ...bounds }
    if (touchesDisplay(next)) {
      record({ ev: 'bounds-refused', id: this.id, bounds: next })
      return
    }
    super.setBounds(next, false)
    this.state('bounds')
  }

  setIgnoreMouseEvents(ignore, options) {
    this.e2e.ignore = { ignore: !!ignore, forward: !!options?.forward }
    super.setIgnoreMouseEvents(ignore, options)
    this.state('ignore-mouse-events')
  }

  setAlwaysOnTop(flag, level, relativeLevel) {
    this.e2e.alwaysOnTop = { flag: !!flag, level: level ?? null }
    super.setAlwaysOnTop(flag, level, relativeLevel)
    this.state('always-on-top')
  }
}

// 3. The menu-bar item is a window on the display. Record it instead.
class RecordingTray {
  constructor(image) { this.destroyed = false; record({ ev: 'tray-created', empty: !!image?.isEmpty?.() }) }
  setTitle(title) { record({ ev: 'tray-title', title }) }
  setToolTip(tip) { record({ ev: 'tray-tooltip', tip }) }
  setImage() {}
  setContextMenu(menu) {
    record({ ev: 'tray-menu', items: (menu?.items ?? []).map(i => ({ label: i.label, type: i.type, checked: i.checked, enabled: i.enabled })) })
  }
  on() { return this }
  once() { return this }
  removeListener() { return this }
  isDestroyed() { return this.destroyed }
  destroy() { this.destroyed = true; record({ ev: 'tray-destroyed' }) }
}

const shortcuts = new Set()
const globalShortcut = {
  register: (accelerator) => { shortcuts.add(accelerator); record({ ev: 'shortcut-registered', accelerator }); return true },
  registerAll: (accelerators) => { for (const a of accelerators) shortcuts.add(a); record({ ev: 'shortcut-registered', accelerators }) },
  isRegistered: accelerator => shortcuts.has(accelerator),
  unregister: accelerator => { shortcuts.delete(accelerator) },
  unregisterAll: () => { shortcuts.clear(); record({ ev: 'shortcuts-cleared' }) }
}
const shell = new Proxy(real.shell, {
  get: (target, key) => key === 'openExternal' || key === 'openPath' || key === 'showItemInFolder'
    ? async (...args) => { record({ ev: 'shell-blocked', call: key, args }); return key === 'openPath' ? '' : undefined }
    : Reflect.get(target, key)
})
const clipboard = new Proxy(real.clipboard, {
  get: (target, key) => typeof key === 'string' && key.startsWith('write')
    ? (...args) => record({ ev: 'clipboard-blocked', call: key, length: String(args[0] ?? '').length })
    : Reflect.get(target, key)
})

const overrides = { BrowserWindow: HeadlessWindow, Tray: RecordingTray, globalShortcut, shell, clipboard }
const electron = new Proxy({}, {
  get: (_, key) => Object.prototype.hasOwnProperty.call(overrides, key) ? overrides[key] : real[key],
  has: (_, key) => key in real,
  ownKeys: () => Reflect.ownKeys(real),
  getOwnPropertyDescriptor: (_, key) => key in real
    ? { configurable: true, enumerable: true, writable: false, value: overrides[key] ?? real[key] }
    : undefined
})

// Only the app's own bundle gets the recording module.
const appDir = path.resolve(APP_ROOT) + path.sep
const load = Module._load
Module._load = function (request, parent, isMain) {
  if ((request === 'electron' || request === 'electron/main') && parent?.filename?.startsWith(appDir)) {
    return electron
  }
  return load.call(this, request, parent, isMain)
}

// 4. Sample the native state the whole run. Written on every change.
let last = ''
const counts = { samples: 0, nativeVisible: 0, focused: 0, dockVisible: 0, onDisplay: 0 }
function sample() {
  const dockVisible = !!app.dock?.isVisible?.()
  const wins = [...windows].filter(w => !w.isDestroyed()).map(w => {
    const bounds = w.getBounds()
    return { id: w.id, nativeVisible: nativeIsVisible.call(w), focused: w.isFocused(), alwaysOnTop: w.isAlwaysOnTop(),
      nativeOpacity: NativeWindow.prototype.getOpacity.call(w), bounds, onDisplay: touchesDisplay(bounds) }
  })
  counts.samples += 1
  if (dockVisible) counts.dockVisible += 1
  for (const w of wins) {
    if (w.nativeVisible) counts.nativeVisible += 1
    if (w.focused) counts.focused += 1
    if (w.onDisplay) counts.onDisplay += 1
  }
  const key = JSON.stringify({ dockVisible, wins })
  if (key !== last) { last = key; record({ ev: 'native', dockVisible, wins }) }
}
// 5. No network. Card art requests get a local placeholder image, and anything
// else gets a 404. Both are recorded. This handler runs before the app's own
// whenReady handler, so it is in place before the overlay page loads.
const ART_HOST = 'cards.scryfall.io'
let placeholder = null
function stubNetwork() {
  placeholder = real.nativeImage.createFromBitmap(Buffer.alloc(16 * 16 * 4, 0x60), { width: 16, height: 16 }).toPNG()
  for (const scheme of ['https', 'http']) {
    real.protocol.handle(scheme, request => {
      const host = new URL(request.url).host
      if (scheme === 'https' && host === ART_HOST) {
        record({ ev: 'network-stubbed', url: request.url })
        return new Response(placeholder, { status: 200, headers: { 'content-type': 'image/png' } })
      }
      record({ ev: 'network-blocked', url: request.url })
      return new Response('', { status: 404 })
    })
  }
}

app.whenReady().then(() => {
  stubNetwork()
  record({ ev: 'ready', displays: real.screen.getAllDisplays().map(d => d.bounds), dockVisible: !!app.dock?.isVisible?.() })
  setInterval(sample, 50)
  setInterval(() => record({ ev: 'counts', ...counts }), 500)
})

// 6. Start the real app. The stub app's main script calls this, after Electron
// has set the stub's folder as the app path. drive.mjs waits for 'app-start'.
globalThis.__mtgaE2eStartApp = () => {
  app.setAppPath(APP_ROOT)
  record({ ev: 'app-start', appPath: app.getAppPath() })
  require(APP_ROOT)
}
record({ ev: 'preload', electron: process.versions.electron, pid: process.pid })
process.removeListener('uncaughtException', failedToLoad)
