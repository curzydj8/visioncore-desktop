# VisionCore Windows Agent + UIA Skeleton (Module A)

Status: **real-Windows verified 2026-12-20** on ai win10 guest
(Win10 19045, 1024x768, DPI 100%), checklist items 1/2/3/5 below; item 4
(DPI 125%/150%) and Tencent Meeting tree NOT tested. Core code authored by
Astra (`gpt-6.3-astra` via AIPOCH gateway, 2026-12-20), integrated by till.
First real run found a blocking bug: HTTP handler threads had no COM
apartment, `/elements` disconnected with "Can not load
UIAutomationCore.dll". Fixed by wrapping backend calls in
`UIAutomationInitializerInThread` (`_com_scope`) plus a 500 JSON guard on
`/elements`; mock tests still 8/8. Agent must run in the interactive
console session (started via `schtasks /IT`), SSH session 0 cannot see the
desktop. Full-tree walk 510-578 elements took 2.7-4.4 s; act calls
0.5-1.2 s. Stale-id hazard confirmed: clicking a closed window's cached id
returned `ok:true` (false positive), and path ids are reused by other
windows after re-walk — always re-fetch `/elements` immediately before act
and verify effect, never trust `ok` alone.

**P0 round 2026-12-30 (v0.3.0, guest-verified, tests 58/58):** drag
action, modifier key combos (dialect-aware SendKeys: uiautomation
`{Ctrl}s`, pywinauto `^s` — mixing them types literal characters,
found on guest), 0-1000 normalized coordinates, `pixel_color`
expectation, screen/DPI in /health with in-process DPI awareness
(verified at 100%/125%/150%), WIN_TOKEN enforced on non-loopback
bind (401 without token, executor client passes with Bearer).
Paint 5-colour drag+pixel verification exact; Ctrl+S/Ctrl+Shift+T/
Alt+F4 verified. Scoped-find bench: Notepad warm p95 ~106ms, heavy
WPF window (v2rayN) 2.68s — pattern probing is the bottleneck.
See ../REAL-VALIDATION-20261230.md.

**P0 upgrade 2026-12-21 (v0.2.0):** per-window scoped query (`GET /windows`,
`GET /elements?window=`, `GET /find`) to kill the 3 s full-tree walk,
`snapshot_id` + ElementRef on every element, ref-based `POST /act` with
pre-execution resolve (ambiguous/gone never execute), `expect`-based
post-action verification (`executed != verified`; unverified expectation
=> `ok:false`), and `GET /input-state`. Resolve/verify logic is embedded
in `win_agent.py` so the agent stays a single deployable file.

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
set, `/elements`, `/windows`, `/find`, `/input-state` and `/act` require
`Authorization: Bearer <token>` (constant-time compare); `/health` stays
open. Binding a non-loopback `--host` without `VISIONCORE_WIN_TOKEN`
refuses to start (exit 2) — no-token operation is loopback-only.
All public backend operations (snapshot/windows/find/act resolve+execute)
are serialized on one lock per backend, so a concurrent request cannot
replace the element cache between resolve and execute.

### `GET /health`

```json
{"ok": true, "agent": "visioncore-win-agent", "version": "0.3.0",
 "backend": "mock|uia", "platform": "win32|linux|...",
 "elements_cached": 17, "started": 1766200000.0}
```

### `GET /windows`

Shallow top-level window list only (root children, no subtree walk — the
fast way to discover what to scope to):

```json
{"ok": true, "source": "uia|mock", "snapshot_id": "<uuid>", "count": 2,
 "elapsed_s": 0.01, "windows": [ <element>, ... ]}
```

### `GET /elements?max=800&depth=8[&window=<name substring>]`

Without `window`: full desktop walk (slow, 2.7-4.4 s measured). With
`window`: only top-level windows whose name contains the substring
(case-insensitive) are walked, each returned as a depth-0 root with its
subtree; unknown window => empty list. Every snapshot carries a fresh
`snapshot_id` (uuid) and every element carries a `ref` (below).

```json
{"ok": true, "source": "uia|mock", "snapshot_id": "<uuid>", "window": null,
 "count": 17, "truncated": false, "elapsed_s": 0.004,
 "elements": [ <element>, ... ]}
```

### `GET /find?name=&type=&window=&max=&depth=`

Filtered query over a (window-scoped when `window` given) snapshot:
`name`/`window` case-insensitive substring, `type` (alias `control_type`)
exact. Returns `{"ok", "source", "snapshot_id", "count", "elements",
"elapsed_s"}`; matched elements carry `ref` for direct use in `/act`.

### `GET /input-state`

```json
{"ok": true, "idle_ms": 1234, "foreground_window": "Notepad",
 "source": "windows|mock", "backend": "uia|mock", "elapsed_s": 0.001}
```

Windows: `GetLastInputInfo` idle milliseconds (DWORD tick arithmetic,
wrap-safe) + `GetForegroundWindow` title, via ctypes. Mock: deterministic
`idle_ms: 0`, `foreground_window: "Meeting"`. For InputGuard-style
human-takeover detection; reports timing/title only, never input content.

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
| `automation_id` | str, optional | UIA `AutomationId` when non-empty |
| `ref` | object | ElementRef (below), attached to every element in every snapshot |
| `source` / `confidence` | str / float | `"uia"`/`1.0` structured, `"mock"` in tests |

ElementRef — the stable handle to act on instead of a raw path id:

```json
{"snapshot_id": "<uuid>", "element_id": "0/2/1", "window_name": "Meeting",
 "control_type": "edit", "name": "Chat input",
 "automation_id": "chat-input", "bbox": [30, 420, 470, 470]}
```

`window_name` is the element's top-level window. Resolution
(`resolve_ref`, embedded): same snapshot + id + name/type match = `exact`;
otherwise semantic match on (window subtree, control_type, name,
automation_id when present): unique = `relocated`, multiple =
`ambiguous` (never guessed; bbox only as last-resort disambiguator,
only with a unique nearest centre within 100px of the ref centre by
default — `max_bbox_distance_px` to configure), zero = `gone`.

### `POST /act`

Mirrors 8770 (`kind` + `elapsed_s` in reply), extended with element addressing:

```json
{"kind": "click", "element_id": "0/1", "snapshot_id": "<uuid>"}  // direct: snapshot_id must match current cache version
{"kind": "click", "x": 640, "y": 360}         // 8770-compatible coordinate click (unverified_path)
{"kind": "type", "element_id": "0/2/1", "snapshot_id": "<uuid>", "text": "hello"}  // requires value/text pattern
{"kind": "key", "key": "Enter"}               // Enter/Escape/Tab/space/F1..F12/ctrl+...
{"kind": "click", "ref": {<ElementRef>}}      // preferred: resolved on a fresh scoped snapshot first
{"kind": "type", "ref": {<ElementRef>}, "text": "hello",
 "expect": {"type": "value_equals", "ref": {<ElementRef>}, "text": "hello"}}
```

With `ref`: a fresh snapshot scoped to `ref.window_name` is taken and the
ref resolved before anything executes; `ambiguous`/`gone` return
`executed: false` and never touch the desktop (this is the stale-id fix —
a reused path id with a different name/type no longer false-positives).
With `expect` (alias `expectation`): after execution the tree is
re-queried (same scope) and the expectation verified. Expectation types:
`value_equals` / `value_contains` / `name_equals` (`ref|element_id`,
`text`), `enabled_equals` (`ref|element_id`, `enabled`), `focused`
(`ref|element_id`), `element_gone` (`ref`), `element_appears` (`name`,
optional `control_type`/`window`). Insufficient evidence (e.g. element
exposes no value) verifies as `unknown`, never as success.

Unified reply: `{"executed": bool, "verified": bool|null, "ok": bool,
"verification": {"verified", "status": "verified|failed|unknown",
"evidence"}|null, "error": str|null, "resolution": {...}?, "kind": ...,
"before_snapshot_id": ..., "after_snapshot_id": ..., "elapsed_s": ...}`.
`ok = executed and verified is not False` — with an expectation, only
`verified: true` gives `ok: true`; executed-but-unverified is `ok: false`.
Without an expectation `verified`/`verification` are `null`.
Direct `element_id` (no `ref`) requires `snapshot_id` equal to the
backend's current snapshot/cache version (from the latest
`/elements`/`/find`/`/windows`); missing or stale → `executed: false`,
nothing runs. Bare `x,y`/`key` still execute but the reply carries
`unverified_path: true` (ref/direct paths: `false`).
`element_appears`/`element_gone` are transition claims: they check the
before snapshot (already-present → `failed`, multi-match → `unknown`;
never-present → `unknown`), never verify on after-state alone.
`value_contains` with empty `text` is `unknown`.
Note mock `type` appends to the existing value while UIA `type` uses
ValuePattern `SetValue` (replace) when available — write expectations
accordingly. Malformed JSON → HTTP 400; unknown route → 404;
missing/wrong token → 401; POST body over 1 MiB → 413, invalid/negative
Content-Length → 400. Prefer `ref` over direct `element_id`.

## Backends

- `MockBackend` — deterministic fake tree (17 elements, two top-level
  windows: Meeting with mute×2 (duplicate name/type, distinct
  automation_ids)/raise-hand buttons, chat edit, member list, one disabled
  button, one offscreen element; Notes with its own mute + note edit).
  Full act semantics incl. value/focus state. Runs anywhere; this is what
  the tests exercise.
- `UiaBackend` — real Windows, lazy-imports `uiautomation` first, falls back
  to `pywinauto` (UIA backend). Walks the desktop root (or only matching
  top-level window subtrees when scoped) with depth/element caps, maps
  control types/bounding rectangles/patterns/automation_id per element
  with per-pattern guards, caches id→control from the last snapshot for
  act-by-id. `/windows` reads root children only. Raises `RuntimeError`
  on non-Windows or missing libraries. Base verified on guest 2026-12-20;
  P0 paths not yet guest-verified.

Run: `python win_agent.py --mock` (any OS) or `python win_agent.py`
(Windows; on non-Windows falls back to mock with a loud stderr warning).
On Windows install one of: `pip install uiautomation` (preferred) or
`pip install pywinauto`. No other dependencies (stdlib HTTP server).

## Tests (local, mock only)

`python3 test_win_agent.py` — 46/46 passed 2026-12-21 after the P0 fix
round (29 before it; direct-`element_id` tests updated to the
snapshot_id contract): mock tree contract validation, id
uniqueness/stability, disabled+offscreen click rejection, type-into-edit
value round-trip + type-into-button rejection, key/xy-click recording,
HTTP end-to-end (health/elements/act, 400 on malformed JSON), token
401/200 with open `/health`, UiaBackend refuses non-Windows; plus P0:
`/windows` shallow list, window-scoped `/elements`, snapshot_id/ref
fields, `/find` filters, mock `/input-state`, resolve
exact/relocated/ambiguous (equidistant duplicates)/bbox-nearest/
automation_id/gone, verify all expectation types incl. failed/unknown
never verifying, ref act relocated, ambiguous/gone refs never execute,
expect verified => `ok:true`, expect failed => executed but `ok:false`,
HTTP ref+expect end-to-end. This proves the contract and mock semantics
only — **not** UIA behaviour, pattern availability in real apps
(Qt/Electron may expose sparse trees, same lesson as AT-SPI vs
wemeetapp), DPI scaling of bbox vs click coordinates, SendKeys
reliability, or the P0 paths on real Windows (scoped walk timing,
GetLastInputInfo) — guest verification still owed at integration.

## Real-Windows verification checklist (run 2026-12-20, ai win10 guest)

1. ✅ `pip install uiautomation` (2.0.29), agent in console session via
   schtasks /IT, `GET /health` shows `backend: uia`.
2. ✅ Notepad (26 descendants, edit `文本编辑器` value pattern) and Explorer
   (67 descendants) trees non-trivial; names/bbox spot-checked against
   virsh screenshot, match. Tencent Meeting not opened (no account login).
   WPF app (v2rayN) tree huge: 436 of 578 elements — walk cost dominated by
   data grids; consider per-window scoping before production use.
3. ✅ Type into Notepad edit by element_id, value read back exact; invoke
   click dismissed a dialog (OK button) and raised Notepad via taskbar;
   coordinate click + `{END}` + Enter produced newline (status 第 2 行).
   Mute/raise-hand not tested (no meeting login).
4. ⏳ DPI 125%/150% not tested; current AppliedDPI 96 (100%), bbox = screen
   coordinates verified at 100% only.
5. ⚠️ Stale id after window close returns `ok:true` false positive; ids
   reused after re-walk. Latency: full walk 2.7-4.4 s, act 0.5-1.2 s.
   P0 v0.2.0 addresses both (ref resolve + scoped walk + expect verify),
   mock-tested only; re-run this item on the guest after deployment:
   closed-window ref must return `executed:false`, scoped walk timing,
   `/input-state` idle/title sanity. 2026-12-21 P0 fix round also gates
   direct `element_id` behind the current `snapshot_id` and serializes
   UIA operations on an RLock — both mock/stub-tested only, guest
   re-verification still owed.
6. Not yet wired into `meeting/middle.py`; standalone, production untouched.
   Before wiring: deploy v0.2.0 to guest and verify item 5, set
   `VISIONCORE_WIN_TOKEN`, decide exposure beyond guest loopback.

## Borrowed ideas / attribution

- UIA tree walk, control types and pattern names follow Microsoft UI
  Automation documentation and the public `uiautomation` / `pywinauto` APIs;
  no external code copied.
- HTTP contract (`/health`, `POST /act {kind}`, `elapsed_s`) mirrors
  VisionCore `meeting/middle.py` `:8770`; element fields align with the
  AT-SPI `/elements` shape consumed by `meeting/recognize.py`, extended with
  `control_type`/`patterns`/`enabled` per the module brief.
