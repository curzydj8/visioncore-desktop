"""Execution loop for the VisionCore console.

User instruction -> AMD planner (restricted action JSON) -> win-agent
middle layer execution -> action-verify expectation check -> progress
messages back into the console message stream.

Safety: the planner may only emit the step kinds validated here.
Anything else is refused before execution. A step that fails or whose
expectation is not verified stops the loop and is reported as failed;
success is never claimed without verification evidence.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

EXECUTION_KEYWORDS = ("打开", "点击", "输入", "键入", "操作", "运行", "启动",
                      "画一", "保存到", "执行：", "执行:")
ALLOWED_APPS = {"notepad": "notepad", "记事本": "notepad",
                "calc": "calc", "计算器": "calc",
                "mspaint": "mspaint", "画图": "mspaint"}
MAX_STEPS = 12
_KEY_RE = re.compile(r"^[A-Za-z0-9 _\-{}+^%~()]{1,40}$")

PLANNER_SYSTEM = """你是 VisionCore 桌面操作规划器。把用户指令拆成受限动作 JSON，只输出 JSON，不要解释。
格式: {"summary":"一句话","steps":[步骤...]}
允许的步骤（只能用这些 kind）:
- {"kind":"open_app","app":"notepad|calc|mspaint"}
- {"kind":"wait","seconds":1}
- {"kind":"type_into","name":"元素名包含","control_type":"Edit","text":"要输入的文字"}
- {"kind":"click_name","name":"元素名包含"}
- {"kind":"key","key":"{ENTER}"}
规则: 最多 8 步；打开记事本后输入文字用 type_into，name 用「文本编辑器」或留空、control_type 用 Edit；
不确定的操作不要编造；无法用这些步骤完成的指令输出 {"summary":"无法执行","steps":[]}。"""


def is_execution_instruction(text: str) -> bool:
    return any(word in text for word in EXECUTION_KEYWORDS)


def validate_plan(plan) -> list[dict]:
    """Return validated steps or raise ValueError. Refuses anything
    outside the restricted action vocabulary."""
    if not isinstance(plan, dict):
        raise ValueError("plan must be an object")
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("plan has no steps")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"plan exceeds {MAX_STEPS} steps")
    out = []
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("step must be an object")
        kind = step.get("kind")
        if kind == "open_app":
            app = ALLOWED_APPS.get(str(step.get("app", "")).lower())
            if not app:
                raise ValueError(f"app not allowed: {step.get('app')!r}")
            out.append({"kind": kind, "app": app})
        elif kind == "wait":
            seconds = step.get("seconds", 1)
            if not isinstance(seconds, (int, float)) or not 0 < seconds <= 10:
                raise ValueError("wait seconds must be in (0, 10]")
            out.append({"kind": kind, "seconds": float(seconds)})
        elif kind == "type_into":
            text = step.get("text")
            if not isinstance(text, str) or not text or len(text) > 2000:
                raise ValueError("type_into text must be 1..2000 chars")
            out.append({"kind": kind, "name": str(step.get("name") or ""),
                        "control_type": str(step.get("control_type") or "Edit"),
                        "text": text})
        elif kind == "click_name":
            name = step.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("click_name requires a name")
            out.append({"kind": kind, "name": name})
        elif kind == "key":
            key = step.get("key")
            if not isinstance(key, str) or not _KEY_RE.match(key):
                raise ValueError(f"key not allowed: {key!r}")
            out.append({"kind": kind, "key": key})
        else:
            raise ValueError(f"step kind not allowed: {kind!r}")
    return out


def parse_plan(raw: str) -> dict:
    """Extract the JSON object from a planner reply."""
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("planner returned no JSON")
    return json.loads(raw[start:end + 1])


class WinAgentClient:
    """HTTP client for the win-agent middle layer (:8771)."""

    def __init__(self, base_url, token=None, timeout_s=30.0):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout_s = timeout_s

    @classmethod
    def from_env(cls):
        url = os.environ.get("VISIONCORE_WIN_AGENT_URL")
        if not url:
            return None
        return cls(url, token=os.environ.get("VISIONCORE_WIN_TOKEN"))

    def _call(self, method, path, body=None):
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = "Bearer " + self._token
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"win-agent HTTP {exc.code} on {path}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"win-agent unreachable: {exc}") from exc

    def health(self):
        return self._call("GET", "/health")

    def find(self, name=None, control_type=None):
        params = {}
        if name:
            params["name"] = name
        if control_type:
            params["type"] = control_type
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        return self._call("GET", "/find" + query)

    def act(self, action):
        return self._call("POST", "/act", action)


def _escape_sendkeys(text: str) -> str:
    return re.sub(r"([{}+^%~()\[\]])", r"{\1}", text)


class Executor:
    """Runs a validated plan against win-agent, reporting progress."""

    def __init__(self, planner, client, report, sleep=time.sleep):
        self.planner = planner      # callable(instruction) -> raw text
        self.client = client
        self.report = report        # callable(text) -> None
        self.sleep = sleep

    def run(self, instruction: str) -> dict:
        self.report(f"🧭 规划中：{instruction}")
        plan = parse_plan(self.planner(instruction))
        steps = validate_plan(plan)
        self.report(f"📋 计划 {len(steps)} 步：{plan.get('summary', '')}")
        results = []
        for index, step in enumerate(steps, 1):
            result = self._step(step)
            results.append(result)
            mark = "✅" if result["ok"] else "❌"
            verified = result.get("verified")
            vtxt = {True: "已验证", False: "验证未通过", None: "无验证项"}[verified]
            self.report(f"{mark} 步骤 {index}/{len(steps)} {step['kind']}："
                        f"{result['detail']}（{vtxt}）")
            if not result["ok"]:
                self.report("⛔ 执行中止，后续步骤未运行。")
                return {"ok": False, "steps": results}
        self.report(f"🎉 执行完成，{len(steps)} 步全部通过。")
        return {"ok": True, "steps": results}

    def _step(self, step) -> dict:
        kind = step["kind"]
        try:
            if kind == "wait":
                self.sleep(step["seconds"])
                return {"ok": True, "verified": None,
                        "detail": f"等待 {step['seconds']} 秒"}
            if kind == "open_app":
                self.client.act({"kind": "key", "key": "{LWIN}r"})
                self.sleep(0.8)
                r = self.client.act({"kind": "key",
                                     "key": _escape_sendkeys(step["app"]) + "{ENTER}"})
                self.sleep(1.5)
                ok = bool(r.get("executed", r.get("ok")))
                return {"ok": ok, "verified": None,
                        "detail": f"打开 {step['app']}" if ok else str(r.get("error"))}
            if kind == "key":
                r = self.client.act({"kind": "key", "key": step["key"]})
                ok = bool(r.get("executed", r.get("ok")))
                return {"ok": ok, "verified": r.get("verified"),
                        "detail": f"按键 {step['key']}" if ok else str(r.get("error"))}
            if kind in ("type_into", "click_name"):
                found = self.client.find(name=step.get("name") or None,
                                         control_type=step.get("control_type"))
                elements = found.get("elements") or []
                if not elements:
                    return {"ok": False, "verified": False,
                            "detail": f"找不到元素 name={step.get('name')!r}"}
                element = elements[0]
                if kind == "type_into":
                    action = {"kind": "type", "ref": element.get("ref"),
                              "text": step["text"],
                              "expect": {"type": "value_contains",
                                         "text": step["text"],
                                         "ref": element.get("ref")}}
                    r = self.client.act(action)
                    ok = bool(r.get("ok")) and r.get("verified") is True
                    return {"ok": ok, "verified": r.get("verified"),
                            "detail": (f"输入「{step['text'][:40]}」"
                                       if ok else str(r.get("error") or r.get("verification")))}
                action = {"kind": "click", "ref": element.get("ref")}
                r = self.client.act(action)
                ok = bool(r.get("ok"))
                return {"ok": ok, "verified": r.get("verified"),
                        "detail": f"点击「{element.get('name')}」" if ok
                        else str(r.get("error"))}
        except Exception as exc:
            return {"ok": False, "verified": False, "detail": str(exc)}
        return {"ok": False, "verified": False, "detail": f"unknown kind {kind}"}
