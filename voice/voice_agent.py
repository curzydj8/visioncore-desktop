#!/usr/bin/env python3
"""
实时语音代理。依赖 Python 标准库、numpy 和外部命令：
pw-record、pw-play、whisper-cli、piper（可选；Ollama 使用 urllib）。

配置通过环境变量设置。
"""
from __future__ import annotations

import io
import json
import os
import queue
import shlex
import signal
import subprocess
import tempfile
import threading
import time
import wave
from collections import deque
from datetime import datetime, timezone
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

try:
    import numpy as np
except ImportError as exc:
    raise SystemExit("缺少 numpy：请先安装 numpy") from exc


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def env_bool(name: str, default: bool = False) -> bool:
    value = env(name, "true" if default else "false").strip().lower()
    return value in {"1", "true", "yes", "on", "y"}


RATE = int(env("VOICE_RATE", "16000"))
FRAME_MS = int(env("VOICE_FRAME_MS", "20"))
FRAME_SAMPLES = RATE * FRAME_MS // 1000
SILENCE_MS = int(env("VOICE_SILENCE_MS", "650"))
MIN_UTTERANCE_MS = int(env("VOICE_MIN_UTTERANCE_MS", "180"))
VAD_RMS = float(env("VOICE_VAD_RMS", "450"))
INTERRUPT_RMS = float(env("VOICE_INTERRUPT_RMS", "1400"))
INTERRUPT_MS = int(env("VOICE_INTERRUPT_MS", "260"))
ECHO_COOLDOWN_MS = int(env("VOICE_ECHO_COOLDOWN_MS", "400"))
ECHO_ADAPT_FACTOR = float(env("VOICE_ECHO_ADAPT_FACTOR", "1.8"))
ECHO_ADAPT_FLOOR = float(env("VOICE_ECHO_ADAPT_FLOOR", "500"))
PORT = int(env("VOICE_PORT", "8767"))
MONITOR_TARGET = env("VOICE_MONITOR_TARGET", "")
MIC_TARGET = env("VOICE_MIC_TARGET", "")
WHISPER = env("WHISPER_BIN", "whisper-cli")
WHISPER_MODEL = env("WHISPER_MODEL", "")
WHISPER_THREADS = env("WHISPER_THREADS", "8")
WHISPER_BEAM_SIZE = int(env("WHISPER_BEAM_SIZE", "3"))
WHISPER_BEST_OF = int(env("WHISPER_BEST_OF", "3"))
WHISPER_INITIAL_PROMPT = env(
    "WHISPER_INITIAL_PROMPT",
    "辛普森悖论，AIPOCH，IdeaForge。",
)
WHISPER_CORRECTIONS = env(
    "WHISPER_CORRECTIONS",
    "伯克力=伯克利|陆取=录取|画部=画布|iDF Forge=IdeaForge|iDF=IdeaForge|IPOCH=AIPOCH|A I P O C H=AIPOCH|AI POCH=AIPOCH|Idea Forge=IdeaForge|新普森备论=辛普森悖论|新铺森备论=辛普森悖论",
)
OLLAMA_URL = env("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = env("OLLAMA_MODEL", "gemma3:4b")
OLLAMA_TIMEOUT = float(env("OLLAMA_TIMEOUT", "90"))
OLLAMA_NUM_PREDICT = int(env("OLLAMA_NUM_PREDICT", "96"))
OLLAMA_KEEP_ALIVE = env("OLLAMA_KEEP_ALIVE", "30m")
OLLAMA_WARMUP = env_bool("VOICE_OLLAMA_WARMUP", True)
PIPER = env("PIPER_BIN", "piper")
PIPER_MODEL = env("PIPER_MODEL", "")
PIPER_EXTRA = env("PIPER_EXTRA_ARGS", "")
PIPER_CACHE_DIR = env("VOICE_CACHE_DIR", "/var/cache/visioncore-voice")
PIPER_PREGENERATE = env(
    "VOICE_PREGENERATE",
    "嗯，我听着。|我想一下。|好的。|你好。|我在。|请继续。",
)
ACK_TEXT = env("VOICE_ACKS", "嗯，我听着。|我想一下。|好的。")
VOICE_LISTEN_DEFAULT = env_bool("VOICE_LISTEN_DEFAULT", False)
SYSTEM_PROMPT = env(
    "VOICE_SYSTEM_PROMPT",
    "你是会议中的语音助手。直接回答，第一分句先给结论，控制在6到12个汉字，"
    "尽早用逗号或句号结束，方便语音快速播出。后续简短解释，总共不超过三句。",
)
EVENTS_PATH = env("VOICE_EVENTS", "voice_events.jsonl")
PLAY_TARGET = MIC_TARGET or None

try:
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
        if VOICE_LISTEN_DEFAULT:
            self.enabled.set()
        self.stop_event = threading.Event()
        self.jobs: queue.Queue = queue.Queue()
        self.events = deque(maxlen=3000)
        self.play_proc: subprocess.Popen | None = None
        self.playing = False
        self.play_started = 0.0
        self.last_play_end = 0.0
        self.play_reference_rms = 0.0
        self.current_play_text = ""
        self.current_play_id = ""
        self.current_play_seq = 0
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
        self._event_seq = 0
        self._event_seq_lock = threading.Lock()
        self._context = threading.local()
        self._turns_lock = threading.Lock()
        self._turns: dict[str, dict] = {}
        self._spoken_lock = threading.Lock()
        self._spoken_chunks: dict[str, list[str]] = {}

    def log(self, event: str, **fields) -> dict:
        now_mono = time.monotonic()
        with self._event_seq_lock:
            self._event_seq += 1
            seq = self._event_seq
        utterance_id = fields.get("id") or getattr(self._context, "utterance_id", None)
        item = {
            "seq": seq,
            "event": event,
            "monotonic": round(now_mono, 6),
            "wall_time": datetime.now(timezone.utc).isoformat(),
            **({"utterance_id": utterance_id} if utterance_id else {}),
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

    def _transition(self, state: AgentState, reason: str = "") -> None:
        with self.state_lock:
            old = self.state
            self.state = state
        if old is not state:
            self.log(
                "state_transition",
                **{"from": old.value, "to": state.value, "reason": reason},
            )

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
        try:
            self._synthesize("好。")
            self.log("piper_preloaded")
        except Exception as exc:
            self.log("piper_preload_error", error=str(exc)[:200])
        self._prepare_acks()
        threading.Thread(target=self._capture_loop, daemon=True, name="capture").start()
        threading.Thread(target=self._worker_loop, daemon=True, name="worker").start()
        if OLLAMA_WARMUP:
            threading.Thread(target=self._warmup_ollama, daemon=True, name="ollama-warmup").start()
        self.log(
            "service_started",
            rate=RATE,
            frame_ms=FRAME_MS,
            model=OLLAMA_MODEL,
            listen=self.enabled.is_set(),
        )

    def _warmup_ollama(self) -> None:
        try:
            payload = {
                "model": OLLAMA_MODEL,
                "stream": False,
                "messages": [{"role": "user", "content": "你好。"}],
                "options": {"num_predict": 1},
                "keep_alive": OLLAMA_KEEP_ALIVE,
            }
            req = Request(
                OLLAMA_URL.rstrip("/") + "/api/chat",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            started = time.monotonic()
            with urlopen(req, timeout=OLLAMA_TIMEOUT) as response:
                response.read()
            self.log("ollama_warmup_done", elapsed_ms=round((time.monotonic() - started) * 1000, 1))
        except Exception as exc:
            self.log("ollama_warmup_error", error=str(exc)[:500])

    def _prepare_acks(self) -> None:
        if not PIPER_MODEL:
            self.log("ack_cache_skipped", reason="PIPER_MODEL is unset")
            return
        try:
            os.makedirs(PIPER_CACHE_DIR, exist_ok=True)
        except Exception as exc:
            self.log("cache_dir_error", error=str(exc))
        texts = []
        for text in (ACK_TEXT + "|" + PIPER_PREGENERATE).split("|"):
            text = text.strip()
            if text and text not in texts:
                texts.append(text)
        for text in texts:
            cache_path = self._cache_path(text)
            try:
                if not os.path.isfile(cache_path) or os.path.getsize(cache_path) <= 44:
                    generated = self._synthesize(text, prefer_cache=False)
                    try:
                        os.replace(generated, cache_path)
                    except OSError:
                        import shutil
                        shutil.copyfile(generated, cache_path)
                        try:
                            os.unlink(generated)
                        except OSError:
                            pass
                if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 44:
                    if text in [s.strip() for s in ACK_TEXT.split("|") if s.strip()]:
                        self.acks.append(cache_path)
                    self.log("phrase_cached", text=text, path=os.path.basename(cache_path))
            except Exception as exc:
                self.log("phrase_cache_error", text=text, error=str(exc))
        if not self.acks:
            self.log("ack_cache_empty")

    @staticmethod
    def _cache_path(text: str) -> str:
        import hashlib
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]
        return os.path.join(PIPER_CACHE_DIR, digest + ".wav")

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

    def _synthesize(self, text: str, prefer_cache: bool = True) -> str:
        if not PIPER_MODEL:
            raise RuntimeError("PIPER_MODEL 未设置")
        if prefer_cache:
            cached = self._cache_path(text)
            if os.path.isfile(cached) and os.path.getsize(cached) > 44:
                return cached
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
                cmd,
                input=text.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=60,
                check=False,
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

    def _play_file(
        self,
        path: str,
        event: str = "audio_play",
        text: str = "",
        utterance_id: str = "",
        chunk_seq: int = 0,
    ) -> None:
        if self.stop_event.is_set():
            return
        cmd = ["pw-play"]
        if PLAY_TARGET:
            cmd += ["--target", PLAY_TARGET]
        cmd.append(path)
        with self.state_lock:
            self.playing = True
            self.play_started = time.monotonic()
            self.play_reference_rms = 0.0
            self.current_play_text = text
            self.current_play_id = utterance_id
            self.current_play_seq = chunk_seq
        self.log(event, id=utterance_id or None, chunk_seq=chunk_seq, text=text, path=os.path.basename(path))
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
                self.log("play_error", id=utterance_id or None, returncode=proc.returncode, stderr=err)
            if proc.returncode == 0 and text and utterance_id:
                with self._spoken_lock:
                    self._spoken_chunks.setdefault(utterance_id, []).append(text)
        except Exception as exc:
            self.log("play_error", id=utterance_id or None, error=str(exc))
        finally:
            with self.state_lock:
                self.play_proc = None
                self.playing = False
                self.last_play_end = time.monotonic()
                self.current_play_text = ""
                self.current_play_id = ""
                self.current_play_seq = 0
            self.log("audio_play_done", id=utterance_id or None, chunk_seq=chunk_seq)

    def _stop_playback(self, reason: str) -> None:
        with self.state_lock:
            proc = self.play_proc
            current_text = self.current_play_text
            current_id = self.current_play_id
            current_seq = self.current_play_seq
        if proc and proc.poll() is None:
            self.log(
                "playback_interrupted",
                id=current_id or None,
                reason=reason,
                interrupted_text=current_text,
                chunk_seq=current_seq,
            )
            if current_id:
                with self._spoken_lock:
                    spoken = list(self._spoken_chunks.get(current_id, []))
                self.log(
                    "interrupted_spoken_text",
                    id=current_id,
                    completed_text="".join(spoken),
                    in_progress_text=current_text,
                )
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
                proc = self.capture_proc
                if proc:
                    try:
                        proc.terminate()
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
            reference = self.play_reference_rms
        if playing:
            with self.state_lock:
                self.play_reference_rms = max(reference * 0.98, level)
            adaptive_threshold = max(INTERRUPT_RMS, ECHO_ADAPT_FLOOR, reference * ECHO_ADAPT_FACTOR)
            if level >= adaptive_threshold:
                self.interrupt_seen += FRAME_MS
                if self.interrupt_seen >= INTERRUPT_MS:
                    self._stop_playback("sustained_input")
                    self.pending_audio = [raw]
                    self.speech_active = True
                    self.last_voice = now
                    self.cancel_response.set()
                    self._transition(AgentState.INTERRUPTED, "barge_in")
                    self.log("barge_in", rms=round(level, 1), threshold=round(adaptive_threshold, 1))
            else:
                self.interrupt_seen = max(0, self.interrupt_seen - FRAME_MS // 2)
            return
        if just_played and level < max(VAD_RMS * 2, reference * ECHO_ADAPT_FACTOR):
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
        started = time.monotonic()
        with self._turns_lock:
            self._turns[utterance_id] = {"started": started}
        self._context.utterance_id = utterance_id
        self._transition(AgentState.UTTERANCE_DONE, "silence")
        self.log("utterance_end", id=utterance_id, duration_ms=round(duration_ms, 1))
        if self.acks:
            path = self.acks[self.ack_index % len(self.acks)]
            self.ack_index += 1
            threading.Thread(
                target=self._play_file,
                args=(path, "ack_play", "", utterance_id, 0),
                daemon=True,
            ).start()
        self.jobs.put({
            "kind": "utterance",
            "audio": audio,
            "id": utterance_id,
            "started": started,
        })

    def _apply_corrections(self, text: str) -> str:
        for item in WHISPER_CORRECTIONS.split("|"):
            if "=" not in item:
                continue
            source, replacement = item.split("=", 1)
            source = source.strip()
            if source:
                text = text.replace(source, replacement.strip())
        return text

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
                WHISPER,
                "-m", WHISPER_MODEL,
                "-f", path,
                "-t", WHISPER_THREADS,
                "--no-timestamps",
                "-nt",
                "-l", "zh",
                "--beam-size", str(WHISPER_BEAM_SIZE),
                "--best-of", str(WHISPER_BEST_OF),
            ]
            if WHISPER_INITIAL_PROMPT:
                cmd += ["--prompt", WHISPER_INITIAL_PROMPT]
            result = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=120,
                check=False,
            )
            if result.returncode:
                raise RuntimeError(
                    f"whisper-cli 失败({result.returncode}): "
                    + result.stderr.decode("utf-8", "replace")[-1000:]
                )
            return self._apply_corrections(result.stdout.decode("utf-8", "replace").strip())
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
            "options": {"temperature": 0.4, "num_predict": OLLAMA_NUM_PREDICT},
            "keep_alive": OLLAMA_KEEP_ALIVE,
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
        chunks: list[str] = []
        start = 0
        for index, char in enumerate(text):
            if char in "。！？!?；;\n":
                part = text[start:index + 1].strip()
                if part:
                    chunks.append(part)
                start = index + 1
        rest = text[start:]
        # 首句尽早切出：优先取自然停顿，无法找到时按较短字符数切分。
        if len(rest) >= 8:
            limit = 8
            candidates = [
                rest.rfind(mark, 0, limit + 1)
                for mark in ("，", ",", "、", "：", " ")
            ]
            cut = max(candidates)
            if cut < 4:
                cut = min(7, len(rest) - 1)
            part = rest[:cut + 1].strip()
            if part:
                chunks.append(part)
            rest = rest[cut + 1:]
        if force and rest.strip():
            chunks.append(rest.strip())
            rest = ""
        return chunks, rest

    def _respond(self, prompt: str, utterance_id: str) -> None:
        self._context.utterance_id = utterance_id
        self.cancel_response.clear()
        self._transition(AgentState.GENERATING_PLAYING, "respond")
        self.log("user_transcript", id=utterance_id, text=prompt)
        accumulated = ""
        sentence_buffer = ""
        first_token_at = None
        generation_start = time.monotonic()
        with self._turns_lock:
            turn = self._turns.setdefault(utterance_id, {"started": generation_start})
            turn["generation_start"] = generation_start
        tts_queue: queue.Queue = queue.Queue()

        def tts_consumer() -> None:
            while True:
                item = tts_queue.get()
                if item is None:
                    return
                if self.cancel_response.is_set():
                    continue
                text, chunk_seq = item
                started = time.monotonic()
                try:
                    path = self._synthesize(text)
                    self.log(
                        "tts_ready",
                        id=utterance_id,
                        chunk_seq=chunk_seq,
                        text=text,
                        elapsed_ms=round((time.monotonic() - started) * 1000, 1),
                    )
                    if self.cancel_response.is_set():
                        continue
                    self._play_file(
                        path,
                        "answer_play",
                        text,
                        utterance_id,
                        chunk_seq,
                    )
                    if path.startswith(tempfile.gettempdir()) and not path.startswith(PIPER_CACHE_DIR):
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
                except Exception as exc:
                    self.log("tts_error", id=utterance_id, chunk_seq=chunk_seq, error=str(exc))

        consumer = threading.Thread(target=tts_consumer, daemon=True, name=f"tts-{utterance_id}")
        consumer.start()
        chunk_seq = 0
        try:
            for token in self._ollama_stream(prompt):
                if self.cancel_response.is_set():
                    self.log("llm_cancelled", id=utterance_id)
                    break
                if first_token_at is None:
                    first_token_at = time.monotonic()
                    self.log(
                        "llm_first_token",
                        id=utterance_id,
                        elapsed_ms=round((first_token_at - generation_start) * 1000, 1),
                    )
                accumulated += token
                sentence_buffer += token
                chunks, sentence_buffer = self._sentence_chunks(sentence_buffer)
                for part in chunks:
                    chunk_seq += 1
                    tts_queue.put((part, chunk_seq))
            if not self.cancel_response.is_set():
                chunks, sentence_buffer = self._sentence_chunks(sentence_buffer, force=True)
                for part in chunks:
                    chunk_seq += 1
                    tts_queue.put((part, chunk_seq))
            self.log(
                "llm_done",
                id=utterance_id,
                chars=len(accumulated),
                elapsed_ms=round((time.monotonic() - generation_start) * 1000, 1),
            )
        except Exception as exc:
            self.log("llm_error", id=utterance_id, error=str(exc))
            if not accumulated and not self.cancel_response.is_set():
                tts_queue.put(("我这边暂时无法生成回答，请稍后再试。", 1))
        finally:
            tts_queue.put(None)
            consumer.join()
            if not self.cancel_response.is_set():
                self._transition(AgentState.LISTENING, "response_finished")
            with self._spoken_lock:
                spoken = "".join(self._spoken_chunks.pop(utterance_id, []))
            with self._turns_lock:
                turn = self._turns.pop(utterance_id, {})
            turn_started = turn.get("started", generation_start)
            self.log(
                "turn_summary",
                id=utterance_id,
                total_ms=round((time.monotonic() - turn_started) * 1000, 1),
                generation_ms=round((time.monotonic() - generation_start) * 1000, 1),
                first_token_ms=(
                    round((first_token_at - generation_start) * 1000, 1)
                    if first_token_at is not None else None
                ),
                generated_chars=len(accumulated),
                spoken_text=spoken,
                interrupted=self.cancel_response.is_set(),
            )
            self._context.utterance_id = None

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
                        "say_tts_ready",
                        source=job["source"],
                        elapsed_ms=round((time.monotonic() - job["at"]) * 1000, 1),
                    )
                    self._play_file(path, "say_play", text=text)
                    if path.startswith(tempfile.gettempdir()) and not path.startswith(PIPER_CACHE_DIR):
                        try:
                            os.unlink(path)
                        except OSError:
                            pass
                elif job["kind"] == "utterance":
                    started = time.monotonic()
                    self._context.utterance_id = job["id"]
                    try:
                        text = self._transcribe(job["audio"])
                        self.log(
                            "asr_done",
                            id=job["id"],
                            text=text,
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
                        self._transition(AgentState.LISTENING, "asr_error")
                    finally:
                        self._context.utterance_id = None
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
                "ok": True,
                "listen": agent.enabled.is_set(),
                "playing": agent.playing,
                "state": agent.state.value,
                "model": OLLAMA_MODEL,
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
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length) or b"{}")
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
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length))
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
