#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Structured Tencent Meeting recognition for VisionCore.

Data-source priority (Astra design, 2026-12-16):
  AT-SPI elements (if the Qt app exposes them; measured: wemeetapp does NOT
  appear in the AT-SPI tree on ai machine) > window geometry + calibrated
  regions > cropped region OCR (labels/members/chat only, never full-screen
  as the primary path) > PipeWire audio nodes > voice-agent events >
  meeting-agent internal state.
Every field carries source + confidence; OCR-derived members/messages are
heuristics, never presented as structured truth. No cookies/credentials/
local app databases are read.
"""
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


def _get_json(url: str, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def parse_chat_lines(text: str) -> List[Dict[str, Any]]:
    """Heuristic sender: message parsing from chat-region OCR text."""
    msgs = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.match(r"^(.{1,24}?)[：:]\s*(.+)$", line)
        if m and not re.match(r"^\d{1,2}$", m.group(1)):
            msgs.append({"sender": m.group(1).strip(), "text": m.group(2).strip(),
                         "time": None, "source": "region_ocr", "confidence": 0.6})
        elif msgs:
            msgs[-1]["text"] += " " + line
    return msgs


def parse_member_lines(text: str) -> List[Dict[str, Any]]:
    members = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or len(line) > 40:
            continue
        role = "host" if "主持人" in line else ("self" if "我" in line[-3:] else "member")
        name = re.sub(r"(主持人|联席主持人|\(我\)|（我）)", "", line).strip(" ·")
        if name and len(name) >= 2 and re.search(r"[\u4e00-\u9fffA-Za-z]{2}", name):
            members.append({"name": name, "role": role, "muted": None,
                            "speaking": None, "hand_raised": "举手" in line,
                            "source": "region_ocr", "confidence": 0.55})
    return members


class Recognizer:
    """Snapshot builder; all IO injectable for tests."""

    def __init__(self, config: Optional[Dict[str, Any]] = None,
                 fetcher: Callable[[str], Optional[Dict[str, Any]]] = _get_json,
                 runner: Optional[Callable[[List[str]], str]] = None,
                 ocr_region: Optional[Callable[[str], str]] = None,
                 agent_status: Optional[Callable[[], Dict[str, Any]]] = None):
        self.config = config or {}
        self.fetcher = fetcher
        self.runner = runner or self._run
        self.ocr_region = ocr_region
        self.agent_status = agent_status
        self._cache: Dict[str, Any] = {}
        self._cache_at = 0.0
        self._seen_chat: List[str] = []

    def _run(self, args: List[str]) -> str:
        env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY", ":0"))
        try:
            return subprocess.run(args, env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True,
                                  timeout=4).stdout
        except Exception:
            return ""

    def window(self) -> Dict[str, Any]:
        wins = self.fetcher("http://127.0.0.1:8765/windows") or {}
        meet = [w for w in wins.get("windows", [])
                if "腾讯会议" in (w.get("title") or "") or "加入会议" in (w.get("title") or "")]
        main = next((w for w in meet if w.get("title") == "腾讯会议"), None)
        return {"present": bool(meet), "windows": meet,
                "main": main, "source": "till-core/windows",
                "confidence": 0.95 if meet else 0.8}

    def elements(self) -> Dict[str, Any]:
        data = self.fetcher("http://127.0.0.1:8765/elements") or {}
        apps = data.get("applications", [])
        atspi_meet = [e for e in data.get("elements", [])
                       if "wemeet" in (e.get("app") or "").lower()
                       or "腾讯" in (e.get("app") or "")]
        calibrated = []
        for name in ("raise_hand", "mute_toggle", "chat_input"):
            pt = self.config.get(name)
            if pt:
                calibrated.append({"id": name, "role": "control", "label": name,
                                   "bbox": {"x": pt[0], "y": pt[1]},
                                   "state": None, "source": "calibrated_region",
                                   "confidence": 0.7})
        return {"atspi_available": bool(atspi_meet),
                "atspi_applications": apps,
                "elements": atspi_meet + calibrated,
                "note": None if atspi_meet else
                        "wemeetapp not in AT-SPI tree (Qt); calibrated regions + region OCR fallback",
                "source": "at-spi+calibrated", "confidence": 0.9 if atspi_meet else 0.65}

    def labels(self) -> Dict[str, Any]:
        text = self.ocr_region("labels") if self.ocr_region else ""
        known = ["静音", "解除静音", "举手", "聊天", "成员", "共享屏幕", "离开会议",
                 "结束会议", "加入会议", "快速会议", "预定会议", "视频", "录制"]
        found = [k for k in known if k in (text or "")]
        return {"labels": found, "raw_ocr": text or None,
                "source": "region_ocr" if text else "none",
                "confidence": 0.6 if found else 0.3}

    def members(self) -> Dict[str, Any]:
        text = self.ocr_region("members") if self.ocr_region else ""
        return {"members": parse_member_lines(text or ""),
                "source": "region_ocr" if text else "none",
                "confidence": 0.55 if text else 0.2}

    def chat(self) -> Dict[str, Any]:
        text = self.ocr_region("chat") if self.ocr_region else ""
        msgs = parse_chat_lines(text or "")
        new = [m for m in msgs
               if (m["sender"] + ":" + m["text"]) not in self._seen_chat]
        self._seen_chat = [m["sender"] + ":" + m["text"] for m in msgs][-100:]
        return {"messages": msgs, "new_messages": new,
                "source": "region_ocr" if text else "none",
                "confidence": 0.6 if msgs else 0.2}

    def voice(self) -> Dict[str, Any]:
        health = self.fetcher("http://127.0.0.1:8767/health") or {}
        events = self.fetcher("http://127.0.0.1:8767/events") or {}
        pw = self.runner(["wpctl", "status"]) or ""
        wemeet_audio = [ln.strip() for ln in pw.splitlines()
                        if "wemeet" in ln.lower() or "virtual" in ln.lower()]
        ev_list = events.get("events", []) if isinstance(events, dict) else events
        last_text = None
        for ev in reversed(ev_list if isinstance(ev_list, list) else []):
            if isinstance(ev, dict) and ev.get("text"):
                last_text = ev["text"]; break
        return {"listen": health.get("listen"), "playing": health.get("playing"),
                "voice_agent_ok": bool(health),
                "last_transcript": last_text,
                "pipewire_nodes": wemeet_audio[:10],
                "source": "voice-agent+pipewire", "confidence": 0.85}

    def _parallel_regions(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        def run(key, fn):
            try: out[key] = fn()
            except Exception as exc: out[key] = {"error": str(exc)}
        threads = [threading.Thread(target=run, args=(k, f))
                   for k, f in (("labels", self.labels),
                                ("members", self.members),
                                ("chat", self.chat))]
        for t in threads: t.start()
        for t in threads: t.join(timeout=5)
        return out

    def snapshot(self, ttl: float = 1.0) -> Dict[str, Any]:
        now = time.monotonic()
        if self._cache and now - self._cache_at < ttl:
            return dict(self._cache, cached=True)
        started = now
        win = self.window()
        status = self.agent_status() if self.agent_status else {}
        snap = {
            "meeting": {"window_present": win["present"], "main_window": win["main"],
                        "in_meeting": status.get("in_meeting"),
                        "source": win["source"], "confidence": win["confidence"]},
            "elements": self.elements(),
            **self._parallel_regions(),
            "voice": self.voice(),
            "controls": {"hand_raised": status.get("hand_raised"),
                         "muted": status.get("muted"),
                         "state": status.get("state"),
                         "source": "meeting-agent", "confidence": 0.8},
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            "cached": False,
        }
        self._cache, self._cache_at = snap, now
        return snap
