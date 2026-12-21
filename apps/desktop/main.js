// VisionCore desktop shell (Windows + Linux): frameless always-on-top
// floating window loading the console UI from the shared backend.
// Config: VISIONCORE_CONSOLE_URL (default http://127.0.0.1:8772),
//         VISIONCORE_CONSOLE_TOKEN (passed to page via preload, never logged).
"use strict";
const path = require("path");

function windowOptions(platform) {
  return {
    width: 460, height: 640, minWidth: 320, minHeight: 400,
    frame: false, transparent: platform !== "linux", // some Linux WMs glitch on transparency
    alwaysOnTop: true, skipTaskbar: false, resizable: true,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true, nodeIntegration: false, sandbox: true,
    },
  };
}
function consoleUrl(env) {
  const base = (env.VISIONCORE_CONSOLE_URL || "http://127.0.0.1:8772").replace(/\/+$/, "");
  return base + "/";
}
if (typeof module !== "undefined") module.exports = { windowOptions, consoleUrl };

// Only run Electron when actually under Electron (keeps node --check /
// unit tests of the pure helpers working without the runtime).
let electron = null;
try { electron = require("electron"); } catch (e) { /* not installed */ }
if (electron && electron.app) {
  const { app, BrowserWindow, Tray, Menu, nativeImage, ipcMain } = electron;
  let win = null, tray = null;
  function createWindow() {
    win = new BrowserWindow(windowOptions(process.platform));
    win.setAlwaysOnTop(true, "floating");
    win.loadURL(consoleUrl(process.env));
    win.on("closed", () => { win = null; });
  }
  app.whenReady().then(() => {
    createWindow();
    try {
      tray = new Tray(nativeImage.createEmpty());
      tray.setToolTip("VisionCore");
      tray.setContextMenu(Menu.buildFromTemplate([
        { label: "显示/隐藏", click: () => { if (win) win.isVisible() ? win.hide() : win.show(); } },
        { label: "置顶开关", click: () => { if (win) win.setAlwaysOnTop(!win.isAlwaysOnTop(), "floating"); } },
        { label: "退出", click: () => app.quit() },
      ]));
    } catch (e) { /* tray unavailable on some Linux desktops; window still works */ }
  });
  ipcMain.handle("visioncore:config", () => ({
    url: consoleUrl(process.env), endName: process.platform === "win32" ? "windows" : "linux",
    hasToken: !!process.env.VISIONCORE_CONSOLE_TOKEN,
  }));
  app.on("window-all-closed", () => { if (process.platform !== "darwin") app.quit(); });
}
