#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import hashlib
import http.client
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
try:
    from recognize import Recognizer
except Exception:
    Recognizer = None
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Tuple


STATES = {
    "IDLE", "PREPARING", "ARMED", "RAISING", "UNMUTING",
    "SPEAKING", "MUTING", "ERROR", "CHAT_BLOCKED"
}


class Driver(Protocol):
    def click(self, name: str) -> None: ...
    def key(self, *keys: str) -> None: ...
    def clipboard_set(self, text: str) -> None: ...
    def clipboard_get(self) -> str: ...
    def screenshot(self, path: str) -> None: ...
    def ocr(self, image_path: str) -> str: ...
    def play_wav(self, path: str) -> None: ...
    def stop_playback(self) -> None: ...
    def now(self) -> float: ...


def wall_time() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_text(text: str) -> str:
    text = text or ""
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[，。！？、；：,.!?;:\"'“”‘’（）()【】\[\]<>《》]", "", text)
    return text.casefold()


def compact_fragment(text: str, size: int = 8) -> str:
    value = normalize_text(text)
    return value[:size]


class EventLog:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def write(self, event: str, **fields: Any) -> Dict[str, Any]:
        item = {
            "mono": time.monotonic(),
            "wall": wall_time(),
            "event": event,
            **fields,
        }
        with self.lock:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")
        return item


class XdotoolDriver:
    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.display = os.environ.get("DISPLAY", ":0")
        self.play_process: Optional[subprocess.Popen] = None

    def now(self) -> float:
        return time.monotonic()

    def _run(self, args: List[str], timeout: float = 3.0) -> str:
        env = os.environ.copy()
        env["DISPLAY"] = self.display
        result = subprocess.run(
            args,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=True,
        )
        return result.stdout

    def click(self, name: str) -> None:
        if self.config.get("_calibrated") is False:
            raise RuntimeError("坐标未校准（config _calibrated=false），拒绝点击: " + name)
        point = self.config.get(name)
        if not point or len(point) != 2:
            raise RuntimeError("缺少坐标配置: " + name)
        self._run(["xdotool", "mousemove", str(point[0]), str(point[1])])
        self._run(["xdotool", "click", "1"])

    def key(self, *keys: str) -> None:
        self._run(["xdotool", "key", "--clearmodifiers", "+".join(keys)])

    def clipboard_set(self, text: str) -> None:
        if shutil.which("xclip"):
            subprocess.run(
                ["xclip", "-selection", "clipboard"],
                input=text,
                text=True,
                timeout=3,
                check=True,
            )
            return
        if shutil.which("xsel"):
            subprocess.run(
                ["xsel", "--clipboard", "--input"],
                input=text,
                text=True,
                timeout=3,
                check=True,
            )
            return
        self._gtk_clipboard("set", text)

    def clipboard_get(self) -> str:
        if shutil.which("xclip"):
            return subprocess.run(
                ["xclip", "-selection", "clipboard", "-o"],
                text=True,
                stdout=subprocess.PIPE,
                timeout=3,
                check=True,
            ).stdout
        if shutil.which("xsel"):
            return subprocess.run(
                ["xsel", "--clipboard", "--output"],
                text=True,
                stdout=subprocess.PIPE,
                timeout=3,
                check=True,
            ).stdout
        return self._gtk_clipboard("get", "")

    def _gtk_clipboard(self, action: str, text: str) -> str:
        # X11 selection owner must stay alive or the clipboard content dies
        # with the process (till integration fix, verified on ai machine).
        # "set" spawns a holder subprocess that owns the selection until the
        # next set; "get" reads via a short-lived Gtk process.
        helper = (
            "import sys, gi\n"
            "gi.require_version('Gtk', '3.0')\n"
            "from gi.repository import Gtk, Gdk\n"
            "cb = Gtk.Clipboard.get_default(Gdk.Display.get_default())\n"
            "if sys.argv[1] == 'set':\n"
            "    cb.set_text(sys.stdin.read(), -1)\n"
            "    cb.store()\n"
            "    print('READY', flush=True)\n"
            "    Gtk.main()\n"
            "else:\n"
            "    sys.stdout.write(cb.wait_for_text() or '')\n"
        )
        env = dict(os.environ, DISPLAY=self.display)
        try:
            if action == "set":
                old = getattr(self, "_clipboard_holder", None)
                if old is not None and old.poll() is None:
                    old.terminate()
                proc = subprocess.Popen(
                    [sys.executable, "-c", helper, "set"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, env=env,
                )
                proc.stdin.write(text)
                proc.stdin.close()
                ready = proc.stdout.readline()
                if "READY" not in ready:
                    raise RuntimeError("剪贴板 holder 未就绪: " + ready)
                self._clipboard_holder = proc
                return ""
            result = subprocess.run(
                [sys.executable, "-c", helper, "get"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=5, env=env, check=True,
            )
            return result.stdout
        except Exception as exc:
            raise RuntimeError("没有可用的剪贴板后端: %s" % exc) from exc

    def screenshot(self, path: str) -> None:
        self._run(["scrot", path], timeout=5)

    def ocr(self, image_path: str) -> str:
        return self._run(
            ["tesseract", image_path, "stdout", "-l", "chi_sim+eng"],
            timeout=10,
        )

    def play_wav(self, path: str) -> None:
        target = os.environ.get("VOICE_MIC_TARGET", "virtual-mic-sink")
        self.play_process = subprocess.Popen(
            ["pw-play", "--target", target, path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            return_code = self.play_process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.stop_playback()
            raise RuntimeError("播放超时")
        if return_code != 0:
            error = self.play_process.stderr.read().decode("utf-8", "replace")
            raise RuntimeError("pw-play 失败: " + error[-500:])

    def stop_playback(self) -> None:
        if self.play_process and self.play_process.poll() is None:
            self.play_process.terminate()
            try:
                self.play_process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.play_process.kill()


class MockDriver:
    def __init__(
        self,
        ocr_text: str = "",
        clipboard_text: Optional[str] = None,
        fail: Optional[str] = None,
        play_delay: float = 0.01,
    ):
        self.actions: List[Tuple[float, str, Any]] = []
        self.ocr_text = ocr_text
        self.clipboard_text = clipboard_text
        self.fail = fail
        self.play_delay = play_delay
        self._clipboard = ""

    def now(self) -> float:
        return time.monotonic()

    def _record(self, name: str, value: Any = None) -> None:
        self.actions.append((self.now(), name, value))
        if self.fail == name:
            raise RuntimeError("MockDriver 注入失败: " + name)

    def click(self, name: str) -> None:
        self._record("click", name)

    def key(self, *keys: str) -> None:
        self._record("key", list(keys))

    def clipboard_set(self, text: str) -> None:
        self._record("clipboard_set", text)
        self._clipboard = text

    def clipboard_get(self) -> str:
        self._record("clipboard_get")
        return self.clipboard_text if self.clipboard_text is not None else self._clipboard

    def screenshot(self, path: str) -> None:
        self._record("screenshot", path)
        Path(path).write_bytes(b"mock screenshot")

    def ocr(self, image_path: str) -> str:
        self._record("ocr", image_path)
        return self.ocr_text

    def play_wav(self, path: str) -> None:
        self._record("play_wav", path)
        time.sleep(self.play_delay)

    def stop_playback(self) -> None:
        self._record("stop_playback")


class PiperSynthesizer:
    def __init__(self, cache_dir: str):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.piper_bin = os.environ.get("PIPER_BIN", "piper")
        self.model = os.environ.get("PIPER_MODEL", "")

    def synthesize(self, text: str, index: int) -> str:
        if not self.model:
            raise RuntimeError("PIPER_MODEL 未设置，无法预合成")
        if not shutil.which(self.piper_bin) and not Path(self.piper_bin).exists():
            raise RuntimeError("找不到 Piper CLI: " + self.piper_bin)

        key = sha256_text(
            json.dumps(
                {
                    "text": text,
                    "model": self.model,
                    "speaker": os.environ.get("PIPER_SPEAKER", ""),
                    "length_scale": os.environ.get("PIPER_LENGTH_SCALE", ""),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        output = self.cache_dir / (key + ".wav")
        if output.exists() and output.stat().st_size > 44:
            return str(output)

        command = [self.piper_bin, "--model", self.model, "--output_file", str(output)]
        speaker = os.environ.get("PIPER_SPEAKER")
        if speaker:
            command.extend(["--speaker", speaker])
        length_scale = os.environ.get("PIPER_LENGTH_SCALE")
        if length_scale:
            command.extend(["--length_scale", length_scale])

        try:
            subprocess.run(
                command,
                input=text,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
                check=True,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Piper 合成超时") from exc
        except subprocess.CalledProcessError as exc:
            raise RuntimeError("Piper 合成失败: " + exc.stderr[-500:]) from exc
        return str(output)


class MeetingAgent:
    def __init__(
        self,
        driver: Driver,
        scripts_path: str = "meeting/scripts.json",
        config_path: str = "meeting/config.json",
        cache_dir: Optional[str] = None,
        event_log_path: str = "meeting/events.jsonl",
    ):
        self.driver = driver
        self.scripts_path = Path(scripts_path)
        self.config_path = Path(config_path)
        self.cache_dir = cache_dir or os.environ.get("VOICE_CACHE_DIR", "meeting/cache")
        self.synth = PiperSynthesizer(self.cache_dir)
        self.events = EventLog(event_log_path)

        self.state = "IDLE"
        self.current_script_id: Optional[str] = None
        self.current_script: Optional[Dict[str, Any]] = None
        self.wavs: List[str] = []
        self.segment_index = 0
        self.last_error = ""
        self.last_events: List[Dict[str, Any]] = []
        self.timings: Dict[str, Any] = {}
        self.prompt_card: Dict[str, Any] = {}
        # Dual independent channels (Astra design 2026-12-16): message and
        # audio never block each other; gui_lock only wraps short GUI
        # transactions (clicks / chat input), never synthesis or playback.
        self.gui_lock = threading.Lock()
        self.audio_lock = threading.Lock()
        self.synth_lock = threading.Lock()
        self.operation_lock = self.gui_lock  # compat alias, short sections only
        self.hand_raised = False
        self.muted = True
        self.playback_until = 0.0
        self.jobs = {}
        self.jobs_lock = threading.Lock()
        self.recognizer = None
        self.abort_event = threading.Event()
        self.auto_enabled = False
        self.auto_cooldown = float(os.environ.get("AUTO_COOLDOWN_SECONDS", "8"))
        self.last_auto_mono = 0.0
        self.last_spoken_text = ""
        self.reply_generator = None
        self._events_thread: Optional[threading.Thread] = None

    def _record(self, event: str, **fields: Any) -> None:
        item = self.events.write(event, state=self.state, **fields)
        self.last_events.append(item)
        self.last_events = self.last_events[-30:]

    def _set_state(self, state: str, **fields: Any) -> None:
        if state not in STATES:
            raise ValueError(state)
        self.state = state
        self._record("state", new_state=state, **fields)

    def _load_scripts(self) -> Dict[str, Dict[str, Any]]:
        if not self.scripts_path.exists():
            raise RuntimeError("找不到 scripts.json: " + str(self.scripts_path))
        data = json.loads(self.scripts_path.read_text(encoding="utf-8"))
        scripts = data.get("scripts", data)
        if isinstance(scripts, list):
            return {item["id"]: item for item in scripts}
        return scripts

    def list_scripts(self) -> List[Dict[str, Any]]:
        return list(self._load_scripts().values())

    def _load_config(self) -> Dict[str, Any]:
        if not self.config_path.exists():
            return {}
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def prepare(self, script_id: str) -> Dict[str, Any]:
        with self.synth_lock:
            self._set_state("PREPARING", script_id=script_id)
            scripts = self._load_scripts()
            if script_id not in scripts:
                self._set_state("ERROR", reason="未知稿件")
                raise RuntimeError("未知稿件: " + script_id)

            script = scripts[script_id]
            segments = script.get("segments", [])
            if not segments:
                self._set_state("ERROR", reason="稿件没有分段")
                raise RuntimeError("稿件没有分段")

            wavs = []
            started = self.driver.now()
            try:
                for index, segment in enumerate(segments):
                    text = segment["text"] if isinstance(segment, dict) else str(segment)
                    wav = self.synth.synthesize(text, index)
                    wavs.append(wav)
                    self._record("segment_prepared", index=index, text=text, wav=wav)
            except Exception as exc:
                self.last_error = str(exc)
                self._set_state("ERROR", reason=self.last_error)
                raise

            total_chars = sum(
                len(segment["text"] if isinstance(segment, dict) else str(segment))
                for segment in segments
            )
            estimated_seconds = max(1.0, total_chars / 4.0)
            self.current_script_id = script_id
            self.current_script = script
            self.wavs = wavs
            self.segment_index = 0
            self.prompt_card = {
                "title": script.get("title", script_id),
                "points": script.get("points", []),
                "segments": [
                    segment["text"] if isinstance(segment, dict) else str(segment)
                    for segment in segments
                ],
                "estimated_seconds": round(estimated_seconds, 1),
            }
            self.timings = {
                "prepare_ms": round((self.driver.now() - started) * 1000, 1),
                "segment_count": len(wavs),
            }
            self._record("prompt_card", card=self.prompt_card)
            self._set_state("ARMED", script_id=script_id)
            return self.status()

    def prepare_text(self, title: str, segments: List[str],
                     points: Optional[List[str]] = None) -> Dict[str, Any]:
        """Arm ad-hoc segments (auto-reply) without writing scripts.json."""
        with self.synth_lock:
            self._set_state("PREPARING", script_id="adhoc")
            started = self.driver.now()
            try:
                wavs = [self.synth.synthesize(text, i)
                        for i, text in enumerate(segments)]
            except Exception as exc:
                self.last_error = str(exc)
                self._set_state("ERROR", reason=self.last_error)
                raise
            self.current_script_id = "adhoc"
            self.current_script = {"id": "adhoc", "title": title}
            self.wavs = wavs
            self.segment_index = 0
            self.prompt_card = {
                "title": title,
                "points": points or [],
                "segments": list(segments),
                "estimated_seconds": round(max(1.0, sum(len(t) for t in segments) / 4.0), 1),
            }
            self.timings = {
                "prepare_ms": round((self.driver.now() - started) * 1000, 1),
                "segment_count": len(wavs),
            }
            self._record("prompt_card", card=self.prompt_card)
            self._set_state("ARMED", script_id="adhoc")
            return self.status()

    def _gui_click(self, name: str) -> None:
        with self.gui_lock:
            self.driver.click(name)

    def sync_state(self, hand_raised=None, muted=None) -> Dict[str, Any]:
        if hand_raised is not None:
            self.hand_raised = bool(hand_raised)
        if muted is not None:
            self.muted = bool(muted)
        self._record("state_sync", hand_raised=self.hand_raised, muted=self.muted)
        return self.status()

    def speak(self) -> Dict[str, Any]:
        with self.audio_lock:
            if self.state != "ARMED":
                message = "必须先 prepare() 并进入 ARMED，当前状态是 " + self.state
                self._record("speak_rejected", reason=message)
                raise RuntimeError(message)
            if not self.wavs:
                raise RuntimeError("没有已准备好的音频")
            self.abort_event.clear()
            unmuted = False
            started = self.driver.now()
            self.timings = {"trigger_mono": started}
            self.last_spoken_text = " ".join(self.prompt_card.get("segments", []))
            est = float(self.prompt_card.get("estimated_seconds", 5))
            self.playback_until = started + est + 1.5  # echo suppression window
            try:
                self._set_state("RAISING")
                if not self.hand_raised:
                    self._gui_click("raise_hand")
                    self.hand_raised = True
                self._set_state("UNMUTING")
                if self.muted:
                    self._gui_click("mute_toggle")
                    self.muted = False
                    unmuted = True
                self._set_state("SPEAKING")
                for index, wav in enumerate(self.wavs):
                    if self.abort_event.is_set():
                        raise RuntimeError("发言已中止")
                    self.segment_index = index
                    if index == 0:
                        self.timings["first_play_call_mono"] = self.driver.now()
                        self.timings["trigger_to_first_sound_ms"] = round(
                            (self.timings["first_play_call_mono"] - started) * 1000, 1)
                    self._record("segment_play", index=index, wav=wav)
                    self.driver.play_wav(wav)  # no gui_lock: chat stays live
                self.timings["speak_ms"] = round((self.driver.now() - started) * 1000, 1)
            except Exception as exc:
                self.last_error = str(exc)
                self._set_state("ERROR", reason=self.last_error)
                raise
            finally:
                self.playback_until = self.driver.now() + 1.5
                if unmuted and not self.muted:
                    self._set_state("MUTING")
                    try:
                        self._gui_click("mute_toggle")
                        self.muted = True
                    except Exception as exc:
                        self.last_error = "静音失败: " + str(exc)
                        self._record("mute_failed", reason=self.last_error)
                    if self.state == "MUTING":
                        self._set_state("IDLE")
            return self.status()

    def chat(self, text: str, verify_only: bool = False) -> Dict[str, Any]:
        """Fast path: clipboard -> paste -> select-all copy readback compare
        -> Enter. OCR is async diagnostics only, never a send gate
        (2026-12-16: OCR small-text false negative blocked a correct
        message for ~3 minutes). Readback mismatch = no Enter, so garbled
        half-sentences still cannot be sent."""
        if not text or not text.strip():
            raise RuntimeError("聊天内容为空")
        if "\x00" in text or len(text) > 2000:
            raise RuntimeError("聊天内容不合法")
        started = self.driver.now()
        try:
            with self.gui_lock:  # short input transaction only
                self.driver.clipboard_set(text)
                if sha256_text(self.driver.clipboard_get()) != sha256_text(text):
                    raise RuntimeError("剪贴板读回 SHA-256 不一致")
                if verify_only:
                    self._record("chat_verified", verify_only=True)
                    return {"ok": True, "verify_only": True,
                            "elapsed_ms": round((self.driver.now()-started)*1000,1)}
                self.driver.click("chat_input")
                time.sleep(0.12)
                self.driver.key("ctrl", "v")
                time.sleep(0.18)
                self.driver.key("ctrl", "a")
                self.driver.key("ctrl", "c")
                time.sleep(0.08)
                readback = self.driver.clipboard_get()
                if readback.rstrip("\r\n") != text.rstrip("\r\n"):
                    raise RuntimeError("输入框读回不一致，未发送: %r" % readback[:80])
                self.driver.key("Right")
                self.driver.key("Return")
            result = {"ok": True, "sent": True, "verify": "input_readback",
                      "elapsed_ms": round((self.driver.now() - started) * 1000, 1)}
            self._record("chat_sent", **result)
            threading.Thread(target=self._chat_ocr_diag, daemon=True).start()
            return result
        except Exception as exc:
            self.last_error = str(exc)
            self._record("chat_blocked", reason=self.last_error)
            return {"ok": False, "sent": False, "reason": self.last_error,
                    "elapsed_ms": round((self.driver.now() - started) * 1000, 1)}

    def _chat_ocr_diag(self) -> None:
        try:
            shot = str(Path(self.cache_dir) / ("chat-diag-%d.png" % (time.time()*1000)))
            self.driver.screenshot(shot)
            self._record("chat_ocr_diag", ocr=self.driver.ocr(shot)[:500])
        except Exception as exc:
            self._record("chat_ocr_diag_failed", reason=str(exc))

    def reply(self, text: str, audio: bool = True, chat: bool = True) -> Dict[str, Any]:
        """Dual-channel reply: message and audio run in parallel threads,
        neither waits for the other. Returns job id immediately."""
        job_id = uuid.uuid4().hex[:12]
        job = {"job_id": job_id, "text": text,
               "message": "queued" if chat else "disabled",
               "audio": "queued" if audio else "disabled",
               "created_mono": self.driver.now()}
        with self.jobs_lock:
            self.jobs[job_id] = job
        def run_chat():
            t0 = self.driver.now()
            r = self.chat(text)
            with self.jobs_lock:
                job["message"] = "sent" if r.get("sent") else "failed"
                job["message_ms"] = round((self.driver.now()-t0)*1000, 1)
                job["message_result"] = r
        def run_audio():
            t0 = self.driver.now()
            try:
                ack = os.environ.get("MEETING_AUTO_ACK", "我在。")
                self.prepare_text("回复", [ack, text])
                r = self.speak()
                with self.jobs_lock:
                    job["audio"] = "played"
                    job["audio_first_sound_ms"] = round(
                        (self.driver.now()-t0)*1000, 1)
                    job["audio_timings"] = r.get("timings", {})
            except Exception as exc:
                with self.jobs_lock:
                    job["audio"] = "failed"; job["audio_error"] = str(exc)
        if chat:
            threading.Thread(target=run_chat, daemon=True).start()
        if audio:
            threading.Thread(target=run_audio, daemon=True).start()
        return {"job_id": job_id, "status_url": "/jobs/" + job_id}

    def job_status(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            return dict(job) if job else None

    def recognize(self, part: str = "all") -> Dict[str, Any]:
        if Recognizer is None:
            raise RuntimeError("recognize 模块不可用")
        if self.recognizer is None:
            self.recognizer = Recognizer(
                config=self._load_config(),
                ocr_region=self._ocr_region,
                agent_status=lambda: {"state": self.state,
                                      "hand_raised": self.hand_raised,
                                      "muted": self.muted})
        if part == "all":
            return self.recognizer.snapshot()
        fn = {"elements": self.recognizer.elements, "labels": self.recognizer.labels,
              "members": self.recognizer.members, "chat": self.recognizer.chat,
              "voice": self.recognizer.voice, "window": self.recognizer.window}.get(part)
        if fn is None:
            raise RuntimeError("未知 recognize 分项: " + part)
        return fn()

    def _ocr_region(self, region: str) -> str:
        """Cropped region OCR from calibrated config regions; empty if the
        region is not calibrated (never full-screen OCR as primary path)."""
        cfg = self._load_config()
        box = cfg.get("regions", {}).get(region)
        if not box or len(box) != 4:
            return ""
        shot = str(Path(self.cache_dir) / ("region-%s.png" % region))
        crop = str(Path(self.cache_dir) / ("region-%s-crop.png" % region))
        try:
            self.driver.screenshot(shot)
            from PIL import Image
            Image.open(shot).crop(tuple(box)).save(crop)
            return self.driver.ocr(crop)
        except Exception:
            return ""

    def abort(self) -> Dict[str, Any]:
        self.abort_event.set()
        try:
            self.driver.stop_playback()
        finally:
            try:
                if not self.muted:
                    self._gui_click("mute_toggle")
                    self.muted = True
            except Exception as exc:
                self._record("abort_mute_failed", reason=str(exc))
            self._set_state("IDLE")
            self._record("aborted")
        return self.status()

    def status(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "current_script": self.current_script_id,
            "title": (self.current_script or {}).get("title"),
            "segment_index": self.segment_index,
            "segment_count": len(self.wavs),
            "last_error": self.last_error,
            "timings": self.timings,
            "prompt_card": self.prompt_card,
            "auto_enabled": self.auto_enabled,
            "hand_raised": self.hand_raised,
            "muted": self.muted,
            "channels": {"message": "independent", "audio": "independent"},
            "echo_suppression_active": self.driver.now() < self.playback_until,
            "recent_events": self.last_events[-10:],
        }

    def set_auto(self, enabled: bool) -> Dict[str, Any]:
        self.auto_enabled = bool(enabled)
        self._record("auto_mode", enabled=self.auto_enabled)
        if self.auto_enabled and not self._events_thread:
            self._start_event_subscription()
        return self.status()

    def _rule_match(self, text: str) -> Dict[str, Any]:
        matches = []
        lowered = text.casefold()
        names = ["till", "张大伟", "fbi-dave", "助手"]
        topics = ["visioncore", "中间层", "课题", "登记", "open-science"]
        direct = ["？", "?", "请问", "怎么"]
        if any(item.casefold() in lowered for item in names):
            matches.append("mentioned")
        if any(item.casefold() in lowered for item in topics):
            matches.append("topic")
        if any(item in text for item in direct):
            matches.append("question")
        return {"matched": bool(matches), "rules": matches}

    def _generate_reply(self, heard: str) -> str:
        if self.reply_generator:
            generated = self.reply_generator(heard)
            if generated:
                return generated

        script_map = {
            "中间层": "中间层就是连接工：往下接屏幕、声音、键鼠，往上给 AI 文字和接口。最厉害的永远是中间商。",
            "open-science": "Open-Science 里我们会完成核心分析并留痕，导出研究包；今晚的断点也会记进实验日志。",
            "登记": "登记我们明天截止前提交，课题是 VisionCore 中间层集合体实测，赛道零二。",
            "visioncore": "VisionCore 是中间层集合体，桌面、会议、浏览器等七个模块统一接口，今晚测的就是会议这一层。",
            "课题": "我们的课题是：AI 为什么碰不到真实世界？测中间层让 AI 参会和操作桌面的延迟、准确率与断点。",
        }
        lowered = heard.casefold()
        for key, value in script_map.items():
            if key in lowered:
                return value
        return "我听到了这个问题，先记录下来；确认数据后我再给出准确答复。"

    def heard(self, text: str, speaker: str = "") -> Dict[str, Any]:
        heard_mono = self.driver.now()
        self._record("heard", text=text, speaker=speaker, heard_mono=heard_mono)
        if not self.auto_enabled:
            return {"triggered": False, "reason": "auto_disabled"}
        if heard_mono < self.playback_until:
            return {"triggered": False, "reason": "echo_suppression"}
        if self.last_spoken_text and normalize_text(self.last_spoken_text) in normalize_text(text):
            return {"triggered": False, "reason": "self_trigger"}
        rule = self._rule_match(text)
        if not rule["matched"]:
            return {"triggered": False, "reason": "no_rule"}
        if heard_mono - self.last_auto_mono < self.auto_cooldown:
            return {"triggered": False, "reason": "cooldown", "rules": rule["rules"]}

        self.last_auto_mono = heard_mono
        reply_started = self.driver.now()
        reply = self._generate_reply(text)
        self._record("auto_trigger", rules=rule["rules"], reply=reply)
        generated_mono = self.driver.now()
        # Dual channel: message first-class, audio parallel; watchdog 55s
        # (hard bound <60s: report failed/queued honestly, never fake sent).
        job = self.reply(reply, audio=True, chat=True)
        deadline = heard_mono + float(os.environ.get("AUTO_REPLY_DEADLINE", "55"))
        status = {}
        while self.driver.now() < deadline:
            status = self.job_status(job["job_id"]) or {}
            if status.get("message") in ("sent", "failed") and \
                    status.get("audio") in ("played", "failed"):
                break
            time.sleep(0.05)
        timing = {
            "heard_to_rule_ms": round((reply_started - heard_mono) * 1000, 1),
            "rule_to_reply_ms": round((generated_mono - reply_started) * 1000, 1),
            "message_ms": status.get("message_ms"),
            "audio_first_sound_ms": status.get("audio_first_sound_ms"),
            "heard_to_message_ms": round((self.driver.now() - heard_mono) * 1000, 1)
                if status.get("message") == "sent" else None,
            "deadline_exceeded": self.driver.now() >= deadline,
        }
        self._record("auto_complete", timing=timing, job=status)
        return {"triggered": True, "rules": rule["rules"], "reply": reply,
                "job": status, "timing": timing}

    def record(self, seconds: float) -> Dict[str, Any]:
        if seconds <= 0 or seconds > 600:
            raise RuntimeError("seconds 必须在 0 到 600 之间")
        recorder = os.environ.get("MEETING_RECORD_BIN", "pw-record")
        if not shutil.which(recorder):
            raise RuntimeError("找不到录音工具 pw-record，无法录制")
        path = Path(self.cache_dir) / ("record-" + str(int(time.time())) + ".wav")
        cmd = [recorder, "--rate", "16000", "--channels", "1"]
        # Record from the VirtualMic *source* (what the meeting hears),
        # not the sink; pw-record on the sink yields silence (verified).
        target = os.environ.get("MEETING_RECORD_TARGET", "virtual-mic")
        if target:
            cmd += ["--target", target]
        cmd.append(str(path))
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            env=dict(os.environ),
        )
        try:
            time.sleep(seconds)
            proc.send_signal(signal.SIGINT)  # let pw-record finalize the WAV header
            proc.wait(timeout=5)
        except Exception:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except Exception:
                proc.kill()
        if not path.exists() or path.stat().st_size <= 44:
            raise RuntimeError("录音设备没有产生有效音频")
        self._record("recorded", path=str(path), seconds=seconds)
        return {"ok": True, "path": str(path)}

    def _start_event_subscription(self) -> None:
        url = os.environ.get("VOICE_AGENT_EVENTS_URL", "")
        if not url:
            return

        def worker() -> None:
            try:
                with urllib.request.urlopen(url, timeout=10) as response:
                    for raw in response:
                        if not self.auto_enabled:
                            continue
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:"):
                            continue
                        payload = json.loads(line[5:].strip())
                        text = payload.get("text", "")
                        if text:
                            self.heard(text, payload.get("speaker", ""))
            except Exception as exc:
                self._record("events_subscription_failed", reason=str(exc))

        self._events_thread = threading.Thread(target=worker, daemon=True)
        self._events_thread.start()


class MeetingHandler(BaseHTTPRequestHandler):
    agent: MeetingAgent = None

    def _json(self, code: int, value: Any) -> None:
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 1024 * 1024:
            raise RuntimeError("请求过大")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8") or "{}")

    def _authorized(self) -> bool:
        token = os.environ.get("MEETING_TOKEN", "")
        if not token:
            return True
        return self.headers.get("Authorization", "") == "Bearer " + token

    def do_GET(self) -> None:
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return
        try:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/status":
                self._json(200, self.agent.status())
            elif parsed.path == "/scripts":
                self._json(200, self.agent.list_scripts())
            elif parsed.path == "/recognize":
                self._json(200, self.agent.recognize("all"))
            elif parsed.path.startswith("/recognize/"):
                self._json(200, self.agent.recognize(parsed.path.split("/", 2)[2]))
            elif parsed.path.startswith("/jobs/"):
                job = self.agent.job_status(parsed.path.split("/", 2)[2])
                self._json(200 if job else 404, job or {"error": "job not found"})
            elif parsed.path == "/":
                body = """
<!doctype html>
<meta charset="utf-8">
<title>VisionCore Meeting</title>
<pre id="status">loading...</pre>
<script>
async function refresh() {
  const r = await fetch('/status');
  document.getElementById('status').textContent =
    JSON.stringify(await r.json(), null, 2);
}
refresh(); setInterval(refresh, 1000);
</script>
"""
                data = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._json(404, {"error": "not found"})
        except Exception as exc:
            self._json(500, {"error": str(exc)})

    def do_POST(self) -> None:
        if not self._authorized():
            self._json(401, {"error": "unauthorized"})
            return
        try:
            payload = self._body()
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/prepare":
                result = self.agent.prepare(str(payload["script_id"]))
            elif parsed.path == "/speak":
                result = self.agent.speak()
            elif parsed.path == "/chat":
                result = self.agent.chat(
                    str(payload.get("text", "")),
                    bool(payload.get("verify_only", False)),
                )
            elif parsed.path == "/abort":
                result = self.agent.abort()
            elif parsed.path == "/auto":
                result = self.agent.set_auto(bool(payload.get("enabled", False)))
            elif parsed.path == "/heard":
                result = self.agent.heard(
                    str(payload.get("text", "")),
                    str(payload.get("speaker", "")),
                )
            elif parsed.path == "/reply":
                result = self.agent.reply(str(payload.get("text", "")),
                                          bool(payload.get("audio", True)),
                                          bool(payload.get("chat", True)))
            elif parsed.path == "/state_sync":
                result = self.agent.sync_state(payload.get("hand_raised"),
                                               payload.get("muted"))
            elif parsed.path == "/record":
                result = self.agent.record(float(payload.get("seconds", 0)))
            else:
                self._json(404, {"error": "not found"})
                return
            self._json(200, result)
        except Exception as exc:
            self._json(400, {"ok": False, "error": str(exc)})

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def make_agent(args: argparse.Namespace) -> MeetingAgent:
    if args.mock:
        driver: Driver = MockDriver(ocr_text=args.mock_ocr or "")
    else:
        config = {}
        if Path(args.config).exists():
            config = json.loads(Path(args.config).read_text(encoding="utf-8"))
        driver = XdotoolDriver(config)
    return MeetingAgent(
        driver=driver,
        scripts_path=args.scripts,
        config_path=args.config,
        cache_dir=args.cache,
        event_log_path=args.log,
    )


def serve(agent: MeetingAgent, host: str, port: int) -> None:
    MeetingHandler.agent = agent
    server = ThreadingHTTPServer((host, port), MeetingHandler)
    print("meeting agent listening on http://%s:%d" % (host, port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scripts", default="meeting/scripts.json")
    parser.add_argument("--config", default="meeting/config.json")
    parser.add_argument("--cache", default=None)
    parser.add_argument("--log", default="meeting/events.jsonl")
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--mock-ocr", default="")
    sub = parser.add_subparsers(dest="command", required=True)

    prepare_parser = sub.add_parser("prepare")
    prepare_parser.add_argument("script_id")

    sub.add_parser("speak")

    chat_parser = sub.add_parser("chat")
    chat_parser.add_argument("text")
    chat_parser.add_argument("--verify-only", action="store_true")

    sub.add_parser("status")

    serve_parser = sub.add_parser("serve")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8769)

    sub.add_parser("simulate")

    args = parser.parse_args()

    if args.command == "simulate":
        driver = MockDriver(ocr_text="这是一次模拟聊天消息，已经完成校验。")
        agent = MeetingAgent(
            driver=driver,
            scripts_path=args.scripts,
            config_path=args.config,
            cache_dir=args.cache or "meeting/mock-cache",
            event_log_path=args.log,
        )
        if not os.environ.get("PIPER_MODEL"):
            agent.synth.synthesize = lambda text, index: str(
                Path(agent.cache_dir) / (sha256_text(text) + ".wav")
            )
            for text in [""]:
                pass
        # 模拟不依赖 Piper，创建最小有效占位文件。
        original = agent.synth.synthesize

        def mock_synthesize(text: str, index: int) -> str:
            path = Path(agent.cache_dir) / (sha256_text(text) + ".wav")
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_bytes(b"RIFF" + b"\x00" * 100)
            return str(path)

        agent.synth.synthesize = mock_synthesize
        if not agent.current_script_id:
            agent.prepare("intro")
        speaking = agent.speak()
        chatting = agent.chat("这是一次模拟聊天消息，已经完成校验。")
        print(json.dumps({
            "speaking": speaking,
            "chatting": chatting,
            "actions": driver.actions,
        }, ensure_ascii=False, indent=2))
        return 0

    agent = make_agent(args)
    try:
        if args.command == "prepare":
            print(json.dumps(agent.prepare(args.script_id), ensure_ascii=False, indent=2))
        elif args.command == "speak":
            print(json.dumps(agent.speak(), ensure_ascii=False, indent=2))
        elif args.command == "chat":
            print(json.dumps(
                agent.chat(args.text, args.verify_only),
                ensure_ascii=False,
                indent=2,
            ))
        elif args.command == "status":
            print(json.dumps(agent.status(), ensure_ascii=False, indent=2))
        elif args.command == "serve":
            serve(agent, args.host, args.port)
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
