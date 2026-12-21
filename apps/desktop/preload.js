// Preload bridge: exposes shell config (incl. console token for auto-fill)
// to the page this shell loads; nothing else.
"use strict";
try {
  const { contextBridge, ipcRenderer } = require("electron");
  contextBridge.exposeInMainWorld("visioncoreShell", {
    config: () => ipcRenderer.invoke("visioncore:config"),
  });
} catch (e) { /* plain browser: no bridge */ }
