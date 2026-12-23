#!/usr/bin/env python3
"""VisionCore elements -> code-image-agent UIX-IR -> generated code.

Minimal integration prototype (2026-12-23). VisionCore supplies structured
elements (win-agent UIA / AT-SPI flat list, RapidOCR items, L0 contours);
code-image-agent supplies IR -> code generation for 10 targets
(html/react/vue/flutter/svg/canvas/swiftui/compose/svelte/angular) via
POST /api/convert {"ir": <Document>, "to": <target>}. Its image
recognition is empty out of the box; this adapter feeds it structure
instead of pixels, so no OCR model is needed on that side.

Element contract (win-agent, modules/win-agent/README.md): flat list of
{id, name, control_type, bbox:[x0,y0,x1,y1], enabled, patterns, focused,
offscreen, depth, parent_id, source, confidence, value?, automation_id?}.
OCR contract (modules/rapid-ocr): [{text, score, bbox:[x0,y0,x1,y1], backend}].

IR contract (code-image-agent crates/uix-ir, version 1.0.0):
Document {version, id, title, root: Node, meta}; Node {id, kind, text?,
props, style, bounds?{x,y,width,height}, children}. Kinds: container,
heading, text, button, input, image, link, list, list_item, divider,
unknown. Node ids must be unique and non-empty (validated server-side).

Stdlib only. No fake success: HTTP/parse failures raise.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request

IR_VERSION = "1.0.0"
TARGETS = ("html", "react", "vue", "flutter", "svg", "canvas",
           "swiftui", "compose", "svelte", "angular")

# UIA / AT-SPI control_type (lowercase) -> IR kind.
KIND_MAP = {
    "window": "container", "pane": "container", "group": "container",
    "document": "container", "custom": "container", "tab": "container",
    "toolbar": "container", "statusbar": "container", "menu": "container",
    "datagrid": "container", "table": "container", "tree": "list",
    "header": "container", "titlebar": "container", "dialog": "container",
    "button": "button", "splitbutton": "button", "menuitem": "button",
    "tabitem": "button", "checkbox": "button", "radiobutton": "button",
    "edit": "input", "combobox": "input", "spinner": "input",
    "slider": "input", "progressbar": "input",
    "text": "text", "static": "text", "label": "text",
    "hyperlink": "link", "link": "link",
    "image": "image", "picture": "image",
    "list": "list", "listitem": "list_item", "treeitem": "list_item",
    "dataitem": "list_item",
    "separator": "divider", "divider": "divider",
}
# Kinds whose `name` is visible text worth carrying into the IR node.
_TEXT_KINDS = {"button", "text", "link", "list_item", "heading"}


def _node_id(raw: str, seen: set[str]) -> str:
    """Sanitize an element id into a unique, non-empty IR node id."""
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", str(raw)).strip("-") or "node"
    nid, n = base, 2
    while nid in seen:
        nid, n = f"{base}-{n}", n + 1
    seen.add(nid)
    return nid


def _bounds(bbox) -> dict | None:
    if (isinstance(bbox, (list, tuple)) and len(bbox) == 4
            and all(isinstance(v, (int, float)) for v in bbox)):
        x0, y0, x1, y1 = (float(v) for v in bbox)
        if x1 >= x0 and y1 >= y0:
            return {"x": x0, "y": y0, "width": x1 - x0, "height": y1 - y0}
    return None


def _direction(children: list[dict]) -> str | None:
    """Infer row/column from child bounds; None when undecidable."""
    pts = [(c["bounds"]["x"], c["bounds"]["y"]) for c in children
           if c.get("bounds")]
    if len(pts) < 2:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return "row" if (max(xs) - min(xs)) > (max(ys) - min(ys)) else "column"


def _element_node(el: dict, seen: set[str]) -> dict:
    ctype = str(el.get("control_type", "")).strip().lower()
    kind = KIND_MAP.get(ctype, "unknown")
    name = el.get("name") if isinstance(el.get("name"), str) else ""
    node: dict = {"id": _node_id(el.get("id", ""), seen), "kind": kind,
                  "props": {"control_type": ctype or "unknown",
                            "source": str(el.get("source", "visioncore"))},
                  "style": {}, "children": []}
    if el.get("automation_id"):
        node["props"]["automation_id"] = str(el["automation_id"])
    if el.get("enabled") is False:
        node["props"]["disabled"] = "true"
    if kind in _TEXT_KINDS and name:
        node["text"] = name
    elif kind == "input":
        value = el.get("value")
        if isinstance(value, str) and value:
            node["text"] = value
        if name:
            node["props"]["placeholder"] = name
            node["props"]["label"] = name
    elif kind == "image":
        node["props"]["alt"] = name or "image"
    elif kind == "container" and name:
        node["props"]["label"] = name
    b = _bounds(el.get("bbox"))
    if b:
        node["bounds"] = b
        node["style"]["width_px"] = b["width"]
        node["style"]["height_px"] = b["height"]
    return node


def elements_to_ir(elements: list[dict], *, title: str = "VisionCore UI",
                   doc_id: str = "visioncore-ui",
                   include_offscreen: bool = False,
                   prune_empty: bool = True) -> dict:
    """Flat VisionCore element list -> UIX-IR Document dict.

    Tree is rebuilt from parent_id (parents precede children in the
    win-agent contract; orphans attach to the root). Offscreen elements
    are dropped unless include_offscreen. With prune_empty, unnamed
    containers with no surviving children are removed (UIA trees carry
    many); named/leaf nodes are always kept.
    """
    if not isinstance(elements, list):
        raise ValueError("elements must be a list")
    seen: set[str] = set()
    nodes: dict[str, dict] = {}
    order: list[tuple[dict, dict]] = []  # (element, node)
    for el in elements:
        if not isinstance(el, dict):
            continue
        if el.get("offscreen") and not include_offscreen:
            continue
        node = _element_node(el, seen)
        nodes[str(el.get("id", ""))] = node
        order.append((el, node))
    roots: list[dict] = []
    for el, node in order:
        parent = nodes.get(str(el.get("parent_id")))
        if parent is not None and parent is not node:
            parent["children"].append(node)
        else:
            roots.append(node)

    def prune(node: dict) -> bool:
        node["children"] = [c for c in node["children"] if prune(c)]
        if not prune_empty:
            return True
        return not (node["kind"] in ("container", "unknown")
                    and not node["children"] and "text" not in node
                    and "label" not in node["props"])

    roots = [r for r in roots if prune(r)]
    if len(roots) == 1 and roots[0]["kind"] == "container":
        root = roots[0]
    else:
        root = {"id": _node_id("root", seen), "kind": "container",
                "props": {"source": "visioncore"}, "style": {},
                "children": roots}
    stack = [root]
    while stack:
        n = stack.pop()
        d = _direction(n["children"])
        if d:
            n["style"]["direction"] = d
        stack.extend(n["children"])
    return {"version": IR_VERSION, "id": doc_id, "title": title,
            "root": root,
            "meta": {"source": "visioncore",
                     "elements_in": str(len(elements))}}


def ocr_to_ir(items: list[dict], *, title: str = "VisionCore OCR",
              doc_id: str = "visioncore-ocr") -> dict:
    """RapidOCR items -> IR Document of text nodes in reading order."""
    seen: set[str] = set()
    usable = [i for i in items if isinstance(i, dict)
              and isinstance(i.get("text"), str) and i["text"].strip()]
    usable.sort(key=lambda i: ((i.get("bbox") or [0, 0])[1],
                               (i.get("bbox") or [0, 0])[0]))
    children = []
    for i, item in enumerate(usable):
        node = {"id": _node_id(f"ocr-{i}", seen), "kind": "text",
                "text": item["text"].strip(),
                "props": {"source": "visioncore-ocr",
                          "backend": str(item.get("backend", "")),
                          "score": str(item.get("score", ""))},
                "style": {}, "children": []}
        b = _bounds(item.get("bbox"))
        if b:
            node["bounds"] = b
        children.append(node)
    root = {"id": _node_id("root", seen), "kind": "container",
            "props": {"source": "visioncore-ocr"},
            "style": {"direction": "column"}, "children": children}
    return {"version": IR_VERSION, "id": doc_id, "title": title,
            "root": root, "meta": {"source": "visioncore-ocr"}}


def convert(ir: dict, target: str = "html", *,
            api_base: str = "http://127.0.0.1:8787",
            token: str | None = None, timeout: float = 30.0) -> dict:
    """POST IR to code-image-agent /api/convert; return parsed response.

    Response shape: {pipeline, document, generated:{target, filename,
    code, verified_build, note}, validation, repairs, events}.
    Raises ValueError on bad target, RuntimeError on HTTP/API failure.
    """
    if target not in TARGETS:
        raise ValueError(f"target must be one of {TARGETS}, got {target!r}")
    body = json.dumps({"ir": ir, "to": target}).encode()
    req = urllib.request.Request(
        api_base.rstrip("/") + "/api/convert", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        raise RuntimeError(f"code-image-agent HTTP {e.code}: {detail}") from e
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        raise RuntimeError(f"code-image-agent unreachable/bad reply: {e}") from e
    if not (payload.get("generated") or {}).get("code"):
        raise RuntimeError(f"no generated code in response: {str(payload)[:300]}")
    return payload


def elements_to_code(elements: list[dict], target: str = "html", **kw) -> dict:
    """Convenience: elements -> IR -> generated code response."""
    api_kw = {k: kw.pop(k) for k in ("api_base", "token", "timeout")
              if k in kw}
    return convert(elements_to_ir(elements, **kw), target, **api_kw)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("input", help="JSON file: element list, {elements:[...]},"
                                  " or OCR item list with --ocr")
    ap.add_argument("--ocr", action="store_true", help="input is OCR items")
    ap.add_argument("--target", default="html", choices=TARGETS)
    ap.add_argument("--api", default="http://127.0.0.1:8787",
                    help="code-image-agent base URL")
    ap.add_argument("--token", default=None, help="CIA_API_TOKEN if set")
    ap.add_argument("--title", default="VisionCore UI")
    ap.add_argument("--ir-only", action="store_true",
                    help="print IR JSON, do not call the API")
    args = ap.parse_args(argv)
    with open(args.input, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and "elements" in data:
        data = data["elements"]
    ir = (ocr_to_ir(data, title=args.title) if args.ocr
          else elements_to_ir(data, title=args.title))
    if args.ir_only:
        print(json.dumps(ir, ensure_ascii=False, indent=2))
        return 0
    result = convert(ir, args.target, api_base=args.api, token=args.token)
    print(result["generated"]["code"])
    print(f"# target={args.target} file={result['generated']['filename']} "
          f"validation_ok={(result.get('validation') or {}).get('ok')}",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
