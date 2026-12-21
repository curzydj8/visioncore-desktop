// node test-client.js — shared client unit tests (fake WebSocket).
"use strict";
const assert = require("assert");
const { VisionCoreClient, applyMessage, wsUrl } = require("./visioncore-client.js");

let n = 0;
function ok(cond, name) { assert(cond, name); n++; }

// wsUrl scheme + token encoding
ok(wsUrl("http://127.0.0.1:8772/", "a b") === "ws://127.0.0.1:8772/ws?token=a%20b", "wsUrl http");
ok(wsUrl("https://x.example", "") === "wss://x.example/ws", "wsUrl https");

// reducer: snapshot, actions, stale drop
const c = new VisionCoreClient({ baseUrl: "http://h:8772", token: "t" });
ok(applyMessage(c, { type: "snapshot", seq: 5, state: { chat: [], content: {title:"T",body:"B"},
  panels: {chat:true,content:true,camera:true,voice:true,api:true},
  voice: {state:"idle",level:0}, camera: {on:false,seq:0} } }), "snapshot");
ok(c.state.content.title === "T" && c.seq === 5, "snapshot state");
ok(!applyMessage(c, { seq: 4, action: { type: "chat.send", text: "stale" } }), "stale dropped");
ok(c.state.chat.length === 0, "stale not applied");
ok(applyMessage(c, { seq: 6, action: { type: "chat.send", role: "user", text: "hi" } }), "chat");
ok(applyMessage(c, { seq: 7, action: { type: "panel.toggle", panel: "camera", visible: false } }), "panel");
ok(c.state.panels.camera === false, "panel off");
ok(!applyMessage(c, { seq: 8, action: { type: "panel.toggle", panel: "nope", visible: true } }), "bad panel");
ok(applyMessage(c, { seq: 9, action: { type: "camera.toggle", on: true, seq: 3 } }), "camera");
ok(c.state.camera.on && c.state.camera.seq === 3, "camera state");
ok(applyMessage(c, { seq: 10, action: { type: "voice.state", state: "listening", level: 0.5 } }), "voice");
ok(applyMessage(c, { seq: 11, action: { type: "content.set", body: "new" } }), "content");
ok(c.state.content.body === "new" && c.state.content.title === "T", "content partial");

// fake WS wiring: connect, receive, send actions
class FakeWS {
  constructor(url) { this.url = url; this.readyState = 1; this.sent = []; FakeWS.last = this; }
  send(s) { this.sent.push(JSON.parse(s)); }
  close() { this.readyState = 3; if (this.onclose) this.onclose(); }
}
let states = 0, statuses = [];
const c2 = new VisionCoreClient({ baseUrl: "http://127.0.0.1:8772", token: "tok",
  endName: "android", WebSocketImpl: FakeWS,
  onState: () => states++, onStatus: (s) => statuses.push(s) });
c2.connect();
ok(FakeWS.last.url === "ws://127.0.0.1:8772/ws?token=tok", "connect url");
FakeWS.last.onopen();
FakeWS.last.onmessage({ data: JSON.stringify({ seq: 1, action: { type: "chat.send", text: "yo" } }) });
ok(states === 1 && c2.state.chat[0].text === "yo", "receive broadcast");
c2.chat("hello"); c2.togglePanel("voice", false); c2.cameraToggle(true);
ok(FakeWS.last.sent.length === 3, "actions sent");
ok(FakeWS.last.sent[0].type === "chat.send" && FakeWS.last.sent[1].visible === false, "action schema");
ok(c2.cameraFrameUrl() === "http://127.0.0.1:8772/camera/frame?token=tok", "frame url");
c2.close();
assert.throws(() => c2.chat("x"), /not connected/); n++;

console.log(`shared client: ${n} checks passed`);
