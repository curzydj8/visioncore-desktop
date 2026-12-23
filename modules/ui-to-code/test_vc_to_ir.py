#!/usr/bin/env python3
"""Tests for vc_to_ir. Fake-API test runs a local stub server; the live
code-image-agent roundtrip only runs when CIA_API is set (e.g.
CIA_API=http://127.0.0.1:18787), so CI without the Rust service still
passes without pretending the integration was exercised."""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from vc_to_ir import convert, elements_to_code, elements_to_ir, ocr_to_ir

HERE = Path(__file__).parent
SAMPLE = json.loads((HERE / "sample_elements.json").read_text())["elements"]


def walk(node):
    yield node
    for c in node["children"]:
        yield from walk(c)


class TestElementsToIr(unittest.TestCase):
    def setUp(self):
        self.ir = elements_to_ir(SAMPLE, title="登录")

    def test_document_shape(self):
        self.assertEqual(self.ir["version"], "1.0.0")
        self.assertEqual(self.ir["title"], "登录")
        self.assertEqual(self.ir["root"]["kind"], "container")
        self.assertEqual(self.ir["root"]["props"]["label"], "登录")

    def test_kind_mapping_and_text(self):
        kinds = {(n["kind"], n.get("text")) for n in walk(self.ir["root"])}
        self.assertIn(("text", "欢迎回来"), kinds)
        self.assertIn(("button", "登录"), kinds)
        self.assertIn(("button", "记住我"), kinds)      # checkbox -> button
        self.assertIn(("link", "忘记密码"), kinds)       # hyperlink -> link
        inputs = [n for n in walk(self.ir["root"]) if n["kind"] == "input"]
        self.assertEqual([n["props"]["placeholder"] for n in inputs],
                         ["账号", "密码"])
        self.assertEqual(inputs[0]["props"]["automation_id"], "username")

    def test_tree_bounds_and_ids(self):
        nodes = list(walk(self.ir["root"]))
        ids = [n["id"] for n in nodes]
        self.assertEqual(len(ids), len(set(ids)))        # unique (IR rule)
        self.assertTrue(all(ids))                        # non-empty
        login = next(n for n in nodes if n.get("text") == "登录"
                     and n["kind"] == "button")
        self.assertEqual(login["bounds"],
                         {"x": 40.0, "y": 380.0, "width": 400.0, "height": 60.0})
        pane = next(n for n in nodes
                    if n["props"].get("label") == "其他登录方式")
        self.assertEqual([c.get("text") for c in pane["children"]],
                         ["微信", "扫码"])
        self.assertEqual(pane["style"]["direction"], "row")
        disabled = next(n for n in nodes if n.get("text") == "扫码")
        self.assertEqual(disabled["props"]["disabled"], "true")

    def test_offscreen_and_empty_pane_pruned(self):
        texts = [n.get("text") for n in walk(self.ir["root"])]
        self.assertNotIn("隐藏的调试按钮", texts)
        # unnamed empty pane 0/7 pruned: root children = 7 of 8 in-window
        self.assertEqual(len(self.ir["root"]["children"]), 7)
        kept = elements_to_ir(SAMPLE, include_offscreen=True,
                              prune_empty=False)
        self.assertIn("隐藏的调试按钮",
                      [n.get("text") for n in walk(kept["root"])])

    def test_orphans_and_duplicate_ids(self):
        els = [{"id": "a/b", "name": "一", "control_type": "button",
                "bbox": [0, 0, 10, 10], "parent_id": "missing"},
               {"id": "a/b", "name": "二", "control_type": "button",
                "bbox": [0, 20, 10, 30], "parent_id": None}]
        ir = elements_to_ir(els)
        ids = [n["id"] for n in walk(ir["root"])]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual([c.get("text") for c in ir["root"]["children"]],
                         ["一", "二"])

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            elements_to_ir({"elements": []})


class TestOcrToIr(unittest.TestCase):
    def test_reading_order(self):
        items = [{"text": "第二行", "score": 0.9, "bbox": [10, 50, 90, 70],
                  "backend": "rapidocr"},
                 {"text": "第一行", "score": 0.95, "bbox": [10, 10, 90, 30],
                  "backend": "rapidocr"},
                 {"text": "  ", "score": 0.1, "bbox": [0, 0, 1, 1],
                  "backend": "rapidocr"}]
        ir = ocr_to_ir(items)
        self.assertEqual([c["text"] for c in ir["root"]["children"]],
                         ["第一行", "第二行"])


class _Stub(BaseHTTPRequestHandler):
    seen = {}

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Stub.seen = {"path": self.path, "body": body,
                      "auth": self.headers.get("Authorization")}
        out = json.dumps({"pipeline": "ir-to-code",
                          "generated": {"target": body["to"],
                                        "filename": "index.html",
                                        "code": "<button>登录</button>",
                                        "verified_build": False, "note": ""},
                          "validation": {"ok": True}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


class TestConvert(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Stub)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_request_shape(self):
        r = elements_to_code(SAMPLE, "react", api_base=self.base,
                             token="t-123", title="登录")
        self.assertEqual(_Stub.seen["path"], "/api/convert")
        self.assertEqual(_Stub.seen["body"]["to"], "react")
        self.assertEqual(_Stub.seen["body"]["ir"]["version"], "1.0.0")
        self.assertEqual(_Stub.seen["auth"], "Bearer t-123")
        self.assertIn("登录", r["generated"]["code"])

    def test_bad_target_and_unreachable(self):
        with self.assertRaises(ValueError):
            convert({}, "cobol", api_base=self.base)
        with self.assertRaises(RuntimeError):
            convert(elements_to_ir(SAMPLE), "html",
                    api_base="http://127.0.0.1:1", timeout=2)


@unittest.skipUnless(os.environ.get("CIA_API"),
                     "CIA_API not set; live roundtrip not exercised")
class TestLiveRoundtrip(unittest.TestCase):
    def test_sample_to_html_and_react(self):
        for target in ("html", "react"):
            r = elements_to_code(SAMPLE, target,
                                 api_base=os.environ["CIA_API"], title="登录")
            code = r["generated"]["code"]
            for text in ("欢迎回来", "登录", "忘记密码"):
                self.assertIn(text, code, f"{target} missing {text}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
