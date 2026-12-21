"""Tests for VisionCore camera module. Pure standard library, no hardware.

Run: python3 -m unittest test_camera -v   (from this directory)
Real V4L2 camera / ffmpeg capture on ai machine: NOT verified here
(no /dev/video0 in this environment).
"""
import importlib.util
import os
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from camera import (  # noqa: E402
    BackendUnavailableError,
    CameraError,
    CameraModule,
    Frame,
    InvalidStateError,
    MockCamera,
    OpenCVBackend,
    V4L2Backend,
    extract_jpegs,
    make_ppm,
    mjpeg_chunk,
)

JPEG1 = b"\xff\xd8" + b"A" * 50 + b"\xff\xd9"
JPEG2 = b"\xff\xd8" + b"B" * 30 + b"\xff\xd9"


def make_fake_binary(dirpath, name, body):
    path = os.path.join(dirpath, name)
    with open(path, "w") as f:
        f.write("#!/usr/bin/env python3\n" + body)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
    return path


class TestMockCamera(unittest.TestCase):
    def test_ppm_frames_differ_and_are_labelled_mock(self):
        cam = MockCamera(width=64, height=48)
        self.assertEqual(cam.available()[0], True)
        self.assertIn("mock", cam.available()[1])
        self.assertIsNone(cam.read_frame())  # before start: nothing captured
        cam.start()
        data1, fmt, w, h = cam.read_frame()
        data2, _, _, _ = cam.read_frame()
        cam.stop()
        self.assertEqual((fmt, w, h), ("ppm", 64, 48))
        self.assertTrue(data1.startswith(b"P6\n64 48\n255\n"))
        self.assertEqual(len(data1), len(b"P6\n64 48\n255\n") + 64 * 48 * 3)
        self.assertNotEqual(data1, data2)
        self.assertIsNone(cam.read_frame())  # after stop

    def test_make_ppm_deterministic(self):
        self.assertEqual(make_ppm(16, 12, 3), make_ppm(16, 12, 3))
        self.assertNotEqual(make_ppm(16, 12, 3), make_ppm(16, 12, 4))

    def test_max_frames_eof(self):
        cam = MockCamera(max_frames=2)
        cam.start()
        self.assertIsNotNone(cam.read_frame())
        self.assertIsNotNone(cam.read_frame())
        self.assertIsNone(cam.read_frame())


class TestExtractJpegs(unittest.TestCase):
    def test_two_frames_plus_garbage_and_partial(self):
        images, tail = extract_jpegs(b"garbage" + JPEG1 + JPEG2 + b"\xff\xd8partial")
        self.assertEqual(images, [JPEG1, JPEG2])
        self.assertEqual(tail, b"\xff\xd8partial")

    def test_split_soi_across_buffers(self):
        images, tail = extract_jpegs(JPEG1 + b"\xff")
        self.assertEqual(images, [JPEG1])
        self.assertEqual(tail, b"\xff")  # kept for next read
        images2, tail2 = extract_jpegs(tail + b"\xd8" + b"C" * 10 + b"\xff\xd9")
        self.assertEqual(len(images2), 1)
        self.assertEqual(tail2, b"")

    def test_no_jpeg(self):
        self.assertEqual(extract_jpegs(b"hello"), ([], b""))
        self.assertEqual(extract_jpegs(b""), ([], b""))


class TestCameraModuleFlow(unittest.TestCase):
    def test_mock_full_flow_seq_snapshot_health(self):
        module = CameraModule(backend=MockCamera(width=32, height=24))
        # Privacy default: off, nothing captured.
        self.assertEqual(module.state, "stopped")
        self.assertIsNone(module.latest_frame())
        health = module.health()
        self.assertFalse(health["capturing"])
        self.assertEqual(health["backend"], "mock")
        self.assertIsNone(health["latest_seq"])

        module.start(threaded=False)
        self.assertEqual(module.pump(3), 3)
        frame = module.latest_frame()
        data, fmt, w, h, ts, seq = frame  # tuple contract
        self.assertEqual((fmt, w, h, seq), ("ppm", 32, 24, 3))
        self.assertTrue(data.startswith(b"P6\n"))
        self.assertEqual(module.frames_captured, 3)
        self.assertEqual(module.pump(2), 2)
        self.assertEqual(module.latest_frame().seq, 5)  # seq keeps incrementing

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "snap.ppm")
            self.assertEqual(module.snapshot(path), path)
            with open(path, "rb") as f:
                self.assertEqual(f.read(), module.snapshot_bytes())

        health = module.health()
        self.assertTrue(health["capturing"])
        self.assertEqual(health["latest_seq"], 5)
        self.assertEqual(health["frames_captured"], 5)
        module.stop()
        self.assertEqual(module.state, "stopped")
        self.assertIsNotNone(module.latest_frame())  # last frame retained

    def test_restart_resets_seq(self):
        module = CameraModule(backend=MockCamera())
        module.start(threaded=False)
        module.pump(2)
        module.stop()
        module.start(threaded=False)
        module.pump(1)
        self.assertEqual(module.latest_frame().seq, 1)
        module.stop()

    def test_fps_with_fake_clock(self):
        ticks = iter([i * 0.1 for i in range(100)])
        module = CameraModule(backend=MockCamera(), clock=lambda: next(ticks))
        module.start(threaded=False)
        self.assertEqual(module.measured_fps(), 0.0)
        module.pump(11)
        self.assertAlmostEqual(module.measured_fps(), 10.0, places=6)
        module.stop()

    def test_snapshot_without_frame_raises(self):
        module = CameraModule(backend=MockCamera())
        self.assertIsNone(module.snapshot_bytes())
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(CameraError):
                module.snapshot(os.path.join(tmp, "x.ppm"))

    def test_threaded_capture_until_eof_auto_stops(self):
        module = CameraModule(backend=MockCamera(max_frames=5))
        module.start(threaded=True)
        deadline = time.time() + 5
        while module.state == "running" and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(module.state, "stopped")  # EOF auto-stop, documented
        self.assertEqual(module.frames_captured, 5)
        self.assertEqual(module.latest_frame().seq, 5)
        self.assertFalse(module.health()["capturing"])


class TestStateMachine(unittest.TestCase):
    def test_illegal_transitions(self):
        module = CameraModule(backend=MockCamera())
        with self.assertRaises(InvalidStateError):
            module.stop()
        with self.assertRaises(InvalidStateError):
            module.pump(1)
        with self.assertRaises(InvalidStateError):
            module.mjpeg_chunks(max_frames=1)  # raises immediately, not lazily
        module.start(threaded=False)
        with self.assertRaises(InvalidStateError):
            module.start(threaded=False)
        module.stop()
        with self.assertRaises(InvalidStateError):
            module.stop()


class TestMjpeg(unittest.TestCase):
    def test_mjpeg_chunks_format_and_content_length(self):
        module = CameraModule(backend=MockCamera(width=16, height=12))
        module.start(threaded=False)
        chunks = list(module.mjpeg_chunks(max_frames=2))
        module.stop()
        self.assertEqual(len(chunks), 2)
        self.assertNotEqual(chunks[0], chunks[1])
        for chunk in chunks:
            header, payload = chunk.split(b"\r\n\r\n", 1)
            self.assertTrue(header.startswith(b"--frame\r\n"))
            self.assertIn(b"Content-Type: image/x-portable-pixmap", header)
            length = int(header.split(b"Content-Length: ")[1])
            self.assertTrue(payload.endswith(b"\r\n"))
            body = payload[:-2]
            self.assertEqual(len(body), length)
            self.assertTrue(body.startswith(b"P6\n16 12\n255\n"))
        self.assertEqual(module.frames_captured, 2)

    def test_mjpeg_custom_boundary_and_jpeg_content_type(self):
        frame = Frame(JPEG1, "jpeg", 640, 480, 1.0, 1)
        chunk = mjpeg_chunk(frame, boundary="visioncore")
        self.assertTrue(chunk.startswith(b"--visioncore\r\n"))
        self.assertIn(b"Content-Type: image/jpeg", chunk)
        self.assertIn(b"Content-Length: " + str(len(JPEG1)).encode(), chunk)
        self.assertTrue(chunk.endswith(JPEG1 + b"\r\n"))

    def test_mjpeg_stops_at_eof(self):
        module = CameraModule(backend=MockCamera(max_frames=2))
        module.start(threaded=False)
        chunks = list(module.mjpeg_chunks(max_frames=10))
        self.assertEqual(len(chunks), 2)
        self.assertEqual(module.state, "stopped")  # EOF auto-stop


class TestMissingBackends(unittest.TestCase):
    def test_v4l2_missing_device(self):
        backend = V4L2Backend(device="/dev/video-nonexistent-xyz")
        ok, reason = backend.available()
        self.assertFalse(ok)
        self.assertIn("device does not exist", reason)
        with self.assertRaises(BackendUnavailableError):
            backend.start()

    def test_v4l2_missing_ffmpeg(self):
        backend = V4L2Backend(device="/dev/null",
                              ffmpeg_path="/nonexistent/ffmpeg-xyz")
        ok, reason = backend.available()
        self.assertFalse(ok)
        self.assertIn("ffmpeg not found", reason)
        with self.assertRaises(BackendUnavailableError):
            backend.start()

    def test_module_start_failure_keeps_stopped_state(self):
        module = CameraModule(backend=V4L2Backend(device="/dev/video-nonexistent-xyz"))
        with self.assertRaises(BackendUnavailableError):
            module.start(threaded=False)
        self.assertEqual(module.state, "stopped")
        health = module.health()
        self.assertFalse(health["available"])
        self.assertFalse(health["capturing"])

    def test_default_module_is_real_backend_and_off(self):
        module = CameraModule()
        self.assertEqual(module.state, "stopped")
        health = module.health()
        self.assertEqual(health["backend"], "v4l2-ffmpeg")
        self.assertFalse(health["capturing"])
        self.assertEqual(health["frames_captured"], 0)

    def test_opencv_missing_is_honest(self):
        if importlib.util.find_spec("cv2") is not None:
            self.skipTest("cv2 installed here; missing-path not testable")
        backend = OpenCVBackend()
        ok, reason = backend.available()
        self.assertFalse(ok)
        self.assertIn("not installed", reason)
        with self.assertRaises(BackendUnavailableError):
            backend.start()


class TestFakeFfmpegBackend(unittest.TestCase):
    """V4L2 pipe parsing verified with a fake ffmpeg; real camera pending."""

    def test_two_jpegs_in_one_write_both_delivered(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(
                tmp, "ffmpeg",
                "import sys, time\n"
                f"sys.stdout.buffer.write({(JPEG1 + JPEG2)!r})\n"
                "sys.stdout.buffer.flush()\n"
                "time.sleep(5)\n",
            )
            backend = V4L2Backend(device="/dev/null", ffmpeg_path=fake)
            self.assertTrue(backend.available()[0])
            backend.start()
            t0 = time.time()
            first = backend.read_frame()
            second = backend.read_frame()
            # Regression: buffered read(n) blocked until the fake exited
            # (5 s sleep); frames must arrive while the pipe stays open.
            self.assertLess(time.time() - t0, 2.0)
            backend.stop()
            self.assertEqual(first, (JPEG1, "jpeg", 640, 480))
            self.assertEqual(second, (JPEG2, "jpeg", 640, 480))



class TestP1Regressions(unittest.TestCase):
    """2026-12-22 review P1: fake success, buffer bound, stop race."""

    def test_ffmpeg_dies_at_startup_not_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(
                tmp, "ffmpeg",
                "import sys\n"
                "print('Permission denied opening /dev/video0', file=sys.stderr)\n"
                "sys.exit(1)\n",
            )
            module = CameraModule(backend=V4L2Backend(device="/dev/null",
                                                      ffmpeg_path=fake))
            self.assertIsNone(module.health()["last_error"])
            with self.assertRaises(BackendUnavailableError) as ctx:
                module.start(threaded=True)
            self.assertIn("Permission denied", str(ctx.exception))  # stderr tail
            self.assertEqual(module.state, "stopped")  # never "running"
            health = module.health()
            self.assertFalse(health["capturing"])
            self.assertIn("Permission denied", health["last_error"])

    def test_ffmpeg_dies_after_probe_thread_state_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(
                tmp, "ffmpeg",
                "import sys, time\n"
                "time.sleep(0.4)\n"
                "print('device unplugged', file=sys.stderr)\n"
                "sys.exit(3)\n",
            )
            module = CameraModule(backend=V4L2Backend(device="/dev/null",
                                                      ffmpeg_path=fake))
            module.start(threaded=True)  # alive through the probe
            deadline = time.time() + 5
            while module.state == "running" and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(module.state, "error")
            health = module.health()
            self.assertFalse(health["capturing"])
            self.assertIn("device unplugged", health["last_error"])

    def test_sync_pump_backend_death_state_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(
                tmp, "ffmpeg",
                "import sys, time\n"
                f"sys.stdout.buffer.write({JPEG1!r})\n"
                "sys.stdout.buffer.flush()\n"
                "time.sleep(0.4)\n"
                "print('stream died', file=sys.stderr)\n"
                "sys.exit(2)\n",
            )
            module = CameraModule(backend=V4L2Backend(device="/dev/null",
                                                      ffmpeg_path=fake))
            module.start(threaded=False)
            self.assertEqual(module.pump(1), 1)
            time.sleep(0.7)
            self.assertEqual(module.pump(1), 0)  # EOF from dead backend
            self.assertEqual(module.state, "error")  # not left "running"
            self.assertIn("stream died", module.health()["last_error"])

    def test_partial_jpeg_buffer_capped(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = make_fake_binary(
                tmp, "ffmpeg",
                "import sys, time\n"
                "sys.stdout.buffer.write(b'\\xff\\xd8' + b'x' * 200000)\n"
                "sys.stdout.buffer.flush()\n"
                "time.sleep(5)\n",
            )
            backend = V4L2Backend(device="/dev/null", ffmpeg_path=fake,
                                  max_buffer_bytes=10000)
            module = CameraModule(backend=backend)
            module.start(threaded=False)
            with self.assertRaises(CameraError):
                module.pump(1)
            self.assertEqual(module.state, "error")
            self.assertIn("max_buffer_bytes", module.health()["last_error"])
            self.assertLessEqual(len(backend._buffer), 10000)

    def test_pump_exception_state_error_and_restart_clears(self):
        class FlakyBackend(MockCamera):
            def __init__(self):
                super().__init__()
                self.fail = True

            def read_frame(self):
                if self.fail:
                    raise RuntimeError("sensor exploded")
                return super().read_frame()

        backend = FlakyBackend()
        module = CameraModule(backend=backend)
        module.start(threaded=False)
        with self.assertRaises(RuntimeError):
            module.pump(1)
        self.assertEqual(module.state, "error")
        self.assertIn("sensor exploded", module.health()["last_error"])
        backend.fail = False
        module.start(threaded=False)  # restart from error allowed
        self.assertIsNone(module.health()["last_error"])
        self.assertEqual(module.pump(1), 1)
        module.stop()

    def test_stop_during_blocked_read_discards_frame(self):
        release = threading.Event()

        class BlockingBackend(MockCamera):
            def read_frame(self):
                release.wait(timeout=10)
                return JPEG1, "jpeg", 640, 480

            def stop(self):
                release.set()

        module = CameraModule(backend=BlockingBackend())
        module.start(threaded=True)
        time.sleep(0.1)  # capture thread blocked in read_frame
        module.stop()
        self.assertEqual(module.state, "stopped")
        self.assertIsNone(module.latest_frame())  # post-stop frame discarded
        self.assertEqual(module.frames_captured, 0)


if __name__ == "__main__":
    unittest.main()
