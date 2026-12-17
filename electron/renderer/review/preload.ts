import { contextBridge, ipcRenderer } from 'electron'

contextBridge.exposeInMainWorld('readGameReview', () => ipcRenderer.invoke('review:games'))
contextBridge.exposeInMainWorld('saveGameReview', () => ipcRenderer.invoke('review:save'))
