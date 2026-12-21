// VisionCore multi-end shared client: one protocol for Web / Windows /
// Linux / Android shells. Pure JS, no dependencies. The console server
// (modules/console) is authoritative; this client only mirrors state,
// drops stale broadcasts by seq, and sends actions.
(function (global) {
  "use strict";
  var PANELS = ["chat", "content", "camera", "voice", "api"];

  function initialState() {
    return {
      chat: [],
      content: { title: "", body: "" },
      panels: { chat: true, content: true, camera: true, voice: true, api: true },
      voice: { state: "idle", level: 0 },
      camera: { on: false, seq: 0 },
    };
  }

  // Apply one server broadcast {seq, origin, action, state?} or snapshot
  // {type:"snapshot", seq, state}. Returns true if state changed.
  function applyMessage(client, msg) {
    if (!msg || typeof msg !== "object") return false;
    if (typeof msg.seq === "number") {
      if (msg.seq < client.seq) return false; // stale, drop
      client.seq = msg.seq;
    }
    if (msg.state && typeof msg.state === "object") {
      client.state = msg.state;
      return true;
    }
    var a = msg.action;
    if (!a || typeof a.type !== "string") return false;
    var s = client.state;
    switch (a.type) {
      case "chat.send":
        s.chat.push({ role: a.role || "user", text: a.text, ts: a.ts || Date.now() / 1000 });
        if (s.chat.length > 200) s.chat = s.chat.slice(-200);
        return true;
      case "panel.toggle":
        if (PANELS.indexOf(a.panel) < 0) return false;
        s.panels[a.panel] = !!a.visible;
        return true;
      case "voice.state":
        s.voice = { state: a.state, level: a.level || 0 };
        return true;
      case "camera.toggle":
        s.camera = { on: !!a.on, seq: a.seq || s.camera.seq + 1 };
        return true;
      case "content.set":
        if (typeof a.title === "string") s.content.title = a.title;
        if (typeof a.body === "string") s.content.body = a.body;
        return true;
      default:
        return false;
    }
  }

  function wsUrl(baseUrl, token) {
    var u = String(baseUrl).replace(/\/+$/, "").replace(/^http/, "ws");
    return u + "/ws" + (token ? "?token=" + encodeURIComponent(token) : "");
  }

  function VisionCoreClient(opts) {
    opts = opts || {};
    this.baseUrl = opts.baseUrl || "http://127.0.0.1:8772";
    this.token = opts.token || "";
    this.endName = opts.endName || "web"; // web|windows|linux|android
    this.state = initialState();
    this.seq = -1;
    this.ws = null;
    this.onState = opts.onState || function () {};
    this.onStatus = opts.onStatus || function () {};
    this._WS = opts.WebSocketImpl || global.WebSocket;
    this._closed = false;
    this._retryMs = 1000;
  }
  VisionCoreClient.prototype.connect = function () {
    var self = this;
    this._closed = false;
    var ws = new this._WS(wsUrl(this.baseUrl, this.token));
    this.ws = ws;
    ws.onopen = function () { self._retryMs = 1000; self.onStatus("connected"); };
    ws.onmessage = function (ev) {
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (applyMessage(self, msg)) self.onState(self.state, msg);
    };
    ws.onclose = function () {
      self.onStatus("disconnected");
      if (!self._closed) {
        setTimeout(function () { if (!self._closed) self.connect(); }, self._retryMs);
        self._retryMs = Math.min(self._retryMs * 2, 15000);
      }
    };
    ws.onerror = function () { try { ws.close(); } catch (e) {} };
    return this;
  };
  VisionCoreClient.prototype.close = function () {
    this._closed = true;
    if (this.ws) try { this.ws.close(); } catch (e) {}
  };
  VisionCoreClient.prototype.send = function (action) {
    if (!this.ws || this.ws.readyState !== 1) throw new Error("not connected");
    this.ws.send(JSON.stringify(action));
  };
  // Convenience actions (same schema as modules/console server).
  VisionCoreClient.prototype.chat = function (text, role) {
    this.send({ type: "chat.send", role: role || "user", text: text });
  };
  VisionCoreClient.prototype.togglePanel = function (panel, visible) {
    var a = { type: "panel.toggle", panel: panel };
    if (typeof visible === "boolean") a.visible = visible;
    this.send(a);
  };
  VisionCoreClient.prototype.setContent = function (title, body) {
    this.send({ type: "content.set", title: title, body: body });
  };
  VisionCoreClient.prototype.voiceState = function (state, level) {
    this.send({ type: "voice.state", state: state, level: level || 0 });
  };
  VisionCoreClient.prototype.cameraToggle = function (on) {
    var a = { type: "camera.toggle" };
    if (typeof on === "boolean") a.on = on;
    this.send(a);
  };
  VisionCoreClient.prototype.cameraFrameUrl = function () {
    return this.baseUrl.replace(/\/+$/, "") + "/camera/frame" +
      (this.token ? "?token=" + encodeURIComponent(this.token) : "");
  };

  var api = { VisionCoreClient: VisionCoreClient, initialState: initialState,
              applyMessage: applyMessage, wsUrl: wsUrl, PANELS: PANELS };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  global.VisionCore = api;
})(typeof window !== "undefined" ? window : globalThis);
