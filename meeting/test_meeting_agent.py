#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import tempfile
import unittest
from pathlib import Path

from meeting_agent import MeetingAgent, MockDriver


class MeetingAgentTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.scripts = root / "scripts.json"
        self.config = root / "config.json"
        self.cache = root / "cache"
        self.log = root / "events.jsonl"

        self.scripts.write_text(
            json.dumps(
                {
                    "scripts": [
                        {
                            "id": "intro",
                            "title": "测试稿",
                            "points": ["测试发言"],
                            "segments": [
                                {"text": "第一段测试发言。"},
                                {"text": "第二段测试发言。"},
                            ],
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.config.write_text(
            json.dumps(
                {
                    "raise_hand": [10, 20],
                    "mute_toggle": [30, 40],
                    "chat_input": [50, 60],
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        import time; time.sleep(0.3)  # async OCR diag thread
        self.temp.cleanup()

    def make_agent(self, driver):
        agent = MeetingAgent(
            driver=driver,
            scripts_path=str(self.scripts),
            config_path=str(self.config),
            cache_dir=str(self.cache),
            event_log_path=str(self.log),
        )

        def synthesize(text, index):
            path = self.cache / ("segment-%d.wav" % index)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_bytes(b"RIFF" + b"\x00" * 100)
            return str(path)

        agent.synth.synthesize = synthesize
        return agent

    def test_speak_rejected_without_armed(self):
        driver = MockDriver()
        agent = self.make_agent(driver)

        with self.assertRaisesRegex(RuntimeError, "必须先 prepare"):
            agent.speak()

        self.assertEqual(agent.state, "IDLE")
        self.assertEqual(driver.actions, [])

    def test_armed_speaking_action_order_and_timing(self):
        driver = MockDriver(play_delay=0.001)
        agent = self.make_agent(driver)

        agent.prepare("intro")
        result = agent.speak()

        action_names = [item[1] for item in driver.actions]
        self.assertEqual(
            action_names,
            [
                "click",
                "click",
                "play_wav",
                "play_wav",
                "click",
            ],
        )
        self.assertEqual(driver.actions[0][2], "raise_hand")
        self.assertEqual(driver.actions[1][2], "mute_toggle")
        self.assertEqual(driver.actions[-1][2], "mute_toggle")
        self.assertEqual(agent.state, "IDLE")
        self.assertIn("trigger_to_first_sound_ms", result["timings"])
        self.assertGreaterEqual(result["timings"]["trigger_to_first_sound_ms"], 0)

    def test_chat_ocr_mismatch_no_longer_blocks_send(self):
        # 2026-12-16 regression: OCR small-text false negative blocked a
        # correct message ~3min. OCR is async diagnostics only now;
        # input readback is the send gate.
        driver = MockDriver(ocr_text="完全不同的文字")
        agent = self.make_agent(driver)
        result = agent.chat("这是需要校验的消息。")
        self.assertTrue(result["sent"])
        self.assertIn(("key", ["Return"]),
                      [(i[1], i[2]) for i in driver.actions])

    def test_chat_readback_mismatch_does_not_press_enter(self):
        driver = MockDriver()
        agent = self.make_agent(driver)
        orig = driver.clipboard_get
        calls = {"n": 0}
        def flaky():
            calls["n"] += 1
            return orig() if calls["n"] == 1 else "半截乱码"
        driver.clipboard_get = flaky
        result = agent.chat("完整消息不能发半截。")
        self.assertFalse(result["sent"])
        self.assertNotIn(("key", ["Return"]),
                         [(i[1], i[2]) for i in driver.actions])

    def test_chat_ocr_match_presses_enter(self):
        text = "这是需要校验的消息。"
        driver = MockDriver(ocr_text=text)
        agent = self.make_agent(driver)

        result = agent.chat(text)

        self.assertTrue(result["ok"])
        self.assertTrue(result["sent"])
        self.assertEqual(agent.state, "IDLE")
        self.assertIn(
            ("key", ["Return"]),
            [(item[1], item[2]) for item in driver.actions],
        )

    def test_clipboard_hash_mismatch_blocks_chat(self):
        driver = MockDriver(
            ocr_text="这是需要校验的消息。",
            clipboard_text="剪贴板被替换了。",
        )
        agent = self.make_agent(driver)

        result = agent.chat("这是需要校验的消息。")

        self.assertFalse(result["sent"])
        names = [item[1] for item in driver.actions]
        self.assertEqual(names, ["clipboard_set", "clipboard_get"])

    def test_abort_stops_playback_and_mutes(self):
        driver = MockDriver()
        agent = self.make_agent(driver)
        agent.muted = False

        result = agent.abort()

        self.assertEqual(agent.state, "IDLE")
        self.assertEqual(result["state"], "IDLE")
        self.assertIn(
            ("stop_playback", None),
            [(item[1], item[2]) for item in driver.actions],
        )
        self.assertIn(
            ("click", "mute_toggle"),
            [(item[1], item[2]) for item in driver.actions],
        )

    def test_heard_auto_reply_records_timing(self):
        driver = MockDriver(ocr_text="")
        agent = self.make_agent(driver)
        agent.set_auto(True)

        result = agent.heard("请问 VisionCore 的中间层怎么登记？", "主持人")

        self.assertTrue(result["triggered"])
        self.assertIn("timing", result)
        self.assertIn("message_ms", result["timing"])
        self.assertEqual(result["job"]["message"], "sent")
        self.assertEqual(agent.state, "IDLE")


class DualChannelTest(MeetingAgentTest):
    def test_chat_not_blocked_by_audio_playback(self):
        import threading, time as _t
        driver = MockDriver(play_delay=1.2)
        agent = self.make_agent(driver)
        agent.prepare("intro")
        th = threading.Thread(target=agent.speak); th.start()
        _t.sleep(0.2)
        t0 = _t.monotonic()
        result = agent.chat("音频播放中消息直发。")
        elapsed = _t.monotonic() - t0
        th.join()
        self.assertTrue(result["sent"])
        self.assertLess(elapsed, 1.0)

    def test_second_speak_does_not_toggle_hand_down(self):
        driver = MockDriver()
        agent = self.make_agent(driver)
        agent.prepare("intro"); agent.speak()
        agent.prepare("intro"); agent.speak()
        clicks = [a for _, n, a in driver.actions if n == "click"]
        self.assertEqual(clicks.count("raise_hand"), 1)

    def test_echo_suppression_window(self):
        driver = MockDriver()
        agent = self.make_agent(driver)
        agent.set_auto(True)
        agent.playback_until = driver.now() + 10
        result = agent.heard("till 你在吗？")
        self.assertEqual(result["reason"], "echo_suppression")

    def test_reply_job_dual_channel(self):
        import time as _t
        driver = MockDriver()
        agent = self.make_agent(driver)
        job = agent.reply("双通道回复。", audio=True, chat=True)
        for _ in range(100):
            st = agent.job_status(job["job_id"])
            if st["message"] == "sent" and st["audio"] == "played":
                break
            _t.sleep(0.05)
        self.assertEqual(st["message"], "sent")
        self.assertEqual(st["audio"], "played")
        self.assertLess(st["message_ms"], 5000)


class RecognizeTest(unittest.TestCase):
    def test_parse_chat_and_members(self):
        from recognize import parse_chat_lines, parse_member_lines
        msgs = parse_chat_lines("张镓洛：你是笨蛋吗？\nTheresa：还分享吗？")
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["sender"], "张镓洛")
        members = parse_member_lines("张镓洛 主持人\nFBI-dave (我)")
        self.assertEqual(members[0]["role"], "host")

    def test_snapshot_structure_mocked(self):
        from recognize import Recognizer
        def fetcher(url):
            if url.endswith("/windows"):
                return {"windows": [{"title": "腾讯会议", "x": 0, "y": 27,
                                     "width": 1024, "height": 741}]}
            if url.endswith("/elements"):
                return {"applications": ["xfce4-panel"], "elements": []}
            if url.endswith("/health"):
                return {"listen": False, "playing": False}
            if url.endswith("/events"):
                return {"events": [{"text": "你好"}]}
            return {}
        r = Recognizer(config={"raise_hand": [1, 2]}, fetcher=fetcher,
                       runner=lambda a: "wemeet input",
                       ocr_region=lambda region: "静音 聊天 成员" if region == "labels" else "",
                       agent_status=lambda: {"state": "IDLE", "hand_raised": False, "muted": True})
        snap = r.snapshot(ttl=0)
        self.assertTrue(snap["meeting"]["window_present"])
        self.assertFalse(snap["elements"]["atspi_available"])
        self.assertIn("静音", snap["labels"]["labels"])
        self.assertEqual(snap["voice"]["last_transcript"], "你好")
        self.assertTrue(snap["controls"]["muted"])


if __name__ == "__main__":
    unittest.main()


class TillIntegrationTest(unittest.TestCase):
    def test_raise_failure_does_not_click_mute(self):
        # If raise-hand click fails before unmuting, finally must NOT click
        # mute_toggle (that would unmute a muted mic).
        import tempfile, json
        from pathlib import Path
        from meeting_agent import MeetingAgent, MockDriver
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            scripts = root / "scripts.json"
            scripts.write_text(json.dumps({"scripts": [{
                "id": "intro", "title": "t", "points": [],
                "segments": [{"text": "你好。"}]}]}, ensure_ascii=False),
                encoding="utf-8")
            driver = MockDriver(fail="click")
            agent = MeetingAgent(driver=driver, scripts_path=str(scripts),
                                 config_path=str(root / "c.json"),
                                 cache_dir=str(root / "cache"),
                                 event_log_path=str(root / "events.jsonl"))
            agent.synth.synthesize = lambda text, index: str(root / "a.wav")
            agent.prepare("intro")
            with self.assertRaises(RuntimeError):
                agent.speak()
            clicks = [a for _, n, a in driver.actions if n == "click"]
            self.assertEqual(clicks, ["raise_hand"])
