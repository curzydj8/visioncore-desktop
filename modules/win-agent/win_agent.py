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


VERSION = "0.2.0"
AGENT_NAME = "visioncore-win-agent"
# Bbox disambiguation among same-name candidates must stay local: a
# unique-nearest candidate farther than this from the ref centre is
# ambiguous, never relocated (same 100px magnitude as element_ref).
DEFAULT_MAX_BBOX_DISTANCE_PX = 100.0
# Hard cap on POST /act bodies; act JSON is small (type text included).
MAX_REQUEST_BODY_BYTES = 1024 * 1024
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
}


def _verify_result(verified: bool, status: str, evidence: dict) -> dict[str, Any]:
    return {"verified": verified, "status": status, "evidence": evidence}


def verify_expectation(
    before_elements: list[dict] | None,
    after_elements: list[dict],
    expectation: Any,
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

    # Direct element_id path (P0-2): validate against the current
    # cache version BEFORE any fresh walk, which would replace the
    # cache (and the version) the caller's id refers to.
    direct_element_id = action.get("element_id") if ref is None else None
    if action.get("kind") == "key":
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
                before_elements, after_elements, expectation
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
        }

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
                key = action.get("key")
                if not isinstance(key, str) or not key:
                    return {"ok": False, "error": "key must be a non-empty string"}
                recorded = {"kind": "key", "key": key}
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

    def _execute_impl(self, action: dict[str, Any]) -> dict[str, Any]:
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
        server_version = "VisionCoreWinAgent/0.2.0"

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
