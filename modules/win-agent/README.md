# VisionCore Windows Agent + UIA Skeleton (Module A)

Status: **skeleton, mock-verified locally, NOT verified on real Windows.**
ai machine was unreachable during this round; no Windows guest test was run.
Core code authored by Astra (`gpt-6.3-astra` via AIPOCH gateway, 2026-12-20),
integrated and tested locally by till. Do not claim Windows support until the
real-machine checklist below passes.

## Why

VisionCore's Linux middle layer (`meeting/middle.py`, `:8770`) exposes
`GET /health` and `POST /act {kind: click|key|...}` and reads structured
elements from till-core `:8765 /elements` (AT-SPI). The Windows guest has no
equivalent: recognition falls back to region OCR (see `meeting/recognize.py`).
This agent mirrors the 8770 contract inside Windows and adds structured
UI Automation (UIA) elements — the Windows counterpart of AT-SPI — so the
middle layer / till can treat both desktops the same way. First priority per
the 2026-12-18 repository audit (Windows agent + UIA was gap #1).

## Interface contract

Default bind `127.0.0.1:8771` (loopback only; expose via Tailscale
deliberately, never `0.0.0.0` by default). If env `VISIONCORE_WIN_TOKEN` is
set, `/elements` and `/act` require `Authorization: Bearer <token>`
(constant-time compare); `/health` stays open.

### `GET /health`

```json
{"ok": true, "agent": "visioncore-win-agent", "version": "0.1.0",
 "backend": "mock|uia", "platform": "win32|linux|...",
 "elements_cached": 13, "started": 1766200000.0}
```

### `GET /elements?max=800&depth=8`

```json
{"ok": true, "source": "uia|mock", "count": 13, "truncated": false,
 "elapsed_s": 0.004, "elements": [ <element>, ... ]}
```

Element schema (validated by `validate_element` / `validate_snapshot`):

| field | type | notes |
|---|---|---|
| `id` | str | path-based (`"0/2/1"`), stable across identical trees; valid only for the latest snapshot on the real backend |
| `name` | str | UIA `Name` |
| `control_type` | str | lower-case, `Control` suffix stripped (`window`, `button`, `edit`, `listitem`, ...) |
| `bbox` | `[x0,y0,x1,y1]` ints | screen coordinates, `x1>=x0`, `y1>=y0` |
| `enabled` | bool | UIA `IsEnabled` |
| `patterns` | list[str] | subset of `invoke, value, toggle, selection_item, expand_collapse, scroll, text, range_value` |
| `focused` / `offscreen` | bool | UIA `HasKeyboardFocus` / `IsOffscreen` |
| `depth` / `parent_id` | int / str\|null | tree position; parent appears earlier in the list |
| `value` | str, optional | present when a value/text pattern exposes one |
| `source` / `confidence` | str / float | `"uia"`/`1.0` structured, `"mock"` in tests |

### `POST /act`

Mirrors 8770 (`kind` + `elapsed_s` in reply), extended with element addressing:

```json
{"kind": "click", "element_id": "0/1"}        // Invoke pattern, else bbox-center click
{"kind": "click", "x": 640, "y": 360}         // 8770-compatible coordinate click
{"kind": "type", "element_id": "0/2/1", "text": "hello"}  // requires value/text pattern
{"kind": "key", "key": "Enter"}               // Enter/Escape/Tab/space/F1..F12/ctrl+...
```

Replies: `{"ok": true, "kind": ..., "elapsed_s": ...}` or
`{"ok": false, "error": "..."}` — disabled/offscreen element, unknown or
stale `element_id` (`stale_element_id`: re-fetch `/elements`), pattern
mismatch, unknown kind. Malformed JSON → HTTP 400; unknown route → 404;
missing/wrong token → 401.

## Backends

- `MockBackend` — deterministic fake meeting-like tree (13 elements: window,
  mute/raise-hand buttons, chat edit, member list, one disabled button, one
  offscreen element). Full act semantics incl. value state. Runs anywhere;
  this is what the tests exercise.
- `UiaBackend` — real Windows, lazy-imports `uiautomation` first, falls back
  to `pywinauto` (UIA backend). Walks the desktop root with depth/element
  caps, maps control types/bounding rectangles/patterns per element with
  per-pattern guards, caches id→control from the last snapshot for act-by-id.
  Raises `RuntimeError` on non-Windows or missing libraries.
  **Correct-by-construction only; never run on Windows yet.**

Run: `python win_agent.py --mock` (any OS) or `python win_agent.py`
(Windows; on non-Windows falls back to mock with a loud stderr warning).
On Windows install one of: `pip install uiautomation` (preferred) or
`pip install pywinauto`. No other dependencies (stdlib HTTP server).

## Tests (local, mock only)

`python3 test_win_agent.py` — 8/8 passed 2026-12-20 (1.5 s):
mock tree contract validation, id uniqueness/stability, disabled+offscreen
click rejection, type-into-edit value round-trip + type-into-button
rejection, key/xy-click recording, HTTP end-to-end (health/elements/act,
400 on malformed JSON), token 401/200 with open `/health`, UiaBackend
refuses non-Windows. This proves the contract and mock semantics only —
**not** UIA behaviour, pattern availability in real apps (Qt/Electron may
expose sparse trees, same lesson as AT-SPI vs wemeetapp), DPI scaling of
bbox vs click coordinates, or SendKeys reliability.

## Real-Windows verification checklist (pending, ai Windows guest)

1. `pip install uiautomation`, start agent, `GET /health` shows `backend: uia`.
2. Open Tencent Meeting / Notepad / Explorer; `/elements` returns non-trivial
   trees; spot-check names/bbox against the screen; note Qt/Electron gaps.
3. Click mute/raise-hand by `element_id`; type into chat edit; key Enter;
   verify effect on screen (sent ≠ executed — observe the app state).
4. DPI 125%/150%: bbox and click coordinates still land correctly.
5. Stale-id behaviour after window closes; latency of full-tree walk.
6. Only then wire into `meeting/middle.py` as a structured source and bump
   version. Until then this module is standalone and production files are
   untouched.

## Borrowed ideas / attribution

- UIA tree walk, control types and pattern names follow Microsoft UI
  Automation documentation and the public `uiautomation` / `pywinauto` APIs;
  no external code copied.
- HTTP contract (`/health`, `POST /act {kind}`, `elapsed_s`) mirrors
  VisionCore `meeting/middle.py` `:8770`; element fields align with the
  AT-SPI `/elements` shape consumed by `meeting/recognize.py`, extended with
  `control_type`/`patterns`/`enabled` per the module brief.
