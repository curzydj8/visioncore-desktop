// Preload bridge: exposes only config (no token value) to the page.
"use strict";
try {
  const { contextBridge, ipcRenderer } = require("electron");
  contextBridge.exposeInMainWorld("visioncoreShell", {
    config: () => ipcRenderer.invoke("visioncore:config"),
  });
} catch (e) { /* plain browser: no bridge */ }
