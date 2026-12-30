"""Standard-library tests for win_agent.py."""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import unittest
from unittest import mock

import win_agent


class MockBackendTests(unittest.TestCase):
    def test_tree_is_valid(self) -> None:
        backend = win_agent.MockBackend()
        elements = backend.elements()
        self.assertGreater(len(elements), 0)
        self.assertEqual(win_agent.validate_snapshot(elements), [])

    def test_ids_are_unique_and_stable(self) -> None:
        backend = win_agent.MockBackend()
        first = backend.elements()
        second = backend.elements()
        first_ids = [element["id"] for element in first]
        second_ids = [element["id"] for element in second]
        self.assertEqual(len(first_ids), len(set(first_ids)))
        self.assertEqual(first_ids, second_ids)

    def test_disabled_and_offscreen_click_rejected(self) -> None:
        backend = win_agent.MockBackend()
        snap = backend.snapshot()
        self.assertEqual(
            backend.act({
                "kind": "click", "element_id": "0/5",
                "snapshot_id": snap["snapshot_id"],
            })["error"],
            "element_disabled",
        )
        self.assertEqual(
            backend.act({
                "kind": "click", "element_id": "0/6",
                "snapshot_id": snap["snapshot_id"],
            })["error"],
            "element_offscreen",
        )

    def test_type_updates_edit_value_and_rejects_button(self) -> None:
        backend = win_agent.MockBackend()
        snap = backend.snapshot()
        result = backend.act(
            {"kind": "type", "element_id": "0/2/1", "text": "Hello",
             "snapshot_id": snap["snapshot_id"]}
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["unverified_path"])
        edit = next(e for e in backend.elements() if e["id"] == "0/2/1")
        self.assertEqual(edit["value"], "Hello")
        snap = backend.snapshot()
        rejected = backend.act(
            {"kind": "type", "element_id": "0/1", "text": "no",
             "snapshot_id": snap["snapshot_id"]}
        )
        self.assertFalse(rejected["ok"])

    def test_key_and_xy_click_are_recorded(self) -> None:
        backend = win_agent.MockBackend()
        self.assertTrue(backend.act({"kind": "key", "key": "Enter"})["ok"])
        self.assertTrue(backend.act({"kind": "click", "x": 12, "y": 34})["ok"])
        self.assertEqual(
            backend.actions[0],
            {"kind": "key", "key": "Enter", "modifiers": [], "sendkeys": "{ENTER}"},
        )
        self.assertEqual(
            backend.actions[1], {"kind": "click", "x": 12, "y": 34}
        )


class _HttpBase(unittest.TestCase):
    def setUp(self) -> None:
        self._old_token = os.environ.get("VISIONCORE_WIN_TOKEN")
        os.environ.pop("VISIONCORE_WIN_TOKEN", None)
        self.backend = win_agent.MockBackend()
        self.server = win_agent.http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), win_agent.make_handler(self.backend)
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        if self._old_token is None:
            os.environ.pop("VISIONCORE_WIN_TOKEN", None)
        else:
            os.environ["VISIONCORE_WIN_TOKEN"] = self._old_token

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        raw = response.read()
        status = response.status
        connection.close()
        return status, json.loads(raw.decode("utf-8"))

class HttpTests(_HttpBase):
    def test_health_elements_act_and_malformed_json(self) -> None:
        status, health = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])
        status, elements = self.request("GET", "/elements?max=800&depth=8")
        self.assertEqual(status, 200)
        self.assertGreater(elements["count"], 0)
        status, action = self.request(
            "POST",
            "/act",
            b'{"kind":"key","key":"Enter"}',
            {"Content-Type": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(action["ok"])
        status, malformed = self.request(
            "POST", "/act", b"{", {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 400)
        self.assertFalse(malformed["ok"])

    def test_token_protects_elements_and_act_but_not_health(self) -> None:
        with mock.patch.dict(os.environ, {"VISIONCORE_WIN_TOKEN": "secret"}):
            # Handler captures the token when created, so use a second server.
            protected = win_agent.http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), win_agent.make_handler(self.backend)
            )
            thread = threading.Thread(target=protected.serve_forever, daemon=True)
            thread.start()
            old_server, old_thread, old_port = self.server, self.thread, self.port
            self.server, self.thread = protected, thread
            self.port = protected.server_address[1]
            try:
                self.assertEqual(self.request("GET", "/health")[0], 200)
                self.assertEqual(self.request("GET", "/elements")[0], 401)
                self.assertEqual(self.request("GET", "/windows")[0], 401)
                self.assertEqual(self.request("GET", "/find?name=Mute")[0], 401)
                self.assertEqual(self.request("GET", "/input-state")[0], 401)
                self.assertEqual(
                    self.request(
                        "GET",
                        "/windows",
                        headers={"Authorization": "Bearer secret"},
                    )[0],
                    200,
                )
                self.assertEqual(
                    self.request(
                        "GET",
                        "/elements",
                        headers={"Authorization": "Bearer secret"},
                    )[0],
                    200,
                )
                self.assertEqual(
                    self.request(
                        "POST",
                        "/act",
                        b'{"kind":"key","key":"Enter"}',
                        {"Authorization": "Bearer secret"},
                    )[0],
                    200,
                )
            finally:
                protected.shutdown()
                protected.server_close()
                thread.join(timeout=2)
                self.server, self.thread, self.port = old_server, old_thread, old_port


def chat_ref(backend: win_agent.MockBackend) -> dict:
    found = backend.find(name="Chat input", control_type="edit")
    assert found["count"] == 1
    return found["elements"][0]["ref"]


class ScopedQueryTests(unittest.TestCase):
    def test_windows_shallow_list(self) -> None:
        backend = win_agent.MockBackend()
        result = backend.windows()
        self.assertEqual([w["name"] for w in result["windows"]], ["Meeting", "Notes"])
        self.assertTrue(all(w["depth"] == 0 for w in result["windows"]))
        self.assertTrue(all(w["control_type"] == "window" for w in result["windows"]))
        for window in result["windows"]:
            self.assertEqual(window["ref"]["window_name"], window["name"])
            self.assertEqual(window["ref"]["snapshot_id"], result["snapshot_id"])

    def test_elements_scoped_to_window_subtree(self) -> None:
        backend = win_agent.MockBackend()
        notes = backend.snapshot(window="Notes")
        self.assertEqual(
            [e["id"] for e in notes["elements"]], ["1", "1/0", "1/1"]
        )
        self.assertTrue(
            all(e["ref"]["window_name"] == "Notes" for e in notes["elements"])
        )
        self.assertEqual(win_agent.validate_snapshot(notes["elements"]), [])
        # Case-insensitive substring; unknown window is an empty snapshot.
        self.assertGreater(backend.snapshot(window="meet")["count"], 3)
        self.assertEqual(backend.snapshot(window="NoSuchWindow")["count"], 0)

    def test_snapshot_ids_and_ref_fields(self) -> None:
        backend = win_agent.MockBackend()
        first = backend.snapshot()
        second = backend.snapshot()
        self.assertNotEqual(first["snapshot_id"], second["snapshot_id"])
        for element in first["elements"]:
            ref = element["ref"]
            self.assertEqual(ref["snapshot_id"], first["snapshot_id"])
            self.assertEqual(ref["element_id"], element["id"])
            self.assertEqual(ref["name"], element["name"])
            self.assertEqual(ref["control_type"], element["control_type"])
            self.assertEqual(ref["bbox"], element["bbox"])
            self.assertIn(ref["window_name"], ("Meeting", "Notes"))

    def test_find_by_name_type_window(self) -> None:
        backend = win_agent.MockBackend()
        mutes = backend.find(name="mute", control_type="button", window="Meeting")
        self.assertEqual([e["id"] for e in mutes["elements"]], ["0/1", "0/7"])
        self.assertTrue(
            all(e["ref"]["snapshot_id"] == mutes["snapshot_id"] for e in mutes["elements"])
        )
        chat = backend.find(name="Chat input", control_type="edit")
        self.assertEqual(chat["count"], 1)
        self.assertEqual(chat["elements"][0]["ref"]["automation_id"], "chat-input")
        self.assertEqual(backend.find(name="Chat input", window="Notes")["count"], 0)

    def test_input_state_mock_deterministic(self) -> None:
        backend = win_agent.MockBackend()
        self.assertEqual(
            backend.input_state(),
            {
                "ok": True,
                "idle_ms": 0,
                "foreground_window": "Meeting",
                "source": "mock",
            },
        )


class ResolveRefTests(unittest.TestCase):
    def test_exact_same_snapshot_and_relocated_fresh(self) -> None:
        backend = win_agent.MockBackend()
        snap = backend.snapshot(window="Meeting")
        ref = next(e["ref"] for e in snap["elements"] if e["id"] == "0/2/1")
        exact = win_agent.resolve_ref(ref, snap["elements"])
        self.assertEqual(exact["status"], "exact")
        fresh = backend.snapshot(window="Meeting")
        relocated = win_agent.resolve_ref(ref, fresh["elements"])
        self.assertEqual(relocated["status"], "relocated")
        self.assertEqual(relocated["element"]["id"], "0/2/1")

    def test_ambiguous_duplicate_without_disambiguator(self) -> None:
        backend = win_agent.MockBackend()
        elements = backend.snapshot(window="Meeting")["elements"]
        # Two Mute buttons (centres x=70 and x=350); ref centre x=210 is
        # equidistant and carries no automation_id: must not guess.
        ref = {
            "snapshot_id": "old",
            "element_id": "0/1",
            "window_name": "Meeting",
            "control_type": "button",
            "name": "Mute",
            "automation_id": None,
            "bbox": [160, 60, 260, 100],
        }
        result = win_agent.resolve_ref(ref, elements)
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["candidates"], 2)
        self.assertIsNone(result["element"])

    def test_bbox_unique_nearest_and_automation_id_disambiguate(self) -> None:
        backend = win_agent.MockBackend()
        elements = backend.snapshot(window="Meeting")["elements"]
        base = {
            "snapshot_id": "old",
            "element_id": "stale",
            "window_name": "Meeting",
            "control_type": "button",
            "name": "Mute",
            "automation_id": None,
            "bbox": [300, 60, 400, 100],
        }
        by_bbox = win_agent.resolve_ref(base, elements)
        self.assertEqual(by_bbox["status"], "relocated")
        self.assertEqual(by_bbox["element"]["id"], "0/7")
        by_auto = win_agent.resolve_ref(
            {**base, "automation_id": "mute-main", "bbox": [0, 0, 10, 10]}, elements
        )
        self.assertEqual(by_auto["status"], "relocated")
        self.assertEqual(by_auto["element"]["id"], "0/1")

    def test_bbox_disambiguation_distance_cap(self) -> None:
        # Regression P1-3: unique-nearest thousands of px away used to
        # relocate; beyond the 100px cap it must be ambiguous.
        def el(element_id, bbox, depth=1, parent_id="0",
               name="Mute", control_type="button"):
            return {
                "id": element_id, "name": name, "control_type": control_type,
                "bbox": bbox, "enabled": True, "patterns": ["invoke"],
                "focused": False, "offscreen": False, "depth": depth,
                "parent_id": parent_id, "source": "mock", "confidence": 1.0,
            }

        elements = [
            el("0", [0, 0, 10000, 10000], depth=0, parent_id=None,
               name="Meeting", control_type="window"),
            el("0/0", [5000, 5000, 5100, 5040]),
            el("0/1", [9000, 9000, 9100, 9040]),
        ]
        ref = {
            "snapshot_id": "old", "element_id": "stale",
            "window_name": "Meeting", "control_type": "button",
            "name": "Mute", "automation_id": None, "bbox": [0, 0, 100, 40],
        }
        far = win_agent.resolve_ref(ref, elements)
        self.assertEqual(far["status"], "ambiguous")
        self.assertIsNone(far["element"])
        self.assertEqual(far["candidates"], 2)
        # The cap is configurable for deliberate callers.
        wide = win_agent.resolve_ref(
            ref, elements, max_bbox_distance_px=10000.0
        )
        self.assertEqual(wide["status"], "relocated")
        self.assertEqual(wide["element"]["id"], "0/0")
        # Boundary: centre distance exactly 100px relocates, 101 does not.
        near_elements = [
            elements[0],
            el("0/0", [100, 0, 200, 40]),    # centre (150,20): 100px away
            el("0/1", [400, 0, 500, 40]),
        ]
        near = win_agent.resolve_ref(ref, near_elements)
        self.assertEqual(near["status"], "relocated")
        self.assertEqual(near["element"]["id"], "0/0")
        just_over = [
            elements[0],
            el("0/0", [101, 0, 201, 40]),    # centre (151,20): 101px away
            el("0/1", [400, 0, 500, 40]),
        ]
        over = win_agent.resolve_ref(ref, just_over)
        self.assertEqual(over["status"], "ambiguous")

    def test_gone_wrong_window_and_invalid_ref(self) -> None:
        backend = win_agent.MockBackend()
        ref = chat_ref(backend)
        notes = backend.snapshot(window="Notes")["elements"]
        self.assertEqual(win_agent.resolve_ref(ref, notes)["status"], "gone")
        self.assertEqual(
            win_agent.resolve_ref({**ref, "window_name": "Notes"}, backend.elements())[
                "status"
            ],
            "gone",
        )
        self.assertEqual(win_agent.resolve_ref("nope", notes)["status"], "gone")


class VerifyExpectationTests(unittest.TestCase):
    def test_value_name_enabled_focused_appears(self) -> None:
        backend = win_agent.MockBackend()
        ref = chat_ref(backend)
        before_snap = backend.snapshot()
        before = before_snap["elements"]
        backend.act({"kind": "type", "element_id": "0/2/1", "text": "Hello",
                     "snapshot_id": before_snap["snapshot_id"]})
        after = backend.elements()
        cases = [
            {"type": "value_equals", "ref": ref, "text": "Hello"},
            {"type": "value_contains", "ref": ref, "text": "ell"},
            {"type": "name_equals", "ref": ref, "text": "Chat input"},
            {"type": "enabled_equals", "ref": ref, "enabled": True},
            {"type": "focused", "ref": ref},
        ]
        for expectation in cases:
            result = win_agent.verify_expectation(before, after, expectation)
            self.assertTrue(result["verified"], expectation)
            self.assertEqual(result["status"], "verified")

    def test_failed_and_unknown_never_verify(self) -> None:
        backend = win_agent.MockBackend()
        ref = chat_ref(backend)
        after = backend.elements()
        failed = win_agent.verify_expectation(
            None, after, {"type": "value_equals", "ref": ref, "text": "Nope"}
        )
        self.assertFalse(failed["verified"])
        self.assertEqual(failed["status"], "failed")
        # Button exposes no value: insufficient evidence is unknown.
        mute = backend.find(name="Raise hand")["elements"][0]["ref"]
        unknown = win_agent.verify_expectation(
            None, after, {"type": "value_equals", "ref": mute, "text": "x"}
        )
        self.assertFalse(unknown["verified"])
        self.assertEqual(unknown["status"], "unknown")
        bogus = win_agent.verify_expectation(None, after, {"type": "whatever"})
        self.assertFalse(bogus["verified"])
        self.assertEqual(bogus["status"], "unknown")

    def test_element_gone(self) -> None:
        backend = win_agent.MockBackend()
        ref = chat_ref(backend)
        before = backend.elements()
        still_there = win_agent.verify_expectation(
            before, before, {"type": "element_gone", "ref": ref}
        )
        self.assertFalse(still_there["verified"])
        self.assertEqual(still_there["status"], "failed")
        self.assertTrue(still_there["evidence"]["before_present"])
        # Present before, absent after: the only verified gone.
        after = [e for e in before if e["id"] != "0/2/1"]
        gone = win_agent.verify_expectation(
            before, after, {"type": "element_gone", "ref": ref}
        )
        self.assertTrue(gone["verified"])
        self.assertEqual(gone["status"], "verified")
        # Regression P0-3: never present before -> unknown, not verified.
        gone_ref = {**ref, "name": "Vanished", "automation_id": None}
        never = win_agent.verify_expectation(
            before, before, {"type": "element_gone", "ref": gone_ref}
        )
        self.assertFalse(never["verified"])
        self.assertEqual(never["status"], "unknown")
        self.assertFalse(never["evidence"]["before_present"])
        # No before snapshot at all -> unknown.
        no_before = win_agent.verify_expectation(
            None, after, {"type": "element_gone", "ref": ref}
        )
        self.assertFalse(no_before["verified"])
        self.assertEqual(no_before["status"], "unknown")
        # element_id form follows the same before_present rule.
        by_id = win_agent.verify_expectation(
            before, after, {"type": "element_gone", "element_id": "0/2/1"}
        )
        self.assertTrue(by_id["verified"])
        by_id_never = win_agent.verify_expectation(
            before, before, {"type": "element_gone", "element_id": "9/9"}
        )
        self.assertFalse(by_id_never["verified"])
        self.assertEqual(by_id_never["status"], "unknown")

    def test_element_appears_checks_before(self) -> None:
        # Regression P0-3: already-present / multi-match / no-before
        # must never verify as "appeared".
        backend = win_agent.MockBackend()
        elements = backend.elements()
        expect = {
            "type": "element_appears",
            "name": "Chat input",
            "control_type": "edit",
        }
        already = win_agent.verify_expectation(elements, elements, expect)
        self.assertFalse(already["verified"])
        self.assertEqual(already["status"], "failed")
        self.assertEqual(already["evidence"]["before_matches"], 1)

        before = [e for e in elements if e["id"] != "0/2/1"]
        appeared = win_agent.verify_expectation(before, elements, expect)
        self.assertTrue(appeared["verified"])
        self.assertEqual(appeared["status"], "verified")

        absent = win_agent.verify_expectation(before, before, expect)
        self.assertFalse(absent["verified"])
        self.assertEqual(absent["status"], "failed")

        no_before = win_agent.verify_expectation(None, elements, expect)
        self.assertFalse(no_before["verified"])
        self.assertEqual(no_before["status"], "unknown")

        # Two Mute buttons in Meeting: multi-match after -> unknown.
        multi = win_agent.verify_expectation(
            [],
            elements,
            {"type": "element_appears", "name": "Mute",
             "control_type": "button", "window_name": "Meeting"},
        )
        self.assertFalse(multi["verified"])
        self.assertEqual(multi["status"], "unknown")
        self.assertEqual(multi["evidence"]["matches"], 2)
        # Multi-match before -> unknown too.
        multi_before = win_agent.verify_expectation(
            elements,
            elements,
            {"type": "element_appears", "name": "Mute",
             "control_type": "button", "window_name": "Meeting"},
        )
        self.assertFalse(multi_before["verified"])
        self.assertEqual(multi_before["status"], "unknown")

    def test_value_contains_empty_text_unknown(self) -> None:
        # Regression P1-9 (win-agent copy of the verifier).
        backend = win_agent.MockBackend()
        ref = chat_ref(backend)
        snap = backend.snapshot()
        backend.act({"kind": "type", "element_id": "0/2/1", "text": "Hello",
                     "snapshot_id": snap["snapshot_id"]})
        after = backend.elements()
        result = win_agent.verify_expectation(
            None, after,
            {"type": "value_contains", "ref": ref, "text": ""},
        )
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "unknown")


class RefActTests(unittest.TestCase):
    def test_click_by_ref_relocated(self) -> None:
        backend = win_agent.MockBackend()
        ref = backend.find(name="Raise hand")["elements"][0]["ref"]
        result = backend.act({"kind": "click", "ref": ref})
        self.assertTrue(result["executed"])
        self.assertIsNone(result["verified"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["resolution"]["status"], "relocated")
        self.assertEqual(backend.actions, [{"kind": "click", "element_id": "0/3"}])

    def test_ambiguous_ref_never_executes(self) -> None:
        backend = win_agent.MockBackend()
        ref = {
            "snapshot_id": "old",
            "element_id": "0/1",
            "window_name": "Meeting",
            "control_type": "button",
            "name": "Mute",
            "automation_id": None,
            "bbox": [160, 60, 260, 100],
        }
        result = backend.act({"kind": "click", "ref": ref})
        self.assertFalse(result["executed"])
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"].startswith("ref_ambiguous"))
        self.assertEqual(backend.actions, [])

    def test_gone_ref_never_executes(self) -> None:
        backend = win_agent.MockBackend()
        ref = {**chat_ref(backend), "window_name": "Notes"}
        result = backend.act({"kind": "click", "ref": ref})
        self.assertFalse(result["executed"])
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"].startswith("ref_gone"))
        self.assertEqual(backend.actions, [])

    def test_type_ref_with_expect_verified(self) -> None:
        backend = win_agent.MockBackend()
        ref = chat_ref(backend)
        result = backend.act(
            {
                "kind": "type",
                "ref": ref,
                "text": "Hello",
                "expect": {"type": "value_equals", "ref": ref, "text": "Hello"},
            }
        )
        self.assertTrue(result["executed"])
        self.assertTrue(result["verified"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["verification"]["status"], "verified")

    def test_expect_failure_ok_false_despite_execution(self) -> None:
        backend = win_agent.MockBackend()
        ref = chat_ref(backend)
        result = backend.act(
            {
                "kind": "type",
                "ref": ref,
                "text": "Hello",
                "expect": {"type": "value_equals", "ref": ref, "text": "Goodbye"},
            }
        )
        self.assertTrue(result["executed"])
        self.assertFalse(result["verified"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["verification"]["status"], "failed")
        self.assertEqual(result["verification"]["evidence"]["actual"], "Hello")

    def test_expect_element_gone_and_appears(self) -> None:
        backend = win_agent.MockBackend()
        ref = backend.find(name="Raise hand")["elements"][0]["ref"]
        result = backend.act(
            {
                "kind": "click",
                "ref": ref,
                "expect": {"type": "element_gone", "ref": ref},
            }
        )
        self.assertTrue(result["executed"])
        self.assertFalse(result["verified"])
        self.assertFalse(result["ok"])
        # Chat input already existed before the keypress, so
        # element_appears must NOT verify (P0-3); the bare key path
        # is also marked unverified_path (P0-2).
        appears = backend.act(
            {
                "kind": "key",
                "key": "Enter",
                "expect": {
                    "type": "element_appears",
                    "name": "Chat input",
                    "control_type": "edit",
                },
            }
        )
        self.assertTrue(appears["executed"])
        self.assertFalse(appears["verified"])
        self.assertFalse(appears["ok"])
        self.assertTrue(appears["unverified_path"])
        self.assertEqual(appears["verification"]["status"], "failed")

    def test_legacy_act_result_shape(self) -> None:
        backend = win_agent.MockBackend()
        result = backend.act({"kind": "key", "key": "Enter"})
        self.assertTrue(result["executed"])
        self.assertIsNone(result["verified"])
        self.assertTrue(result["ok"])
        self.assertIsNone(result["verification"])
        self.assertIsNone(result["error"])
        self.assertTrue(result["unverified_path"])


class DirectElementIdTests(unittest.TestCase):
    """Regression P0-2: direct element_id needs current snapshot_id."""

    def test_direct_without_snapshot_id_refused_not_executed(self) -> None:
        backend = win_agent.MockBackend()
        backend.snapshot()
        result = backend.act({"kind": "click", "element_id": "0/3"})
        self.assertFalse(result["executed"])
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"].startswith("stale_snapshot_id"))
        self.assertEqual(backend.actions, [])

    def test_direct_before_any_snapshot_refused(self) -> None:
        backend = win_agent.MockBackend()
        result = backend.act(
            {"kind": "click", "element_id": "0/3", "snapshot_id": "anything"}
        )
        self.assertFalse(result["executed"])
        self.assertEqual(backend.actions, [])

    def test_direct_with_stale_snapshot_id_refused(self) -> None:
        backend = win_agent.MockBackend()
        first = backend.snapshot()
        backend.snapshot()  # cache version moved on
        result = backend.act(
            {"kind": "click", "element_id": "0/3",
             "snapshot_id": first["snapshot_id"]}
        )
        self.assertFalse(result["executed"])
        self.assertFalse(result["ok"])
        self.assertEqual(backend.actions, [])
        # A windows() walk also replaces the cache version.
        second = backend.snapshot()
        backend.windows()
        result = backend.act(
            {"kind": "click", "element_id": "0/3",
             "snapshot_id": second["snapshot_id"]}
        )
        self.assertFalse(result["executed"])
        self.assertEqual(backend.actions, [])

    def test_direct_with_current_snapshot_id_executes(self) -> None:
        backend = win_agent.MockBackend()
        snap = backend.snapshot()
        result = backend.act(
            {"kind": "click", "element_id": "0/3",
             "snapshot_id": snap["snapshot_id"]}
        )
        self.assertTrue(result["executed"])
        self.assertTrue(result["ok"])
        self.assertFalse(result["unverified_path"])
        self.assertEqual(backend.actions,
                         [{"kind": "click", "element_id": "0/3"}])
        # find() snapshot ids are current-cache versions too.
        found = backend.find(name="Raise hand")
        result = backend.act(
            {"kind": "click", "element_id": "0/3",
             "snapshot_id": found["snapshot_id"]}
        )
        self.assertTrue(result["executed"])

    def test_direct_with_expectation_verifies_against_caller_snapshot(
        self,
    ) -> None:
        backend = win_agent.MockBackend()
        snap = backend.snapshot()
        result = backend.act(
            {
                "kind": "type",
                "element_id": "0/2/1",
                "snapshot_id": snap["snapshot_id"],
                "text": "Hello",
                "expect": {
                    "type": "value_equals",
                    "element_id": "0/2/1",
                    "text": "Hello",
                },
            }
        )
        self.assertTrue(result["executed"])
        self.assertTrue(result["verified"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["before_snapshot_id"], snap["snapshot_id"])

    def test_direct_refused_with_expectation_not_verified(self) -> None:
        backend = win_agent.MockBackend()
        result = backend.act(
            {
                "kind": "type",
                "element_id": "0/2/1",
                "text": "Hello",
                "expect": {
                    "type": "value_equals",
                    "element_id": "0/2/1",
                    "text": "Hello",
                },
            }
        )
        self.assertFalse(result["executed"])
        self.assertFalse(result["verified"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["verification"]["status"], "unknown")
        self.assertEqual(backend.actions, [])

    def test_xy_and_key_marked_unverified_path(self) -> None:
        backend = win_agent.MockBackend()
        xy = backend.act({"kind": "click", "x": 12, "y": 34})
        self.assertTrue(xy["executed"])
        self.assertTrue(xy["unverified_path"])
        key = backend.act({"kind": "key", "key": "Enter"})
        self.assertTrue(key["executed"])
        self.assertTrue(key["unverified_path"])
        # Ref path is the verified-targeting path.
        ref = backend.find(name="Raise hand")["elements"][0]["ref"]
        by_ref = backend.act({"kind": "click", "ref": ref})
        self.assertTrue(by_ref["executed"])
        self.assertFalse(by_ref["unverified_path"])


class HttpP0Tests(_HttpBase):
    def test_windows_find_scoped_elements_input_state(self) -> None:
        status, windows = self.request("GET", "/windows")
        self.assertEqual(status, 200)
        self.assertEqual([w["name"] for w in windows["windows"]], ["Meeting", "Notes"])
        self.assertTrue(windows["snapshot_id"])

        status, scoped = self.request("GET", "/elements?window=Notes")
        self.assertEqual(status, 200)
        self.assertEqual(scoped["count"], 3)
        self.assertEqual(scoped["window"], "Notes")
        self.assertTrue(
            all(e["ref"]["window_name"] == "Notes" for e in scoped["elements"])
        )

        status, found = self.request("GET", "/find?name=Mute&type=button&window=Meeting")
        self.assertEqual(status, 200)
        self.assertEqual(found["count"], 2)
        self.assertEqual(found["elements"][0]["ref"]["snapshot_id"], found["snapshot_id"])

        status, state = self.request("GET", "/input-state")
        self.assertEqual(status, 200)
        self.assertEqual(state["idle_ms"], 0)
        self.assertEqual(state["foreground_window"], "Meeting")

    def test_act_ref_expect_over_http(self) -> None:
        status, found = self.request("GET", "/find?name=Chat%20input&type=edit")
        self.assertEqual(status, 200)
        ref = found["elements"][0]["ref"]
        body = json.dumps(
            {
                "kind": "type",
                "ref": ref,
                "text": "Hi",
                "expect": {"type": "value_equals", "ref": ref, "text": "Hi"},
            }
        ).encode()
        status, result = self.request(
            "POST", "/act", body, {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(result["executed"])
        self.assertTrue(result["verified"])
        self.assertTrue(result["ok"])

        body = json.dumps(
            {
                "kind": "type",
                "ref": ref,
                "text": "!",
                "expect": {"type": "value_equals", "ref": ref, "text": "Nope"},
            }
        ).encode()
        status, result = self.request(
            "POST", "/act", body, {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(result["executed"])
        self.assertFalse(result["verified"])
        self.assertFalse(result["ok"])


class HttpGuardTests(_HttpBase):
    """Regression P0-2 (HTTP surface) + P1 Content-Length cap."""

    def test_direct_element_id_over_http_requires_snapshot_id(self) -> None:
        status, elements = self.request("GET", "/elements")
        self.assertEqual(status, 200)
        # No snapshot_id: refused, nothing executed.
        body = json.dumps({"kind": "click", "element_id": "0/3"}).encode()
        status, result = self.request(
            "POST", "/act", body, {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 200)
        self.assertFalse(result["executed"])
        self.assertEqual(self.backend.actions, [])
        # Current snapshot_id: executes.
        body = json.dumps(
            {"kind": "click", "element_id": "0/3",
             "snapshot_id": elements["snapshot_id"]}
        ).encode()
        status, result = self.request(
            "POST", "/act", body, {"Content-Type": "application/json"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(result["executed"])
        self.assertFalse(result["unverified_path"])
        # Bare key over HTTP is marked unverified_path.
        body = json.dumps({"kind": "key", "key": "Enter"}).encode()
        status, result = self.request(
            "POST", "/act", body, {"Content-Type": "application/json"}
        )
        self.assertTrue(result["executed"])
        self.assertTrue(result["unverified_path"])

    def _raw_post_with_content_length(self, length: str) -> tuple[int, dict]:
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.sendall(
                (
                    "POST /act HTTP/1.1\r\n"
                    "Host: 127.0.0.1\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {length}\r\n"
                    "Connection: close\r\n"
                    "\r\n"
                ).encode()
            )
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        raw = b"".join(chunks).decode("utf-8", "replace")
        status = int(raw.split(" ", 2)[1])
        payload = json.loads(raw.split("\r\n\r\n", 1)[1])
        return status, payload

    def test_content_length_cap_and_invalid_values(self) -> None:
        status, payload = self._raw_post_with_content_length(
            str(win_agent.MAX_REQUEST_BODY_BYTES + 1)
        )
        self.assertEqual(status, 413)
        self.assertEqual(payload["error"], "payload_too_large")
        self.assertEqual(self.backend.actions, [])
        for bad in ("-1", "not-a-number"):
            status, payload = self._raw_post_with_content_length(bad)
            self.assertEqual(status, 400, bad)
            self.assertEqual(payload["error"], "invalid_content_length")


class BindGuardTests(unittest.TestCase):
    """Regression P1-5: non-loopback bind without token refuses."""

    def test_loopback_detection(self) -> None:
        for host in ("127.0.0.1", "127.5.0.1", "::1", "[::1]",
                     "localhost", "LOCALHOST"):
            self.assertTrue(win_agent._is_loopback_host(host), host)
        for host in ("0.0.0.0", "", "::", "192.168.1.10", "100.64.0.1",
                     "example.com"):
            self.assertFalse(win_agent._is_loopback_host(host), host)

    def test_serve_and_main_refuse_non_loopback_without_token(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("VISIONCORE_WIN_TOKEN", None)
            with self.assertRaisesRegex(RuntimeError, "VISIONCORE_WIN_TOKEN"):
                win_agent.serve(win_agent.MockBackend(), host="0.0.0.0", port=0)
            self.assertEqual(
                win_agent.main(["--mock", "--host", "0.0.0.0", "--port", "0"]),
                2,
            )

    def test_serve_allows_non_loopback_with_token_and_loopback_without(
        self,
    ) -> None:
        bound = []

        class FakeServer:
            def __init__(self, address, handler):
                bound.append(address)

            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        with mock.patch.object(
            win_agent.http.server, "ThreadingHTTPServer", FakeServer
        ):
            with mock.patch.dict(
                os.environ, {"VISIONCORE_WIN_TOKEN": "secret"}
            ):
                with self.assertRaises(KeyboardInterrupt):
                    win_agent.serve(
                        win_agent.MockBackend(), host="0.0.0.0", port=8771
                    )
            with mock.patch.dict(os.environ):
                os.environ.pop("VISIONCORE_WIN_TOKEN", None)
                with self.assertRaises(KeyboardInterrupt):
                    win_agent.serve(
                        win_agent.MockBackend(), host="127.0.0.1", port=8771
                    )
        self.assertEqual(bound, [("0.0.0.0", 8771), ("127.0.0.1", 8771)])


class UiaBackendTests(unittest.TestCase):
    @unittest.skipIf(__import__("sys").platform == "win32", "non-Windows behavior only")
    def test_uia_backend_rejects_non_windows(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "requires Windows"):
            win_agent.UiaBackend()

    @staticmethod
    def _bare_uia() -> win_agent.UiaBackend:
        # UiaBackend without __init__ (no Windows/COM here): the lock
        # and scope logic under test are platform-independent.
        backend = object.__new__(win_agent.UiaBackend)
        backend._lock = threading.RLock()
        backend._cache = {}
        backend._framework = "pywinauto"  # _com_scope is a no-op
        backend._current_snapshot_id = None
        backend._last_snapshot_elements = None
        return backend

    def test_public_scope_serializes_threads(self) -> None:
        # Regression P0-1: a second public operation must not enter
        # while the first holds the scope.
        backend = self._bare_uia()
        entered = threading.Event()
        release = threading.Event()
        second_entered = threading.Event()

        def first() -> None:
            with backend._public_scope():
                entered.set()
                release.wait(timeout=5)

        def second() -> None:
            with backend._public_scope():
                second_entered.set()

        t1 = threading.Thread(target=first)
        t2 = threading.Thread(target=second)
        t1.start()
        self.assertTrue(entered.wait(timeout=2))
        t2.start()
        self.assertFalse(second_entered.wait(timeout=0.3))
        release.set()
        self.assertTrue(second_entered.wait(timeout=2))
        t1.join(timeout=2)
        t2.join(timeout=2)
        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())

    def test_snapshot_windows_find_blocked_during_act_execute(self) -> None:
        # Regression P0-1 end-to-end shape: while act is executing
        # (cache in use), concurrent snapshot/windows/find -- each of
        # which would replace the cache -- cannot start their walks.
        backend = self._bare_uia()
        executing = threading.Event()
        release = threading.Event()
        walk_entered = threading.Event()

        def fake_execute(action):
            executing.set()
            release.wait(timeout=5)
            return {"ok": True, "kind": "key", "key": action.get("key")}

        def fake_snapshot(window=None, max_depth=8, max_elements=800):
            walk_entered.set()
            return []

        def fake_windows():
            walk_entered.set()
            return []

        backend._execute_impl = fake_execute  # type: ignore[method-assign]
        backend._snapshot_impl = fake_snapshot  # type: ignore[method-assign]
        backend._windows_impl = fake_windows  # type: ignore[method-assign]

        results: dict[str, object] = {}
        act_thread = threading.Thread(
            target=lambda: results.__setitem__(
                "act", backend.act({"kind": "key", "key": "Enter"})
            )
        )
        act_thread.start()
        self.assertTrue(executing.wait(timeout=2))
        others = [
            threading.Thread(
                target=lambda: results.__setitem__("snap", backend.snapshot())
            ),
            threading.Thread(
                target=lambda: results.__setitem__("win", backend.windows())
            ),
            threading.Thread(
                target=lambda: results.__setitem__(
                    "find", backend.find(name="Mute")
                )
            ),
        ]
        for thread in others:
            thread.start()
        self.assertFalse(walk_entered.wait(timeout=0.3))
        release.set()
        act_thread.join(timeout=2)
        for thread in others:
            thread.join(timeout=2)
        self.assertTrue(walk_entered.is_set())
        self.assertTrue(results["act"]["executed"])  # type: ignore[index]
        self.assertEqual(results["snap"]["count"], 0)  # type: ignore[index]


class P0ActionCompletionTests(unittest.TestCase):
    """2026-12-30 P0-2/3: drag, key combos, norm coords, pixel_color."""

    def test_parse_key_combo(self) -> None:
        self.assertEqual(
            win_agent.parse_key_combo("ctrl+s"),
            {"modifiers": ["ctrl"], "key": "s"},
        )
        self.assertEqual(
            win_agent.parse_key_combo("Ctrl+Shift+T")["modifiers"],
            ["ctrl", "shift"],
        )
        self.assertEqual(win_agent.parse_key_combo("alt+f4")["key"], "f4")
        self.assertEqual(win_agent.parse_key_combo("Enter")["key"], "enter")
        for bad in ("", "ctrl+", "ctrl", "hyper+s", "ctrl+banana", None, 3):
            with self.assertRaises(ValueError):
                win_agent.parse_key_combo(bad)

    def test_key_combo_to_sendkeys(self) -> None:
        # uiautomation dialect (real guest backend): {Ctrl}s, NOT ^s --
        # "^s" typed literal characters on the guest 2026-12-30.
        cases = {
            "ctrl+s": "{Ctrl}s",
            "ctrl+shift+t": "{Ctrl}{Shift}t",
            "alt+f4": "{Alt}{F4}",
            "Enter": "{ENTER}",
            "ctrl+plus": "{Ctrl}+",
            "a": "a",
            "win+d": "{Win}d",
            "backspace": "{BACK}",
            "pageup": "{PAGEUP}",
        }
        for spec, expected in cases.items():
            got = win_agent.key_combo_to_sendkeys(win_agent.parse_key_combo(spec))
            self.assertEqual(got, expected, spec)
        # pywinauto dialect keeps the ^%+ prefix syntax.
        pywinauto_cases = {
            "ctrl+s": "^s",
            "ctrl+shift+t": "^+t",
            "alt+f4": "%{F4}",
            "backspace": "{BACKSPACE}",
            "pageup": "{PGUP}",
        }
        for spec, expected in pywinauto_cases.items():
            got = win_agent.key_combo_to_sendkeys(
                win_agent.parse_key_combo(spec), dialect="pywinauto")
            self.assertEqual(got, expected, spec)
        with self.assertRaises(ValueError):
            win_agent.key_combo_to_sendkeys(
                win_agent.parse_key_combo("win+d"), dialect="pywinauto")

    def test_ctrl_s_act_records_sendkeys_not_literal(self) -> None:
        backend = win_agent.MockBackend()
        result = backend.act({"kind": "key", "key": "ctrl+s"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["sendkeys"], "{Ctrl}s")
        bad = backend.act({"kind": "key", "key": "ctrl+banana"})
        self.assertFalse(bad["ok"])
        self.assertFalse(bad["executed"])

    def test_drag_trajectory_endpoints_and_clamp(self) -> None:
        traj = win_agent.drag_trajectory(0, 0, 100, 50, steps=5)
        self.assertEqual(traj[0], (0, 0))
        self.assertEqual(traj[-1], (100, 50))
        self.assertEqual(len(traj), 5)
        self.assertEqual(len(win_agent.drag_trajectory(0, 0, 1, 1, steps=9999)), 200)
        self.assertEqual(len(win_agent.drag_trajectory(0, 0, 1, 1, steps=1)), 2)

    def test_drag_act_mock(self) -> None:
        backend = win_agent.MockBackend()
        result = backend.act(
            {"kind": "drag", "x1": 10, "y1": 10, "x2": 210, "y2": 110, "steps": 20}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["steps"], 20)
        self.assertEqual(backend.actions[-1]["trajectory"][0], (10, 10))
        bad = backend.act({"kind": "drag", "x1": 10, "y1": 10, "x2": "x", "y2": 1})
        self.assertFalse(bad["ok"])

    def test_norm_to_pixel_contract(self) -> None:
        self.assertEqual(win_agent.norm_to_pixel(0, 0, 1920, 1080), (0, 0))
        self.assertEqual(win_agent.norm_to_pixel(1000, 1000, 1920, 1080), (1919, 1079))
        self.assertEqual(win_agent.norm_to_pixel(500, 500, 1920, 1080), (960, 540))
        # Same normalized point, different DPI-scaled physical screens:
        # conversion is proportional, so point-in-box is scale-invariant.
        for w, h in ((1920, 1080), (2400, 1350), (2880, 1620)):
            x, y = win_agent.norm_to_pixel(250, 750, w, h)
            nx, ny = win_agent.pixel_to_norm(x, y, w, h)
            self.assertAlmostEqual(nx, 250, delta=1)
            self.assertAlmostEqual(ny, 750, delta=1)
        for bad in ((-1, 0, 1920, 1080), (0, 1001, 1920, 1080),
                    (0, 0, 0, 1080), ("5", 0, 1920, 1080)):
            with self.assertRaises(ValueError):
                win_agent.norm_to_pixel(*bad)

    def test_norm_click_and_drag_convert_once(self) -> None:
        backend = win_agent.MockBackend()
        result = backend.act({
            "kind": "click", "coord": "norm1000", "x": 500, "y": 500,
            "screen_width": 1920, "screen_height": 1080,
        })
        self.assertTrue(result["ok"])
        self.assertEqual((result["x"], result["y"]), (960, 540))
        drag = backend.act({
            "kind": "drag", "coord": "norm1000",
            "x1": 0, "y1": 0, "x2": 1000, "y2": 1000,
            "screen_width": 1920, "screen_height": 1080,
        })
        self.assertTrue(drag["ok"])
        self.assertEqual((drag["x2"], drag["y2"]), (1919, 1079))
        bad = backend.act({
            "kind": "click", "coord": "norm1000", "x": 500, "y": 500,
        })
        self.assertFalse(bad["ok"])
        self.assertFalse(bad["executed"])
        self.assertIn("bad_coordinates", bad["error"])

    def test_pixel_color_expectation_catches_failed_colour_change(self) -> None:
        backend = win_agent.MockBackend()
        backend.set_pixel(100, 100, (255, 0, 0))
        ok = backend.act({
            "kind": "click", "x": 100, "y": 100,
            "expect": {"type": "pixel_color", "x": 100, "y": 100,
                       "color": [250, 10, 10], "tolerance": 16},
        })
        self.assertTrue(ok["ok"])
        self.assertTrue(ok["verified"])
        # Deliberate failure: colour never took (still red, expect blue).
        failed = backend.act({
            "kind": "click", "x": 100, "y": 100,
            "expect": {"type": "pixel_color", "x": 100, "y": 100,
                       "color": [0, 0, 255]},
        })
        self.assertTrue(failed["executed"])
        self.assertFalse(failed["verified"])
        self.assertFalse(failed["ok"])  # executed != verified, no fake success
        self.assertEqual(
            failed["verification"]["evidence"]["actual"], [255, 0, 0]
        )

    def test_health_reports_screen(self) -> None:
        health = win_agent.MockBackend().health()
        self.assertEqual(health["screen"]["dpi_scale"], 1.0)

    def test_raw_sendkeys_passthrough_for_executor(self) -> None:
        # console/executor.py sends raw SendKeys; combo parser must not
        # reject it, while ctrl+s still converts instead of typing.
        for spec in ("{ENTER}", "{LWIN}r", "notepad{ENTER}"):
            sendkeys, modifiers = win_agent.key_spec_to_sendkeys(spec)
            self.assertEqual(sendkeys, spec)
            self.assertEqual(modifiers, [])
        self.assertEqual(win_agent.key_spec_to_sendkeys("ctrl+s"), ("{Ctrl}s", ["ctrl"]))
        with self.assertRaises(ValueError):
            win_agent.key_spec_to_sendkeys("{ENTER")
        backend = win_agent.MockBackend()
        result = backend.act({"kind": "key", "key": "{LWIN}r"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["sendkeys"], "{LWIN}r")

    def test_uia_drag_release_signature_and_no_default_waits(self) -> None:
        # Guest 2026-12-30: ReleaseMouse(x, y) raised TypeError (it
        # takes only waitTime) and default 0.5s waits made drag ~14s.
        calls = []

        class FakeAutomation:
            def MoveTo(self, x, y, moveSpeed=1, waitTime=0.5):
                calls.append(("MoveTo", x, y, moveSpeed, waitTime))

            def PressMouse(self, x, y, waitTime=0.5):
                calls.append(("PressMouse", x, y, waitTime))

            def ReleaseMouse(self, waitTime=0.5):
                calls.append(("ReleaseMouse", waitTime))

        backend = object.__new__(win_agent.UiaBackend)
        backend._framework = "uiautomation"
        backend._automation = FakeAutomation()
        backend._drag([(0, 0), (50, 50), (100, 100)], duration_ms=0)
        self.assertEqual(calls[0], ("MoveTo", 0, 0, 0, 0))
        self.assertEqual(calls[1], ("PressMouse", 0, 0, 0))
        self.assertEqual(calls[-1], ("ReleaseMouse", 0))
        self.assertTrue(all(c[-1] == 0 for c in calls))

    def test_set_dpi_aware_noop_off_windows(self) -> None:
        if win_agent.sys.platform != "win32":
            self.assertFalse(win_agent._set_dpi_aware())


if __name__ == "__main__":
    unittest.main(verbosity=2)
