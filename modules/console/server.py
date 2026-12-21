"""Standard-library HTTP and WebSocket server for the VisionCore console.

Security bounds: WS messages are capped by declared length before the
payload is buffered (close 1009), total connections are capped, HTTP and
WS reads time out, camera frame/stream require camera.on, and requests
carrying a cross-site Origin are rejected (so --allow-no-auth on loopback
is not silently drivable by any web page the user visits).
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import hmac
import json
import os
import select
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit


try:
    import executor as _executor
except Exception:  # pragma: no cover - executor is optional wiring
    _executor = None

MAX_HTTP_BODY = 1024 * 1024
MAX_WS_MESSAGE = 1024 * 1024
MAX_CHAT_MESSAGES = 200
MAX_CONNECTIONS = 64
HTTP_READ_TIMEOUT_S = 10.0
WS_READ_TIMEOUT_S = 120.0
WS_SEND_TIMEOUT_S = 2.0
MAX_CAMERA_STREAM_S = 300.0
DEFAULT_INDEX_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")

AMD_DEFAULT_BASE_URL = "https://developer.amd.com.cn/radeon/api/v1"
AMD_DEFAULT_MODEL = "Qwen4-35B-A3B"
# User words that ask the AI to look at the camera / screen frame.
VISION_KEYWORDS = ("看", "画面", "摄像头", "识别", "理解", "直播", "屏幕", "图里", "图上")
AI_SYSTEM_PROMPT = (
    "你是 VisionCore 中间层的助手 till，运行在用户本地设备上。"
    "回答简洁、具体；涉及画面时只描述真实看到的内容，不确定就明说。"
)


class AmdChatResponder:
    """OpenAI-compatible chat responder backed by the AMD Radeon API.

    The API key comes from the environment only (AMD_RADEON_API_KEY,
    falling back to AMD_RADEON_API_KEY_2); it is never stored in state,
    broadcast to clients, or written to disk by this module.
    """

    def __init__(self, api_key, base_url=AMD_DEFAULT_BASE_URL,
                 model=AMD_DEFAULT_MODEL, timeout_s=60.0):
        if not api_key:
            raise ValueError("AMD API key is required")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = float(timeout_s)

    @classmethod
    def from_env(cls):
        """Build from env, or return None when AI reply is off / no key."""
        if os.environ.get("VISIONCORE_AI_REPLY", "1") == "0":
            return None
        key = (os.environ.get("AMD_RADEON_API_KEY")
               or os.environ.get("AMD_RADEON_API_KEY_2"))
        if not key:
            return None
        return cls(
            key,
            base_url=os.environ.get("AMD_RADEON_BASE_URL", AMD_DEFAULT_BASE_URL),
            model=os.environ.get("VISIONCORE_AMD_MODEL", AMD_DEFAULT_MODEL),
        )

    def plan(self, instruction):
        """Ask the model for a restricted action plan (raw text)."""
        if _executor is None:
            raise RuntimeError("executor module unavailable")
        payload = json.dumps({
            "model": self.model,
            "messages": [{"role": "system", "content": _executor.PLANNER_SYSTEM},
                         {"role": "user", "content": instruction}],
            "max_tokens": 800,
            "chat_template_kwargs": {"enable_thinking": False},
        }).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/chat/completions", data=payload,
            headers={"Authorization": "Bearer " + self._api_key,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"AMD API HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"AMD API unreachable: {exc}") from exc
        return body["choices"][0]["message"]["content"]

    def __call__(self, history, frame=None):
        """history: [{role, text}]; frame: (bytes, content_type) or None."""
        messages = [{"role": "system", "content": AI_SYSTEM_PROMPT}]
        for item in history[-10:]:
            role = item.get("role")
            if role not in ("user", "assistant"):
                continue
            messages.append({"role": role, "content": item.get("text", "")})
        if frame is not None and messages[-1]["role"] == "user":
            messages.insert(1, {"role": "system", "content":
                "用户消息随附的图片就是摄像头当前帧（或当前屏幕画面），"
                "请直接基于它回答，不要说没有收到画面。"})
            data, content_type = frame
            if content_type in ("image/jpeg", "image/png"):
                encoded = base64.b64encode(data).decode("ascii")
                messages[-1] = {"role": "user", "content": [
                    {"type": "text", "text": messages[-1]["content"]},
                    {"type": "image_url", "image_url": {
                        "url": f"data:{content_type};base64,{encoded}"}},
                ]}
        payload = json.dumps({
            "model": self.model, "messages": messages, "max_tokens": 800,
            # Qwen thinking mode adds ~15s; console replies must be snappy
            "chat_template_kwargs": {"enable_thinking": False},
        }).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/chat/completions", data=payload,
            headers={"Authorization": "Bearer " + self._api_key,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"AMD API HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"AMD API unreachable: {exc}") from exc
        try:
            text = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("AMD API returned an unexpected body") from exc
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("AMD API returned an empty reply")
        return text.strip()



def compute_accept_key(key: str) -> str:
    """Return the RFC 6455 Sec-WebSocket-Accept value for a client key."""
    if not isinstance(key, str):
        raise TypeError("key must be a string")
    digest = hashlib.sha1(
        (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_frame(
    data: bytes,
    opcode: int = 0x1,
    fin: bool = True,
    mask_key: bytes | None = None,
) -> bytes:
    """Encode a single WebSocket frame."""
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    if not isinstance(opcode, int) or not 0 <= opcode <= 0xF:
        raise ValueError("opcode must be an integer from 0 to 15")
    if not isinstance(fin, bool):
        raise TypeError("fin must be a bool")
    if mask_key is not None and (not isinstance(mask_key, bytes) or len(mask_key) != 4):
        raise ValueError("mask_key must be exactly 4 bytes")

    length = len(data)
    first = (0x80 if fin else 0) | opcode
    masked = mask_key is not None
    mask_bit = 0x80 if masked else 0

    if length < 126:
        header = bytes((first, mask_bit | length))
    elif length <= 0xFFFF:
        header = bytes((first, mask_bit | 126)) + struct.pack("!H", length)
    else:
        header = bytes((first, mask_bit | 127)) + struct.pack("!Q", length)

    if not masked:
        return header + data

    assert mask_key is not None
    payload = bytes(byte ^ mask_key[i & 3] for i, byte in enumerate(data))
    return header + mask_key + payload


def parse_frame(data: bytes) -> tuple[bool, int, bytes, int] | None:
    """Parse one frame from the front of a byte string.

    Return None if the frame is incomplete. Raise ValueError for protocol
    errors, including nonzero RSV bits, an invalid 64-bit length, or invalid
    control-frame fragmentation/length.
    """
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    if len(data) < 2:
        return None

    first, second = data[0], data[1]
    if first & 0x70:
        raise ValueError("RSV bits must be zero")

    fin = bool(first & 0x80)
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    length_code = second & 0x7F
    offset = 2

    if length_code == 126:
        if len(data) < offset + 2:
            return None
        payload_length = struct.unpack("!H", data[offset : offset + 2])[0]
        offset += 2
    elif length_code == 127:
        if len(data) < offset + 8:
            return None
        length_bytes = data[offset : offset + 8]
        if length_bytes[0] & 0x80:
            raise ValueError("invalid 64-bit payload length MSB")
        payload_length = struct.unpack("!Q", length_bytes)[0]
        offset += 8
    else:
        payload_length = length_code

    is_control = bool(opcode & 0x08)
    if is_control and (not fin or payload_length > 125):
        raise ValueError("invalid control frame")

    mask_key: bytes | None = None
    if masked:
        if len(data) < offset + 4:
            return None
        mask_key = data[offset : offset + 4]
        offset += 4

    end = offset + payload_length
    if len(data) < end:
        return None

    payload = data[offset:end]
    if mask_key is not None:
        payload = bytes(byte ^ mask_key[i & 3] for i, byte in enumerate(payload))

    return fin, opcode, payload, end


def frame_payload_length(data: bytes) -> int | None:
    """Declared payload length from a (possibly partial) frame header.

    Return None while the header itself is incomplete. This lets the
    server reject an oversized message from its header alone, before
    buffering the payload it declares.
    """
    if len(data) < 2:
        return None
    length_code = data[1] & 0x7F
    if length_code < 126:
        return length_code
    if length_code == 126:
        if len(data) < 4:
            return None
        return struct.unpack("!H", data[2:4])[0]
    if len(data) < 10:
        return None
    if data[2] & 0x80:
        raise ValueError("invalid 64-bit payload length MSB")
    return struct.unpack("!Q", data[2:10])[0]


def make_initial_state() -> dict[str, Any]:
    """Return a fresh initial console state."""
    return {
        "chat": [],
        "content": {"title": "", "body": ""},
        # Default view is the full-screen message stream only; camera /
        # voice / api panels open on demand from the bottom nav.
        "panels": {
            "chat": True,
            "content": True,
            "camera": False,
            "voice": False,
            "api": False,
        },
        "voice": {"state": "idle", "level": 0.0},
        "camera": {"on": False, "seq": 0},
    }


class StateStore:
    """Thread-safe authoritative state for the console."""

    def __init__(self) -> None:
        """Create a state store with the initial console state."""
        self._lock = threading.RLock()
        self._state = make_initial_state()
        self._seq = 0

    @property
    def seq(self) -> int:
        """Monotonic broadcast sequence; clients drop stale (older) states."""
        with self._lock:
            return self._seq

    def snapshot(self) -> dict[str, Any]:
        """Return an independent deep copy of the current state."""
        with self._lock:
            return copy.deepcopy(self._state)

    def snapshot_with_seq(self) -> tuple[int, dict[str, Any]]:
        """Atomically return (seq, deep-copied state) that belong together."""
        with self._lock:
            return self._seq, copy.deepcopy(self._state)

    def camera_on(self) -> bool:
        with self._lock:
            return bool(self._state["camera"]["on"])

    def apply(self, action: dict[str, Any], origin: str) -> dict[str, Any]:
        """Validate and apply an action, returning its broadcast message."""
        if not isinstance(action, dict):
            raise ValueError("action must be an object")
        if not isinstance(origin, str):
            raise ValueError("origin must be a string")

        with self._lock:
            action_type = action.get("type")
            if not isinstance(action_type, str):
                raise ValueError("action type must be a string")

            normalized: dict[str, Any]
            updates: list[tuple[str, Any]] = []

            if action_type == "chat.send":
                text = action.get("text")
                if not isinstance(text, str):
                    raise ValueError("text must be a string")
                text = text.strip()
                if not text:
                    raise ValueError("text must not be empty")
                if len(text) > 4000:
                    raise ValueError("text must be at most 4000 characters")
                role = action.get("role", "user")
                if not isinstance(role, str) or role not in {"user", "assistant", "system"}:
                    raise ValueError("role must be user, assistant, or system")
                normalized = {"type": "chat.send", "role": role, "text": text}
                updates.append(
                    ("chat", ({"role": role, "text": text, "ts": time.time()}))
                )

            elif action_type == "panel.toggle":
                panel = action.get("panel")
                if not isinstance(panel, str) or panel not in self._state["panels"]:
                    raise ValueError("panel must be one of the available panels")
                if "visible" in action:
                    visible = action["visible"]
                    if not isinstance(visible, bool):
                        raise ValueError("visible must be a bool")
                else:
                    visible = not self._state["panels"][panel]
                normalized = {
                    "type": "panel.toggle",
                    "panel": panel,
                    "visible": visible,
                }
                updates.append(("panel", (panel, visible)))

            elif action_type == "voice.state":
                voice_state = action.get("state")
                if not isinstance(voice_state, str) or voice_state not in {"listening", "speaking", "idle"}:
                    raise ValueError("state must be listening, speaking, or idle")
                level = action.get("level", self._state["voice"]["level"])
                if isinstance(level, bool) or not isinstance(level, (int, float)):
                    raise ValueError("level must be a number")
                if not 0 <= level <= 1:
                    raise ValueError("level must be between 0 and 1")
                level = float(level)
                normalized = {
                    "type": "voice.state",
                    "state": voice_state,
                    "level": level,
                }
                updates.append(("voice", (voice_state, level)))

            elif action_type == "camera.toggle":
                if "on" in action:
                    camera_on = action["on"]
                    if not isinstance(camera_on, bool):
                        raise ValueError("on must be a bool")
                else:
                    camera_on = not self._state["camera"]["on"]
                seq = self._state["camera"]["seq"] + 1
                normalized = {
                    "type": "camera.toggle",
                    "on": camera_on,
                    "seq": seq,
                }
                updates.append(("camera", (camera_on, seq)))

            elif action_type == "content.set":
                if "title" not in action and "body" not in action:
                    raise ValueError("content.set requires title and/or body")
                normalized = {"type": "content.set"}
                for field, limit in (("title", 500), ("body", 20000)):
                    if field in action:
                        value = action[field]
                        if not isinstance(value, str):
                            raise ValueError(f"{field} must be a string")
                        if len(value) > limit:
                            raise ValueError(f"{field} must be at most {limit} characters")
                        normalized[field] = value
                updates.append(
                    ("content", {k: v for k, v in normalized.items() if k != "type"})
                )

            else:
                raise ValueError(f"unknown action type: {action_type}")

            # All validation is complete before state mutation begins.
            for target, value in updates:
                if target == "chat":
                    self._state["chat"].append(value)
                    self._state["chat"] = self._state["chat"][-MAX_CHAT_MESSAGES:]
                elif target == "panel":
                    panel, visible = value
                    self._state["panels"][panel] = visible
                elif target == "voice":
                    state_value, level_value = value
                    self._state["voice"]["state"] = state_value
                    self._state["voice"]["level"] = level_value
                elif target == "camera":
                    camera_on, seq_value = value
                    self._state["camera"]["on"] = camera_on
                    self._state["camera"]["seq"] = seq_value
                elif target == "content":
                    self._state["content"].update(value)

            self._seq += 1
            return {
                "type": "action",
                "seq": self._seq,
                "origin": origin,
                "action": normalized,
                "state": copy.deepcopy(self._state),
            }


class _ConsoleHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        token: str | None,
        allow_no_auth: bool,
        frame_provider: Any,
        index_path: str,
        ai_responder: Any = None,
        win_client: Any = None,
        max_connections: int = MAX_CONNECTIONS,
        http_read_timeout_s: float = HTTP_READ_TIMEOUT_S,
        ws_read_timeout_s: float = WS_READ_TIMEOUT_S,
        max_camera_stream_s: float = MAX_CAMERA_STREAM_S,
    ) -> None:
        self.store = StateStore()
        self.token = token
        self.allow_no_auth = allow_no_auth
        self.frame_provider = frame_provider
        self.index_path = index_path
        self.ai_responder = ai_responder
        self.win_client = win_client
        self._ai_lock = threading.Lock()
        self.max_connections = int(max_connections)
        self.http_read_timeout_s = float(http_read_timeout_s)
        self.ws_read_timeout_s = float(ws_read_timeout_s)
        self.max_camera_stream_s = float(max_camera_stream_s)
        self._conn_semaphore = threading.BoundedSemaphore(self.max_connections)
        self._clients_lock = threading.RLock()
        self._clients: dict[str, tuple[socket.socket, threading.Lock]] = {}
        super().__init__(server_address, handler_class)

    def process_request(self, request, client_address):  # type: ignore[override]
        if not self._conn_semaphore.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: 32\r\nConnection: close\r\n\r\n"
                    b'{"error":"too many connections"}'
                )
            except OSError:
                pass
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_semaphore.release()
            raise

    def process_request_thread(self, request, client_address):  # type: ignore[override]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_semaphore.release()

    def handle_error(self, request, client_address):  # type: ignore[override]
        # Read timeouts / vanished peers are expected under the DoS bounds;
        # do not dump a stack trace per slowloris connection.
        exc = sys.exc_info()[1]
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return
        super().handle_error(request, client_address)

    def client_count(self) -> int:
        """Return the number of currently registered WebSocket clients."""
        with self._clients_lock:
            return len(self._clients)

    def register_client(
        self, client_id: str, sock: socket.socket
    ) -> threading.Lock:
        lock = threading.Lock()
        with self._clients_lock:
            self._clients[client_id] = (sock, lock)
        return lock

    def unregister_client(self, client_id: str) -> None:
        with self._clients_lock:
            self._clients.pop(client_id, None)

    def maybe_ai_reply(self, action: dict[str, Any]) -> None:
        """If a user chat message arrived and an AI responder is wired,
        answer it in a background thread and broadcast the reply.

        Replies are serialized (one in flight); a vision frame is
        attached only when the user asks to look and the camera switch
        is on. Failures surface as a system message, never a fake reply.
        """
        if self.ai_responder is None:
            return
        if action.get("type") != "chat.send" or action.get("role", "user") != "user":
            return
        text = action.get("text", "")

        def work() -> None:
            with self._ai_lock:
                frame = None
                if (self.frame_provider is not None and self.store.camera_on()
                        and any(word in text for word in VISION_KEYWORDS)):
                    try:
                        result = self.frame_provider()
                    except Exception:
                        result = None
                    if isinstance(result, bytes):
                        frame = (result, "image/jpeg")
                    elif (isinstance(result, tuple) and len(result) == 2
                          and isinstance(result[0], bytes)):
                        frame = result
                self.broadcast(self.store.apply(
                    {"type": "voice.state", "state": "speaking"}, "ai"))
                if (_executor is not None and self.win_client is not None
                        and _executor.is_execution_instruction(text)):
                    def report(msg):
                        self.broadcast(self.store.apply(
                            {"type": "chat.send", "role": "assistant",
                             "text": msg}, "ai"))
                    try:
                        _executor.Executor(
                            self.ai_responder.plan, self.win_client,
                            report).run(text)
                    except Exception as exc:
                        report(f"❌ 执行失败：{exc}")
                    self.broadcast(self.store.apply(
                        {"type": "voice.state", "state": "idle"}, "ai"))
                    return
                try:
                    history = self.store.snapshot()["chat"]
                    reply = self.ai_responder(history, frame)
                    message = self.store.apply(
                        {"type": "chat.send", "role": "assistant",
                         "text": reply}, "ai")
                except Exception as exc:
                    message = self.store.apply(
                        {"type": "chat.send", "role": "system",
                         "text": f"AI 回复失败：{exc}"}, "ai")
                self.broadcast(message)
                self.broadcast(self.store.apply(
                    {"type": "voice.state", "state": "idle"}, "ai"))

        threading.Thread(target=work, daemon=True,
                         name="visioncore-ai-reply").start()

    def broadcast(self, message: dict[str, Any]) -> None:
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        frame = encode_frame(payload)
        with self._clients_lock:
            clients = list(self._clients.items())

        dead: list[str] = []
        for client_id, (sock, lock) in clients:
            try:
                with lock:
                    sock.sendall(frame)
            except (OSError, TimeoutError):
                dead.append(client_id)

        for client_id in dead:
            # Close the socket too: unregistering alone leaves a zombie
            # whose handler thread still applies actions but never
            # receives broadcasts. shutdown() wakes its blocking recv.
            with self._clients_lock:
                entry = self._clients.pop(client_id, None)
            if entry is not None:
                sock = entry[0]
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass


class _ConsoleHandler(BaseHTTPRequestHandler):
    server: _ConsoleHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress request and error logging."""
        return

    def setup(self) -> None:  # type: ignore[override]
        # Bound slowloris reads of the request line/headers/body. The WS
        # and camera-stream paths reset this once upgraded/streaming.
        try:
            self.request.settimeout(self.server.http_read_timeout_s)
        except OSError:
            pass
        super().setup()

    def _origin_allowed(self) -> bool:
        """Reject cross-site browser requests (Origin present, host differs).

        Non-browser clients send no Origin and are unaffected. This is
        what stops an arbitrary web page from driving a loopback
        --allow-no-auth console over WebSocket / simple POST.
        """
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        host = self.headers.get("Host", "")
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        if parsed.scheme not in ("http", "https", "ws", "wss"):
            return False
        if not parsed.hostname:
            return False
        try:
            origin_port = parsed.port or (443 if parsed.scheme in ("https", "wss") else 80)
            host_parsed = urlsplit(f"//{host}")
            host_port = host_parsed.port or origin_port
        except ValueError:
            return False
        return (
            host_parsed.hostname is not None
            and parsed.hostname.lower() == host_parsed.hostname.lower()
            and origin_port == host_port
        )

    def _origin_or_reply(self) -> bool:
        if self._origin_allowed():
            return True
        self._json(403, {"error": "cross-site origin rejected"})
        return False

    def _json(self, status: int, value: dict[str, Any]) -> None:
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _authorized(self) -> bool:
        if self.server.allow_no_auth:
            return True
        expected = self.server.token
        if not expected:
            return False

        supplied: str | None = None
        authorization = self.headers.get("Authorization", "")
        scheme, separator, credential = authorization.partition(" ")
        if separator and scheme.lower() == "bearer":
            supplied = credential.strip()
        if supplied is None:
            values = parse_qs(urlsplit(self.path).query, keep_blank_values=True).get(
                "token"
            )
            if values:
                supplied = values[0]
        return supplied is not None and hmac.compare_digest(
            supplied.encode('utf-8', 'replace'), expected.encode('utf-8', 'replace')
        )

    def _path(self) -> str:
        return urlsplit(self.path).path

    def _auth_or_reply(self) -> bool:
        if self._authorized():
            return True
        self._json(401, {"error": "unauthorized"})
        return False

    def do_GET(self) -> None:
        path = self._path()
        if path == "/":
            try:
                with open(self.server.index_path, "rb") as index_file:
                    body = index_file.read()
            except OSError:
                self._json(404, {"error": "not found"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            self.close_connection = True
            return

        if path == "/health":
            self._json(
                200,
                {
                    "ok": True,
                    "clients": self.server.client_count(),
                    "camera_provider": self.server.frame_provider is not None,
                    "ai_provider": self.server.ai_responder is not None,
                    "ai_model": getattr(self.server.ai_responder, "model", None),
                    "executor": self.server.win_client is not None,
                },
            )
            return

        if path == "/ws":
            self._websocket()
            return

        if not self._auth_or_reply():
            return

        if path == "/state":
            self._json(200, {"state": self.server.store.snapshot()})
        elif path == "/camera/frame":
            self._camera_frame()
        elif path == "/camera/stream":
            self._camera_stream()
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = self._path()
        if path != "/action":
            self._json(404, {"error": "not found"})
            return
        if not self._origin_or_reply():
            return
        if not self._auth_or_reply():
            return

        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else 0
        except ValueError:
            self._json(400, {"error": "invalid Content-Length"})
            return
        if length < 0:
            self._json(400, {"error": "invalid Content-Length"})
            return
        if length > MAX_HTTP_BODY:
            self._json(413, {"error": "request body too large"})
            return

        try:
            raw_body = self.rfile.read(length)
            body = json.loads(raw_body.decode("utf-8"))
        except (TimeoutError, ConnectionError, OSError):
            self.close_connection = True
            return
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"error": "invalid JSON"})
            return
        if not isinstance(body, dict):
            self._json(400, {"error": "request body must be an object"})
            return

        action = dict(body)
        origin = action.pop("origin", "http")
        if not isinstance(origin, str):
            self._json(400, {"error": "origin must be a string"})
            return
        try:
            message = self.server.store.apply(action, origin)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return

        self.server.broadcast(message)
        self.server.maybe_ai_reply(action)
        self._json(
            200,
            {
                "ok": True,
                "origin": origin,
                "state": message["state"],
            },
        )

    def do_PUT(self) -> None:
        self._json(405, {"error": "method not allowed"})

    def do_DELETE(self) -> None:
        self._json(405, {"error": "method not allowed"})

    def do_PATCH(self) -> None:
        self._json(405, {"error": "method not allowed"})

    def do_OPTIONS(self) -> None:
        self._json(405, {"error": "method not allowed"})

    def _camera_value(self) -> tuple[bytes, str] | None:
        provider = self.server.frame_provider
        if provider is None:
            return None
        result = provider()
        if result is None:
            return None
        if isinstance(result, bytes):
            return result, "image/jpeg"
        if (
            isinstance(result, tuple)
            and len(result) == 2
            and isinstance(result[0], bytes)
            and isinstance(result[1], str)
        ):
            return result[0], result[1]
        raise ValueError("frame_provider must return bytes, (bytes, content_type), or None")

    def _camera_off_reply(self) -> bool:
        """True (and 403 sent) when the console camera switch is off.

        The UI toggle is a privacy switch: frame/stream must not serve
        while camera.on is false, even to an authenticated client.
        """
        if self.server.store.camera_on():
            return False
        self._json(403, {"error": "camera is off"})
        return True

    def _camera_frame(self) -> None:
        if self._camera_off_reply():
            return
        if self.server.frame_provider is None:
            self._json(503, {"error": "camera provider not available"})
            return
        try:
            frame = self._camera_value()
        except Exception as exc:
            self._json(503, {"error": str(exc)})
            return
        if frame is None:
            self._json(503, {"error": "camera provider not available"})
            return

        data, content_type = frame
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _camera_stream(self) -> None:
        if self._camera_off_reply():
            return
        if self.server.frame_provider is None:
            self._json(503, {"error": "camera provider not available"})
            return
        try:
            first = self._camera_value()
        except Exception as exc:
            self._json(503, {"error": str(exc)})
            return
        if first is None:
            self._json(503, {"error": "camera provider not available"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:  # a stuck stream consumer must not pin this thread forever
            self.connection.settimeout(None)
            self.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_SNDTIMEO,
                struct.pack("ll", int(WS_SEND_TIMEOUT_S), 0),
            )
        except OSError:
            pass

        frame: tuple[bytes, str] | None = first
        deadline = time.monotonic() + self.server.max_camera_stream_s
        try:
            while frame is not None:
                if not self.server.store.camera_on():
                    return  # privacy switch turned off mid-stream
                if time.monotonic() >= deadline:
                    return  # bounded stream lifetime; client may reconnect
                data, content_type = frame
                part = (
                    b"--frame\r\n"
                    + f"Content-Type: {content_type}\r\n".encode("ascii", "replace")
                    + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
                    + data
                    + b"\r\n"
                )
                self.wfile.write(part)
                self.wfile.flush()
                time.sleep(0.05)
                try:
                    frame = self._camera_value()
                except Exception:
                    break
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _websocket(self) -> None:
        if not self._origin_or_reply():
            return
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return

        upgrade = self.headers.get("Upgrade", "")
        key = self.headers.get("Sec-WebSocket-Key")
        if upgrade.lower() != "websocket" or not key:
            self._json(400, {"error": "invalid WebSocket handshake"})
            return
        try:
            compute_accept_key(key)
        except (UnicodeEncodeError, TypeError):
            self._json(400, {"error": "invalid WebSocket key"})
            return

        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", compute_accept_key(key))
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True

        sock = self.connection
        client_id = uuid.uuid4().hex[:12]
        try:
            sock.settimeout(None)
            # Bound a stuck send (snapshot/broadcast) without touching recv.
            sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_SNDTIMEO,
                struct.pack("ll", int(WS_SEND_TIMEOUT_S), 0),
            )
        except OSError:
            pass
        # Register + capture the snapshot under the clients lock, but send
        # it AFTER releasing the lock: a half-dead new client must not
        # block broadcast/register/health. A broadcast may overtake the
        # snapshot on the wire; its seq is newer, and clients ignore a
        # snapshot whose seq is older than what they already applied.
        with self.server._clients_lock:
            send_lock = self.server.register_client(client_id, sock)
            snap_seq, snap_state = self.server.store.snapshot_with_seq()

        def send_bytes(frame_bytes: bytes) -> bool:
            try:
                with send_lock:
                    sock.sendall(frame_bytes)
                return True
            except (OSError, TimeoutError):
                return False

        def send_json(value: dict[str, Any]) -> bool:
            try:
                payload = json.dumps(
                    value, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            except (TypeError, ValueError):
                return False
            return send_bytes(encode_frame(payload))

        try:
            snapshot_ok = send_json(
                {
                    "type": "snapshot",
                    "seq": snap_seq,
                    "client_id": client_id,
                    "state": snap_state,
                }
            )
            if not snapshot_ok:
                return

            buffer = b""
            fragmented: bytearray | None = None

            while True:
                # Idle read timeout via select, so SO_SNDTIMEO still bounds
                # sends independently. Idle clients are closed, not pinned.
                readable, _, _ = select.select(
                    [sock], [], [], self.server.ws_read_timeout_s
                )
                if not readable:
                    send_bytes(encode_frame(struct.pack("!H", 1001), opcode=0x8))
                    return
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buffer += chunk
                # Hard receive bound: reject from the declared length in
                # the header, before the declared payload is buffered.
                if len(buffer) > MAX_WS_MESSAGE + 14:
                    send_bytes(encode_frame(struct.pack("!H", 1009), opcode=0x8))
                    return

                while buffer:
                    try:
                        declared = frame_payload_length(buffer)
                    except ValueError:
                        send_bytes(encode_frame(struct.pack("!H", 1002), opcode=0x8))
                        return
                    if declared is not None and declared > MAX_WS_MESSAGE:
                        send_bytes(encode_frame(struct.pack("!H", 1009), opcode=0x8))
                        return
                    try:
                        parsed = parse_frame(buffer)
                    except ValueError:
                        send_bytes(encode_frame(struct.pack("!H", 1002), opcode=0x8))
                        return
                    if parsed is None:
                        break

                    fin, opcode, payload, consumed = parsed
                    buffer = buffer[consumed:]

                    if opcode == 0x9:
                        if not send_bytes(encode_frame(payload, opcode=0xA)):
                            return
                        continue
                    if opcode == 0xA:
                        continue
                    if opcode == 0x8:
                        close_payload = payload if len(payload) != 1 else b""
                        send_bytes(encode_frame(close_payload, opcode=0x8))
                        return

                    if opcode == 0x1:
                        if fragmented is not None:
                            send_bytes(encode_frame(struct.pack("!H", 1002), opcode=0x8))
                            return
                        if fin:
                            message_payload = payload
                        else:
                            fragmented = bytearray(payload)
                            if len(fragmented) > MAX_WS_MESSAGE:
                                send_bytes(
                                    encode_frame(struct.pack("!H", 1009), opcode=0x8)
                                )
                                return
                            continue
                    elif opcode == 0x0:
                        if fragmented is None:
                            send_bytes(encode_frame(struct.pack("!H", 1002), opcode=0x8))
                            return
                        fragmented.extend(payload)
                        if len(fragmented) > MAX_WS_MESSAGE:
                            send_bytes(encode_frame(struct.pack("!H", 1009), opcode=0x8))
                            return
                        if not fin:
                            continue
                        message_payload = bytes(fragmented)
                        fragmented = None
                    elif opcode == 0x2:
                        if not send_json(
                            {"type": "error", "error": "binary not supported"}
                        ):
                            return
                        continue
                    else:
                        send_bytes(encode_frame(struct.pack("!H", 1002), opcode=0x8))
                        return

                    if len(message_payload) > MAX_WS_MESSAGE:
                        send_bytes(encode_frame(struct.pack("!H", 1009), opcode=0x8))
                        return
                    try:
                        text = message_payload.decode("utf-8")
                    except UnicodeDecodeError:
                        if not send_json({"type": "error", "error": "invalid utf-8"}):
                            return
                        continue
                    try:
                        client_message = json.loads(text)
                    except json.JSONDecodeError as exc:
                        if not send_json(
                            {"type": "error", "error": f"invalid JSON: {exc.msg}"}
                        ):
                            return
                        continue
                    if not isinstance(client_message, dict):
                        if not send_json(
                            {"type": "error", "error": "message must be an object"}
                        ):
                            return
                        continue

                    action = dict(client_message)
                    action.pop("origin", None)
                    try:
                        broadcast_message = self.server.store.apply(action, client_id)
                    except ValueError as exc:
                        if not send_json({"type": "error", "error": str(exc)}):
                            return
                        continue
                    self.server.broadcast(broadcast_message)
                    self.server.maybe_ai_reply(action)
        except (OSError, ConnectionError):
            pass
        finally:
            self.server.unregister_client(client_id)
            try:
                sock.close()
            except OSError:
                pass


def make_server(
    host: str = "127.0.0.1",
    port: int = 8772,
    token: str | None = None,
    allow_no_auth: bool = False,
    frame_provider: Any = None,
    index_path: str | None = None,
    ai_responder: Any = None,
    win_client: Any = None,
    max_connections: int = MAX_CONNECTIONS,
    http_read_timeout_s: float = HTTP_READ_TIMEOUT_S,
    ws_read_timeout_s: float = WS_READ_TIMEOUT_S,
    max_camera_stream_s: float = MAX_CAMERA_STREAM_S,
) -> ThreadingHTTPServer:
    """Build and bind a configured console HTTP/WebSocket server."""
    if not token and not allow_no_auth:
        raise ValueError("VISIONCORE_CONSOLE_TOKEN is required unless allow_no_auth is enabled")
    resolved_index = index_path if index_path is not None else DEFAULT_INDEX_PATH
    return _ConsoleHTTPServer(
        (host, port),
        _ConsoleHandler,
        token=token,
        allow_no_auth=allow_no_auth,
        frame_provider=frame_provider,
        index_path=resolved_index,
        ai_responder=ai_responder,
        win_client=win_client,
        max_connections=max_connections,
        http_read_timeout_s=http_read_timeout_s,
        ws_read_timeout_s=ws_read_timeout_s,
        max_camera_stream_s=max_camera_stream_s,
    )


def main(argv: list[str] | None = None) -> int:
    """Run the console server from command line arguments."""
    parser = argparse.ArgumentParser(description="VisionCore console server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8772)
    parser.add_argument("--allow-no-auth", action="store_true")
    args = parser.parse_args(argv)

    token = os.environ.get("VISIONCORE_CONSOLE_TOKEN")
    if not token and not args.allow_no_auth:
        print(
            "VISIONCORE_CONSOLE_TOKEN is required unless --allow-no-auth is specified",
            file=sys.stderr,
        )
        return 2

    ai_responder = AmdChatResponder.from_env()
    if ai_responder is not None:
        print(f"AI reply on: AMD {ai_responder.model} via {ai_responder.base_url}",
              file=sys.stderr)
    win_client = _executor.WinAgentClient.from_env() if _executor else None
    if win_client is not None:
        print(f"Executor on: win-agent {win_client.base_url}", file=sys.stderr)
    server = make_server(
        host=args.host,
        port=args.port,
        ai_responder=ai_responder,
        win_client=win_client,
        token=token,
        allow_no_auth=args.allow_no_auth,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
