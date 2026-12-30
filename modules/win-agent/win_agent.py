"""VisionCore Windows agent and UI Automation skeleton.

The UIA control patterns and tree walk follow Microsoft UI Automation
documentation and the public APIs of uiautomation and pywinauto. No code was
copied. The HTTP contract mirrors VisionCore middle.py on port 8770.

Base agent verified on real Windows guest 2026-12-20 (see README).
P0 upgrade 2026-12-21: per-window scoped query (``/windows``, ``/find``,
``/elements?window=``), snapshot ids + ElementRef on every element,
ref-based act with pre-execution resolve (ambiguous/gone never execute),
expect-based post-action verification (executed != verified; an
unverified expectation makes ``ok`` False), and ``/input-state``.
Resolve/verify logic is embedded here on purpose: this file must stay
deployable to the Windows guest as a single file. The P0 additions are
mock-tested only; NOT yet verified on real Windows.

P0 fix round 2026-12-21 (review-20261221-p0.md): UIA public operations
serialized on an RLock; direct element_id acts require a snapshot_id
matching the current cache version (bare x,y/key marked
unverified_path); element_appears/element_gone check the before
snapshot; bbox disambiguation capped at 100px by default; non-loopback
bind without token refuses to start; POST body size capped.

P0 round 2026-12-30 (优化方案 P0-2/3/4): drag action (press-move-
release trajectory), modifier key combos (``ctrl+s`` parsed and
converted to SendKeys syntax -- the old path sent the literal string),
0-1000 normalized coordinate contract (``coord="norm1000"`` +
screen_width/height, single conversion point), ``pixel_color``
expectation for colour-change verification, and screen/DPI info in
/health.  Mock-tested only; real-Windows verification pending
(ai machine boot 2026-12-30 evening).
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hmac
import http.server
import ipaddress
import json
import math
import os
import platform
import sys
import threading
import time
import urllib.parse
import uuid
from typing import Any, Iterator


VERSION = "0.3.0"
AGENT_NAME = "visioncore-win-agent"
# Bbox disambiguation among same-name candidates must stay local: a
# unique-nearest candidate farther than this from the ref centre is
# ambiguous, never relocated (same 100px magnitude as element_ref).
DEFAULT_MAX_BBOX_DISTANCE_PX = 100.0
# Hard cap on POST /act bodies; act JSON is small (type text included).
MAX_REQUEST_BODY_BYTES = 1024 * 1024

# --- P0-3 coordinate contract -------------------------------------------
# All cross-layer coordinates are 0-1000 normalized (OS-Atlas style)
# plus the physical screen size they were normalized against.  The
# single conversion point is norm_to_pixel(); backends only ever see
# physical pixels.  DPI scaling is handled by the agent process being
# DPI-aware (see _screen_info) so UIA rects and click pixels share one
# physical-pixel space at 100%/125%/150%.
COORD_NORM_MAX = 1000


def norm_to_pixel(nx: Any, ny: Any, width: Any, height: Any) -> tuple[int, int]:
    """Convert 0-1000 normalized coords to physical pixels.

    Raises ValueError on anything out of contract (non-numeric,
    outside 0..1000, non-positive screen size) -- never guesses.
    """
    for value, name in ((nx, "x"), (ny, "y")):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"norm {name} must be a number, got {value!r}")
        if not 0 <= value <= COORD_NORM_MAX:
            raise ValueError(f"norm {name}={value} outside 0..{COORD_NORM_MAX}")
    for value, name in ((width, "screen_width"), (height, "screen_height")):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive int, got {value!r}")
    return (
        round(nx / COORD_NORM_MAX * (width - 1)),
        round(ny / COORD_NORM_MAX * (height - 1)),
    )


def pixel_to_norm(x: int, y: int, width: int, height: int) -> tuple[float, float]:
    """Inverse of norm_to_pixel (for reporting element centres)."""
    if width <= 1 or height <= 1:
        raise ValueError("screen size must exceed 1px per axis")
    return (x / (width - 1) * COORD_NORM_MAX, y / (height - 1) * COORD_NORM_MAX)


def _resolve_norm_coords(action: dict) -> dict:
    """Return a copy with norm1000 coords converted to physical pixels.

    Applies to click x/y and drag x1/y1/x2/y2.  No-op unless
    action["coord"] == "norm1000".  Raises ValueError on bad input.
    """
    if action.get("coord") != "norm1000":
        return action
    width, height = action.get("screen_width"), action.get("screen_height")
    out = dict(action)
    if "x" in out or "y" in out:
        out["x"], out["y"] = norm_to_pixel(out.get("x"), out.get("y"), width, height)
    if any(k in out for k in ("x1", "y1", "x2", "y2")):
        out["x1"], out["y1"] = norm_to_pixel(out.get("x1"), out.get("y1"), width, height)
        out["x2"], out["y2"] = norm_to_pixel(out.get("x2"), out.get("y2"), width, height)
    out["coord"] = "pixel"
    out["norm_screen"] = {"width": width, "height": height}
    return out


# --- P0-2 modifier key combos -------------------------------------------
# The 2026-12-21 paint run found Ctrl combos silently ineffective: the
# old key path sent the literal string ("ctrl+s") to SendKeys, which
# types those characters instead of holding Ctrl.  Combos are now
# parsed, validated, and converted to SendKeys syntax (^ % +).
_KEY_MODIFIERS = {"ctrl": "ctrl", "control": "ctrl", "alt": "alt",
                  "shift": "shift", "win": "win", "meta": "win", "super": "win"}
_SPECIAL_KEYS = {
    "enter": "{ENTER}", "return": "{ENTER}", "esc": "{ESC}",
    "escape": "{ESC}", "tab": "{TAB}", "space": " ", "backspace": "{BACKSPACE}",
    "delete": "{DELETE}", "del": "{DELETE}", "insert": "{INSERT}",
    "home": "{HOME}", "end": "{END}", "pageup": "{PGUP}", "pagedown": "{PGDN}",
    "up": "{UP}", "down": "{DOWN}", "left": "{LEFT}", "right": "{RIGHT}",
    **{f"f{i}": "{F%d}" % i for i in range(1, 13)},
}


def parse_key_combo(spec: Any) -> dict[str, Any]:
    """Parse 'ctrl+shift+t' / 'alt+f4' / 'Enter' into modifiers+key.

    Raises ValueError for empty specs, unknown modifiers/keys, or a
    modifier with no key.  A bare '+' key is written 'plus'.
    """
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("key must be a non-empty string")
    parts = [part.strip().lower() for part in spec.split("+")]
    if any(not part for part in parts):
        raise ValueError(f"malformed key combo: {spec!r}")
    modifiers: list[str] = []
    for part in parts[:-1]:
        modifier = _KEY_MODIFIERS.get(part)
        if modifier is None:
            raise ValueError(f"unknown modifier {part!r} in key combo {spec!r}")
        if modifier not in modifiers:
            modifiers.append(modifier)
    key = parts[-1]
    if key in _KEY_MODIFIERS:
        raise ValueError(f"key combo {spec!r} has no non-modifier key")
    if key == "plus":
        key = "+"
    elif len(key) > 1 and key not in _SPECIAL_KEYS:
        raise ValueError(f"unknown key {key!r} in key combo {spec!r}")
    return {"modifiers": modifiers, "key": key}


# The two SendKeys dialects differ and mixing them silently types
# literal characters (real-guest finding 2026-12-30: "^s" in
# uiautomation typed "^s" into Notepad instead of Ctrl+S).
#   uiautomation: {Ctrl}s, {Ctrl}{Shift}t, {Alt}{F4}, {BACK}, {PAGEUP}
#   pywinauto:    ^s, ^+t, %{F4}, {BACKSPACE}, {PGUP}
_UIA_SPECIAL_KEYS = {
    **_SPECIAL_KEYS,
    "backspace": "{BACK}", "pageup": "{PAGEUP}", "pagedown": "{PAGEDOWN}",
    "space": "{SPACE}",
}


def key_combo_to_sendkeys(parsed: dict[str, Any], dialect: str = "uiautomation") -> str:
    """Convert parse_key_combo output to the backend's SendKeys dialect."""
    if "win" in parsed["modifiers"]:
        if dialect == "uiautomation":
            prefix = "".join(
                {"ctrl": "{Ctrl}", "alt": "{Alt}", "shift": "{Shift}",
                 "win": "{Win}"}[m]
                for m in parsed["modifiers"]
            )
            key = parsed["key"]
            body = _UIA_SPECIAL_KEYS.get(key, key)
            return prefix + body
        raise ValueError("win modifier not supported via pywinauto SendKeys")
    key = parsed["key"]
    if dialect == "uiautomation":
        prefix = "".join(
            {"ctrl": "{Ctrl}", "alt": "{Alt}", "shift": "{Shift}"}[m]
            for m in parsed["modifiers"]
        )
        return prefix + _UIA_SPECIAL_KEYS.get(key, key)
    prefix = "".join(
        {"ctrl": "^", "alt": "%", "shift": "+"}[m] for m in parsed["modifiers"]
    )
    if key in _SPECIAL_KEYS:
        body = _SPECIAL_KEYS[key]
    elif key in "+^%~(){}[]":
        body = "{%s}" % key  # SendKeys metacharacters must be braced
    else:
        body = key
    return prefix + body


def key_spec_to_sendkeys(spec: Any, dialect: str = "uiautomation") -> tuple[str, list[str]]:
    """Resolve a /act key spec to SendKeys syntax + modifiers.

    Two dialects reach this agent: combo syntax (``ctrl+s``,
    ``alt+f4``) and the console executor's raw SendKeys syntax
    (``{ENTER}``, ``{LWIN}r``, ``notepad{ENTER}``).  A spec containing
    braces is already SendKeys and passes through (balanced braces
    required); anything else is parsed as a combo, so ``ctrl+s`` can
    never again be typed literally.
    """
    if isinstance(spec, str) and "{" in spec:
        depth = 0
        for char in spec:
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth < 0:
                    break
        if depth != 0 or not spec.strip():
            raise ValueError(f"malformed SendKeys spec: {spec!r}")
        return spec, []
    parsed = parse_key_combo(spec)
    return key_combo_to_sendkeys(parsed, dialect), parsed["modifiers"]


def drag_trajectory(
    x1: int, y1: int, x2: int, y2: int, steps: int = 20
) -> list[tuple[int, int]]:
    """Linear press-move-release waypoints, endpoints inclusive.

    steps is clamped to 2..200; the paint task's dense-click strokes
    (660 clicks) become one drag with ~20 waypoints.
    """
    steps = max(2, min(200, int(steps)))
    return [
        (
            round(x1 + (x2 - x1) * i / (steps - 1)),
            round(y1 + (y2 - y1) * i / (steps - 1)),
        )
        for i in range(steps)
    ]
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

    if "automation_id" in el and el["automation_id"] is not None and not isinstance(
        el["automation_id"], str
    ):
        errors.append("automation_id must be a string or None when present")

    if "ref" in el:
        ref = el["ref"]
        if not isinstance(ref, dict):
            errors.append("ref must be a dict when present")
        else:
            for key in (
                "snapshot_id",
                "element_id",
                "window_name",
                "control_type",
                "name",
            ):
                if not isinstance(ref.get(key), str):
                    errors.append(f"ref.{key} must be a string")
            if ref.get("automation_id") is not None and not isinstance(
                ref.get("automation_id"), str
            ):
                errors.append("ref.automation_id must be a string or None")
            ref_bbox = ref.get("bbox")
            if (
                not isinstance(ref_bbox, list)
                or len(ref_bbox) != 4
                or any(type(v) is not int for v in ref_bbox)
            ):
                errors.append("ref.bbox must be a list of four integers")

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
    automation_id: str | None = None,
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
    if automation_id is not None:
        result["automation_id"] = automation_id
    return result


# ---------------------------------------------------------------------------
# ElementRef / resolve / verify (embedded; single-file deployment)
#
# ElementRef: {snapshot_id, element_id, window_name, control_type, name,
#              automation_id|null, bbox:[x0,y0,x1,y1]}
# Iron rule: executed != verified. ambiguous/gone refs never execute, and
# an expectation that is not verified makes the act result ok=False.
# ---------------------------------------------------------------------------


def _window_name_map(elements: list[dict]) -> dict[str, str]:
    """Map element id -> name of its top-level window.

    Full UIA snapshots are rooted at the desktop, so the top-level window
    is the child of the root on the element's ancestor chain. Scoped
    snapshots (and the mock tree) are rooted at window elements
    themselves. The desktop root itself maps to "".
    """
    by_id = {el.get("id"): el for el in elements if isinstance(el, dict)}
    result: dict[str, str] = {}
    for el in elements:
        if not isinstance(el, dict):
            continue
        chain: list[dict] = []
        seen: set[Any] = set()
        node: Any = el
        while isinstance(node, dict) and node.get("id") not in seen:
            seen.add(node.get("id"))
            chain.append(node)
            parent_id = node.get("parent_id")
            node = by_id.get(parent_id) if parent_id is not None else None
        root = chain[-1] if chain else el
        if root.get("control_type") == "window":
            window_name = str(root.get("name", ""))
        elif len(chain) >= 2:
            window_name = str(chain[-2].get("name", ""))
        else:
            window_name = ""
        result[el.get("id")] = window_name
    return result


def _element_window_name(el: dict, window_map: dict[str, str]) -> str:
    ref = el.get("ref")
    if isinstance(ref, dict) and isinstance(ref.get("window_name"), str):
        return ref["window_name"]
    return window_map.get(el.get("id"), "")


def attach_refs(elements: list[dict], snapshot_id: str) -> list[dict]:
    """Attach an ElementRef to every element, in place; returns the list."""
    window_map = _window_name_map(elements)
    for el in elements:
        el["ref"] = {
            "snapshot_id": snapshot_id,
            "element_id": el.get("id"),
            "window_name": window_map.get(el.get("id"), ""),
            "control_type": el.get("control_type"),
            "name": el.get("name"),
            "automation_id": el.get("automation_id"),
            "bbox": list(el.get("bbox") or [0, 0, 0, 0]),
        }
    return elements


def _valid_bbox(raw: Any) -> bool:
    return (
        isinstance(raw, list)
        and len(raw) == 4
        and all(type(v) is int for v in raw)
    )


def resolve_ref(
    ref: Any,
    elements: list[dict],
    max_bbox_distance_px: float = DEFAULT_MAX_BBOX_DISTANCE_PX,
) -> dict[str, Any]:
    """Resolve an ElementRef against a (fresh) element list.

    Returns {status: exact|relocated|ambiguous|gone, element, candidates,
    reason}. Same snapshot + id hit + name/type match = exact. Otherwise
    semantic match on (window subtree, control_type, name, automation_id
    when the ref carries one): unique = relocated, several = ambiguous
    (never guess), zero = gone. bbox is only a last-resort disambiguator
    among same-name candidates: it must have a unique nearest centre
    AND that centre must be within ``max_bbox_distance_px`` of the ref
    centre (default 100px, as in element_ref; pass a larger value only
    deliberately). A far-away unique-nearest is ambiguous, not a guess.
    """
    if not isinstance(ref, dict):
        return {
            "status": "gone",
            "element": None,
            "candidates": 0,
            "reason": "invalid_ref: ref must be an object",
        }
    name = ref.get("name")
    control_type = ref.get("control_type")
    window_name = ref.get("window_name")
    if not isinstance(name, str) or not isinstance(control_type, str):
        return {
            "status": "gone",
            "element": None,
            "candidates": 0,
            "reason": "invalid_ref: name and control_type must be strings",
        }
    window_map = _window_name_map(elements)
    scoped = [
        el
        for el in elements
        if isinstance(el, dict)
        and (
            not isinstance(window_name, str)
            or not window_name
            or _element_window_name(el, window_map) == window_name
        )
    ]

    element_id = ref.get("element_id")
    snapshot_id = ref.get("snapshot_id")
    for el in scoped:
        el_ref = el.get("ref") if isinstance(el.get("ref"), dict) else {}
        if (
            element_id is not None
            and el.get("id") == element_id
            and el.get("name") == name
            and el.get("control_type") == control_type
            and snapshot_id is not None
            and el_ref.get("snapshot_id") == snapshot_id
        ):
            return {
                "status": "exact",
                "element": el,
                "candidates": 1,
                "reason": "same snapshot, id and name/type match",
            }

    automation_id = ref.get("automation_id")
    candidates = [
        el
        for el in scoped
        if el.get("name") == name
        and el.get("control_type") == control_type
        and (automation_id is None or el.get("automation_id") == automation_id)
    ]
    if not candidates:
        return {
            "status": "gone",
            "element": None,
            "candidates": 0,
            "reason": "no element matches window/control_type/name/automation_id",
        }
    if len(candidates) == 1:
        return {
            "status": "relocated",
            "element": candidates[0],
            "candidates": 1,
            "reason": "unique semantic match in window subtree",
        }

    ref_bbox = ref.get("bbox")
    if (
        _valid_bbox(ref_bbox)
        and isinstance(max_bbox_distance_px, (int, float))
        and not isinstance(max_bbox_distance_px, bool)
        and max_bbox_distance_px >= 0
        and all(_valid_bbox(el.get("bbox")) for el in candidates)
    ):
        ref_cx = (ref_bbox[0] + ref_bbox[2]) / 2.0
        ref_cy = (ref_bbox[1] + ref_bbox[3]) / 2.0

        def centre_distance(el: dict) -> float:
            bbox = el["bbox"]
            cx = (bbox[0] + bbox[2]) / 2.0
            cy = (bbox[1] + bbox[3]) / 2.0
            return math.hypot(cx - ref_cx, cy - ref_cy)

        ranked = sorted(candidates, key=centre_distance)
        nearest = centre_distance(ranked[0])
        if nearest < centre_distance(ranked[1]) and nearest <= max_bbox_distance_px:
            return {
                "status": "relocated",
                "element": ranked[0],
                "candidates": len(candidates),
                "reason": (
                    "bbox unique-nearest disambiguation among duplicates "
                    f"({nearest:.1f}px <= {float(max_bbox_distance_px):.1f}px cap)"
                ),
            }
    return {
        "status": "ambiguous",
        "element": None,
        "candidates": len(candidates),
        "reason": (
            "multiple semantic matches and no unique bbox nearest within "
            f"{max_bbox_distance_px!r}px; refusing to guess"
        ),
    }


EXPECTATION_TYPES = {
    "value_equals",
    "value_contains",
    "element_gone",
    "element_appears",
    "focused",
    "name_equals",
    "enabled_equals",
    "pixel_color",
}


def _verify_result(verified: bool, status: str, evidence: dict) -> dict[str, Any]:
    return {"verified": verified, "status": status, "evidence": evidence}


def verify_expectation(
    before_elements: list[dict] | None,
    after_elements: list[dict],
    expectation: Any,
    pixel_sampler: Any = None,
) -> dict[str, Any]:
    """Verify one expectation against the after-action element list.

    Returns {verified, status: verified|failed|unknown, evidence}.
    Insufficient evidence is unknown with verified=False; never a
    default success.
    """
    if not isinstance(expectation, dict):
        return _verify_result(False, "unknown", {"error": "expectation must be an object"})
    kind = expectation.get("type") or expectation.get("kind")
    if kind not in EXPECTATION_TYPES:
        return _verify_result(
            False, "unknown", {"error": f"unknown expectation type: {kind!r}"}
        )

    if kind == "pixel_color":
        # Colour-change verification (paint 换色不稳, 2026-12-21): the
        # action executed but the colour never took, and no element
        # expectation could see it.  Reads one physical pixel back.
        x, y = expectation.get("x"), expectation.get("y")
        color = expectation.get("color")
        tolerance = expectation.get("tolerance", 16)
        if type(x) is not int or type(y) is not int:
            return _verify_result(
                False, "unknown", {"error": "pixel_color requires integer x/y"}
            )
        if (
            not isinstance(color, (list, tuple))
            or len(color) != 3
            or any(type(c) is not int or not 0 <= c <= 255 for c in color)
        ):
            return _verify_result(
                False, "unknown", {"error": "pixel_color requires color [r,g,b] 0..255"}
            )
        if pixel_sampler is None:
            return _verify_result(
                False, "unknown", {"error": "no pixel sampler on this backend"}
            )
        try:
            actual = pixel_sampler(x, y)
        except Exception as exc:
            return _verify_result(
                False, "unknown", {"error": f"pixel sample failed: {exc}"}
            )
        if actual is None:
            return _verify_result(
                False, "unknown", {"error": f"no pixel at ({x},{y})"}
            )
        diff = max(abs(int(a) - int(c)) for a, c in zip(actual, color))
        ok = diff <= tolerance
        return _verify_result(
            ok,
            "verified" if ok else "failed",
            {"x": x, "y": y, "expected": list(color),
             "actual": list(actual), "max_channel_diff": diff,
             "tolerance": tolerance},
        )

    if kind == "element_appears":
        name = expectation.get("name")
        if not isinstance(name, str):
            return _verify_result(
                False, "unknown", {"error": "element_appears requires a name string"}
            )
        control_type = expectation.get("control_type")
        window_name = expectation.get("window_name") or expectation.get("window")

        def _matches(elements: list[dict]) -> list[dict]:
            window_map = _window_name_map(elements)
            return [
                el
                for el in elements
                if isinstance(el, dict)
                and el.get("name") == name
                and (control_type is None or el.get("control_type") == control_type)
                and (
                    not window_name
                    or str(window_name).lower()
                    in _element_window_name(el, window_map).lower()
                )
            ]

        matches = _matches(after_elements)
        # "Appears" is a transition claim: without a before snapshot,
        # or with the element already present before, presence after
        # proves nothing about the action.
        if before_elements is None:
            return _verify_result(
                False,
                "unknown",
                {
                    "name": name,
                    "control_type": control_type,
                    "matches": len(matches),
                    "matched_ids": [el.get("id") for el in matches],
                    "error": "element_appears requires a before snapshot",
                },
            )
        before_matches = _matches(before_elements)
        evidence = {
            "name": name,
            "control_type": control_type,
            "before_matches": len(before_matches),
            "before_matched_ids": [el.get("id") for el in before_matches],
            "matches": len(matches),
            "matched_ids": [el.get("id") for el in matches],
        }
        if len(before_matches) > 1 or len(matches) > 1:
            evidence["error"] = "multiple matching elements; identity ambiguous"
            return _verify_result(False, "unknown", evidence)
        if not matches:
            return _verify_result(False, "failed", evidence)
        if before_matches:
            evidence["error"] = "matching element was already present before"
            return _verify_result(False, "failed", evidence)
        return _verify_result(True, "verified", evidence)

    ref = expectation.get("ref")
    element_id = expectation.get("element_id")
    if isinstance(ref, dict):
        resolution = resolve_ref(ref, after_elements)
    elif isinstance(element_id, str):
        found = next(
            (el for el in after_elements if isinstance(el, dict) and el.get("id") == element_id),
            None,
        )
        resolution = {
            "status": "exact" if found is not None else "gone",
            "element": found,
            "candidates": 1 if found is not None else 0,
            "reason": "element_id lookup in after snapshot",
        }
    else:
        return _verify_result(
            False, "unknown", {"error": "expectation requires ref or element_id"}
        )

    evidence: dict[str, Any] = {
        "resolution_status": resolution["status"],
        "candidates": resolution["candidates"],
        "reason": resolution["reason"],
    }

    if kind == "element_gone":
        # "Gone" is a transition claim: it only verifies if the target
        # was uniquely present before and is absent after.  A target
        # that never existed (or cannot be uniquely resolved before)
        # is unknown, never verified.
        if before_elements is None:
            evidence["before_present"] = None
            evidence["error"] = "element_gone requires a before snapshot"
            return _verify_result(False, "unknown", evidence)
        if isinstance(ref, dict):
            before_resolution = resolve_ref(ref, before_elements)
            evidence["before_resolution_status"] = before_resolution["status"]
            evidence["before_candidates"] = before_resolution["candidates"]
            before_present = before_resolution["status"] in ("exact", "relocated")
            before_ambiguous = before_resolution["status"] == "ambiguous"
        else:
            before_ids = [
                el
                for el in before_elements
                if isinstance(el, dict) and el.get("id") == element_id
            ]
            evidence["before_candidates"] = len(before_ids)
            before_present = len(before_ids) == 1
            before_ambiguous = len(before_ids) > 1
        evidence["before_present"] = before_present
        if before_ambiguous:
            evidence["error"] = "target was ambiguous in the before snapshot"
            return _verify_result(False, "unknown", evidence)
        if not before_present:
            evidence["error"] = "target was not present before; cannot verify it is gone"
            return _verify_result(False, "unknown", evidence)
        if resolution["status"] == "gone":
            return _verify_result(True, "verified", evidence)
        if resolution["status"] == "ambiguous":
            return _verify_result(False, "unknown", evidence)
        evidence["element_id"] = resolution["element"].get("id")
        return _verify_result(False, "failed", evidence)

    if resolution["status"] == "ambiguous":
        return _verify_result(False, "unknown", evidence)
    if resolution["status"] == "gone" or resolution["element"] is None:
        return _verify_result(False, "failed", evidence)

    element = resolution["element"]
    evidence["element_id"] = element.get("id")

    if kind in ("value_equals", "value_contains"):
        text = expectation.get("text")
        if not isinstance(text, str):
            return _verify_result(
                False, "unknown", {**evidence, "error": "text must be a string"}
            )
        if kind == "value_contains" and text == "":
            # "" is contained in every value: no evidence, never verified.
            return _verify_result(
                False,
                "unknown",
                {**evidence, "error": "text must be non-empty for value_contains"},
            )
        if "value" not in element:
            return _verify_result(
                False,
                "unknown",
                {**evidence, "error": "element exposes no value to verify against"},
            )
        actual = element["value"]
        evidence.update({"expected": text, "actual": actual})
        ok = actual == text if kind == "value_equals" else text in actual
        return _verify_result(ok, "verified" if ok else "failed", evidence)

    if kind == "name_equals":
        text = expectation.get("text")
        if not isinstance(text, str):
            return _verify_result(
                False, "unknown", {**evidence, "error": "text must be a string"}
            )
        evidence.update({"expected": text, "actual": element.get("name")})
        ok = element.get("name") == text
        return _verify_result(ok, "verified" if ok else "failed", evidence)

    if kind == "enabled_equals":
        expected = expectation.get("enabled")
        if type(expected) is not bool:
            return _verify_result(
                False, "unknown", {**evidence, "error": "enabled must be a bool"}
            )
        evidence.update({"expected": expected, "actual": element.get("enabled")})
        ok = element.get("enabled") is expected
        return _verify_result(ok, "verified" if ok else "failed", evidence)

    if kind == "focused":
        evidence["actual_focused"] = element.get("focused")
        ok = element.get("focused") is True
        return _verify_result(ok, "verified" if ok else "failed", evidence)

    return _verify_result(False, "unknown", {**evidence, "error": "unhandled expectation"})


def find_elements(
    elements: list[dict],
    name: str | None = None,
    control_type: str | None = None,
    window: str | None = None,
) -> list[dict]:
    """Filter elements: name/window case-insensitive substring, type exact."""
    window_map = _window_name_map(elements)
    result = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        if name and name.lower() not in str(el.get("name", "")).lower():
            continue
        if control_type and str(el.get("control_type", "")).lower() != control_type.lower():
            continue
        if window and window.lower() not in _element_window_name(el, window_map).lower():
            continue
        result.append(el)
    return result


def _take_snapshot(
    backend: Any,
    window: str | None = None,
    max_depth: int = 8,
    max_elements: int = 800,
) -> tuple[str, list[dict]]:
    elements = backend._snapshot_impl(
        window=window, max_depth=max_depth, max_elements=max_elements
    )
    snapshot_id = str(uuid.uuid4())
    attach_refs(elements, snapshot_id)
    # Tag the backend cache with this snapshot's id: a later direct
    # element_id act must present exactly this id (P0-2).  Caller
    # holds the backend scope, so no concurrent snapshot can slip in.
    note = getattr(backend, "_note_snapshot", None)
    if callable(note):
        note(snapshot_id, elements)
    return snapshot_id, elements


def _expectation_of(action: dict) -> Any:
    if "expect" in action:
        return action.get("expect")
    return action.get("expectation")


def _scope_window(action: dict, ref: Any, expectation: Any) -> str | None:
    """Window name to scope fresh walks to, or None for a full walk.

    Scoping is only used when every named window agrees; conflicting
    scopes fall back to a full walk rather than risk missing the target.
    """
    scopes: set[str] = set()
    if isinstance(ref, dict) and isinstance(ref.get("window_name"), str) and ref["window_name"]:
        scopes.add(ref["window_name"])
    if isinstance(expectation, dict):
        exp_ref = expectation.get("ref")
        if isinstance(exp_ref, dict) and exp_ref.get("window_name"):
            scopes.add(str(exp_ref["window_name"]))
        for key in ("window_name", "window"):
            if isinstance(expectation.get(key), str) and expectation[key]:
                scopes.add(expectation[key])
    if isinstance(action.get("window"), str) and action["window"]:
        scopes.add(action["window"])
    if len(scopes) == 1:
        return scopes.pop()
    return None


def _act_orchestrated(backend: Any, action: Any) -> dict[str, Any]:
    """Shared act flow: resolve ref, execute, verify expectation.

    Caller must hold the backend scope (mock lock / UIA lock+COM), so
    snapshot -> resolve -> execute is atomic against other requests.

    Targeting paths, in order of safety:
    - ``ref``: re-walk, resolve, refuse ambiguous/gone, execute the
      resolved element.  ``unverified_path=False``.
    - direct ``element_id`` (no ref): only with a ``snapshot_id``
      equal to the backend's current cache version; missing/stale
      snapshot_id is refused with ``executed=False`` and nothing runs
      (positional ids from an old walk may name a different control).
      Executes against that cache without re-walking.
      ``unverified_path=False``.
    - bare ``x,y`` / ``key`` (no ref, no element_id): still allowed
      for compatibility, but the result is marked
      ``unverified_path=True`` -- nothing checked what is there.

    Result: {executed, verified, ok, verification, error,
    unverified_path, ...} where ok = executed and verified is not
    False; with an expectation, only verified=True yields ok=True.
    """
    if not isinstance(action, dict):
        return {
            "executed": False,
            "verified": None,
            "ok": False,
            "verification": None,
            "error": "action must be an object",
            "unverified_path": True,
        }
    ref = action.get("ref")
    expectation = _expectation_of(action)
    has_expectation = expectation is not None
    scope = _scope_window(action, ref, expectation)

    before_snapshot_id: str | None = None
    before_elements: list[dict] | None = None
    resolution: dict[str, Any] | None = None
    execute_action = {
        k: v
        for k, v in action.items()
        if k not in ("ref", "expect", "expectation", "window", "snapshot_id")
    }
    # (rebuilt below after coordinate conversion)

    # Direct element_id path (P0-2): validate against the current
    # cache version BEFORE any fresh walk, which would replace the
    # cache (and the version) the caller's id refers to.
    # P0-3: convert normalized coords once, before any backend sees them.
    try:
        action = _resolve_norm_coords(action)
    except ValueError as exc:
        return {
            "kind": action.get("kind"),
            "executed": False,
            "verified": False if has_expectation else None,
            "ok": False,
            "verification": None,
            "error": f"bad_coordinates: {exc}",
            "unverified_path": True,
            "before_snapshot_id": None,
            "after_snapshot_id": None,
        }
    direct_element_id = action.get("element_id") if ref is None else None
    if action.get("kind") in ("key", "drag"):
        # Keys carry no element target; a stray element_id is ignored
        # and the key path stays explicitly unverified.
        direct_element_id = None
        execute_action.pop("element_id", None)
    unverified_path = ref is None and direct_element_id is None
    if direct_element_id is not None:
        current_snapshot_id, last_elements = backend._current_snapshot()
        supplied_snapshot_id = action.get("snapshot_id")
        if (
            not isinstance(supplied_snapshot_id, str)
            or not supplied_snapshot_id
            or current_snapshot_id is None
            or supplied_snapshot_id != current_snapshot_id
        ):
            verification = (
                _verify_result(
                    False,
                    "unknown",
                    {
                        "error": "action not executed; expectation not verified",
                        "resolution_status": "stale_snapshot",
                    },
                )
                if has_expectation
                else None
            )
            return {
                "kind": action.get("kind"),
                "executed": False,
                "verified": False if has_expectation else None,
                "ok": False,
                "verification": verification,
                "error": (
                    "stale_snapshot_id: direct element_id requires "
                    "snapshot_id matching the current snapshot "
                    f"({current_snapshot_id!r}); got {supplied_snapshot_id!r}. "
                    "Take a fresh snapshot or act by ref."
                ),
                "unverified_path": False,
                "before_snapshot_id": current_snapshot_id,
                "after_snapshot_id": None,
            }
        # Verified against the caller's own snapshot; do not re-walk
        # before executing or the cache under this id could change.
        before_snapshot_id = current_snapshot_id
        before_elements = last_elements
        execute_action.pop("x", None)
        execute_action.pop("y", None)
    elif ref is not None or has_expectation:
        before_snapshot_id, before_elements = _take_snapshot(backend, window=scope)

    if ref is not None:
        resolution = resolve_ref(ref, before_elements or [])
        if resolution["status"] in ("ambiguous", "gone"):
            verification = (
                _verify_result(
                    False,
                    "unknown",
                    {
                        "error": "action not executed; expectation not verified",
                        "resolution_status": resolution["status"],
                    },
                )
                if has_expectation
                else None
            )
            return {
                "kind": action.get("kind"),
                "executed": False,
                "verified": False if has_expectation else None,
                "ok": False,
                "verification": verification,
                "error": f"ref_{resolution['status']}: {resolution['reason']}",
                "unverified_path": False,
                "resolution": {
                    "status": resolution["status"],
                    "candidates": resolution["candidates"],
                    "reason": resolution["reason"],
                },
                "before_snapshot_id": before_snapshot_id,
                "after_snapshot_id": None,
            }
        execute_action["element_id"] = resolution["element"]["id"]
        execute_action.pop("x", None)
        execute_action.pop("y", None)

    # Rebuild from the (possibly coordinate-converted) action, keeping
    # any ref-resolved element_id.
    resolved_element_id = execute_action.get("element_id")
    execute_action = {
        k: v
        for k, v in action.items()
        if k not in ("ref", "expect", "expectation", "window", "snapshot_id")
    }
    if resolved_element_id is not None:
        execute_action["element_id"] = resolved_element_id
        execute_action.pop("x", None)
        execute_action.pop("y", None)
    if action.get("kind") in ("key", "drag"):
        execute_action.pop("element_id", None)
    raw = backend._execute_impl(execute_action)
    executed = bool(raw.get("ok"))
    error = raw.get("error")

    verified: bool | None = None
    verification: dict[str, Any] | None = None
    after_snapshot_id: str | None = None
    if has_expectation:
        if executed:
            after_snapshot_id, after_elements = _take_snapshot(backend, window=scope)
            verification = verify_expectation(
                before_elements,
                after_elements,
                expectation,
                pixel_sampler=getattr(backend, "pixel_color", None),
            )
            verified = bool(verification["verified"])
        else:
            verification = _verify_result(
                False,
                "unknown",
                {"error": "action not executed; expectation not verified"},
            )
            verified = False

    result: dict[str, Any] = dict(raw)
    result.update(
        {
            "executed": executed,
            "verified": verified,
            "ok": executed and verified is not False,
            "verification": verification,
            "error": error,
            "unverified_path": unverified_path,
            "before_snapshot_id": before_snapshot_id,
            "after_snapshot_id": after_snapshot_id,
        }
    )
    if resolution is not None:
        result["resolution"] = {
            "status": resolution["status"],
            "candidates": resolution["candidates"],
            "reason": resolution["reason"],
            "element_id": resolution["element"]["id"],
        }
    return result


class _BackendMixin:
    """Public backend API shared by mock and UIA backends.

    Subclasses provide _public_scope(), _snapshot_impl(window, max_depth,
    max_elements), _windows_impl(), _execute_impl(action),
    _input_state_impl(), health() and backend_name.
    """

    backend_name = "base"

    @contextlib.contextmanager
    def _public_scope(self) -> Iterator[None]:  # pragma: no cover - overridden
        yield

    # -- snapshot-version tracking (P0-2) -------------------------------
    # _current_snapshot_id names the snapshot that produced the
    # backend's current element cache; _last_snapshot_elements is a
    # shallow copy of that snapshot, kept so a direct element_id act
    # with an expectation can verify against the caller's snapshot
    # without re-walking (a re-walk would replace the cache the
    # element_id refers to).  Both are only touched inside
    # _public_scope.
    def _note_snapshot(self, snapshot_id: str, elements: list[dict]) -> None:
        self._current_snapshot_id = snapshot_id  # type: ignore[attr-defined]
        self._last_snapshot_elements = [  # type: ignore[attr-defined]
            dict(el) for el in elements if isinstance(el, dict)
        ]

    def _current_snapshot(self) -> tuple[str | None, list[dict] | None]:
        return (
            getattr(self, "_current_snapshot_id", None),
            getattr(self, "_last_snapshot_elements", None),
        )

    def snapshot(
        self,
        window: str | None = None,
        max_depth: int = 8,
        max_elements: int = 800,
    ) -> dict[str, Any]:
        with self._public_scope():
            snapshot_id, elements = _take_snapshot(
                self, window=window, max_depth=max_depth, max_elements=max_elements
            )
        return {"snapshot_id": snapshot_id, "count": len(elements), "elements": elements}

    def elements(
        self,
        max_depth: int = 8,
        max_elements: int = 800,
        window: str | None = None,
    ) -> list[dict]:
        return self.snapshot(
            window=window, max_depth=max_depth, max_elements=max_elements
        )["elements"]

    def windows(self) -> dict[str, Any]:
        """Shallow top-level window list (no subtree walk)."""
        with self._public_scope():
            windows = self._windows_impl()  # type: ignore[attr-defined]
            snapshot_id = str(uuid.uuid4())
            attach_refs(windows, snapshot_id)
            # The shallow windows walk replaces the element cache, so
            # it also becomes the current snapshot version.
            self._note_snapshot(snapshot_id, windows)
        return {"snapshot_id": snapshot_id, "count": len(windows), "windows": windows}

    def find(
        self,
        name: str | None = None,
        control_type: str | None = None,
        window: str | None = None,
        max_depth: int = 8,
        max_elements: int = 800,
    ) -> dict[str, Any]:
        with self._public_scope():
            snapshot_id, elements = _take_snapshot(
                self, window=window, max_depth=max_depth, max_elements=max_elements
            )
            matches = find_elements(
                elements, name=name, control_type=control_type, window=window
            )
        return {"snapshot_id": snapshot_id, "count": len(matches), "elements": matches}

    def input_state(self) -> dict[str, Any]:
        with self._public_scope():
            return self._input_state_impl()  # type: ignore[attr-defined]

    def act(self, action: dict[str, Any]) -> dict[str, Any]:
        with self._public_scope():
            return _act_orchestrated(self, action)


class MockBackend(_BackendMixin):
    """Deterministic meeting-like UIA tree for development and tests."""

    backend_name = "mock"

    def __init__(self) -> None:
        self.actions: list[dict[str, Any]] = []
        self._values: dict[str, str] = {"0/2/1": "", "1/1": ""}
        self._focused_id: str | None = None
        self._pixels: dict[tuple[int, int], tuple[int, int, int]] = {}
        self._lock = threading.RLock()
        self._current_snapshot_id: str | None = None
        self._last_snapshot_elements: list[dict] | None = None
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
                automation_id="mute-main",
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
                automation_id="chat-input",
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
            # Duplicate name/type inside Meeting: exercises ambiguous refs
            # (distinguishable only by automation_id or bbox).
            _element(
                "0/7",
                "Mute",
                "button",
                [300, 60, 400, 100],
                patterns=["invoke", "toggle"],
                depth=1,
                parent_id="0",
                automation_id="mute-secondary",
            ),
            # Second top-level window: exercises /windows and window scoping.
            _element("1", "Notes", "window", [1010, 0, 1600, 700]),
            _element(
                "1/0",
                "Mute",
                "button",
                [1030, 60, 1130, 100],
                patterns=["invoke", "toggle"],
                depth=1,
                parent_id="1",
                automation_id="mute-notes",
            ),
            _element(
                "1/1",
                "Note input",
                "edit",
                [1030, 120, 1500, 170],
                patterns=["value", "text"],
                depth=1,
                parent_id="1",
                value="",
                automation_id="note-input",
            ),
        ]

    @contextlib.contextmanager
    def _public_scope(self) -> Iterator[None]:
        with self._lock:
            yield

    def _copy(self, item: dict) -> dict:
        copied = dict(item)
        copied["bbox"] = list(item["bbox"])
        copied["patterns"] = list(item["patterns"])
        if item["id"] in self._values:
            copied["value"] = self._values[item["id"]]
        copied["focused"] = item["id"] == self._focused_id
        return copied

    def _snapshot_impl(
        self,
        window: str | None = None,
        max_depth: int = 8,
        max_elements: int = 800,
    ) -> list[dict]:
        max_depth = max(0, int(max_depth))
        max_elements = max(0, int(max_elements))
        root_ids: set[str] | None = None
        if window:
            root_ids = {
                item["id"]
                for item in self._tree
                if item["depth"] == 0
                and item["control_type"] == "window"
                and window.lower() in item["name"].lower()
            }
        result = []
        for item in self._tree:
            if root_ids is not None:
                root_id = item["id"].split("/")[0]
                if root_id not in root_ids:
                    continue
            if item["depth"] <= max_depth and len(result) < max_elements:
                result.append(self._copy(item))
        return result

    def _windows_impl(self) -> list[dict]:
        return [
            self._copy(item)
            for item in self._tree
            if item["depth"] == 0 and item["control_type"] == "window"
        ]

    def _input_state_impl(self) -> dict[str, Any]:
        return {
            "ok": True,
            "idle_ms": 0,
            "foreground_window": "Meeting",
            "source": "mock",
        }

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "agent": AGENT_NAME,
            "version": VERSION,
            "backend": self.backend_name,
            "platform": platform.system().lower(),
            "elements_cached": len(self._tree),
            "screen": {"width": 1920, "height": 1080, "dpi_scale": 1.0},
        }

    def set_pixel(self, x: int, y: int, color: tuple[int, int, int]) -> None:
        """Test hook: seed the mock canvas for pixel_color checks."""
        with self._lock:
            self._pixels[(x, y)] = color

    def pixel_color(self, x: int, y: int) -> tuple[int, int, int] | None:
        with self._lock:
            return self._pixels.get((x, y), (255, 255, 255))

    def _execute_impl(self, action: dict[str, Any]) -> dict[str, Any]:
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
                    self._focused_id = element_id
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
                self._focused_id = element_id
                recorded = {"kind": "type", "element_id": element_id, "text": text}
                self.actions.append(dict(recorded))
                return {"ok": True, **recorded}

            if kind == "key":
                try:
                    sendkeys, modifiers = key_spec_to_sendkeys(action.get("key"))
                except ValueError as exc:
                    return {"ok": False, "error": f"bad_key: {exc}"}
                recorded = {
                    "kind": "key",
                    "key": action.get("key"),
                    "modifiers": modifiers,
                    "sendkeys": sendkeys,
                }
                self.actions.append(dict(recorded))
                return {"ok": True, **recorded}

            if kind == "drag":
                coords = [action.get(k) for k in ("x1", "y1", "x2", "y2")]
                if any(type(c) is not int for c in coords):
                    return {
                        "ok": False,
                        "error": "drag requires integer x1/y1/x2/y2",
                    }
                steps = action.get("steps", 20)
                if type(steps) is not int or steps < 2:
                    return {"ok": False, "error": "drag steps must be an int >= 2"}
                trajectory = drag_trajectory(*coords, steps=steps)
                recorded = {
                    "kind": "drag",
                    "x1": coords[0], "y1": coords[1],
                    "x2": coords[2], "y2": coords[3],
                    "steps": len(trajectory),
                    "trajectory": trajectory,
                }
                self.actions.append(dict(recorded))
                return {"ok": True, **recorded}

            return {"ok": False, "error": "unknown_kind"}


def _windows_input_state() -> dict[str, Any]:
    """Idle milliseconds (GetLastInputInfo) + foreground window title.

    Windows only, via ctypes. Idle uses DWORD tick arithmetic so the
    ~49.7-day GetTickCount wrap is handled by masking to 32 bits.
    """
    if sys.platform != "win32":
        raise RuntimeError("input-state requires Windows (win32)")

    class _LastInputInfo(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_ulong)]

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    info = _LastInputInfo()
    info.cbSize = ctypes.sizeof(_LastInputInfo)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        raise OSError("GetLastInputInfo failed")
    # GetTickCount lives in kernel32, not user32 (real-guest bug 2026-12-21:
    # user32.GetTickCount raised "function 'GetTickCount' not found").
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    idle_ms = (int(kernel32.GetTickCount()) - int(info.dwTime)) & 0xFFFFFFFF

    title = ""
    hwnd = user32.GetForegroundWindow()
    if hwnd:
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length > 0:
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            title = buffer.value
    return {
        "ok": True,
        "idle_ms": idle_ms,
        "foreground_window": title,
        "source": "windows",
    }


_DPI_AWARE = False


def _set_dpi_aware() -> bool:
    """Make this process DPI-aware before any UIA/coordinate work.

    Without it, at 125%/150% scaling Windows virtualizes coordinates:
    UIA rects, click pixels and GetPixel would disagree.  Tries
    per-monitor-v2 awareness context first, falls back to the legacy
    SetProcessDPIAware.  No-op (False) off Windows.  Must run before
    the backend is created; result is reported in /health.
    """
    global _DPI_AWARE
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            _DPI_AWARE = True
            return True
    except Exception:
        pass
    try:
        _DPI_AWARE = bool(user32.SetProcessDPIAware())
    except Exception:
        _DPI_AWARE = False
    return _DPI_AWARE


def _windows_screen_info() -> dict[str, Any]:
    """Physical screen size + DPI scale (Windows only, ctypes).

    The agent must run DPI-aware (SetProcessDPIAware at startup on the
    guest) so UIA rects, click pixels and GetPixel share physical
    pixels at 100%/125%/150% scaling; dpi_scale is reported so the
    caller can detect a non-100% desktop instead of drifting silently.
    NOT yet verified on real Windows (P0-3).
    """
    if sys.platform != "win32":
        raise RuntimeError("screen info requires Windows (win32)")
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    width = int(user32.GetSystemMetrics(0))   # SM_CXSCREEN
    height = int(user32.GetSystemMetrics(1))  # SM_CYSCREEN
    dpi = 96
    try:
        dpi = int(user32.GetDpiForSystem())
    except Exception:
        try:
            hdc = user32.GetDC(0)
            dpi = int(ctypes.windll.gdi32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
            user32.ReleaseDC(0, hdc)
        except Exception:
            dpi = 96
    return {"width": width, "height": height, "dpi_scale": dpi / 96.0}


def _windows_pixel_color(x: int, y: int) -> tuple[int, int, int] | None:
    """Read one physical pixel via GDI GetPixel.  NOT yet real-verified."""
    if sys.platform != "win32":
        raise RuntimeError("pixel_color requires Windows (win32)")
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    gdi32 = ctypes.windll.gdi32  # type: ignore[attr-defined]
    hdc = user32.GetDC(0)
    if not hdc:
        return None
    try:
        value = int(gdi32.GetPixel(hdc, x, y))
    finally:
        user32.ReleaseDC(0, hdc)
    if value == -1:  # CLR_INVALID
        return None
    return (value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF)


class UiaBackend(_BackendMixin):
    """Windows UIA backend.

    Base walk/act verified on real Windows guest 2026-12-20; the P0
    scoped-query/ref/verify/input-state paths are NOT yet verified on
    real Windows.
    """

    backend_name = "uia"

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("UiaBackend requires Windows (win32)")
        self._lock = threading.RLock()
        self._current_snapshot_id: str | None = None
        self._last_snapshot_elements: list[dict] | None = None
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

    def _uia_entry(
        self, control: Any, element_id: str, depth: int, parent_id: str | None
    ) -> dict:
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
        automation_id = str(self._safe(control, "AutomationId", "") or "") or None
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
            automation_id=automation_id,
        )
        try:
            value_pattern = control.GetValuePattern()
            if value_pattern is not None:
                entry["value"] = str(getattr(value_pattern, "Value", "") or "")
        except Exception:
            pass
        return entry

    def _uia_walk(
        self, max_depth: int, max_elements: int, window: str | None = None
    ) -> list[dict]:
        # With window set, only matching top-level window subtrees are
        # walked (root children matched by name substring); each matched
        # window becomes a depth-0 root of the returned snapshot. This
        # is the fix for the 2.7-4.4 s full-desktop walk.
        root = self._automation.GetRootControl()
        output: list[dict] = []
        cache: dict[str, Any] = {}

        def visit(control: Any, element_id: str, depth: int, parent_id: str | None) -> None:
            if depth > max_depth or len(output) >= max_elements:
                return
            output.append(self._uia_entry(control, element_id, depth, parent_id))
            cache[element_id] = control
            if depth < max_depth:
                for index, child in enumerate(self._uia_children(control)):
                    if len(output) >= max_elements:
                        break
                    visit(child, f"{element_id}/{index}", depth + 1, element_id)

        if window:
            for index, child in enumerate(self._uia_children(root)):
                if len(output) >= max_elements:
                    break
                child_name = str(self._safe(child, "Name", "") or "")
                if window.lower() in child_name.lower():
                    visit(child, f"0/{index}", 0, None)
        else:
            visit(root, "0", 0, None)
        with self._lock:
            self._cache = cache
        return output

    def _pywinauto_entry(
        self, wrapper: Any, element_id: str, depth: int, parent_id: str | None
    ) -> dict:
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
        automation_id = str(getattr(info, "automation_id", "") or "") or None
        entry = _element(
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
            automation_id=automation_id,
        )
        try:
            value_pattern = wrapper.iface_value()
            if value_pattern is not None:
                entry["value"] = str(value_pattern.CurrentValue or "")
        except Exception:
            pass
        return entry

    @staticmethod
    def _pywinauto_children(wrapper: Any) -> list[Any]:
        try:
            return list(wrapper.children() or [])
        except Exception:
            return []

    def _pywinauto_walk(
        self, max_depth: int, max_elements: int, window: str | None = None
    ) -> list[dict]:
        root = self._Desktop(backend="uia").get_desktop()
        output: list[dict] = []
        cache: dict[str, Any] = {}

        def visit(wrapper: Any, element_id: str, depth: int, parent_id: str | None) -> None:
            if depth > max_depth or len(output) >= max_elements:
                return
            output.append(self._pywinauto_entry(wrapper, element_id, depth, parent_id))
            cache[element_id] = wrapper
            if depth < max_depth:
                for index, child in enumerate(self._pywinauto_children(wrapper)):
                    if len(output) >= max_elements:
                        break
                    visit(child, f"{element_id}/{index}", depth + 1, element_id)

        if window:
            for index, child in enumerate(self._pywinauto_children(root)):
                if len(output) >= max_elements:
                    break
                child_name = str(getattr(child.element_info, "name", "") or "")
                if window.lower() in child_name.lower():
                    visit(child, f"0/{index}", 0, None)
        else:
            visit(root, "0", 0, None)
        with self._lock:
            self._cache = cache
        return output

    @contextlib.contextmanager
    def _com_scope(self):
        # HTTP handler threads have no COM apartment; uiautomation raises
        # "Can not load UIAutomationCore.dll" unless each thread initializes.
        # Verified on real Windows guest 2026-12-20.
        if self._framework == "uiautomation":
            with self._automation.UIAutomationInitializerInThread():
                yield
        else:
            yield

    @contextlib.contextmanager
    def _public_scope(self) -> Iterator[None]:
        # Serialize every public operation (snapshot / windows / find /
        # act's resolve+execute / input_state) on one RLock.  The HTTP
        # server is threaded and element ids are positional: without
        # this, a concurrent /elements, /find, /windows or /act could
        # replace _cache between resolve and execute, so the same id
        # string would resolve to a different control and the click
        # would land on the wrong element (P0-1).  RLock because the
        # walk/execute helpers re-acquire it for cache access.  COM is
        # initialized inside the lock, per calling thread.
        with self._lock:
            with self._com_scope():
                yield

    def _snapshot_impl(
        self,
        window: str | None = None,
        max_depth: int = 8,
        max_elements: int = 800,
    ) -> list[dict]:
        max_depth = max(0, int(max_depth))
        max_elements = max(0, int(max_elements))
        if self._framework == "uiautomation":
            return self._uia_walk(max_depth, max_elements, window=window)
        return self._pywinauto_walk(max_depth, max_elements, window=window)

    def _windows_impl(self) -> list[dict]:
        # Shallow: root children only, no subtree walk.
        windows: list[dict] = []
        cache: dict[str, Any] = {}
        if self._framework == "uiautomation":
            root = self._automation.GetRootControl()
            for index, child in enumerate(self._uia_children(root)):
                element_id = f"0/{index}"
                windows.append(self._uia_entry(child, element_id, 0, None))
                cache[element_id] = child
        else:
            root = self._Desktop(backend="uia").get_desktop()
            for index, child in enumerate(self._pywinauto_children(root)):
                element_id = f"0/{index}"
                windows.append(self._pywinauto_entry(child, element_id, 0, None))
                cache[element_id] = child
        with self._lock:
            self._cache = cache
        return windows

    def _input_state_impl(self) -> dict[str, Any]:
        return _windows_input_state()

    def health(self) -> dict[str, Any]:
        with self._lock:
            count = len(self._cache)
        result = {
            "ok": True,
            "agent": AGENT_NAME,
            "version": VERSION,
            "backend": self.backend_name,
            "platform": platform.system().lower(),
            "elements_cached": count,
        }
        try:
            result["screen"] = self.screen_info()
        except Exception:
            pass  # health must not fail on a DPI probe
        return result

    def screen_info(self) -> dict[str, Any]:
        return _windows_screen_info()

    def pixel_color(self, x: int, y: int) -> tuple[int, int, int] | None:
        return _windows_pixel_color(x, y)

    def _send_key(self, key: str) -> None:
        if self._framework == "uiautomation":
            # Default waitTime=0.5s dominated key-act latency on the
            # guest; verification walks provide the settle time.
            self._automation.SendKeys(key, waitTime=0.05)
        else:
            self._send_keys(key)

    def _drag(
        self, trajectory: list[tuple[int, int]], duration_ms: Any = 300
    ) -> None:
        """Press-move-release along waypoints.

        uiautomation exposes PressMouse/MoveTo/ReleaseMouse; pywinauto
        exposes mouse.press/move/release.  The release runs in finally
        so a failed move never leaves the button held down.
        Real-guest finding 2026-12-30: uiautomation ReleaseMouse takes
        only waitTime (no coords -- it releases at the cursor), and
        every MoveTo/Press/Release defaults to a 0.5s wait, which made
        a 20-step drag take ~14s; pass waitTime=0 and pace by
        duration_ms instead.
        """
        if not trajectory:
            raise ValueError("empty drag trajectory")
        try:
            delay = max(0.0, float(duration_ms) / 1000.0) / max(
                1, len(trajectory) - 1
            )
        except (TypeError, ValueError):
            delay = 0.015
        x0, y0 = trajectory[0]
        if self._framework == "uiautomation":
            auto = self._automation
            auto.MoveTo(x0, y0, moveSpeed=0, waitTime=0)
            auto.PressMouse(x0, y0, waitTime=0)
            try:
                for x, y in trajectory[1:]:
                    auto.MoveTo(x, y, moveSpeed=0, waitTime=0)
                    if delay:
                        time.sleep(delay)
            finally:
                auto.ReleaseMouse(waitTime=0)
        else:
            from pywinauto import mouse  # type: ignore[import-not-found]

            mouse.move(coords=(x0, y0))
            mouse.press(coords=(x0, y0))
            try:
                for x, y in trajectory[1:]:
                    mouse.move(coords=(x, y))
                    if delay:
                        time.sleep(delay)
            finally:
                mouse.release(coords=trajectory[-1])

    def _execute_impl(self, action: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(action, dict):
            return {"ok": False, "error": "action must be an object"}
        kind = action.get("kind")
        try:
            if kind == "key":
                # P0-2: parse combos (ctrl+s) instead of sending the
                # literal string, which typed the characters.
                try:
                    sendkeys, modifiers = key_spec_to_sendkeys(
                        action.get("key"), dialect=self._framework
                    )
                except ValueError as exc:
                    return {"ok": False, "error": f"bad_key: {exc}"}
                self._send_key(sendkeys)
                return {
                    "ok": True,
                    "kind": "key",
                    "key": action.get("key"),
                    "modifiers": modifiers,
                    "sendkeys": sendkeys,
                }

            if kind == "drag":
                coords = [action.get(k) for k in ("x1", "y1", "x2", "y2")]
                if any(type(c) is not int for c in coords):
                    return {
                        "ok": False,
                        "error": "drag requires integer x1/y1/x2/y2",
                    }
                steps = action.get("steps", 20)
                if type(steps) is not int or steps < 2:
                    return {"ok": False, "error": "drag steps must be an int >= 2"}
                duration_ms = action.get("duration_ms", 300)
                trajectory = drag_trajectory(*coords, steps=steps)
                self._drag(trajectory, duration_ms)
                return {
                    "ok": True,
                    "kind": "drag",
                    "x1": coords[0], "y1": coords[1],
                    "x2": coords[2], "y2": coords[3],
                    "steps": len(trajectory),
                }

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
                    self._automation.Click(x, y, waitTime=0.05)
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
        server_version = f"VisionCoreWinAgent/{VERSION}"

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

        def _caps(self, params: dict) -> tuple[int, int] | None:
            try:
                max_elements = int(params.get("max", ["800"])[0])
                max_depth = int(params.get("depth", ["8"])[0])
                if max_elements < 0 or max_depth < 0:
                    raise ValueError
            except (TypeError, ValueError):
                self._json(
                    400,
                    {"ok": False, "error": "max and depth must be non-negative integers"},
                )
                return None
            return max_depth, max_elements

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
                        "dpi_aware": _DPI_AWARE,
                        "started": started,
                    }
                )
                self._json(200, result)
                return
            if parsed.path not in ("/elements", "/windows", "/find", "/input-state"):
                self._json(404, {"ok": False, "error": "not_found"})
                return
            if not self._authorized():
                self._json(401, {"ok": False, "error": "unauthorized"})
                return
            params = urllib.parse.parse_qs(parsed.query)
            source = "mock" if backend.backend_name == "mock" else "uia"
            began = time.monotonic()
            try:
                if parsed.path == "/input-state":
                    payload = dict(backend.input_state())
                    payload.setdefault("ok", True)
                    payload["backend"] = backend.backend_name
                    payload["elapsed_s"] = time.monotonic() - began
                    self._json(200, payload)
                    return
                if parsed.path == "/windows":
                    result = backend.windows()
                    self._json(
                        200,
                        {
                            "ok": True,
                            "source": source,
                            "snapshot_id": result["snapshot_id"],
                            "count": result["count"],
                            "windows": result["windows"],
                            "elapsed_s": time.monotonic() - began,
                        },
                    )
                    return
                caps = self._caps(params)
                if caps is None:
                    return
                max_depth, max_elements = caps
                window = params.get("window", [None])[0] or None
                if parsed.path == "/find":
                    control_type = (
                        params.get("type", [None])[0]
                        or params.get("control_type", [None])[0]
                        or None
                    )
                    result = backend.find(
                        name=params.get("name", [None])[0] or None,
                        control_type=control_type,
                        window=window,
                        max_depth=max_depth,
                        max_elements=max_elements,
                    )
                    self._json(
                        200,
                        {
                            "ok": True,
                            "source": source,
                            "snapshot_id": result["snapshot_id"],
                            "count": result["count"],
                            "elements": result["elements"],
                            "elapsed_s": time.monotonic() - began,
                        },
                    )
                    return
                result = backend.snapshot(
                    window=window, max_depth=max_depth, max_elements=max_elements
                )
                self._json(
                    200,
                    {
                        "ok": True,
                        "source": source,
                        "snapshot_id": result["snapshot_id"],
                        "window": window,
                        "count": result["count"],
                        "elements": result["elements"],
                        "truncated": result["count"] >= max_elements,
                        "elapsed_s": time.monotonic() - began,
                    },
                )
            except Exception as exc:
                self._json(
                    500,
                    {"ok": False, "error": f"{parsed.path[1:]}_failed: {exc}"},
                )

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
            except (TypeError, ValueError):
                self._json(400, {"ok": False, "error": "invalid_content_length"})
                return
            if length < 0:
                # read(-1) would block reading to EOF, hanging the thread.
                self._json(400, {"ok": False, "error": "invalid_content_length"})
                return
            if length > MAX_REQUEST_BODY_BYTES:
                self._json(
                    413,
                    {
                        "ok": False,
                        "error": "payload_too_large",
                        "max_bytes": MAX_REQUEST_BODY_BYTES,
                    },
                )
                return
            try:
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


def _is_loopback_host(host: str) -> bool:
    """True only for loopback binds; anything unparseable is not.

    "" (all interfaces), "0.0.0.0", "::", LAN/Tailscale addresses and
    hostnames other than localhost are non-loopback: fail closed.
    """
    if not isinstance(host, str):
        return False
    name = host.strip().strip("[]").rstrip(".").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _require_token_for_host(host: str, token: str | None) -> None:
    """Refuse to expose desktop control beyond loopback without auth.

    No-token operation is a loopback-only convenience; binding a
    non-loopback interface without VISIONCORE_WIN_TOKEN would hand
    unauthenticated /act to the network.
    """
    if not _is_loopback_host(host) and not token:
        raise RuntimeError(
            f"refusing to bind non-loopback host {host!r} without "
            "VISIONCORE_WIN_TOKEN set"
        )


def serve(backend: Any, host: str = "127.0.0.1", port: int = 8771) -> None:
    """Serve the agent HTTP API until interrupted."""
    _require_token_for_host(host, os.environ.get("VISIONCORE_WIN_TOKEN"))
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

    try:
        _require_token_for_host(
            args.host, os.environ.get("VISIONCORE_WIN_TOKEN")
        )
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    _set_dpi_aware()  # before any UIA/coordinate work (P0-3)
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
