'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('releaseBoardDesktop', {
  isElectron: true,
  minimize: () => ipcRenderer.invoke('window:minimize'),
  toggleMaximize: () => ipcRenderer.invoke('window:toggleMaximize'),
  close: () => ipcRenderer.invoke('window:close'),
  isMaximized: () => ipcRenderer.invoke('window:isMaximized'),
  onMaximizedChanged: (cb) => {
    const handler = (_, value) => cb(Boolean(value));
    ipcRenderer.on('window:maximized', handler);
    return () => ipcRenderer.removeListener('window:maximized', handler);
  },
  pickDirectory: (defaultPath) => ipcRenderer.invoke('dialog:pickDirectory', defaultPath),
  openExternal: (url) => ipcRenderer.invoke('shell:openExternal', url),
  installUpdate: () => ipcRenderer.invoke('app:installUpdate'),
  getInfo: () => ipcRenderer.invoke('app:getInfo')
});
