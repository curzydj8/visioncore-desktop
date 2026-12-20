"""VisionCore Windows agent and UI Automation skeleton.

The UIA control patterns and tree walk follow Microsoft UI Automation
documentation and the public APIs of uiautomation and pywinauto. No code was
copied. The HTTP contract mirrors VisionCore middle.py on port 8770.

NOT verified on real Windows.
"""

from __future__ import annotations

import argparse
import hmac
import http.server
import json
import os
import platform
import sys
import threading
import time
import urllib.parse
from typing import Any


VERSION = "0.1.0"
AGENT_NAME = "visioncore-win-agent"
ALLOWED_PATTERNS = {
    "invoke",
    "value",
    "toggle",
    "selection_item",
    "expand_collapse",
    "scroll",
    "text",
    "range_value",
}
_REQUIRED_ELEMENT_KEYS = {
    "id",
    "name",
    "control_type",
    "bbox",
    "enabled",
    "patterns",
    "focused",
    "offscreen",
    "depth",
    "parent_id",
    "source",
    "confidence",
}


def validate_element(el: Any) -> list[str]:
    """Return schema errors for one element."""
    errors: list[str] = []
    if not isinstance(el, dict):
        return ["element must be a dict"]

    missing = sorted(_REQUIRED_ELEMENT_KEYS - set(el))
    if missing:
        errors.append("missing keys: " + ", ".join(missing))

    if not isinstance(el.get("id"), str):
        errors.append("id must be a string")
    if not isinstance(el.get("name"), str):
        errors.append("name must be a string")
    if not isinstance(el.get("control_type"), str):
        errors.append("control_type must be a string")

    bbox = el.get("bbox")
    if (
        not isinstance(bbox, list)
        or len(bbox) != 4
        or any(type(v) is not int for v in bbox)
    ):
        errors.append("bbox must be a list of four integers")
    elif bbox[2] < bbox[0] or bbox[3] < bbox[1]:
        errors.append("bbox must have x1 >= x0 and y1 >= y0")

    for key in ("enabled", "focused", "offscreen"):
        if key in el and type(el[key]) is not bool:
            errors.append(f"{key} must be a bool")

    patterns = el.get("patterns")
    if not isinstance(patterns, list) or any(
        not isinstance(p, str) for p in patterns
    ):
        errors.append("patterns must be a list of strings")
    elif any(p not in ALLOWED_PATTERNS for p in patterns):
        errors.append("patterns contains an unsupported pattern")

    if type(el.get("depth")) is not int or el.get("depth", -1) < 0:
        errors.append("depth must be a non-negative integer")

    parent_id = el.get("parent_id")
    if parent_id is not None and not isinstance(parent_id, str):
        errors.append("parent_id must be a string or None")

    if el.get("source") not in ("uia", "mock"):
        errors.append('source must be "uia" or "mock"')

    confidence = el.get("confidence")
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.0 <= confidence <= 1.0
    ):
        errors.append("confidence must be a number from 0.0 to 1.0")

    if "value" in el and not isinstance(el["value"], str):
        errors.append("value must be a string when present")

    return errors


def validate_snapshot(payload: Any) -> list[str]:
    """Return schema and parent-order errors for an element list or payload."""
    elements = payload.get("elements") if isinstance(payload, dict) else payload
    if not isinstance(elements, list):
        return ["snapshot must be a list or an object with an elements list"]

    errors: list[str] = []
    seen: set[str] = set()
    for index, element in enumerate(elements):
        item_errors = validate_element(element)
        errors.extend(f"elements[{index}]: {error}" for error in item_errors)
        if not isinstance(element, dict):
            continue

        element_id = element.get("id")
        if isinstance(element_id, str):
            if element_id in seen:
                errors.append(f"elements[{index}]: duplicate id {element_id!r}")
            seen.add(element_id)

        parent_id = element.get("parent_id")
        if parent_id is not None and parent_id not in seen:
            errors.append(
                f"elements[{index}]: parent_id {parent_id!r} "
                "does not refer to an earlier element"
            )
    return errors


def _element(
    element_id: str,
    name: str,
    control_type: str,
    bbox: list[int],
    *,
    enabled: bool = True,
    patterns: list[str] | None = None,
    focused: bool = False,
    offscreen: bool = False,
    depth: int = 0,
    parent_id: str | None = None,
    source: str = "mock",
    confidence: float = 1.0,
    value: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": element_id,
        "name": name,
        "control_type": control_type,
        "bbox": bbox,
        "enabled": enabled,
        "patterns": list(patterns or []),
        "focused": focused,
        "offscreen": offscreen,
        "depth": depth,
        "parent_id": parent_id,
        "source": source,
        "confidence": confidence,
    }
    if value is not None:
        result["value"] = value
    return result


class MockBackend:
    """Deterministic meeting-like UIA tree for development and tests."""

    backend_name = "mock"

    def __init__(self) -> None:
        self.actions: list[dict[str, Any]] = []
        self._values: dict[str, str] = {"0/2/1": ""}
        self._lock = threading.RLock()
        self._tree = [
            _element("0", "Meeting", "window", [0, 0, 1000, 700]),
            _element(
                "0/0",
                "Title bar",
                "pane",
                [0, 0, 1000, 40],
                depth=1,
                parent_id="0",
            ),
            _element(
                "0/1",
                "Mute",
                "button",
                [20, 60, 120, 100],
                patterns=["invoke", "toggle"],
                depth=1,
                parent_id="0",
            ),
            _element(
                "0/2",
                "Chat input area",
                "pane",
                [20, 120, 500, 500],
                depth=1,
                parent_id="0",
            ),
            _element(
                "0/2/0",
                "Chat",
                "text",
                [30, 130, 470, 170],
                patterns=["text"],
                depth=2,
                parent_id="0/2",
            ),
            _element(
                "0/2/1",
                "Chat input",
                "edit",
                [30, 420, 470, 470],
                patterns=["value", "text"],
                depth=2,
                parent_id="0/2",
                value="",
            ),
            _element(
                "0/3",
                "Raise hand",
                "button",
                [140, 60, 260, 100],
                patterns=["invoke"],
                depth=1,
                parent_id="0",
            ),
            _element(
                "0/4",
                "Members",
                "list",
                [520, 100, 850, 400],
                patterns=["selection_item"],
                depth=1,
                parent_id="0",
            ),
            _element(
                "0/4/0",
                "Avery Chen",
                "listitem",
                [530, 120, 830, 165],
                patterns=["selection_item"],
                depth=2,
                parent_id="0/4",
            ),
            _element(
                "0/4/1",
                "Jordan Lee",
                "listitem",
                [530, 175, 830, 220],
                patterns=["selection_item"],
                depth=2,
                parent_id="0/4",
            ),
            _element(
                "0/4/2",
                "Morgan Diaz",
                "listitem",
                [530, 230, 830, 275],
                patterns=["selection_item"],
                depth=2,
                parent_id="0/4",
            ),
            _element(
                "0/5",
                "Recording unavailable",
                "button",
                [20, 540, 180, 580],
                enabled=False,
                patterns=["invoke"],
                depth=1,
                parent_id="0",
            ),
            _element(
                "0/6",
                "More options",
                "button",
                [900, 900, 980, 950],
                patterns=["invoke"],
                offscreen=True,
                depth=1,
                parent_id="0",
            ),
        ]

    def elements(self, max_depth: int = 8, max_elements: int = 800) -> list[dict]:
        max_depth = max(0, int(max_depth))
        max_elements = max(0, int(max_elements))
        with self._lock:
            result = []
            for item in self._tree:
                if item["depth"] <= max_depth and len(result) < max_elements:
                    copied = dict(item)
                    if item["id"] in self._values:
                        copied["value"] = self._values[item["id"]]
                    result.append(copied)
            return result

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "agent": AGENT_NAME,
            "version": VERSION,
            "backend": self.backend_name,
            "platform": platform.system().lower(),
            "elements_cached": len(self._tree),
        }

    def act(self, action: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(action, dict):
            return {"ok": False, "error": "action must be an object"}
        kind = action.get("kind")
        with self._lock:
            if kind == "click":
                element_id = action.get("element_id")
                if element_id is not None:
                    target = next(
                        (item for item in self._tree if item["id"] == element_id),
                        None,
                    )
                    if target is None:
                        return {"ok": False, "error": "stale_element_id"}
                    if not target["enabled"]:
                        return {"ok": False, "error": "element_disabled"}
                    if target["offscreen"]:
                        return {"ok": False, "error": "element_offscreen"}
                    recorded = {"kind": "click", "element_id": element_id}
                else:
                    x, y = action.get("x"), action.get("y")
                    if type(x) is not int or type(y) is not int:
                        return {"ok": False, "error": "click requires element_id or integer x/y"}
                    recorded = {"kind": "click", "x": x, "y": y}
                self.actions.append(dict(recorded))
                return {"ok": True, **recorded}

            if kind == "type":
                element_id = action.get("element_id")
                text = action.get("text")
                target = next(
                    (item for item in self._tree if item["id"] == element_id),
                    None,
                )
                if target is None:
                    return {"ok": False, "error": "stale_element_id"}
                if not target["enabled"]:
                    return {"ok": False, "error": "element_disabled"}
                if not isinstance(text, str):
                    return {"ok": False, "error": "text must be a string"}
                if not ({"value", "text"} & set(target["patterns"])):
                    return {"ok": False, "error": "element_not_text_entry"}
                self._values[element_id] = self._values.get(element_id, "") + text
                recorded = {"kind": "type", "element_id": element_id, "text": text}
                self.actions.append(dict(recorded))
                return {"ok": True, **recorded}

            if kind == "key":
                key = action.get("key")
                if not isinstance(key, str) or not key:
                    return {"ok": False, "error": "key must be a non-empty string"}
                recorded = {"kind": "key", "key": key}
                self.actions.append(dict(recorded))
                return {"ok": True, **recorded}

            return {"ok": False, "error": "unknown_kind"}


class UiaBackend:
    """Windows UIA backend. NOT verified on real Windows."""

    backend_name = "uia"

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("UiaBackend requires Windows (win32)")
        self._lock = threading.RLock()
        self._cache: dict[str, Any] = {}
        self._framework = ""
        try:
            import uiautomation as automation  # type: ignore[import-not-found]

            self._automation = automation
            self._framework = "uiautomation"
        except ImportError:
            try:
                from pywinauto import Desktop  # type: ignore[import-not-found]
                from pywinauto.keyboard import send_keys  # type: ignore[import-not-found]

                self._Desktop = Desktop
                self._send_keys = send_keys
                self._framework = "pywinauto"
            except ImportError as exc:
                raise RuntimeError(
                    "UiaBackend requires either uiautomation or pywinauto"
                ) from exc

    @staticmethod
    def _safe(obj: Any, name: str, default: Any = None) -> Any:
        try:
            value = getattr(obj, name)
            return value() if callable(value) else value
        except Exception:
            return default

    @staticmethod
    def _bbox(raw: Any) -> list[int]:
        try:
            if isinstance(raw, (tuple, list)) and len(raw) == 4:
                return [int(v) for v in raw]
            return [
                int(raw.left),
                int(raw.top),
                int(raw.right),
                int(raw.bottom),
            ]
        except Exception:
            return [0, 0, 0, 0]

    def _uia_children(self, control: Any) -> list[Any]:
        try:
            children = control.GetChildren()
            return list(children or [])
        except Exception:
            return []

    def _uia_walk(self, max_depth: int, max_elements: int) -> list[dict]:
        root = self._automation.GetRootControl()
        output: list[dict] = []
        cache: dict[str, Any] = {}

        def visit(control: Any, element_id: str, depth: int, parent_id: str | None) -> None:
            if depth > max_depth or len(output) >= max_elements:
                return
            name = str(self._safe(control, "Name", "") or "")
            type_name = str(self._safe(control, "ControlTypeName", "control") or "control")
            control_type = type_name[:-7] if type_name.endswith("Control") else type_name
            rect = self._bbox(self._safe(control, "BoundingRectangle", None))
            enabled = bool(self._safe(control, "IsEnabled", True))
            focused = bool(self._safe(control, "HasKeyboardFocus", False))
            offscreen = bool(self._safe(control, "IsOffscreen", False))
            patterns: list[str] = []
            pattern_names = {
                "Invoke": "invoke",
                "Value": "value",
                "Toggle": "toggle",
                "SelectionItem": "selection_item",
                "ExpandCollapse": "expand_collapse",
                "Scroll": "scroll",
                "Text": "text",
                "RangeValue": "range_value",
            }
            for method, pattern_name in pattern_names.items():
                try:
                    getter = getattr(control, f"Get{method}Pattern")
                    if getter() is not None:
                        patterns.append(pattern_name)
                except Exception:
                    pass
            entry = _element(
                element_id,
                name,
                control_type.lower(),
                rect,
                enabled=enabled,
                patterns=patterns,
                focused=focused,
                offscreen=offscreen,
                depth=depth,
                parent_id=parent_id,
                source="uia",
                confidence=1.0,
            )
            try:
                value_pattern = control.GetValuePattern()
                if value_pattern is not None:
                    entry["value"] = str(getattr(value_pattern, "Value", "") or "")
            except Exception:
                pass
            output.append(entry)
            cache[element_id] = control
            if depth < max_depth:
                for index, child in enumerate(self._uia_children(control)):
                    if len(output) >= max_elements:
                        break
                    visit(child, f"{element_id}/{index}", depth + 1, element_id)

        visit(root, "0", 0, None)
        with self._lock:
            self._cache = cache
        return output

    def _pywinauto_walk(self, max_depth: int, max_elements: int) -> list[dict]:
        root = self._Desktop(backend="uia").get_desktop()
        output: list[dict] = []
        cache: dict[str, Any] = {}

        def visit(wrapper: Any, element_id: str, depth: int, parent_id: str | None) -> None:
            if depth > max_depth or len(output) >= max_elements:
                return
            info = wrapper.element_info
            type_name = str(getattr(info, "control_type", "control") or "control")
            control_type = type_name[:-7] if type_name.endswith("Control") else type_name
            rect = self._bbox(self._safe(wrapper, "rectangle", None))
            patterns: list[str] = []
            for method, pat in (
                ("iface_invoke", "invoke"),
                ("iface_value", "value"),
                ("iface_toggle", "toggle"),
                ("iface_selection_item", "selection_item"),
                ("iface_expand_collapse", "expand_collapse"),
                ("iface_scroll", "scroll"),
                ("iface_text", "text"),
                ("iface_range_value", "range_value"),
            ):
                try:
                    if getattr(wrapper, method)() is not None:
                        patterns.append(pat)
                except Exception:
                    pass
            output.append(
                _element(
                    element_id,
                    str(getattr(info, "name", "") or ""),
                    control_type.lower(),
                    rect,
                    enabled=bool(self._safe(wrapper, "is_enabled", True)),
                    patterns=patterns,
                    focused=bool(self._safe(wrapper, "has_keyboard_focus", False)),
                    offscreen=False,
                    depth=depth,
                    parent_id=parent_id,
                    source="uia",
                )
            )
            cache[element_id] = wrapper
            if depth < max_depth:
                try:
                    children = wrapper.children()
                except Exception:
                    children = []
                for index, child in enumerate(children):
                    if len(output) >= max_elements:
                        break
                    visit(child, f"{element_id}/{index}", depth + 1, element_id)

        visit(root, "0", 0, None)
        with self._lock:
            self._cache = cache
        return output

    def elements(self, max_depth: int = 8, max_elements: int = 800) -> list[dict]:
        max_depth = max(0, int(max_depth))
        max_elements = max(0, int(max_elements))
        if self._framework == "uiautomation":
            return self._uia_walk(max_depth, max_elements)
        return self._pywinauto_walk(max_depth, max_elements)

    def health(self) -> dict[str, Any]:
        with self._lock:
            count = len(self._cache)
        return {
            "ok": True,
            "agent": AGENT_NAME,
            "version": VERSION,
            "backend": self.backend_name,
            "platform": platform.system().lower(),
            "elements_cached": count,
        }

    def _send_key(self, key: str) -> None:
        if self._framework == "uiautomation":
            self._automation.SendKeys(key)
        else:
            self._send_keys(key)

    def act(self, action: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(action, dict):
            return {"ok": False, "error": "action must be an object"}
        kind = action.get("kind")
        try:
            if kind == "key":
                key = action.get("key")
                if not isinstance(key, str) or not key:
                    return {"ok": False, "error": "key must be a non-empty string"}
                key_map = {
                    "Enter": "{ENTER}",
                    "Escape": "{ESC}",
                    "Tab": "{TAB}",
                    "space": " ",
                }
                self._send_key(key_map.get(key, key))
                return {"ok": True, "kind": "key", "key": key}

            element_id = action.get("element_id")
            control = None
            if element_id is not None:
                with self._lock:
                    control = self._cache.get(element_id)
                if control is None:
                    return {"ok": False, "error": "stale_element_id"}

            if kind == "click":
                if control is not None:
                    if self._framework == "uiautomation":
                        try:
                            pattern = control.GetInvokePattern()
                        except Exception:
                            pattern = None
                        if pattern is not None:
                            pattern.Invoke()
                        else:
                            rect = self._bbox(self._safe(control, "BoundingRectangle", None))
                            self._automation.Click((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
                    else:
                        try:
                            control.iface_invoke().Invoke()
                        except Exception:
                            control.click_input()
                    return {"ok": True, "kind": "click", "element_id": element_id}

                x, y = action.get("x"), action.get("y")
                if type(x) is not int or type(y) is not int:
                    return {"ok": False, "error": "click requires element_id or integer x/y"}
                if self._framework == "uiautomation":
                    self._automation.Click(x, y)
                else:
                    self._send_key(f"{{CLICK {x} {y}}}")
                return {"ok": True, "kind": "click", "x": x, "y": y}

            if kind == "type":
                text = action.get("text")
                if control is None:
                    return {"ok": False, "error": "element_id is required"}
                if not isinstance(text, str):
                    return {"ok": False, "error": "text must be a string"}
                if self._framework == "uiautomation":
                    try:
                        pattern = control.GetValuePattern()
                    except Exception:
                        pattern = None
                    if pattern is not None:
                        pattern.SetValue(text)
                    else:
                        control.SetFocus()
                        self._automation.SendKeys(text)
                else:
                    try:
                        control.iface_value().SetValue(text)
                    except Exception:
                        control.set_focus()
                        control.type_keys(text, with_spaces=True)
                return {"ok": True, "kind": "type", "element_id": element_id, "text": text}

            return {"ok": False, "error": "unknown_kind"}
        except Exception as exc:
            return {"ok": False, "error": f"uia_action_failed: {exc}"}


def make_handler(backend: Any) -> type[http.server.BaseHTTPRequestHandler]:
    started = time.time()
    token = os.environ.get("VISIONCORE_WIN_TOKEN")

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "VisionCoreWinAgent/0.1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            if not token:
                return True
            supplied = self.headers.get("Authorization", "")
            expected = "Bearer " + token
            return hmac.compare_digest(supplied.encode(), expected.encode())

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/health":
                result = backend.health()
                result.update(
                    {
                        "ok": True,
                        "agent": AGENT_NAME,
                        "version": VERSION,
                        "backend": backend.backend_name,
                        "platform": platform.system().lower(),
                        "elements_cached": result.get("elements_cached", 0),
                        "started": started,
                    }
                )
                self._json(200, result)
                return
            if parsed.path == "/elements":
                if not self._authorized():
                    self._json(401, {"ok": False, "error": "unauthorized"})
                    return
                params = urllib.parse.parse_qs(parsed.query)
                try:
                    max_elements = int(params.get("max", ["800"])[0])
                    max_depth = int(params.get("depth", ["8"])[0])
                    if max_elements < 0 or max_depth < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    self._json(400, {"ok": False, "error": "max and depth must be non-negative integers"})
                    return
                began = time.monotonic()
                elements = backend.elements(max_depth=max_depth, max_elements=max_elements)
                elapsed = time.monotonic() - began
                self._json(
                    200,
                    {
                        "ok": True,
                        "source": "mock" if backend.backend_name == "mock" else "uia",
                        "count": len(elements),
                        "elements": elements,
                        "truncated": len(elements) >= max_elements,
                        "elapsed_s": elapsed,
                    },
                )
                return
            self._json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/act":
                self._json(404, {"ok": False, "error": "not_found"})
                return
            if not self._authorized():
                self._json(401, {"ok": False, "error": "unauthorized"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("JSON body must be an object")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
                self._json(400, {"ok": False, "error": f"malformed_json: {exc}"})
                return
            began = time.monotonic()
            result = backend.act(body)
            result = dict(result)
            result["elapsed_s"] = time.monotonic() - began
            self._json(200, result)

    return Handler


def serve(backend: Any, host: str = "127.0.0.1", port: int = 8771) -> None:
    """Serve the agent HTTP API until interrupted."""
    server = http.server.ThreadingHTTPServer((host, port), make_handler(backend))
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="VisionCore Windows UIA agent")
    parser.add_argument("--mock", action="store_true", help="use deterministic mock backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8771)
    args = parser.parse_args(argv)

    if args.mock:
        backend: Any = MockBackend()
    elif sys.platform == "win32":
        backend = UiaBackend()
    else:
        print(
            "WARNING: non-Windows platform; using mock backend. "
            "Pass --mock to silence this warning.",
            file=sys.stderr,
        )
        backend = MockBackend()

    serve(backend, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
