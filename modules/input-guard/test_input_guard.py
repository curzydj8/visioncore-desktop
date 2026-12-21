"""Tests for input_guard.py (state machine + Mock backend).

All timing is driven by an injected fake clock and all input by a
MockBackend, so these tests are deterministic and touch no real input.
"""

import unittest

from input_guard import (
    AGENT_ACTIVE,
    HUMAN_ACTIVE,
    IDLE,
    TAKEOVER,
    BackendError,
    InputGuard,
    MockBackend,
    parse_xdotool_mouselocation,
)


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_guard(**kwargs):
    clock = FakeClock()
    backend = MockBackend(mouse_x=100, mouse_y=100, idle_ms=60_000.0,
                          foreground_window="App")
    guard = InputGuard(backend=backend, clock=clock, **kwargs)
    guard.poll()  # establish baseline
    return guard, backend, clock


class InputGuardTests(unittest.TestCase):
    def test_idle_allows_agent(self):
        guard, _backend, _clock = make_guard()
        decision = guard.check()
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["state"], IDLE)

    def test_human_mouse_move_triggers_takeover_and_check_refuses(self):
        guard, backend, _clock = make_guard()
        backend.set_mouse(400, 300)  # human grab, no agent self-report
        decision = guard.check()
        self.assertEqual(decision["state"], TAKEOVER)
        self.assertFalse(decision["allowed"])
        self.assertIn("human is driving", decision["reason"])

    def test_agent_self_reported_move_no_false_positive(self):
        guard, backend, _clock = make_guard()
        guard.note_agent_move(500, 500)
        backend.set_mouse(300, 300)  # mid-flight, inside the corridor
        self.assertTrue(guard.check()["allowed"])
        backend.set_mouse(500, 500)  # arrival
        decision = guard.check()
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["state"], AGENT_ACTIVE)

    def test_move_far_off_agent_corridor_is_takeover(self):
        guard, backend, _clock = make_guard()
        guard.note_agent_move(500, 100)      # agent heading right
        backend.set_mouse(100, 600)          # human yanks it down instead
        decision = guard.check()
        self.assertEqual(decision["state"], TAKEOVER)
        self.assertFalse(decision["allowed"])

    def test_human_move_after_agent_move_ttl_expires(self):
        guard, backend, clock = make_guard(agent_move_ttl_s=2.0)
        guard.note_agent_move(500, 500)
        backend.set_mouse(500, 500)
        self.assertTrue(guard.check()["allowed"])
        clock.advance(3.0)                    # TTL long gone
        backend.set_mouse(200, 200)           # now a human move
        self.assertEqual(guard.check()["state"], TAKEOVER)

    def test_keyboard_idle_reset_is_human_active_and_refuses(self):
        guard, backend, _clock = make_guard()
        backend.idle_ms = 50.0  # was 60s idle, suddenly active: a keypress
        decision = guard.check()
        self.assertEqual(decision["state"], HUMAN_ACTIVE)
        self.assertFalse(decision["allowed"])

    def test_agent_action_suppresses_idle_and_window_signals(self):
        guard, backend, _clock = make_guard()
        guard.note_agent_action()             # agent types / opens window
        backend.idle_ms = 50.0
        backend.foreground_window = "New Window"
        decision = guard.check()
        self.assertTrue(decision["allowed"])
        self.assertEqual(decision["state"], AGENT_ACTIVE)

    def test_foreground_window_change_is_human_active(self):
        guard, backend, _clock = make_guard()
        backend.foreground_window = "Browser"
        self.assertEqual(guard.check()["state"], HUMAN_ACTIVE)
        self.assertFalse(guard.allowed())

    def test_human_input_interrupting_agent_is_takeover(self):
        guard, backend, clock = make_guard()
        guard.note_agent_action()
        self.assertEqual(guard.check()["state"], AGENT_ACTIVE)
        clock.advance(3.0)                    # suppression window over,
        backend.idle_ms = 60_000.0            # agent still active (<5s)
        guard.poll()
        backend.idle_ms = 10.0                # human presses a key
        self.assertEqual(guard.check()["state"], TAKEOVER)

    def test_takeover_recovers_after_human_quiet(self):
        guard, backend, clock = make_guard(takeover_quiet_s=5.0)
        backend.set_mouse(400, 300)
        self.assertEqual(guard.check()["state"], TAKEOVER)
        clock.advance(4.0)
        self.assertFalse(guard.check()["allowed"])   # still holding
        clock.advance(1.5)                            # quiet long enough
        decision = guard.check()
        self.assertEqual(decision["state"], IDLE)
        self.assertTrue(decision["allowed"])

    def test_continued_human_motion_extends_takeover(self):
        guard, backend, clock = make_guard(takeover_quiet_s=5.0)
        backend.set_mouse(400, 300)
        guard.check()
        clock.advance(4.0)
        backend.set_mouse(450, 320)           # human still driving
        guard.check()
        clock.advance(4.0)
        self.assertFalse(guard.check()["allowed"])
        clock.advance(1.5)
        self.assertTrue(guard.check()["allowed"])

    def test_human_active_recovers_after_quiet(self):
        guard, backend, clock = make_guard(human_quiet_s=3.0)
        backend.idle_ms = 50.0
        self.assertEqual(guard.check()["state"], HUMAN_ACTIVE)
        backend.idle_ms = 3_500.0
        clock.advance(3.5)
        self.assertEqual(guard.check()["state"], IDLE)

    def test_agent_active_expires_to_idle(self):
        guard, _backend, clock = make_guard(agent_quiet_s=5.0)
        guard.note_agent_move(100, 100)
        self.assertEqual(guard.check()["state"], AGENT_ACTIVE)
        clock.advance(6.0)
        self.assertEqual(guard.check()["state"], IDLE)

    def test_small_jitter_below_epsilon_ignored(self):
        guard, backend, _clock = make_guard(move_epsilon_px=2.0)
        backend.set_mouse(101, 101)
        self.assertTrue(guard.check()["allowed"])

    def test_backend_failure_fails_closed(self):
        guard, backend, _clock = make_guard()
        backend.fail_with = BackendError("xdotool died")
        decision = guard.check()
        self.assertFalse(decision["allowed"])
        self.assertIn("backend unavailable", decision["reason"])

    def test_reset_is_operator_override(self):
        guard, backend, _clock = make_guard()
        backend.set_mouse(400, 300)
        self.assertEqual(guard.check()["state"], TAKEOVER)
        guard.reset()
        decision = guard.check()  # re-baselines at current position
        self.assertEqual(decision["state"], IDLE)
        self.assertTrue(decision["allowed"])

    def test_first_sample_is_baseline_not_takeover(self):
        # Mouse position / window on the first sample have no baseline,
        # so they alone never trigger; with idle time high the agent
        # is allowed.
        clock = FakeClock()
        backend = MockBackend(mouse_x=999, mouse_y=888, idle_ms=60_000.0,
                              foreground_window="Whatever")
        guard = InputGuard(backend=backend, clock=clock)
        self.assertTrue(guard.check()["allowed"])

    def test_first_sample_low_idle_is_human_active(self):
        # Regression P0-4/P1-14: prev=None must judge idle_ms by its
        # absolute value.  Input 0ms ago on the very first poll means
        # a human was already driving before the guard started.
        clock = FakeClock()
        backend = MockBackend(mouse_x=999, mouse_y=888, idle_ms=0.0,
                              foreground_window="Whatever")
        guard = InputGuard(backend=backend, clock=clock)
        decision = guard.check()
        self.assertEqual(decision["state"], HUMAN_ACTIVE)
        self.assertFalse(decision["allowed"])

    def test_sustained_typing_never_expires_to_allowed(self):
        # Regression P0-4: idle_ms stays low while the human keeps
        # typing (no new downward edge).  Each poll must refresh the
        # human timestamp; the quiet timer must not expire mid-typing.
        guard, backend, clock = make_guard(human_quiet_s=3.0)
        backend.idle_ms = 150.0
        self.assertFalse(guard.check()["allowed"])
        for _ in range(6):
            clock.advance(1.0)          # 6s total, well past quiet 3s
            backend.idle_ms = 150.0     # still typing
            decision = guard.check()
            self.assertEqual(decision["state"], HUMAN_ACTIVE)
            self.assertFalse(decision["allowed"])
        # Human actually stops: idle climbs above threshold, then the
        # quiet period runs and the agent is allowed again.
        backend.idle_ms = 10_000.0
        clock.advance(3.5)
        self.assertTrue(guard.check()["allowed"])

    def test_sustained_input_extends_takeover(self):
        guard, backend, clock = make_guard(takeover_quiet_s=5.0)
        backend.set_mouse(400, 300)     # human grab -> takeover
        self.assertEqual(guard.check()["state"], TAKEOVER)
        for _ in range(8):
            clock.advance(1.0)          # 8s > takeover_quiet_s
            backend.idle_ms = 100.0     # human keeps typing/clicking
            decision = guard.check()
            self.assertEqual(decision["state"], TAKEOVER)
            self.assertFalse(decision["allowed"])

    def test_low_idle_after_agent_suppression_expires_is_human(self):
        # Human starts during the agent-action suppression window and
        # keeps going: once suppression expires, the still-low idle
        # must be detected (level, not edge).
        guard, backend, clock = make_guard(agent_action_suppress_s=2.0)
        guard.note_agent_action()
        backend.idle_ms = 50.0
        self.assertTrue(guard.check()["allowed"])   # suppressed
        clock.advance(2.5)                          # suppression over
        backend.idle_ms = 50.0                      # still typing
        decision = guard.check()
        self.assertFalse(decision["allowed"])
        self.assertIn(decision["state"], (HUMAN_ACTIVE, TAKEOVER))


    def test_agent_input_not_blamed_when_threshold_exceeds_suppression(self):
        # Level detection + threshold (5s) longer than the configured
        # suppression (2s): the agent's own noted action must not read
        # as human input once the short suppression would have expired.
        guard, backend, clock = make_guard(
            agent_action_suppress_s=2.0, idle_reset_threshold_ms=5_000.0
        )
        guard.note_agent_action()
        clock.advance(2.5)
        backend.idle_ms = 2_500.0   # exactly the agent's action age
        self.assertTrue(guard.check()["allowed"])
        clock.advance(3.0)          # suppression (extended to 5s) over
        backend.idle_ms = 100.0     # fresh input now: human
        self.assertFalse(guard.check()["allowed"])


class BackendParseTests(unittest.TestCase):
    def test_parse_xdotool_mouselocation(self):
        text = "X=640\nY=480\nSCREEN=0\nWINDOW=12345\n"
        self.assertEqual(parse_xdotool_mouselocation(text), (640, 480))
        self.assertEqual(parse_xdotool_mouselocation("X=-5\nY=0\n"), (-5, 0))

    def test_parse_xdotool_garbage_raises(self):
        with self.assertRaises(BackendError):
            parse_xdotool_mouselocation("no coordinates here")


if __name__ == "__main__":
    unittest.main()
