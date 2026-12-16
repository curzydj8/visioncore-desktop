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

    def test_chat_ocr_mismatch_does_not_press_enter(self):
        driver = MockDriver(ocr_text="完全不同的文字")
        agent = self.make_agent(driver)

        result = agent.chat("这是需要校验的消息。")

        self.assertFalse(result["sent"])
        self.assertEqual(agent.state, "CHAT_BLOCKED")
        self.assertNotIn(
            ("key", ["Return"]),
            [(item[1], item[2]) for item in driver.actions],
        )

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
        self.assertEqual(agent.state, "CHAT_BLOCKED")
        names = [item[1] for item in driver.actions]
        self.assertEqual(names, ["clipboard_set", "clipboard_get"])

    def test_abort_stops_playback_and_mutes(self):
        driver = MockDriver()
        agent = self.make_agent(driver)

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
        self.assertIn("heard_to_first_sound_ms", result["timing"])
        self.assertEqual(agent.state, "IDLE")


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
