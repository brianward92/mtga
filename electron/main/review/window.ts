import { app, BrowserWindow, ipcMain } from 'electron'
import { join } from 'node:path'
import { loadArenaCards } from '../data/arena-cards'
import { findBundleRoot } from '../data/bundle'
import type { ReviewReport } from '../../shared/review'
import { reviewGames } from './games'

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
  ipcMain.handle('review:games', (event) => {
    if (win.isDestroyed() || event.sender !== win.webContents || event.senderFrame !== win.webContents.mainFrame) return
    if (pending) return pending
    const root = findBundleRoot()
    const cards = root ? loadArenaCards(root) : null
    pending = reviewGames(files(), id => cards?.name(id)).finally(() => { pending = undefined })
    return pending
  })
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  win.webContents.on('will-navigate', e => e.preventDefault())
  win.once('closed', () => {
    ipcMain.removeHandler('review:games')
    current = null
  })
  win.once('ready-to-show', () => win.show())
  if (!app.isPackaged && process.env.ELECTRON_RENDERER_URL) {
    void win.loadURL(`${process.env.ELECTRON_RENDERER_URL}/review/index.html`)
  } else {
    void win.loadFile(join(__dirname, '../renderer/review/index.html'))
  }
}
