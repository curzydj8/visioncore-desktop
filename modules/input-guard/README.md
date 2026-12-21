# VisionCore InputGuard (P0 module B2)

Human-takeover detection / agent emergency stop. Watches **input state
only** — mouse position, input idle time, foreground window title. It
never reads key contents, typed text, or screen content.

Spec: `~/workspace/visioncore/p0-spec-20261221.md`. Pure standard library.

## State machine

| state | meaning | agent may act? |
|---|---|---|
| `idle` | nobody driving | yes |
| `agent_active` | agent recently moved/acted (self-reported) | yes |
| `human_active` | human keyboard/window activity, no agent running | **no** |
| `takeover` | human grabbed the mouse, or human input interrupted a running agent | **no** |

Recovery is by quiet period: `human_active` clears after
`human_quiet_s` (default 3s) with no new human input, `takeover` after
`takeover_quiet_s` (default 5s), `agent_active` expires to `idle` after
`agent_quiet_s` (default 5s). Continued human motion extends the hold.
`reset()` is an explicit operator override ("resume") — never call it
automatically to clear a takeover.

## Agent contract

```python
from input_guard import InputGuard

guard = InputGuard()                    # backend auto-detected by platform
guard.poll()                            # baseline before starting

decision = guard.check()                # poll + decide
if not decision["allowed"]:
    stop_and_wait(decision["reason"])   # human is driving

guard.note_agent_move(x, y)             # BEFORE moving the mouse
move_mouse(x, y)
guard.note_agent_action()               # BEFORE typing / opening windows
type_text("...")
```

- `note_agent_move(x, y)` registers the intended cursor path. Observed
  motion inside the corridor from the last known position to `(x, y)`
  (within `agent_move_tolerance_px`, default 16px, and
  `agent_move_ttl_s`, default 2s) is the agent's own and never a false
  takeover. Motion far off that corridor is still a takeover — a human
  yanking the cursor mid-move is caught.
- `note_agent_action()` suppresses idle-time-reset and
  foreground-window-change signals for `agent_action_suppress_s`
  (default 2s), so the agent's own typing/window opening is not blamed
  on a human.
- **Fail-closed:** if the backend cannot be sampled, `check()` refuses.
  "Cannot tell whether a human is driving" is never "safe".
- The guard only advances on `poll()`/`check()`; poll on a timer for
  continuous detection.

`check()` returns `{allowed, reason, state, detail, error, backend,
mouse, idle_ms, foreground_window, last_human_at, last_agent_at, now}`.

## Backends

- `LinuxBackend` — `xdotool getmouselocation --shell` +
  `getactivewindow getwindowname`; `xprintidle` for idle time when
  present, otherwise idle is `None` and detection uses mouse + window
  changes only.
- `WindowsBackend` — `GetLastInputInfo` (idle ms, DWORD-wrap safe) +
  `GetCursorPos` + `GetForegroundWindow`/`GetWindowTextW` via ctypes.
  This mirrors the win-agent `GET /input-state` contract.
- `MockBackend` — settable mouse/idle/window (+ injectable failure) for
  tests; `InputGuard(backend=..., clock=...)` takes an injectable
  monotonic clock, so the whole state machine is deterministic in tests.

Not yet verified on a real desktop (Linux X11 session / Windows guest);
the state machine and parsers are unit-tested, backend sampling on real
hardware is the remaining validation step.

## Tests

```bash
cd modules/input-guard && python3 -m unittest test_input_guard -v
```

Covers: human mouse move → takeover + `check()` refusal, self-reported
agent move without false positive (incl. mid-flight corridor), off-
corridor grab during an agent move, TTL expiry, keyboard idle reset →
`human_active`, window change, human interrupting an active agent →
takeover, quiet-period recovery (incl. extension by continued motion),
backend failure fail-closed, operator reset, xdotool output parsing.
