import { app, BrowserWindow, dialog, ipcMain, type IpcMainInvokeEvent } from 'electron'
import { writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { loadArenaCards } from '../data/arena-cards'
import { findBundleRoot } from '../data/bundle'
import type { ReviewReport } from '../../shared/review'
import { reviewGames } from './games'
import { reviewSnapshot } from './snapshot'

let current: BrowserWindow | null = null

/** Only read log files when a person opens or refreshes the review. */
export function openGameReview(files: () => string[]): void {
  if (current && !current.isDestroyed()) {
    if (current.isMinimized()) current.restore()
    current.focus()
    current.reload()
    return
  }
  const win = new BrowserWindow({
    title: 'Limited review', width: 1020, height: 740, minWidth: 780, minHeight: 530,
    show: false, backgroundColor: '#0b101b',
    webPreferences: {
      sandbox: true, contextIsolation: true, nodeIntegration: false,
      preload: join(__dirname, '../preload/review.js')
    }
  })
  current = win
  let pending: Promise<ReviewReport> | undefined
  let latest: ReviewReport | undefined
  let saving = false
  const fromReview = (event: IpcMainInvokeEvent) => !win.isDestroyed() &&
    event.sender === win.webContents && event.senderFrame === win.webContents.mainFrame
  ipcMain.handle('review:games', (event) => {
    if (!fromReview(event)) return
    if (pending) return pending
    const root = findBundleRoot()
    const cards = root ? loadArenaCards(root) : null
    latest = undefined
    pending = reviewGames(files(), id => cards?.name(id))
      .then(report => latest = report).finally(() => { pending = undefined })
    return pending
  })
  // The renderer supplies neither a path nor HTML. Export exactly the report
  // it last received, even if Arena rotates the log while the dialog is open.
  ipcMain.handle('review:save', async event => {
    if (!fromReview(event) || saving || !latest?.games.length) return false
    const report = latest
    saving = true
    try {
      const { canceled, filePath } = await dialog.showSaveDialog(win, {
        title: 'Save Limited games', defaultPath: 'DraftFM Limited games.html',
        filters: [{ name: 'Offline HTML', extensions: ['html'] }]
      })
      if (canceled || !filePath) return false
      const html = await reviewSnapshot(join(__dirname, '../renderer'), report)
      await writeFile(filePath, html, { mode: 0o600 })
      return true
    } finally {
      saving = false
    }
  })
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  win.webContents.on('will-navigate', e => e.preventDefault())
  win.once('closed', () => {
    ipcMain.removeHandler('review:games')
    ipcMain.removeHandler('review:save')
    current = null
  })
  win.once('ready-to-show', () => win.show())
  if (!app.isPackaged && process.env.ELECTRON_RENDERER_URL) {
    void win.loadURL(`${process.env.ELECTRON_RENDERER_URL}/review/index.html`)
  } else {
    void win.loadFile(join(__dirname, '../renderer/review/index.html'))
  }
}
