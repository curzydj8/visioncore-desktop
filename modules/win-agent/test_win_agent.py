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
        self.assertEqual(
            backend.act({"kind": "click", "element_id": "0/5"})["error"],
            "element_disabled",
        )
        self.assertEqual(
            backend.act({"kind": "click", "element_id": "0/6"})["error"],
            "element_offscreen",
        )

    def test_type_updates_edit_value_and_rejects_button(self) -> None:
        backend = win_agent.MockBackend()
        result = backend.act(
            {"kind": "type", "element_id": "0/2/1", "text": "Hello"}
        )
        self.assertTrue(result["ok"])
        edit = next(e for e in backend.elements() if e["id"] == "0/2/1")
        self.assertEqual(edit["value"], "Hello")
        rejected = backend.act(
            {"kind": "type", "element_id": "0/1", "text": "no"}
        )
        self.assertFalse(rejected["ok"])

    def test_key_and_xy_click_are_recorded(self) -> None:
        backend = win_agent.MockBackend()
        self.assertTrue(backend.act({"kind": "key", "key": "Enter"})["ok"])
        self.assertTrue(backend.act({"kind": "click", "x": 12, "y": 34})["ok"])
        self.assertEqual(backend.actions[0], {"kind": "key", "key": "Enter"})
        self.assertEqual(
            backend.actions[1], {"kind": "click", "x": 12, "y": 34}
        )


class HttpTests(unittest.TestCase):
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


class UiaBackendTests(unittest.TestCase):
    @unittest.skipIf(__import__("sys").platform == "win32", "non-Windows behavior only")
    def test_uia_backend_rejects_non_windows(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "requires Windows"):
            win_agent.UiaBackend()


if __name__ == "__main__":
    unittest.main(verbosity=2)
