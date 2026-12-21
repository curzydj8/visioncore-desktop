"""VisionCore InputGuard: human-takeover detection / agent emergency stop.

The guard watches *input state only* -- mouse position, input idle time,
foreground window title.  It never reads key contents, typed text, or
screen content.

State machine
-------------
idle          nobody is driving; agent may start.
agent_active  the agent recently moved/acted (self-reported); agent may
              continue.  Expires to idle after ``agent_quiet_s``.
human_active  human input seen that is not a mouse grab (idle time
              below the reset threshold, foreground-window change)
              with no agent running.  Agent actions are refused.
              Sustained input keeps refreshing the human-activity
              timestamp; the quiet timer only runs once idle time is
              back above the threshold.
takeover      a human moved the mouse (not explained by an agent
              self-reported move), or human input interrupted an active
              agent.  Agent actions are refused until the human has
              been quiet for ``takeover_quiet_s``.

Agent contract
--------------
Before every synthetic input action: ``decision = guard.check()`` and
only act when ``decision["allowed"]`` is True.
Before moving the mouse: ``guard.note_agent_move(x, y)`` so the guard
does not mistake the agent's own cursor motion for a human grab.
Before keyboard / window-changing actions: ``guard.note_agent_action()``
so the resulting idle-time reset / window change is not blamed on a
human.

Fail-closed: if the backend cannot be sampled, ``check()`` refuses.
"Cannot tell whether a human is driving" is never treated as "safe".

Backends: LinuxBackend (xdotool, optional xprintidle), WindowsBackend
(GetLastInputInfo / GetCursorPos / GetForegroundWindow via ctypes),
MockBackend (injectable position / idle / window for tests).
Pure standard library.

Spec: ~/workspace/visioncore/p0-spec-20261221.md (modules/input-guard/).
"""

from __future__ import annotations

import math
import platform
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

VERSION = "0.1.0"

IDLE = "idle"
AGENT_ACTIVE = "agent_active"
HUMAN_ACTIVE = "human_active"
TAKEOVER = "takeover"
STATES = (IDLE, AGENT_ACTIVE, HUMAN_ACTIVE, TAKEOVER)


@dataclass
class InputSample:
    """One backend observation.  None = signal unavailable on this host."""

    mouse_x: Optional[int] = None
    mouse_y: Optional[int] = None
    idle_ms: Optional[float] = None
    foreground_window: Optional[str] = None


class BackendError(RuntimeError):
    """The input backend could not produce a sample."""


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


class MockBackend:
    """Deterministic backend for tests; fields are set directly."""

    name = "mock"

    def __init__(
        self,
        mouse_x: int = 0,
        mouse_y: int = 0,
        idle_ms: Optional[float] = 60_000.0,
        foreground_window: Optional[str] = "Mock Window",
    ) -> None:
        self.mouse_x = mouse_x
        self.mouse_y = mouse_y
        self.idle_ms = idle_ms
        self.foreground_window = foreground_window
        self.fail_with: Optional[Exception] = None

    def set_mouse(self, x: int, y: int) -> None:
        self.mouse_x, self.mouse_y = x, y

    def sample(self) -> InputSample:
        if self.fail_with is not None:
            raise self.fail_with
        return InputSample(
            mouse_x=self.mouse_x,
            mouse_y=self.mouse_y,
            idle_ms=self.idle_ms,
            foreground_window=self.foreground_window,
        )


_MOUSE_RE = re.compile(r"^X=(-?\d+)\s*$", re.M)
_MOUSE_Y_RE = re.compile(r"^Y=(-?\d+)\s*$", re.M)


def parse_xdotool_mouselocation(text: str) -> tuple[int, int]:
    """Parse `xdotool getmouselocation --shell` output (X=.. / Y=..)."""
    mx = _MOUSE_RE.search(text or "")
    my = _MOUSE_Y_RE.search(text or "")
    if not mx or not my:
        raise BackendError("unparseable xdotool getmouselocation output: %r" % text)
    return int(mx.group(1)), int(my.group(1))


class LinuxBackend:
    """xdotool mouse + active window; xprintidle when available.

    Without xprintidle, idle_ms is None and the guard infers human
    activity from mouse / window changes only (per spec).
    """

    name = "linux-xdotool"

    def __init__(self, timeout_s: float = 2.0) -> None:
        self.timeout_s = timeout_s
        self._xdotool = shutil.which("xdotool")
        self._xprintidle = shutil.which("xprintidle")

    def _run(self, argv: list[str]) -> str:
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=self.timeout_s
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BackendError("%s failed: %s" % (argv[0], exc)) from exc
        if proc.returncode != 0:
            raise BackendError(
                "%s exited %d: %s" % (argv[0], proc.returncode, proc.stderr.strip())
            )
        return proc.stdout

    def sample(self) -> InputSample:
        if not self._xdotool:
            raise BackendError("xdotool not found on PATH")
        x, y = parse_xdotool_mouselocation(
            self._run([self._xdotool, "getmouselocation", "--shell"])
        )
        window: Optional[str] = None
        try:
            window = self._run(
                [self._xdotool, "getactivewindow", "getwindowname"]
            ).strip() or None
        except BackendError:
            window = None  # no active window is not a sampling failure
        idle_ms: Optional[float] = None
        if self._xprintidle:
            try:
                idle_ms = float(self._run([self._xprintidle]).strip())
            except (BackendError, ValueError):
                idle_ms = None
        return InputSample(mouse_x=x, mouse_y=y, idle_ms=idle_ms,
                           foreground_window=window)


class WindowsBackend:
    """GetLastInputInfo idle time + cursor pos + foreground title.

    ctypes against user32/kernel32; only constructible on Windows.
    """

    name = "windows-getlastinputinfo"

    def __init__(self) -> None:
        if platform.system() != "Windows":
            raise BackendError("WindowsBackend requires Windows")
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

        self._LASTINPUTINFO = LASTINPUTINFO
        self._POINT = wintypes.POINT

    def sample(self) -> InputSample:
        ctypes = self._ctypes
        info = self._LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(self._LASTINPUTINFO)
        if not self._user32.GetLastInputInfo(ctypes.byref(info)):
            raise BackendError("GetLastInputInfo failed")
        # DWORD tick arithmetic wraps at 2**32; mask to stay correct.
        idle_ms = float((self._kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF)

        point = self._POINT()
        if not self._user32.GetCursorPos(ctypes.byref(point)):
            raise BackendError("GetCursorPos failed")

        window: Optional[str] = None
        hwnd = self._user32.GetForegroundWindow()
        if hwnd:
            length = self._user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                if self._user32.GetWindowTextW(hwnd, buf, length + 1):
                    window = buf.value or None
        return InputSample(mouse_x=int(point.x), mouse_y=int(point.y),
                           idle_ms=idle_ms, foreground_window=window)


def default_backend() -> Any:
    system = platform.system()
    if system == "Windows":
        return WindowsBackend()
    if system == "Linux":
        return LinuxBackend()
    raise BackendError("no InputGuard backend for platform %r" % system)


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------


def _dist_to_segment(px: float, py: float, ax: float, ay: float,
                     bx: float, by: float) -> float:
    """Distance from point P to segment AB (agent-move corridor check)."""
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    if length_sq == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_sq))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


class InputGuard:
    """Human-takeover state machine over an input backend.

    ``clock`` is injectable (monotonic seconds) for deterministic tests.
    The guard only advances when poll()/check() is called; callers that
    need continuous detection should poll on a timer.
    """

    def __init__(
        self,
        backend: Any = None,
        clock: Callable[[], float] = time.monotonic,
        move_epsilon_px: float = 2.0,
        agent_move_tolerance_px: float = 16.0,
        agent_move_ttl_s: float = 2.0,
        agent_action_suppress_s: float = 2.0,
        agent_quiet_s: float = 5.0,
        human_quiet_s: float = 3.0,
        takeover_quiet_s: float = 5.0,
        idle_reset_threshold_ms: float = 1000.0,
    ) -> None:
        self.backend = backend if backend is not None else default_backend()
        self._clock = clock
        self.move_epsilon_px = move_epsilon_px
        self.agent_move_tolerance_px = agent_move_tolerance_px
        self.agent_move_ttl_s = agent_move_ttl_s
        self.agent_action_suppress_s = agent_action_suppress_s
        self.agent_quiet_s = agent_quiet_s
        self.human_quiet_s = human_quiet_s
        self.takeover_quiet_s = takeover_quiet_s
        self.idle_reset_threshold_ms = idle_reset_threshold_ms
        # Level-based idle detection (idle < threshold = recent input)
        # needs suppression to cover the whole threshold window after
        # a noted agent action; otherwise the agent's own input would
        # still read as "recent" when a short suppression expires.
        self._suppress_s = max(
            agent_action_suppress_s, idle_reset_threshold_ms / 1000.0
        )

        self._lock = threading.Lock()
        self._state = IDLE
        self._last_sample: Optional[InputSample] = None
        self._last_error: Optional[str] = None
        self._last_reason = "initialised"
        self._last_human_at: Optional[float] = None
        self._last_agent_at: Optional[float] = None
        # Pending self-reported agent moves: (from_x, from_y, to_x, to_y, expires)
        self._expected_moves: list[tuple] = []
        self._suppress_until = 0.0  # idle/window signals blamed on agent

    # -- agent self-reporting -------------------------------------------

    def note_agent_move(self, x: int, y: int) -> None:
        """Register an imminent agent mouse move to (x, y).

        Observed motion inside the corridor from the last known cursor
        position to (x, y), within the TTL, is treated as the agent's
        own and never as a human grab.  Motion far off that corridor is
        still a takeover.
        """
        now = self._clock()
        with self._lock:
            if self._last_sample is not None and self._last_sample.mouse_x is not None:
                from_x, from_y = self._last_sample.mouse_x, self._last_sample.mouse_y
            else:
                from_x, from_y = x, y
            self._expected_moves.append(
                (from_x, from_y, x, y, now + self.agent_move_ttl_s)
            )
            self._last_agent_at = now
            self._suppress_until = max(
                self._suppress_until, now + self._suppress_s
            )
            if self._state == IDLE:
                self._state = AGENT_ACTIVE
                self._last_reason = "agent move noted"

    def note_agent_action(self) -> None:
        """Register an imminent non-mouse agent action (key, click that
        may change the foreground window, ...)."""
        now = self._clock()
        with self._lock:
            self._last_agent_at = now
            self._suppress_until = max(
                self._suppress_until, now + self._suppress_s
            )
            if self._state == IDLE:
                self._state = AGENT_ACTIVE
                self._last_reason = "agent action noted"

    # -- polling / decision ----------------------------------------------

    def poll(self) -> dict:
        """Sample the backend once, advance the state machine, return status."""
        now = self._clock()
        try:
            sample = self.backend.sample()
        except Exception as exc:  # fail closed, keep last state
            with self._lock:
                self._last_error = "%s: %s" % (type(exc).__name__, exc)
                self._last_reason = "backend sample failed"
                return self._status_locked(now)
        with self._lock:
            self._last_error = None
            self._advance_locked(sample, now)
            self._last_sample = sample
            return self._status_locked(now)

    def check(self) -> dict:
        """Poll, then decide whether the agent may act right now.

        Returns the status dict plus ``allowed``/``reason``.  Refused in
        human_active and takeover, and whenever the backend cannot be
        sampled (fail-closed).
        """
        status = self.poll()
        if status["error"] is not None:
            status["allowed"] = False
            status["reason"] = "input backend unavailable: " + status["error"]
        elif status["state"] in (HUMAN_ACTIVE, TAKEOVER):
            status["allowed"] = False
            status["reason"] = "human is driving (%s): %s" % (
                status["state"], status["detail"])
        else:
            status["allowed"] = True
            status["reason"] = "no human input detected (%s)" % status["state"]
        return status

    def allowed(self) -> bool:
        return bool(self.check()["allowed"])

    def state(self) -> str:
        with self._lock:
            return self._state

    def reset(self) -> None:
        """Operator override: back to idle, re-baseline on next poll.

        Use only on explicit human instruction (e.g. "resume"), never
        automatically to clear a takeover.  Note the next poll still
        judges idle_ms by its absolute value: if input was recent
        (< threshold) the guard goes straight back to human_active.
        """
        with self._lock:
            self._state = IDLE
            self._last_sample = None
            self._expected_moves.clear()
            self._last_human_at = None
            self._last_error = None
            self._last_reason = "reset by operator"

    # -- state machine internals ------------------------------------------

    def _advance_locked(self, sample: InputSample, now: float) -> None:
        prev = self._last_sample
        self._expected_moves = [m for m in self._expected_moves if m[4] >= now]

        human_mouse = False
        human_other = False
        detail = ""

        suppressed = now <= self._suppress_until
        # Idle time below the threshold is itself evidence of recent
        # human input -- not just a downward edge.  A human typing
        # continuously keeps idle_ms low with no new edge; treating
        # only the edge as activity let the quiet timers expire and
        # re-allow the agent mid-typing (P0-4).  This also covers the
        # first sample (prev is None): judge by the absolute idle
        # value instead of baselining blindly.  Agent self-reported
        # actions suppress this signal for agent_action_suppress_s;
        # if input is still recent after suppression expires, it is
        # (re-)detected here.
        if (
            not suppressed
            and sample.idle_ms is not None
            and sample.idle_ms < self.idle_reset_threshold_ms
        ):
            human_other = True
            detail = "input idle below threshold (recent keyboard/click)"

        if prev is not None:
            # Mouse motion not explained by a self-reported agent move.
            if (
                sample.mouse_x is not None and prev.mouse_x is not None
                and math.hypot(sample.mouse_x - prev.mouse_x,
                               sample.mouse_y - prev.mouse_y) > self.move_epsilon_px
            ):
                if self._explained_by_agent_move(sample):
                    self._last_agent_at = now
                    detail = "agent cursor motion"
                else:
                    human_mouse = True
                    detail = "unexplained mouse move to (%s,%s)" % (
                        sample.mouse_x, sample.mouse_y)

            # Foreground window change not caused by a noted agent action.
            if (
                not suppressed
                and sample.foreground_window is not None
                and prev.foreground_window is not None
                and sample.foreground_window != prev.foreground_window
            ):
                human_other = True
                detail = detail or "foreground window changed to %r" % (
                    sample.foreground_window,)

        if human_mouse or human_other:
            self._last_human_at = now
            if human_mouse or self._state == AGENT_ACTIVE:
                # Mouse grab always takes over; any human input that
                # interrupts a running agent also takes over.
                self._state = TAKEOVER
            elif self._state != TAKEOVER:
                self._state = HUMAN_ACTIVE
            self._last_reason = detail
            return

        # No new human input: apply quiet-period transitions.
        if self._state == TAKEOVER:
            if self._last_human_at is not None and \
                    now - self._last_human_at >= self.takeover_quiet_s:
                self._state = IDLE
                self._last_reason = "human quiet after takeover"
        elif self._state == HUMAN_ACTIVE:
            if self._last_human_at is not None and \
                    now - self._last_human_at >= self.human_quiet_s:
                self._state = IDLE
                self._last_reason = "human quiet"
        elif self._state == AGENT_ACTIVE:
            if self._last_agent_at is not None and \
                    now - self._last_agent_at >= self.agent_quiet_s:
                self._state = IDLE
                self._last_reason = "agent quiet"
        elif detail:
            self._last_reason = detail

    def _explained_by_agent_move(self, sample: InputSample) -> bool:
        for from_x, from_y, to_x, to_y, _expires in self._expected_moves:
            if _dist_to_segment(sample.mouse_x, sample.mouse_y,
                                from_x, from_y, to_x, to_y) \
                    <= self.agent_move_tolerance_px:
                return True
        return False

    def _status_locked(self, now: float) -> dict:
        sample = self._last_sample
        return {
            "state": self._state,
            "detail": self._last_reason,
            "error": self._last_error,
            "backend": getattr(self.backend, "name", type(self.backend).__name__),
            "mouse": (
                [sample.mouse_x, sample.mouse_y]
                if sample is not None and sample.mouse_x is not None else None
            ),
            "idle_ms": sample.idle_ms if sample is not None else None,
            "foreground_window": (
                sample.foreground_window if sample is not None else None
            ),
            "last_human_at": self._last_human_at,
            "last_agent_at": self._last_agent_at,
            "now": now,
        }
