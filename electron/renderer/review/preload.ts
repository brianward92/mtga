import { contextBridge, ipcRenderer } from 'electron'

contextBridge.exposeInMainWorld('readGameReview', () => ipcRenderer.invoke('review:games'))
