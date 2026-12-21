import json
import unittest

import executor


class FakeClient:
    def __init__(self, verified=True):
        self.calls = []
        self.verified = verified

    def find(self, name=None, control_type=None):
        self.calls.append(("find", name, control_type))
        return {"elements": [{"name": "文本编辑器", "ref": {"id": "e1"}}]}

    def act(self, action):
        self.calls.append(("act", action))
        if action.get("expect"):
            return {"ok": self.verified, "executed": True,
                    "verified": self.verified}
        return {"ok": True, "executed": True, "verified": None}


def planner_returning(plan):
    return lambda instruction: json.dumps(plan, ensure_ascii=False)


class ExecutorTests(unittest.TestCase):
    def test_keyword_gate(self):
        self.assertTrue(executor.is_execution_instruction("打开记事本输入你好"))
        self.assertFalse(executor.is_execution_instruction("今天天气怎么样"))

    def test_validate_rejects_unknown_kind_and_app(self):
        with self.assertRaises(ValueError):
            executor.validate_plan({"steps": [{"kind": "shell", "cmd": "rm"}]})
        with self.assertRaises(ValueError):
            executor.validate_plan({"steps": [{"kind": "open_app", "app": "cmd"}]})
        with self.assertRaises(ValueError):
            executor.validate_plan({"steps": []})

    def test_full_loop_verified(self):
        reports = []
        client = FakeClient()
        plan = {"summary": "打开记事本输入", "steps": [
            {"kind": "open_app", "app": "notepad"},
            {"kind": "wait", "seconds": 1},
            {"kind": "type_into", "name": "文本编辑器",
             "control_type": "Edit", "text": "你好 VisionCore"}]}
        result = executor.Executor(planner_returning(plan), client,
                                   reports.append, sleep=lambda s: None).run(
            "打开记事本输入你好 VisionCore")
        self.assertTrue(result["ok"])
        self.assertTrue(any("已验证" in r for r in reports))
        self.assertTrue(any("执行完成" in r for r in reports))
        type_call = [c for c in client.calls
                     if c[0] == "act" and c[1].get("kind") == "type"][0]
        self.assertEqual(type_call[1]["expect"]["type"], "value_contains")

    def test_unverified_step_stops_loop(self):
        reports = []
        client = FakeClient(verified=False)
        plan = {"summary": "x", "steps": [
            {"kind": "type_into", "name": "文本编辑器", "text": "hi"},
            {"kind": "key", "key": "{ENTER}"}]}
        result = executor.Executor(planner_returning(plan), client,
                                   reports.append, sleep=lambda s: None).run("输入hi")
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["steps"]), 1)
        self.assertTrue(any("中止" in r for r in reports))

    def test_missing_element_fails_honestly(self):
        class EmptyClient(FakeClient):
            def find(self, name=None, control_type=None):
                return {"elements": []}
        plan = {"summary": "x", "steps": [
            {"kind": "click_name", "name": "不存在的按钮"}]}
        result = executor.Executor(planner_returning(plan), EmptyClient(),
                                   lambda m: None, sleep=lambda s: None).run("点击")
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
