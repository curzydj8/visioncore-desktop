#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Synthetic tests only; no real-machine OCR validation yet.
Run: python3 -m unittest test_meeting_structure -v  (in this dir)"""
import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from meeting_structure import (parse_chat, parse_chat_detailed,
                               parse_meeting, parse_members,
                               parse_members_detailed)
import samples


class Members(unittest.TestCase):
    def test_standard(self):
        d = parse_members_detailed(dict(samples.MEMBER_SAMPLES)["standard"])
        self.assertEqual(d["declared_count"], 5)
        ms = d["members"]
        self.assertEqual([m["name"] for m in ms],
                         ["张三", "李四", "王五", "FBI-dave", "Theresa"])
        self.assertTrue(ms[0]["is_self"]); self.assertEqual(ms[0]["role"], "self")
        self.assertEqual(ms[1]["role"], "host")

    def test_states_and_cohost_before_host(self):
        ms = parse_members(dict(samples.MEMBER_SAMPLES)["states"])
        self.assertTrue(ms[0]["speaking"]); self.assertFalse(ms[0]["muted"])
        self.assertTrue(ms[1]["muted"]); self.assertTrue(ms[2]["hand_raised"])
        self.assertEqual(ms[3]["role"], "cohost")
        self.assertIsNone(ms[1]["speaking"])  # unknown stays unknown

    def test_cjk_space_repair_lowers_confidence(self):
        ms = parse_members(dict(samples.MEMBER_SAMPLES)["cjk_space_ocr"])
        self.assertEqual([m["name"] for m in ms], ["欧阳锋", "司马相如", "李明"])
        clean = parse_members("欧阳锋")[0]
        self.assertLess(ms[0]["confidence"], clean["confidence"])

    def test_noise_and_sentence_dropped_with_reasons(self):
        d = parse_members_detailed(dict(samples.MEMBER_SAMPLES)["noise_garbage"])
        self.assertEqual([m["name"] for m in d["members"]], ["张三", "李四", "王五"])
        self.assertTrue(d["dropped"])

    def test_duplicate_merge(self):
        ms = parse_members(dict(samples.MEMBER_SAMPLES)["dup_and_merge"])
        self.assertEqual(len(ms), 2)
        self.assertEqual(ms[0]["role"], "host"); self.assertTrue(ms[0]["is_self"])
        self.assertTrue(ms[1]["muted"]); self.assertTrue(ms[1]["hand_raised"])

    def test_self_marker_not_substring(self):
        ms = parse_members(dict(samples.MEMBER_SAMPLES)["self_not_substring"])
        self.assertFalse(ms[0]["is_self"]); self.assertFalse(ms[1]["is_self"])
        self.assertTrue(ms[2]["is_self"])

    def test_ocr_confidence_input(self):
        hi = parse_members([{"text": "张三", "confidence": 0.99}])[0]
        lo = parse_members([{"text": "张三", "confidence": 0.2}])[0]
        self.assertLess(lo["confidence"], hi["confidence"])
        self.assertLessEqual(hi["confidence"], 0.95)


class Chat(unittest.TestCase):
    def test_formats(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["formats"])
        self.assertEqual([(m["sender"], m["time"]) for m in ms],
                         [("张三", "14:32"), ("李四", "14:33"), ("王五", None),
                          ("赵六", "14:35"), ("钱七", "14:36")])
        self.assertTrue(all(m["kind"] == "message" for m in ms))

    def test_header_body_split_and_cjk_join(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["header_body_split"])
        self.assertEqual(len(ms), 2)
        self.assertEqual(ms[0]["text"], "这是一条很长的消息内容被OCR拆成了两行")
        self.assertEqual(ms[0]["time"], "14:32:05")
        self.assertEqual(len(ms[0]["raw_lines"]), 3)

    def test_system_messages(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["system"])
        self.assertEqual(len(ms), 6)
        self.assertTrue(all(m["kind"] == "system" and m["sender"] is None
                            for m in ms))
        self.assertEqual(ms[2]["text"], "全体静音已开启")

    def test_ocr_time_repair_and_semicolon(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["ocr_errors"])
        self.assertEqual(ms[0]["time"], "14:30")
        self.assertEqual((ms[1]["sender"], ms[1]["text"]), ("李四", "收到"))
        self.assertLess(ms[1]["confidence"], ms[0]["confidence"])

    def test_colon_and_time_in_body_not_resplit(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["colon_in_body"])
        self.assertEqual(ms[0]["text"], "会议时间:14:30开始")
        self.assertEqual(ms[1]["text"], "我的时间是 15:00:00")

    def test_mentions(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["mentions_mixed"])
        self.assertEqual(ms[0]["mentions"], ["李四"])
        self.assertEqual(ms[1]["mentions"], ["Theresa"])
        self.assertEqual(ms[1]["sender"], "FBI-dave")

    def test_continuation_join_rules(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["continuation_mixed"])
        self.assertEqual(ms[0]["text"],
                         "Hello world 这是续行中文 another english line")

    def test_time_divider_attaches_to_next(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["time_divider"])
        self.assertEqual(ms[0]["time"], "14:32")
        self.assertIsNone(ms[1]["time"])  # divider consumed once

    def test_orphan_unknown_not_dropped(self):
        d = parse_chat_detailed(dict(samples.CHAT_SAMPLES)["orphan_and_noise"])
        self.assertEqual(d["messages"][0]["kind"], "unknown")
        self.assertEqual(d["dropped"][0]["reason"], "ui_noise")
        self.assertEqual(d["messages"][1]["sender"], "张三")

    def test_empty_header_kept_low_confidence(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["empty_header"])
        self.assertEqual(ms[0]["text"], "")
        self.assertLess(ms[0]["confidence"], ms[1]["confidence"])

    def test_sender_prefixed_systemlike_stays_message(self):
        ms = parse_chat(dict(samples.CHAT_SAMPLES)["sender_says_systemlike"])
        self.assertTrue(all(m["kind"] == "message" for m in ms))

    def test_known_sender_boost_and_bare_header(self):
        text = "张三\n这是正文\n陌生人：你好"
        ms = parse_chat(text, known_senders=["张三"])
        self.assertEqual((ms[0]["sender"], ms[0]["text"]), ("张三", "这是正文"))
        plain = parse_chat("张三：你好")[0]
        known = parse_chat("张三：你好", known_senders=["张三"])[0]
        self.assertGreater(known["confidence"], plain["confidence"])

    def test_semicolon_restricted_when_known_list_given(self):
        ms = parse_chat("努力；坚持到底", known_senders=["张三"])
        self.assertEqual(ms[0]["kind"], "unknown")  # not split into sender

    def test_invalid_time_not_accepted_as_header(self):
        ms = parse_chat("张三 25:99 你好")
        self.assertFalse(any(m["time"] == "25:99" for m in ms))

    def test_parse_meeting_cross_validates(self):
        r = parse_meeting("张三 主持人\n李四", "张三 14:32 开始\n李四：收到")
        self.assertEqual(len(r["members"]), 2)
        self.assertEqual([m["sender"] for m in r["chat"]], ["张三", "李四"])
        self.assertEqual(r["schema_version"], "meeting-structure/1")

    def test_empty_and_none(self):
        self.assertEqual(parse_chat(""), [])
        self.assertEqual(parse_members(None), [])
        self.assertEqual(parse_chat("\n\n"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
