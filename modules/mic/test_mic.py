"""Tests for VisionCore mic module. Pure standard library, no hardware.

Run: python3 -m unittest test_mic -v   (from this directory)
Real mic / arecord / whisper.cpp on ai machine: NOT verified here.
"""
import math
import os
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mic import (  # noqa: E402
    AudioSegment,
    ArecordBackend,
    BackendUnavailableError,
    EnergyVAD,
    InvalidStateError,
    MicError,
    MicModule,
    MockBackend,
    MockTranscriber,
    PwRecordBackend,
    TranscriberUnavailableError,
    WhisperCppTranscriber,
)

SR = 16000
CHUNK = SR * 20 // 1000  # 320 samples = 20 ms


def speech_chunk(amplitude=8000):
    return struct.pack(
        "<" + "h" * CHUNK,
        *[int(amplitude * math.sin(2 * math.pi * 440 * i / SR)) for i in range(CHUNK)],
    )


def silence_chunk():
    return b"\x00\x00" * CHUNK


def feed_seconds(vad, chunk, seconds):
    out = []
    for _ in range(int(round(seconds * 1000 / 20))):
        out.extend(vad.feed(chunk))
    return out


def make_fake_binary(dirpath, name, body):
    path = os.path.join(dirpath, name)
    with open(path, "w") as f:
        f.write("#!/usr/bin/env python3\n" + body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


class TestEnergyVAD(unittest.TestCase):
    def test_segment_after_one_second_pause(self):
        vad = EnergyVAD()  # hangover 1.0 s (Zhang spec: pause > 1s emits)
        self.assertEqual(feed_seconds(vad, speech_chunk(), 0.5), [])
        emitted = feed_seconds(vad, silence_chunk(), 1.2)
        self.assertEqual(len(emitted), 1)
        seg = emitted[0]
        self.assertAlmostEqual(seg.start_s, 0.0, places=6)
        self.assertAlmostEqual(seg.end_s, 0.5, places=6)
        self.assertAlmostEqual(seg.duration_s, 0.5, places=6)
        # Trailing silence excluded: PCM length matches segment duration.
        self.assertEqual(len(seg.pcm), int(0.5 * SR) * 2)
        self.assertEqual(seg.sample_rate, SR)

    def test_exact_hangover_boundary_emits(self):
        vad = EnergyVAD(hangover_s=1.0)
        feed_seconds(vad, speech_chunk(), 0.4)
        emitted = feed_seconds(vad, silence_chunk(), 1.0)
        self.assertEqual(len(emitted), 1)
        self.assertAlmostEqual(emitted[0].end_s, 0.4, places=6)

    def test_short_pause_keeps_one_segment_with_inner_silence(self):
        vad = EnergyVAD()
        feed_seconds(vad, speech_chunk(), 0.4)
        feed_seconds(vad, silence_chunk(), 0.5)  # pause < 1s
        feed_seconds(vad, speech_chunk(), 0.4)
        emitted = feed_seconds(vad, silence_chunk(), 1.2)
        self.assertEqual(len(emitted), 1)
        seg = emitted[0]
        self.assertAlmostEqual(seg.start_s, 0.0, places=6)
        self.assertAlmostEqual(seg.end_s, 1.3, places=6)
        self.assertEqual(len(seg.pcm), int(1.3 * SR) * 2)  # inner silence kept

    def test_silence_only_never_emits(self):
        vad = EnergyVAD()
        self.assertEqual(feed_seconds(vad, silence_chunk(), 3.0), [])
        self.assertEqual(vad.flush(), [])

    def test_flush_emits_pending_and_excludes_trailing_silence(self):
        vad = EnergyVAD()
        feed_seconds(vad, silence_chunk(), 0.2)
        feed_seconds(vad, speech_chunk(), 0.6)
        feed_seconds(vad, silence_chunk(), 0.4)  # < hangover, then flush
        emitted = vad.flush()
        self.assertEqual(len(emitted), 1)
        self.assertAlmostEqual(emitted[0].start_s, 0.2, places=6)
        self.assertAlmostEqual(emitted[0].end_s, 0.8, places=6)
        self.assertEqual(len(emitted[0].pcm), int(0.6 * SR) * 2)
        self.assertEqual(vad.flush(), [])  # second flush empty

    def test_min_segment_drops_click(self):
        vad = EnergyVAD(min_segment_s=0.1)
        feed_seconds(vad, speech_chunk(), 0.04)
        self.assertEqual(feed_seconds(vad, silence_chunk(), 1.2), [])

    def test_two_segments_timestamps(self):
        vad = EnergyVAD()
        out = []
        out += feed_seconds(vad, speech_chunk(), 0.5)
        out += feed_seconds(vad, silence_chunk(), 1.2)
        out += feed_seconds(vad, speech_chunk(), 0.5)
        out += feed_seconds(vad, silence_chunk(), 1.2)
        self.assertEqual(len(out), 2)
        self.assertAlmostEqual(out[1].start_s, 1.7, places=6)
        self.assertAlmostEqual(out[1].end_s, 2.2, places=6)

    def test_reset_clears_time(self):
        vad = EnergyVAD()
        feed_seconds(vad, speech_chunk(), 0.5)
        vad.reset()
        feed_seconds(vad, speech_chunk(), 0.5)
        emitted = feed_seconds(vad, silence_chunk(), 1.2)
        self.assertAlmostEqual(emitted[0].start_s, 0.0, places=6)


class TestMockBackend(unittest.TestCase):
    def test_read_before_start_and_after_stop_is_none(self):
        backend = MockBackend(script=[("speech", 0.1)])
        self.assertIsNone(backend.read_chunk())
        backend.start()
        self.assertIsNotNone(backend.read_chunk())
        backend.stop()
        self.assertIsNone(backend.read_chunk())

    def test_deterministic_and_eof(self):
        def drain():
            b = MockBackend(script=[("speech", 0.1), ("silence", 0.1)])
            b.start()
            chunks = []
            while True:
                c = b.read_chunk()
                if c is None:
                    break
                chunks.append(c)
            return b"".join(chunks)

        self.assertEqual(drain(), drain())
        self.assertEqual(len(drain()), int(0.2 * SR) * 2)

    def test_inject_pcm(self):
        backend = MockBackend(script=[])
        backend.inject_pcm(b"\x01\x00" * 100)
        backend.start()
        self.assertEqual(backend.read_chunk(), b"\x01\x00" * 100)
        self.assertIsNone(backend.read_chunk())


class TestMicModuleFlow(unittest.TestCase):
    def make_module(self, **kw):
        backend = MockBackend(
            script=[("speech", 0.5), ("silence", 1.2),
                    ("speech", 0.5), ("silence", 1.2)]
        )
        return MicModule(backend=backend, **kw)

    def test_mock_full_flow_callback_events_transcript_health(self):
        seen = []
        module = self.make_module(
            transcriber=MockTranscriber(["hello", "world"]),
            on_segment=lambda seg, text: seen.append((seg, text)),
        )
        self.assertEqual(module.state, "stopped")
        health = module.health()
        self.assertEqual(health["backend"], "mock")
        self.assertTrue(health["available"])
        self.assertFalse(health["save"])  # privacy default
        self.assertEqual(health["transcriber"], "mock")

        module.start(threaded=False)
        chunks = module.pump()
        self.assertEqual(chunks, int(3.4 * 1000 / 20))
        self.assertEqual(module.state, "stopped")  # EOF auto-stop

        self.assertEqual([text for _, text in seen], ["hello", "world"])
        events = [module.get_event(timeout=0), module.get_event(timeout=0)]
        self.assertEqual([e["type"] for e in events], ["segment", "segment"])
        self.assertEqual([e["transcript"] for e in events], ["hello", "world"])
        self.assertIsNone(events[0]["error"])
        self.assertAlmostEqual(events[1]["start_s"], 1.7, places=6)
        self.assertEqual(module.health()["segments_emitted"], 2)
        self.assertEqual(module.state, "stopped")

    def test_threaded_flow(self):
        module = self.make_module(transcriber=MockTranscriber("hi"))
        module.start(threaded=True)
        deadline = time.time() + 5
        while module.state == "running" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(module.state, "stopped")  # EOF auto-stop
        self.assertEqual(module.health()["segments_emitted"], 2)
        self.assertEqual(module.get_event(timeout=0)["transcript"], "hi")

    def test_state_machine_illegal_transitions_and_restart(self):
        module = self.make_module()
        with self.assertRaises(InvalidStateError):
            module.stop()
        with self.assertRaises(InvalidStateError):
            module.pump()
        module.start(threaded=False)
        with self.assertRaises(InvalidStateError):
            module.start(threaded=False)
        module.pump(max_chunks=5)  # 0.1 s of speech, no pause yet
        module.stop()  # stop() flushes the pending segment
        self.assertEqual(module.health()["segments_emitted"], 1)
        with self.assertRaises(InvalidStateError):
            module.stop()
        # Restart works and replays the mock script.
        module.start(threaded=False)
        module.pump()
        self.assertEqual(module.state, "stopped")
        self.assertEqual(module.health()["segments_emitted"], 3)  # 1 + 2 replayed

    def test_transcriber_error_recorded_not_faked(self):
        calls = {"n": 0}

        def flaky(segment):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return "recovered"

        module = self.make_module(transcriber=MockTranscriber(flaky))
        module.start(threaded=False)
        module.pump()
        first, second = module.get_event(0), module.get_event(0)
        self.assertIsNone(first["transcript"])
        self.assertIn("boom", first["error"])
        self.assertEqual(second["transcript"], "recovered")

    def test_callback_exception_does_not_kill_pipeline(self):
        def bad_callback(seg, text):
            raise ValueError("callback bug")

        module = self.make_module(on_segment=bad_callback)
        module.start(threaded=False)
        module.pump()
        self.assertEqual(module.health()["segments_emitted"], 2)
        self.assertIn("callback bug", module.last_callback_error)

    def test_privacy_no_save_by_default_and_save_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            module = self.make_module(save_dir=tmp)  # save defaults False
            module.start(threaded=False)
            module.pump()
            self.assertEqual(os.listdir(tmp), [])

            module2 = self.make_module(save=True, save_dir=tmp)
            module2.start(threaded=False)
            module2.pump()
            files = sorted(os.listdir(tmp))
            self.assertEqual(len(files), 2)
            self.assertTrue(all(f.startswith("segment-") and f.endswith(".wav")
                                for f in files), files)
            with wave.open(os.path.join(tmp, files[0]), "rb") as wav:
                self.assertEqual(wav.getframerate(), SR)
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getnframes(), int(0.5 * SR))


class TestMissingBackends(unittest.TestCase):
    def test_arecord_missing_binary(self):
        backend = ArecordBackend(arecord_path="/nonexistent/arecord-xyz")
        ok, reason = backend.available()
        self.assertFalse(ok)
        self.assertIn("arecord", reason)
        with self.assertRaises(BackendUnavailableError):
            backend.start()

    def test_pw_record_missing_binary(self):
        backend = PwRecordBackend(pw_record_path="/nonexistent/pw-record-xyz")
        ok, reason = backend.available()
        self.assertFalse(ok)
        self.assertIn("pw-record", reason)
        with self.assertRaises(BackendUnavailableError):
            backend.start()

    def test_module_start_failure_keeps_stopped_state(self):
        module = MicModule(backend=ArecordBackend(arecord_path="/nonexistent/x"))
        with self.assertRaises(BackendUnavailableError):
            module.start(threaded=False)
        self.assertEqual(module.state, "stopped")
        health = module.health()
        self.assertFalse(health["available"])
        self.assertEqual(health["backend"], "arecord")

    def test_default_module_is_real_backend_and_off(self):
        module = MicModule()
        self.assertEqual(module.state, "stopped")
        health = module.health()
        self.assertEqual(health["backend"], "arecord")
        self.assertEqual(health["sample_rate"], SR)
        self.assertFalse(health["save"])
        self.assertIsNone(health["transcriber"])


class TestFakeSubprocessBackends(unittest.TestCase):
    """Subprocess plumbing verified with fake binaries; real arecord pending."""

    def test_arecord_fake_binary_read_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(
                tmp, "arecord",
                "import sys, time\n"
                "sys.stdout.buffer.write(b'\\x01\\x00' * 16000)\n"
                "sys.stdout.buffer.flush()\n"
                "time.sleep(5)\n",
            )
            backend = ArecordBackend(arecord_path=fake)
            self.assertTrue(backend.available()[0])
            backend.start()
            chunk = backend.read_chunk()
            self.assertEqual(len(chunk), CHUNK * 2)
            backend.start()  # restart while running must not deadlock
            self.assertEqual(len(backend.read_chunk()), CHUNK * 2)
            backend.stop()
            self.assertIsNone(backend.read_chunk())


class TestWhisperCppTranscriber(unittest.TestCase):
    def segment(self):
        return AudioSegment(0.0, 0.5, speech_chunk() * 25, sample_rate=SR)

    def test_missing_binary_and_model_raise_not_fake(self):
        t = WhisperCppTranscriber("/nonexistent/model.bin",
                                  binary="/nonexistent/whisper-cli-xyz")
        ok, reason = t.available()
        self.assertFalse(ok)
        self.assertIn("binary not found", reason)
        with self.assertRaises(TranscriberUnavailableError):
            t.transcribe(self.segment())

    def test_missing_model_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(tmp, "whisper-cli", "print('x')\n")
            t = WhisperCppTranscriber(os.path.join(tmp, "nope.bin"), binary=fake)
            ok, reason = t.available()
            self.assertFalse(ok)
            self.assertIn("model file not found", reason)
            with self.assertRaises(TranscriberUnavailableError):
                t.transcribe(self.segment())

    def test_fake_whisper_roundtrip_and_temp_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "wav-path.txt")
            fake = make_fake_binary(
                tmp, "whisper-cli",
                "import sys, wave\n"
                "args = sys.argv[1:]\n"
                "wav_path = args[args.index('-f') + 1]\n"
                f"open({marker!r}, 'w').write(wav_path)\n"
                "w = wave.open(wav_path, 'rb')\n"
                "assert w.getframerate() == 16000 and w.getnchannels() == 1\n"
                "print('  hello world  ')\n",
            )
            model = os.path.join(tmp, "model.bin")
            with open(model, "wb") as f:
                f.write(b"fake-model")
            t = WhisperCppTranscriber(model, binary=fake)
            self.assertTrue(t.available()[0])
            self.assertEqual(t.transcribe(self.segment()), "hello world")
            with open(marker) as f:
                wav_path = f.read()
            self.assertFalse(os.path.exists(wav_path))  # temp WAV deleted

    def test_fake_whisper_failure_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(
                tmp, "whisper-cli",
                "import sys\nprint('bad model', file=sys.stderr)\nsys.exit(3)\n",
            )
            model = os.path.join(tmp, "model.bin")
            with open(model, "wb") as f:
                f.write(b"fake-model")
            t = WhisperCppTranscriber(model, binary=fake)
            with self.assertRaises(MicError):
                t.transcribe(self.segment())



class TestP1Regressions(unittest.TestCase):
    """2026-12-22 review P1: fake success, DoS bounds, orphan thread."""

    def test_arecord_and_pw_record_die_at_startup_not_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(
                tmp, "rec",
                "import sys\n"
                "print('device busy: no such device', file=sys.stderr)\n"
                "sys.exit(1)\n",
            )
            for backend in (ArecordBackend(arecord_path=fake),
                            PwRecordBackend(pw_record_path=fake)):
                module = MicModule(backend=backend)
                with self.assertRaises(BackendUnavailableError) as ctx:
                    module.start(threaded=True)
                self.assertIn("device busy", str(ctx.exception))  # stderr tail
                self.assertEqual(module.state, "stopped")  # never "running"
                health = module.health()
                self.assertIn("device busy", health["last_error"])
                self.assertIn("exited with status 1", health["last_error"])

    def test_backend_dies_after_probe_thread_state_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(
                tmp, "arecord",
                "import sys, time\n"
                "time.sleep(0.4)\n"
                "print('usb device vanished', file=sys.stderr)\n"
                "sys.exit(3)\n",
            )
            module = MicModule(backend=ArecordBackend(arecord_path=fake))
            module.start(threaded=True)  # alive through the probe
            deadline = time.time() + 5
            while module.state == "running" and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(module.state, "error")
            self.assertIn("usb device vanished", module.health()["last_error"])
            event = module.get_event(timeout=1)
            self.assertEqual(event["type"], "error")
            self.assertIn("usb device vanished", event["error"])

    def test_thread_exception_state_error_health_last_error(self):
        class ExplodingBackend(MockBackend):
            def read_chunk(self):
                raise RuntimeError("capture exploded")

        module = MicModule(backend=ExplodingBackend(script=[]))
        self.assertIsNone(module.health()["last_error"])
        module.start(threaded=True)
        deadline = time.time() + 5
        while module.state == "running" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(module.state, "error")
        self.assertIn("capture exploded", module.health()["last_error"])

    def test_events_queue_bounded_drops_oldest_counted(self):
        script = []
        for _ in range(5):
            script += [("speech", 0.2), ("silence", 1.2)]
        module = MicModule(backend=MockBackend(script=script),
                           event_queue_size=2)
        module.start(threaded=False)
        module.pump()
        self.assertEqual(module.health()["segments_emitted"], 5)
        self.assertLessEqual(module.events.qsize(), 2)
        self.assertEqual(module.health()["events_dropped"], 3)
        remaining = [module.get_event(0), module.get_event(0)]
        self.assertAlmostEqual(remaining[-1]["start_s"], 5.6, places=6)  # newest kept

    def test_vad_max_segment_cuts_truncated(self):
        vad = EnergyVAD(max_segment_s=0.5)
        emitted = feed_seconds(vad, speech_chunk(), 1.2)
        emitted += vad.flush()
        self.assertEqual(len(emitted), 3)
        self.assertTrue(emitted[0].truncated)
        self.assertTrue(emitted[1].truncated)
        self.assertFalse(emitted[2].truncated)
        for seg in emitted:
            self.assertLessEqual(len(seg.pcm), int(0.5 * SR) * 2 + 2)
        self.assertAlmostEqual(sum(s.duration_s for s in emitted), 1.2, places=6)
        self.assertAlmostEqual(emitted[1].start_s, 0.5, places=6)

    def test_truncated_annotated_on_event(self):
        module = MicModule(
            backend=MockBackend(script=[("speech", 0.8), ("silence", 1.2)]),
            vad=EnergyVAD(max_segment_s=0.3),
        )
        module.start(threaded=False)
        module.pump()
        events = []
        while True:
            event = module.get_event(timeout=0)
            if event is None:
                break
            events.append(event)
        self.assertTrue(any(e["truncated"] for e in events))

    def test_stop_orphan_thread_blocks_restart_until_exit(self):
        entered = threading.Event()
        release = threading.Event()

        def blocking_transcribe(segment):
            entered.set()
            release.wait(timeout=10)
            return "late"

        backend = MockBackend(script=[("speech", 0.5), ("silence", 1.2),
                                      ("speech", 0.5), ("silence", 1.2)])
        module = MicModule(backend=backend,
                           transcriber=MockTranscriber(blocking_transcribe))
        module.start(threaded=True)
        self.assertTrue(entered.wait(timeout=5))
        module.stop(join_timeout_s=0.2)  # thread stuck in transcribe
        self.assertEqual(module.state, "stopping")
        self.assertTrue(module.health()["capture_thread_alive"])
        with self.assertRaises(InvalidStateError):
            module.start(threaded=False)  # no concurrent second thread
        release.set()
        deadline = time.time() + 5
        while module.state != "stopped" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(module.state, "stopped")
        module.start(threaded=False)  # restart allowed once orphan exited
        module.pump(max_chunks=1)
        module.stop()

    def test_save_names_unique_across_module_instances(self):
        with tempfile.TemporaryDirectory() as tmp:
            for _ in range(2):
                module = MicModule(
                    backend=MockBackend(script=[("speech", 0.5),
                                                ("silence", 1.2)]),
                    save=True, save_dir=tmp,
                )
                module.start(threaded=False)
                module.pump()
            self.assertEqual(len(os.listdir(tmp)), 2)  # no overwrite


if __name__ == "__main__":
    unittest.main()
