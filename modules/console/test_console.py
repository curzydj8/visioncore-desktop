"""Tests for the VisionCore console module (stdlib only, local server thread)."""

import base64
import http.client
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

import server as console


TOKEN = "test-token-123"
MASK = b"\x01\x02\x03\x04"


class WSClient:
    """Minimal raw-socket WebSocket client for tests."""

    def __init__(self, port, token=TOKEN, path="/ws", origin=None):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.settimeout(5)
        key = base64.b64encode(os.urandom(16)).decode()
        query = f"?token={token}" if token else ""
        origin_header = f"Origin: {origin}\r\n" if origin else ""
        request = (
            f"GET {path}{query} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"{origin_header}"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode())
        self.buffer = b""
        while b"\r\n\r\n" not in self.buffer:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            self.buffer += chunk
        head, _, self.buffer = self.buffer.partition(b"\r\n\r\n")
        self.status_line = head.decode("latin-1").splitlines()[0]
        self.headers = head.decode("latin-1")
        self.expected_accept = console.compute_accept_key(key)

    def send_text(self, text):
        self.sock.sendall(console.encode_frame(text.encode(), opcode=0x1, mask_key=MASK))

    def send_json(self, value):
        self.send_text(json.dumps(value))

    def send_frame(self, payload, opcode, fin=True):
        self.sock.sendall(console.encode_frame(payload, opcode=opcode, fin=fin, mask_key=MASK))

    def recv_frame(self):
        while True:
            parsed = console.parse_frame(self.buffer) if self.buffer else None
            if parsed is not None:
                fin, opcode, payload, consumed = parsed
                self.buffer = self.buffer[consumed:]
                return fin, opcode, payload
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("socket closed while waiting for frame")
            self.buffer += chunk

    def recv_json(self):
        fin, opcode, payload = self.recv_frame()
        assert opcode == 0x1, f"expected text frame, got opcode {opcode}"
        return json.loads(payload.decode())

    def close(self):
        try:
            self.send_frame(struct.pack("!H", 1000), opcode=0x8)
        except OSError:
            pass
        self.sock.close()


class FrameCodecTest(unittest.TestCase):
    def test_accept_key_rfc6455_example(self):
        # RFC 6455 section 1.3 example.
        self.assertEqual(
            console.compute_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )

    def test_frame_roundtrip_sizes_masked_and_unmasked(self):
        for size in (0, 1, 125, 126, 1000, 65535, 65536):
            payload = bytes(i % 251 for i in range(size))
            for mask in (None, MASK):
                frame = console.encode_frame(payload, opcode=0x2, mask_key=mask)
                fin, opcode, decoded, consumed = console.parse_frame(frame)
                self.assertTrue(fin)
                self.assertEqual(opcode, 0x2)
                self.assertEqual(decoded, payload)
                self.assertEqual(consumed, len(frame))

    def test_parse_incomplete_returns_none(self):
        frame = console.encode_frame(b"hello world", mask_key=MASK)
        for cut in range(len(frame)):
            self.assertIsNone(console.parse_frame(frame[:cut]), cut)
        self.assertIsNone(console.parse_frame(b""))
        self.assertIsNone(console.parse_frame(b"\x81"))

    def test_parse_two_frames_consumed(self):
        blob = console.encode_frame(b"one") + console.encode_frame(b"two")
        _, _, payload, consumed = console.parse_frame(blob)
        self.assertEqual(payload, b"one")
        _, _, payload2, _ = console.parse_frame(blob[consumed:])
        self.assertEqual(payload2, b"two")

    def test_parse_protocol_errors(self):
        with self.assertRaises(ValueError):  # RSV1 set
            console.parse_frame(bytes([0xC1, 0x00]))
        with self.assertRaises(ValueError):  # fragmented control frame
            console.parse_frame(bytes([0x09, 0x00]))
        with self.assertRaises(ValueError):  # control payload > 125
            console.parse_frame(console.encode_frame(b"x" * 126, opcode=0x9))
        with self.assertRaises(ValueError):  # 64-bit length MSB set
            console.parse_frame(b"\x82\x7f" + b"\xff" + b"\x00" * 7)

    def test_encode_rejects_bad_mask(self):
        with self.assertRaises(ValueError):
            console.encode_frame(b"x", mask_key=b"abc")


class StateStoreTest(unittest.TestCase):
    def test_initial_state_shape(self):
        self.assertEqual(
            console.make_initial_state(),
            {
                "chat": [],
                "content": {"title": "", "body": ""},
                "panels": {"chat": True, "content": True, "camera": False,
                           "voice": False, "api": False},
                "voice": {"state": "idle", "level": 0.0},
                "camera": {"on": False, "seq": 0},
            },
        )

    def test_all_actions_and_seq(self):
        store = console.StateStore()
        msg = store.apply({"type": "chat.send", "text": " 你好 "}, "c1")
        self.assertEqual(msg["origin"], "c1")
        self.assertEqual(msg["seq"], 1)
        self.assertEqual(msg["state"]["chat"][0]["text"], "你好")
        self.assertEqual(msg["state"]["chat"][0]["role"], "user")
        self.assertIn("ts", msg["state"]["chat"][0])

        msg = store.apply({"type": "panel.toggle", "panel": "camera"}, "c1")
        self.assertTrue(msg["state"]["panels"]["camera"])
        self.assertEqual(msg["action"]["visible"], True)
        msg = store.apply({"type": "panel.toggle", "panel": "camera", "visible": True}, "c2")
        self.assertTrue(msg["state"]["panels"]["camera"])

        msg = store.apply({"type": "voice.state", "state": "listening", "level": 0.5}, "c1")
        self.assertEqual(msg["state"]["voice"], {"state": "listening", "level": 0.5})

        msg = store.apply({"type": "camera.toggle"}, "c1")
        self.assertEqual(msg["state"]["camera"], {"on": True, "seq": 1})
        msg = store.apply({"type": "camera.toggle", "on": False}, "c1")
        self.assertEqual(msg["state"]["camera"], {"on": False, "seq": 2})

        msg = store.apply({"type": "content.set", "title": "标题"}, "http")
        self.assertEqual(msg["state"]["content"], {"title": "标题", "body": ""})
        self.assertEqual(msg["seq"], 7)
        self.assertEqual(store.seq, 7)

    def test_invalid_actions_rejected_state_unchanged(self):
        store = console.StateStore()
        store.apply({"type": "chat.send", "text": "keep"}, "c1")
        before = store.snapshot()
        bad_actions = [
            None, "x", {}, {"type": "nope"},
            {"type": "chat.send", "text": "  "},
            {"type": "chat.send", "text": "x", "role": "admin"},
            {"type": "chat.send", "text": "x", "role": ["user"]},
            {"type": "chat.send", "text": 3},
            {"type": "panel.toggle", "panel": "nope"},
            {"type": "panel.toggle", "panel": "chat", "visible": 1},
            {"type": "voice.state", "state": "yelling"},
            {"type": "voice.state", "state": ["idle"]},
            {"type": "voice.state", "state": "idle", "level": 2},
            {"type": "voice.state", "state": "idle", "level": True},
            {"type": "camera.toggle", "on": "yes"},
            {"type": "content.set"},
            {"type": "content.set", "title": 5},
        ]
        for action in bad_actions:
            with self.assertRaises(ValueError, msg=repr(action)):
                store.apply(action, "c1")
        self.assertEqual(store.snapshot(), before)
        self.assertEqual(store.seq, 1)

    def test_snapshot_is_deep_copy(self):
        store = console.StateStore()
        snap = store.snapshot()
        snap["panels"]["chat"] = False
        snap["chat"].append({"role": "user", "text": "x", "ts": 0})
        self.assertTrue(store.snapshot()["panels"]["chat"])
        self.assertEqual(store.snapshot()["chat"], [])


class ServerTestBase(unittest.TestCase):
    frame_provider = None

    def setUp(self):
        fd, self.index_path = tempfile.mkstemp(suffix=".html")
        with os.fdopen(fd, "w") as f:
            f.write("<html><body>console-test-index</body></html>")
        self.server = console.make_server(
            host="127.0.0.1", port=0, token=TOKEN,
            frame_provider=self.frame_provider, index_path=self.index_path,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.server.shutdown()
        self.server.server_close()
        os.unlink(self.index_path)

    def ws(self, token=TOKEN, origin=None):
        client = WSClient(self.port, token=token, origin=origin)
        self.clients.append(client)
        return client

    def http(self, method, path, body=None, token=TOKEN, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        payload = None
        if body is not None:
            payload = body if isinstance(body, (bytes, str)) else json.dumps(body)
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), data


class HttpTest(ServerTestBase):
    def test_index_and_health_no_auth(self):
        status, headers, data = self.http("GET", "/", token=None)
        self.assertEqual(status, 200)
        self.assertIn(b"console-test-index", data)
        self.assertIn("text/html", headers["Content-Type"])
        status, _, data = self.http("GET", "/health", token=None)
        self.assertEqual(status, 200)
        health = json.loads(data)
        self.assertTrue(health["ok"])
        self.assertFalse(health["camera_provider"])

    def test_auth_401(self):
        for path in ("/state", "/camera/frame", "/camera/stream"):
            status, _, data = self.http("GET", path, token=None)
            self.assertEqual(status, 401, path)
            self.assertEqual(json.loads(data)["error"], "unauthorized")
            status, _, _ = self.http("GET", path, token="wrong")
            self.assertEqual(status, 401, path)
        status, _, _ = self.http("POST", "/action",
                                  {"type": "chat.send", "text": "x"}, token=None)
        self.assertEqual(status, 401)

    def test_state_and_post_action(self):
        status, _, data = self.http("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["state"], console.make_initial_state())
        status, _, data = self.http(
            "POST", "/action",
            {"type": "content.set", "title": "T", "body": "B", "origin": "api-test"})
        self.assertEqual(status, 200)
        body = json.loads(data)
        self.assertTrue(body["ok"])
        self.assertEqual(body["origin"], "api-test")
        self.assertEqual(body["state"]["content"], {"title": "T", "body": "B"})

    def test_post_action_invalid_400(self):
        for payload in ({"type": "nope"}, {"type": "chat.send", "text": ""},
                        ["not", "dict"]):
            status, _, data = self.http("POST", "/action", payload)
            self.assertEqual(status, 400, payload)
            self.assertIn("error", json.loads(data))
        status, _, _ = self.http("POST", "/action", b"{not json")
        self.assertEqual(status, 400)

    def test_camera_missing_503_no_fake_image(self):
        # camera switch off (default): privacy gate answers 403 first
        for path in ("/camera/frame", "/camera/stream"):
            status, _, data = self.http("GET", path)
            self.assertEqual(status, 403, path)
            self.assertIn("camera is off", json.loads(data)["error"])
        self.http("POST", "/action", {"type": "camera.toggle", "on": True})
        for path in ("/camera/frame", "/camera/stream"):
            status, headers, data = self.http("GET", path)
            self.assertEqual(status, 503, path)
            self.assertIn("application/json", headers["Content-Type"])
            self.assertIn("not available", json.loads(data)["error"])

    def test_unknown_404_and_method_405(self):
        status, _, _ = self.http("GET", "/nope")
        self.assertEqual(status, 404)
        status, _, _ = self.http("PUT", "/state")
        self.assertEqual(status, 405)

    def test_no_token_refuses_to_start(self):
        with self.assertRaises(ValueError):
            console.make_server(host="127.0.0.1", port=0)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(console.main(["--port", "0"]), 2)


class CameraProviderTest(ServerTestBase):
    frames = [b"\xff\xd8frame-one\xff\xd9", b"\xff\xd8frame-two\xff\xd9"]

    def setUp(self):
        self.remaining = list(self.frames)
        type(self).frame_provider = staticmethod(
            lambda: self.remaining.pop(0) if self.remaining else None)
        super().setUp()

    def test_frame_and_stream_with_provider(self):
        self.http("POST", "/action", {"type": "camera.toggle", "on": True})
        status, headers, data = self.http("GET", "/camera/frame")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/jpeg")
        self.assertEqual(data, self.frames[0])
        # one frame left, then provider returns None -> stream ends cleanly
        status, headers, data = self.http("GET", "/camera/stream")
        self.assertEqual(status, 200)
        self.assertIn("multipart/x-mixed-replace", headers["Content-Type"])
        self.assertIn(b"--frame", data)
        self.assertIn(self.frames[1], data)
        # provider exhausted -> honest 503 again
        status, _, _ = self.http("GET", "/camera/frame")
        self.assertEqual(status, 503)


class WebSocketTest(ServerTestBase):
    def test_handshake_and_snapshot(self):
        client = self.ws()
        self.assertIn("101", client.status_line)
        self.assertIn(f"Sec-WebSocket-Accept: {client.expected_accept}", client.headers)
        snap = client.recv_json()
        self.assertEqual(snap["type"], "snapshot")
        self.assertTrue(snap["client_id"])
        self.assertEqual(snap["seq"], 0)
        self.assertEqual(snap["state"], console.make_initial_state())
        self.assertEqual(self.server.client_count(), 1)

    def test_ws_auth_401_no_upgrade(self):
        client = self.ws(token="wrong")
        self.assertIn("401", client.status_line)
        self.assertEqual(self.server.client_count(), 0)
        client2 = self.ws(token=None)
        self.assertIn("401", client2.status_line)

    def test_two_clients_sync_broadcast_with_origin(self):
        a, b = self.ws(), self.ws()
        snap_a, snap_b = a.recv_json(), b.recv_json()
        self.assertNotEqual(snap_a["client_id"], snap_b["client_id"])

        a.send_json({"type": "chat.send", "text": "hello from a",
                     "origin": "spoofed-origin"})
        msg_a, msg_b = a.recv_json(), b.recv_json()
        for msg in (msg_a, msg_b):
            self.assertEqual(msg["type"], "action")
            self.assertEqual(msg["origin"], snap_a["client_id"])  # server-assigned
            self.assertEqual(msg["state"]["chat"][-1]["text"], "hello from a")
        self.assertEqual(msg_a["seq"], msg_b["seq"])

        b.send_json({"type": "panel.toggle", "panel": "voice", "visible": False})
        msg_a, msg_b = a.recv_json(), b.recv_json()
        self.assertEqual(msg_a["origin"], snap_b["client_id"])
        self.assertFalse(msg_b["state"]["panels"]["voice"])
        self.assertGreater(msg_a["seq"], 1)

        # late joiner snapshot reflects everything
        c = self.ws()
        snap_c = c.recv_json()
        self.assertEqual(snap_c["state"]["chat"][-1]["text"], "hello from a")
        self.assertFalse(snap_c["state"]["panels"]["voice"])
        self.assertEqual(snap_c["seq"], 2)

    def test_http_action_broadcasts_to_ws(self):
        client = self.ws()
        client.recv_json()
        status, _, _ = self.http("POST", "/action",
                                 {"type": "voice.state", "state": "speaking",
                                  "level": 0.25, "origin": "api"})
        self.assertEqual(status, 200)
        msg = client.recv_json()
        self.assertEqual(msg["origin"], "api")
        self.assertEqual(msg["state"]["voice"], {"state": "speaking", "level": 0.25})

    def test_invalid_action_error_to_sender_only(self):
        a, b = self.ws(), self.ws()
        a.recv_json(); b.recv_json()
        a.send_json({"type": "chat.send", "text": ""})
        err = a.recv_json()
        self.assertEqual(err["type"], "error")
        # b got nothing: next thing b receives is the following valid broadcast
        a.send_json({"type": "camera.toggle", "on": True})
        msg_b = b.recv_json()
        self.assertEqual(msg_b["type"], "action")
        self.assertEqual(msg_b["state"]["camera"], {"on": True, "seq": 1})
        self.assertEqual(msg_b["state"]["chat"], [])
        a.recv_json()  # drain a's copy

    def test_ping_pong_and_close(self):
        client = self.ws()
        client.recv_json()
        client.send_frame(b"pingdata", opcode=0x9)
        fin, opcode, payload = client.recv_frame()
        self.assertEqual(opcode, 0xA)
        self.assertEqual(payload, b"pingdata")
        client.send_frame(struct.pack("!H", 1000), opcode=0x8)
        fin, opcode, payload = client.recv_frame()
        self.assertEqual(opcode, 0x8)

    def test_fragmented_text_message(self):
        client = self.ws()
        client.recv_json()
        raw = json.dumps({"type": "chat.send", "text": "fragmented"}).encode()
        client.send_frame(raw[:10], opcode=0x1, fin=False)
        client.send_frame(raw[10:], opcode=0x0, fin=True)
        msg = client.recv_json()
        self.assertEqual(msg["state"]["chat"][-1]["text"], "fragmented")

    def test_bad_json_error_connection_stays_open(self):
        client = self.ws()
        client.recv_json()
        client.send_text("{broken")
        self.assertEqual(client.recv_json()["type"], "error")
        client.send_json({"type": "chat.send", "text": "still alive"})
        self.assertEqual(client.recv_json()["state"]["chat"][-1]["text"], "still alive")


class NoAuthTest(unittest.TestCase):
    def test_allow_no_auth_explicit(self):
        server = console.make_server(host="127.0.0.1", port=0, allow_no_auth=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/state")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            resp.read(); conn.close()
            client = WSClient(port, token=None)
            self.assertIn("101", client.status_line)
            self.assertEqual(client.recv_json()["type"], "snapshot")
            client.close()
        finally:
            server.shutdown()
            server.server_close()



class P1RegressionTest(ServerTestBase):
    """2026-12-22 review P1: privacy gate, Origin, DoS bounds, zombies."""

    frame_provider = staticmethod(lambda: b"\xff\xd8frame\xff\xd9")

    def test_camera_off_blocks_frame_and_stream_provider_not_called(self):
        calls = []
        self.server.frame_provider = lambda: calls.append(1) or b"\xff\xd8x\xff\xd9"
        for path in ("/camera/frame", "/camera/stream"):
            status, _, data = self.http("GET", path)
            self.assertEqual(status, 403, path)
            self.assertIn("camera is off", json.loads(data)["error"])
        self.assertEqual(calls, [])  # provider never invoked while off
        self.http("POST", "/action", {"type": "camera.toggle", "on": True})
        status, _, _ = self.http("GET", "/camera/frame")
        self.assertEqual(status, 200)
        self.http("POST", "/action", {"type": "camera.toggle", "on": False})
        status, _, _ = self.http("GET", "/camera/frame")
        self.assertEqual(status, 403)  # off again: no stale access

    def test_stream_ends_when_camera_turned_off_mid_stream(self):
        frames = [b"\xff\xd8one\xff\xd9", b"\xff\xd8two\xff\xd9"]
        state = {"n": 0}

        def provider():
            state["n"] += 1
            if state["n"] == 2:
                self.server.store.apply(
                    {"type": "camera.toggle", "on": False}, "test")
            return frames[min(state["n"] - 1, 1)]

        self.server.frame_provider = provider
        self.http("POST", "/action", {"type": "camera.toggle", "on": True})
        status, _, data = self.http("GET", "/camera/stream")
        self.assertEqual(status, 200)
        self.assertIn(frames[0], data)
        self.assertNotIn(frames[1], data)  # cut at the privacy switch

    def test_cross_site_origin_rejected_ws_and_post(self):
        evil = self.ws(origin="http://evil.example")
        self.assertIn("403", evil.status_line)
        self.assertEqual(self.server.client_count(), 0)
        status, _, _ = self.http(
            "POST", "/action", {"type": "chat.send", "text": "x"},
            headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        # Same-site Origin and no Origin (non-browser) both still work.
        good = self.ws(origin="http://127.0.0.1")
        self.assertIn("101", good.status_line)
        self.assertEqual(good.recv_json()["type"], "snapshot")
        status, _, _ = self.http(
            "POST", "/action", {"type": "chat.send", "text": "ok"},
            headers={"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200)
        good.recv_json()

    def test_ws_declared_huge_length_close_1009_without_payload(self):
        client = self.ws()
        client.recv_json()
        # Header declares 10 GB; server must reject from the header alone.
        client.sock.sendall(bytes([0x81, 0xFF]) + struct.pack("!Q", 10 ** 10) + MASK)
        fin, opcode, payload = client.recv_frame()
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1009)

    def test_frame_payload_length_helper(self):
        self.assertIsNone(console.frame_payload_length(b"\x81"))
        self.assertEqual(console.frame_payload_length(b"\x81\x05"), 5)
        self.assertEqual(
            console.frame_payload_length(b"\x81\xfe" + struct.pack("!H", 1000)),
            1000)
        self.assertEqual(
            console.frame_payload_length(b"\x81\xff" + struct.pack("!Q", 10 ** 9)),
            10 ** 9)

    def test_broadcast_failure_closes_zombie(self):
        class DeadSock:
            def __init__(self):
                self.closed = False
                self.shutdown_called = False

            def sendall(self, data):
                raise OSError("peer gone")

            def shutdown(self, how):
                self.shutdown_called = True

            def close(self):
                self.closed = True

        dead = DeadSock()
        self.server.register_client("dead1", dead)
        self.server.broadcast({"type": "action", "seq": 1, "state": {}})
        self.assertEqual(self.server.client_count(), 0)
        self.assertTrue(dead.shutdown_called)
        self.assertTrue(dead.closed)

    def test_snapshot_send_not_under_global_lock(self):
        entered = threading.Event()
        release = threading.Event()
        real_sendall = socket.socket.sendall

        def blocking_sendall(sock_self, data, *args, **kwargs):
            if b'"snapshot"' in data and threading.current_thread() is not threading.main_thread():
                entered.set()
                release.wait(timeout=5)
            return real_sendall(sock_self, data, *args, **kwargs)

        with mock.patch.object(socket.socket, "sendall", blocking_sendall):
            client = self.ws()
            self.assertTrue(entered.wait(timeout=5))
            # While the snapshot send is stuck, global-lock users proceed.
            self.assertEqual(self.server.client_count(), 1)
            status, _, data = self.http("GET", "/health", token=None)
            self.assertEqual(status, 200)
            release.set()
            self.assertEqual(client.recv_json()["type"], "snapshot")

    def test_index_discloses_web_speech_cloud(self):
        with open(console.DEFAULT_INDEX_PATH, encoding="utf-8") as f:
            html = f.read()
        self.assertIn("云端", html)
        self.assertIn("离开本机", html)


class LimitsTest(unittest.TestCase):
    """Connection cap + read timeouts + stream bound (custom limits)."""

    def make(self, **kwargs):
        server = console.make_server(host="127.0.0.1", port=0, token=TOKEN,
                                     **kwargs)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, server.server_address[1]

    def test_connection_cap_503_then_recovers(self):
        server, port = self.make(max_connections=1)
        client = WSClient(port)
        self.assertEqual(client.recv_json()["type"], "snapshot")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/health")
        resp = conn.getresponse()
        self.assertEqual(resp.status, 503)
        resp.read(); conn.close()
        client.close()
        deadline = time.time() + 5
        status = None
        while time.time() < deadline:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            status = resp.status
            resp.read(); conn.close()
            if status == 200:
                break
            time.sleep(0.05)
        self.assertEqual(status, 200)

    def test_ws_idle_read_timeout_close_1001(self):
        server, port = self.make(ws_read_timeout_s=0.3)
        client = WSClient(port)
        self.assertEqual(client.recv_json()["type"], "snapshot")
        fin, opcode, payload = client.recv_frame()
        self.assertEqual(opcode, 0x8)
        self.assertEqual(struct.unpack("!H", payload[:2])[0], 1001)
        client.sock.close()

    def test_http_slowloris_read_timeout(self):
        server, port = self.make(http_read_timeout_s=0.3)
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.settimeout(5)
        start = time.time()
        sock.sendall(b"GET /state HTTP/1.1\r\nHost: 127.0.0.1\r\n")  # never ends
        data = b""
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        except (ConnectionResetError, socket.timeout):
            pass
        self.assertLess(time.time() - start, 4)  # closed by timeout, not pinned
        sock.close()

    def test_camera_stream_bounded_duration(self):
        server, port = self.make(
            frame_provider=lambda: b"\xff\xd8f\xff\xd9",
            max_camera_stream_s=0.2)
        server.store.apply({"type": "camera.toggle", "on": True}, "test")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/camera/stream",
                     headers={"Authorization": f"Bearer {TOKEN}"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        data = resp.read()  # must terminate on its own
        self.assertIn(b"--frame", data)
        conn.close()

    def test_allow_no_auth_cross_site_ws_rejected(self):
        server = console.make_server(host="127.0.0.1", port=0,
                                     allow_no_auth=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        evil = WSClient(port, token=None, origin="http://evil.example")
        self.assertIn("403", evil.status_line)
        evil.sock.close()
        good = WSClient(port, token=None, origin="http://127.0.0.1")
        self.assertIn("101", good.status_line)
        self.assertEqual(good.recv_json()["type"], "snapshot")
        good.close()


if __name__ == "__main__":
    unittest.main()


class AiReplyTest(ServerTestBase):
    """AMD responder wiring, with a fake responder (no network)."""

    def make_ai_server(self, responder, frame_provider=None):
        self.server.shutdown()
        self.server.server_close()
        self.server = console.make_server(
            host="127.0.0.1", port=0, token=TOKEN,
            frame_provider=frame_provider, index_path=self.index_path,
            ai_responder=responder,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def wait_chat(self, count, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status, _, data = self.http("GET", "/state")
            chat = json.loads(data)["state"]["chat"]
            if len(chat) >= count:
                return chat
            time.sleep(0.05)
        self.fail(f"chat did not reach {count} messages: {chat}")

    def test_user_message_gets_assistant_reply(self):
        seen = {}

        def responder(history, frame):
            seen["history"] = history
            seen["frame"] = frame
            return "你好，我是 till"

        self.make_ai_server(responder)
        status, _, data = self.http("GET", "/health", token=None)
        health = json.loads(data)
        self.assertTrue(health["ai_provider"])
        self.http("POST", "/action",
                  {"type": "chat.send", "role": "user", "text": "你好"})
        chat = self.wait_chat(2)
        self.assertEqual(chat[1]["role"], "assistant")
        self.assertEqual(chat[1]["text"], "你好，我是 till")
        self.assertIsNone(seen["frame"])

    def test_vision_keyword_attaches_frame_when_camera_on(self):
        seen = {}

        def responder(history, frame):
            seen["frame"] = frame
            return "看到画面了"

        self.make_ai_server(
            responder,
            frame_provider=lambda: (b"\x89PNG-fake", "image/png"))
        self.http("POST", "/action", {"type": "camera.toggle", "on": True})
        self.http("POST", "/action",
                  {"type": "chat.send", "role": "user",
                   "text": "看一下画面里有什么"})
        chat = self.wait_chat(2)
        self.assertEqual(chat[1]["text"], "看到画面了")
        self.assertEqual(seen["frame"], (b"\x89PNG-fake", "image/png"))

    def test_no_frame_when_camera_off(self):
        seen = {}

        def responder(history, frame):
            seen["frame"] = frame
            return "摄像头没开"

        self.make_ai_server(
            responder,
            frame_provider=lambda: (b"\x89PNG-fake", "image/png"))
        self.http("POST", "/action",
                  {"type": "chat.send", "role": "user", "text": "看画面"})
        self.wait_chat(2)
        self.assertIsNone(seen["frame"])

    def test_responder_failure_surfaces_as_system_message(self):
        def responder(history, frame):
            raise RuntimeError("AMD API HTTP 500")

        self.make_ai_server(responder)
        self.http("POST", "/action",
                  {"type": "chat.send", "role": "user", "text": "hi"})
        chat = self.wait_chat(2)
        self.assertEqual(chat[1]["role"], "system")
        self.assertIn("AI 回复失败", chat[1]["text"])

    def test_assistant_message_does_not_trigger_reply(self):
        calls = []

        def responder(history, frame):
            calls.append(history)
            return "loop"

        self.make_ai_server(responder)
        self.http("POST", "/action",
                  {"type": "chat.send", "role": "assistant", "text": "hi"})
        time.sleep(0.4)
        self.assertEqual(calls, [])
