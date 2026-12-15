#!/usr/bin/env python3
"""
实时语音代理。依赖 Python 标准库、numpy 和外部命令：
pw-record、pw-play、whisper-cli、piper、curl（可选；Ollama 使用 urllib）。

配置通过环境变量设置，详见部署步骤。
"""
from __future__ import annotations

import io
import json
import math
import os
import queue
import random
import signal
import struct
import subprocess
import tempfile
import threading
import time
import wave
from collections import deque
from datetime import datetime, timezone
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.request import Request, urlopen

try:
    import numpy as np
except ImportError as exc:
    raise SystemExit("缺少 numpy：请先安装 numpy") from exc


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


RATE = int(env("VOICE_RATE", "16000"))
FRAME_MS = int(env("VOICE_FRAME_MS", "20"))
FRAME_SAMPLES = RATE * FRAME_MS // 1000
SILENCE_MS = int(env("VOICE_SILENCE_MS", "1000"))
MIN_UTTERANCE_MS = int(env("VOICE_MIN_UTTERANCE_MS", "180"))
VAD_RMS = float(env("VOICE_VAD_RMS", "450"))
INTERRUPT_RMS = float(env("VOICE_INTERRUPT_RMS", "1800"))
INTERRUPT_MS = int(env("VOICE_INTERRUPT_MS", "1000"))
ECHO_COOLDOWN_MS = int(env("VOICE_ECHO_COOLDOWN_MS", "500"))
PORT = int(env("VOICE_PORT", "8767"))
MONITOR_TARGET = env("VOICE_MONITOR_TARGET", "")
MIC_TARGET = env("VOICE_MIC_TARGET", "")
WHISPER = env("WHISPER_BIN", "whisper-cli")
WHISPER_MODEL = env("WHISPER_MODEL", "")
WHISPER_THREADS = env("WHISPER_THREADS", "8")
OLLAMA_URL = env("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = env("OLLAMA_MODEL", "gemma3:4b")
OLLAMA_TIMEOUT = float(env("OLLAMA_TIMEOUT", "90"))
PIPER = env("PIPER_BIN", "piper")
PIPER_MODEL = env("PIPER_MODEL", "")
PIPER_EXTRA = env("PIPER_EXTRA_ARGS", "")
ACK_TEXT = env("VOICE_ACKS", "嗯，我听着。|我想一下。|好的。")
SYSTEM_PROMPT = env(
    "VOICE_SYSTEM_PROMPT",
    "你是会议中的语音助手。直接回答，第一分句先给结论约8到20字，再简短解释，总共不超过三句，适合直接朗读。",
)
EVENTS_PATH = env("VOICE_EVENTS", "voice_events.jsonl")
PLAY_TARGET = MIC_TARGET or None

try:
    import shlex
    PIPER_ARGS = shlex.split(PIPER_EXTRA)
except Exception:
    PIPER_ARGS = []


class AgentState(Enum):
    LISTENING = "监听"
    UTTERANCE_DONE = "说完判定"
    GENERATING_PLAYING = "生成播放"
    INTERRUPTED = "打断回监听"


class Agent:
    def __init__(self) -> None:
        self.events_lock = threading.Lock()
        self.state_lock = threading.RLock()
        self.enabled = threading.Event()
        self.enabled.set()
        self.stop_event = threading.Event()
        self.jobs: queue.Queue = queue.Queue()
        self.events = deque(maxlen=3000)
        self.play_proc: subprocess.Popen | None = None
        self.playing = False
        self.play_started = 0.0
        self.last_play_end = 0.0
        self.acks: list[str] = []
        self.ack_index = 0
        self.capture_proc: subprocess.Popen | None = None
        self.interrupt_seen = 0
        self.pending_audio: list[bytes] = []
        self.last_voice = 0.0
        self.speech_active = False
        self.state = AgentState.LISTENING
        self.cancel_response = threading.Event()
        self.capture_started_at = 0.0

    def log(self, event: str, **fields) -> dict:
        now_mono = time.monotonic()
        item = {
            "event": event,
            "monotonic": round(now_mono, 6),
            "wall_time": datetime.now(timezone.utc).isoformat(),
            **fields,
        }
        line = json.dumps(item, ensure_ascii=False)
        with self.events_lock:
            self.events.append(item)
            try:
                with open(EVENTS_PATH, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass
        print(line, flush=True)
        return item

    def _transition(self, state, reason=""):
        with self.state_lock:
            old = self.state; self.state = state
        if old is not state:
            self.log("state_transition", **{"from": old.value, "to": state.value, "reason": reason})

    @staticmethod
    def rms(raw: bytes) -> float:
        if not raw:
            return 0.0
        usable = len(raw) & ~1
        samples = np.frombuffer(raw[:usable], dtype="<i2").astype(np.float32)
        if samples.size == 0:
            return 0.0
        return float(np.sqrt(np.mean(samples * samples)))

    def start(self) -> None:
        self._prepare_acks()
        threading.Thread(target=self._capture_loop, daemon=True, name="capture").start()
        threading.Thread(target=self._worker_loop, daemon=True, name="worker").start()
        self.log("service_started", rate=RATE, frame_ms=FRAME_MS, model=OLLAMA_MODEL)

    def _prepare_acks(self) -> None:
        if not PIPER_MODEL:
            self.log("ack_cache_skipped", reason="PIPER_MODEL is unset")
            return
        texts = [s.strip() for s in ACK_TEXT.split("|") if s.strip()]
        for text in texts:
            try:
                path = self._synthesize(text)
                self.acks.append(path)
                self.log("ack_cached", text=text)
            except Exception as exc:
                self.log("ack_cache_error", text=text, error=str(exc))
        if not self.acks:
            self.log("ack_cache_empty")

    @staticmethod
    def _wav_bytes(raw: bytes, rate: int = RATE) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(raw)
        return buf.getvalue()

    _piper_voice = None
    _piper_lock = threading.Lock()

    def _synthesize(self, text: str) -> str:
        if not PIPER_MODEL:
            raise RuntimeError("PIPER_MODEL 未设置")
        try:
            with Agent._piper_lock:
                if Agent._piper_voice is None:
                    from piper_tts import PiperVoice
                    Agent._piper_voice = PiperVoice.load(PIPER_MODEL)
                fd, path = tempfile.mkstemp(prefix="voice-", suffix=".wav")
                os.close(fd)
                with wave.open(path, "wb") as wf:
                    Agent._piper_voice.synthesize_wav(text, wf)
                if os.path.getsize(path) > 44:
                    return path
        except Exception as exc:
            self.log("piper_inprocess_fallback", error=str(exc)[:300])
        fd, path = tempfile.mkstemp(prefix="voice-", suffix=".wav")
        os.close(fd)
        cmd = [PIPER, "--model", PIPER_MODEL, "--output_file", path, *PIPER_ARGS]
        try:
            result = subprocess.run(
                cmd, input=text.encode("utf-8"), stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, timeout=60, check=False,
            )
            if result.returncode != 0 or not os.path.exists(path) or os.path.getsize(path) < 44:
                raise RuntimeError(
                    f"piper 失败({result.returncode}): "
                    + result.stderr.decode("utf-8", "replace")[-1000:]
                )
            return path
        except Exception:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise

    def _play_file(self, path: str, event: str = "audio_play") -> None:
        if self.stop_event.is_set():
            return
        cmd = ["pw-play"]
        if PLAY_TARGET:
            cmd += ["--target", PLAY_TARGET]
        cmd.append(path)
        with self.state_lock:
            self.playing = True
            self.play_started = time.monotonic()
            self.interrupt_seen = 0
        self.log(event, path=os.path.basename(path))
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            with self.state_lock:
                self.play_proc = proc
            while proc.poll() is None and not self.stop_event.is_set():
                time.sleep(0.02)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if proc.returncode not in (0, None, -15, -9):
                err = proc.stderr.read().decode("utf-8", "replace")[-1000:] if proc.stderr else ""
                self.log("play_error", returncode=proc.returncode, stderr=err)
        except Exception as exc:
            self.log("play_error", error=str(exc))
        finally:
            with self.state_lock:
                self.play_proc = None
                self.playing = False
                self.last_play_end = time.monotonic()
            self.log("audio_play_done")

    def _stop_playback(self, reason: str) -> None:
        with self.state_lock:
            proc = self.play_proc
        if proc and proc.poll() is None:
            self.log("playback_interrupted", reason=reason)
            try:
                proc.terminate()
            except Exception:
                pass

    def say(self, text: str, source: str = "api") -> None:
        text = " ".join(text.split())[:5000]
        if text:
            self.jobs.put({"kind": "say", "text": text, "source": source, "at": time.monotonic()})
            self.log("say_queued", source=source, text=text[:300])

    def _capture_loop(self) -> None:
        cmd = ["pw-record", "--rate", str(RATE), "--channels", "1", "--format", "s16", "-"]
        if MONITOR_TARGET:
            cmd += ["--target", MONITOR_TARGET]
        while not self.stop_event.is_set():
            try:
                self.log("capture_start", command=cmd)
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
                self.capture_proc = proc
                self.capture_started_at = time.monotonic()
                if not proc.stdout:
                    raise RuntimeError("pw-record stdout 未创建")
                while not self.stop_event.is_set():
                    raw = proc.stdout.read(FRAME_SAMPLES * 2)
                    if not raw:
                        raise RuntimeError("pw-record 音频流结束")
                    if not self.enabled.is_set():
                        self.pending_audio.clear()
                        self.speech_active = False
                        continue
                    self._process_frame(raw)
            except Exception as exc:
                self.log("capture_error", error=str(exc))
                p = self.capture_proc
                if p:
                    try:
                        p.terminate()
                    except Exception:
                        pass
                time.sleep(1)

    def _process_frame(self, raw: bytes) -> None:
        now = time.monotonic()
        if now - self.capture_started_at < 2.0:
            return
        level = self.rms(raw)
        with self.state_lock:
            playing = self.playing
            just_played = (now - self.last_play_end) * 1000 < ECHO_COOLDOWN_MS

        if playing:
            if level >= INTERRUPT_RMS:
                self.interrupt_seen += FRAME_MS
                if self.interrupt_seen >= INTERRUPT_MS:
                    self._stop_playback("sustained_input")
                    self.pending_audio = [raw]
                    self.speech_active = True
                    self.last_voice = now
                    self.cancel_response.set()
                    self._transition(AgentState.INTERRUPTED, "barge_in")
                    self.log("barge_in", rms=round(level, 1))
            else:
                self.interrupt_seen = 0
            return

        if just_played:
            if level < VAD_RMS * 2:
                return
        if level >= VAD_RMS:
            self.pending_audio.append(raw)
            self.last_voice = now
            if not self.speech_active:
                self.speech_active = True
                self.log("speech_start", rms=round(level, 1))
        elif self.speech_active:
            self.pending_audio.append(raw)
            elapsed = (now - self.last_voice) * 1000
            if elapsed >= SILENCE_MS:
                audio = b"".join(self.pending_audio)
                self.pending_audio.clear()
                self.speech_active = False
                duration_ms = len(audio) * 1000 / (RATE * 2)
                if duration_ms >= MIN_UTTERANCE_MS:
                    self._on_utterance(audio, duration_ms)

    def _on_utterance(self, audio: bytes, duration_ms: float) -> None:
        utterance_id = f"u{int(time.monotonic() * 1000)}"
        start = time.monotonic()
        self._transition(AgentState.UTTERANCE_DONE, "silence_1s")
        self.log("utterance_end", id=utterance_id, duration_ms=round(duration_ms, 1))
        if self.acks:
            path = self.acks[self.ack_index % len(self.acks)]
            self.ack_index += 1
            threading.Thread(
                target=self._play_file, args=(path, "ack_play"),
                daemon=True,
            ).start()
        self.jobs.put({
            "kind": "utterance", "audio": audio, "id": utterance_id,
            "started": start,
        })

    def _transcribe(self, audio: bytes) -> str:
        if not WHISPER_MODEL:
            raise RuntimeError("WHISPER_MODEL 未设置")
        fd, path = tempfile.mkstemp(prefix="voice-in-", suffix=".wav")
        os.close(fd)
        try:
            with wave.open(path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(RATE)
                wf.writeframes(audio)
            cmd = [
                WHISPER, "-m", WHISPER_MODEL, "-f", path, "-t", WHISPER_THREADS,
                "--no-timestamps", "-nt", "-l", "zh",
            ]
            result = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=120, check=False,
            )
            if result.returncode:
                raise RuntimeError(
                    f"whisper-cli 失败({result.returncode}): "
                    + result.stderr.decode("utf-8", "replace")[-1000:]
                )
            return result.stdout.decode("utf-8", "replace").strip()
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _ollama_stream(self, prompt: str):
        payload = {
            "model": OLLAMA_MODEL,
            "stream": True,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "options": {"temperature": 0.4, "num_predict": 160},
            "keep_alive": "30m",
        }
        req = Request(
            OLLAMA_URL.rstrip("/") + "/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=OLLAMA_TIMEOUT) as response:
            for line in response:
                if not line.strip():
                    continue
                obj = json.loads(line)
                text = obj.get("message", {}).get("content", "")
                if text:
                    yield text
                if obj.get("done"):
                    break

    @staticmethod
    def _sentence_chunks(text: str, force: bool = False) -> tuple[list[str], str]:
        chunks = []
        start = 0
        for i, char in enumerate(text):
            if char in "。！？!?；;\n":
                part = text[start:i + 1].strip()
                if part:
                    chunks.append(part)
                start = i + 1
        rest = text[start:]
        # 句子很长时按逗号或长度切分，尽早开始 TTS。
        if len(rest) >= 20:
            cut = max(rest.rfind("，", 0, 24), rest.rfind(",", 0, 24), rest.rfind("、", 0, 24))
            if cut < 8:
                cut = 20
            part = rest[:cut + 1].strip()
            if part:
                chunks.append(part)
            rest = rest[cut + 1:]
        if force and rest.strip():
            chunks.append(rest.strip())
            rest = ""
        return chunks, rest

    def _respond(self, prompt: str, utterance_id: str) -> None:
        self.cancel_response.clear()
        self._transition(AgentState.GENERATING_PLAYING, "respond")
        self.log("user_transcript", id=utterance_id, text=prompt)
        accumulated = ""
        sentence_buffer = ""
        first_token_at = None
        tts_queue: queue.Queue = queue.Queue()

        def tts_consumer():
            while True:
                item = tts_queue.get()
                if item is None:
                    return
                if self.cancel_response.is_set():
                    continue
                text, seq = item
                started = time.monotonic()
                try:
                    path = self._synthesize(text)
                    self.log(
                        "tts_ready", id=utterance_id, seq=seq, text=text,
                        elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                    )
                    self._play_file(path, "answer_play")
                except Exception as exc:
                    self.log("tts_error", id=utterance_id, seq=seq, error=str(exc))

        consumer = threading.Thread(target=tts_consumer, daemon=True)
        consumer.start()
        seq = 0
        generation_start = time.monotonic()
        try:
            for token in self._ollama_stream(prompt):
                if self.cancel_response.is_set():
                    self.log("llm_cancelled", id=utterance_id); break
                if first_token_at is None:
                    first_token_at = time.monotonic()
                    self.log(
                        "llm_first_token", id=utterance_id,
                        elapsed_ms=round((first_token_at - generation_start) * 1000, 1),
                    )
                accumulated += token
                sentence_buffer += token
                chunks, sentence_buffer = self._sentence_chunks(sentence_buffer)
                for part in chunks:
                    seq += 1
                    tts_queue.put((part, seq))
            chunks, sentence_buffer = self._sentence_chunks(sentence_buffer, force=True)
            for part in chunks:
                seq += 1
                tts_queue.put((part, seq))
            self.log(
                "llm_done", id=utterance_id, chars=len(accumulated),
                elapsed_ms=round((time.monotonic() - generation_start) * 1000, 1),
            )
        except Exception as exc:
            self.log("llm_error", id=utterance_id, error=str(exc))
            if not accumulated:
                fallback = "我这边暂时无法生成回答，请稍后再试。"
                tts_queue.put((fallback, 1))
        finally:
            tts_queue.put(None)
            consumer.join()
            if not self.cancel_response.is_set():
                self._transition(AgentState.LISTENING, "response_finished")

    def _worker_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                job = self.jobs.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                if job["kind"] == "say":
                    text = job["text"]
                    path = self._synthesize(text)
                    self.log(
                        "say_tts_ready", source=job["source"],
                        elapsed_ms=round((time.monotonic() - job["at"]) * 1000, 1),
                    )
                    self._play_file(path, "say_play")
                elif job["kind"] == "utterance":
                    started = time.monotonic()
                    try:
                        text = self._transcribe(job["audio"])
                        self.log(
                            "asr_done", id=job["id"], text=text,
                            elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                        )
                        clean = text.replace("[BLANK_AUDIO]", "").strip(" []")
                        if clean:
                            self._respond(clean, job["id"])
                        else:
                            self.log("asr_blank_skip", id=job["id"])
                            self._transition(AgentState.LISTENING, "blank_audio")
                    except Exception as exc:
                        self.log("asr_error", id=job["id"], error=str(exc))
            except Exception as exc:
                self.log("worker_error", error=str(exc))
            finally:
                self.jobs.task_done()

    def snapshot(self) -> list[dict]:
        with self.events_lock:
            return list(self.events)

    def shutdown(self) -> None:
        self.stop_event.set()
        self.enabled.clear()
        self._stop_playback("shutdown")
        if self.capture_proc:
            try:
                self.capture_proc.terminate()
            except Exception:
                pass
        self.log("service_stopping")


agent = Agent()


class Handler(BaseHTTPRequestHandler):
    server_version = "VisionCoreVoice/1.0"

    def _json(self, status: int, value) -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/health":
            self._json(200, {
                "ok": True, "listen": agent.enabled.is_set(),
                "playing": agent.playing, "state": agent.state.value, "model": OLLAMA_MODEL,
            })
        elif self.path == "/events":
            try:
                limit = min(1000, max(1, int(self.headers.get("X-Limit", "200"))))
            except ValueError:
                limit = 200
            self._json(200, agent.snapshot()[-limit:])
        elif self.path == "/listen":
            agent.enabled.set()
            agent.log("listen_enabled")
            self._json(200, {"listen": True})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path == "/listen":
            try:
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            except Exception:
                data = {}
            enabled = bool(data.get("enabled", True))
            if enabled:
                agent.enabled.set()
            else:
                agent.enabled.clear()
                agent.pending_audio.clear()
                agent.speech_active = False
            agent.log("listen_changed", enabled=enabled)
            self._json(200, {"listen": enabled})
        elif self.path == "/say":
            try:
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                text = str(data.get("text", "")).strip()
                if not text:
                    self._json(400, {"error": "text is required"})
                    return
                agent.say(text)
                self._json(202, {"queued": True})
            except Exception as exc:
                self._json(400, {"error": str(exc)})
        else:
            self._json(404, {"error": "not found"})

    def log_message(self, fmt: str, *args) -> None:
        return


def main() -> None:
    agent.start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True

    def stop(_sig, _frame):
        agent.shutdown()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    agent.log("http_started", port=PORT)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        agent.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
