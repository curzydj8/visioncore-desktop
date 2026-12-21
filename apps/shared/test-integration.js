// Integration: shared client vs real modules/console server (no-auth, loopback).
"use strict";
const { spawn } = require("child_process");
const path = require("path");
const assert = require("assert");
const { VisionCoreClient } = require("./visioncore-client.js");
const port = 18772;
const srv = spawn("python3", [path.join(__dirname, "../../modules/console/server.py"),
  "--host", "127.0.0.1", "--port", String(port), "--allow-no-auth"], { stdio: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
(async () => {
  try {
    await sleep(800);
    const got = [];
    const mk = (end) => new VisionCoreClient({ baseUrl: `http://127.0.0.1:${port}`,
      endName: end, onState: (s) => got.push([end, JSON.parse(JSON.stringify(s))]) });
    const web = mk("web").connect(), android = mk("android").connect();
    await sleep(600);
    web.chat("from web end");
    android.togglePanel("api", false);
    await sleep(600);
    const webChat = got.filter(([e, s]) => e === "web" && s.chat.some((m) => m.text === "from web end"));
    const andChat = got.filter(([e, s]) => e === "android" && s.chat.some((m) => m.text === "from web end"));
    const panelOff = got.filter(([, s]) => s.panels.api === false);
    assert(webChat.length > 0, "web sees own chat via broadcast");
    assert(andChat.length > 0, "android end syncs web chat");
    assert(panelOff.length > 0, "panel toggle syncs across ends");
    web.close(); android.close();
    console.log("integration: shared client <-> console server, cross-end sync OK");
  } finally { srv.kill(); }
})().catch((e) => { srv.kill(); console.error(e); process.exit(1); });
