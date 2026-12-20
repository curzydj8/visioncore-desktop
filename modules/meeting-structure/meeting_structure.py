#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Meeting members/chat structure parser for region-OCR text lines.

Pure text, stdlib only, no IO, deterministic. Input is OCR text already
cropped to the members panel or the chat panel (never full-screen text:
the two regions use different grammars and must not be mixed).

Design draft generated with AMD Token Factory (Qwen4-35B-A3B,
2026-12-20) and integrated/corrected locally; see README.md for the
deviations. NOT validated on a real machine / real Tencent Meeting OCR
(ai machine unreachable at build time); synthetic samples only.

Compatibility with meeting/recognize.py parse_chat_lines /
parse_member_lines: same core keys (sender/text/time/source/confidence,
name/role/muted/speaking/hand_raised/source/confidence), plus additive
fields. role adds "cohost"; a self-only member keeps role "self" as
before, but host+self is role "host" with is_self=True (old code lost
the self fact in that case).
"""
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

__all__ = ["parse_members", "parse_members_detailed", "parse_chat",
           "parse_chat_detailed", "parse_meeting", "SCHEMA_VERSION"]
SCHEMA_VERSION = "meeting-structure/1"

Line = Union[str, Dict[str, Any]]
_CJK = r"[\u4e00-\u9fff]"
# Time token, OCR O/o allowed where a digit belongs (repaired later).
_TIME = r"[0-2O][0-9O][:：][0-5O][0-9O](?:[:：][0-5O][0-9O])?"
_TIME_ONLY_RE = re.compile(r"^[\[\(（]?\s*(" + _TIME + r")\s*[\]\)）]?$")
_COUNT_RE = re.compile(
    r"^(?:成员|参会者|与会者|参会人员)\s*[\(（]?\s*(\d{1,4})\s*[\)）]?\s*(?:人)?$")
_MEMBER_NOISE = {
    "搜索", "邀请", "添加成员", "邀请成员", "分享", "设置", "更多",
    "成员列表", "参会者列表", "成员", "参会者", "全部成员", "已加入",
    "未加入", "等待中", "举手", "静音", "解除静音", "全体静音",
    "邀请入会", "复制会议号", "会议号", "主持人", "联席主持人",
}
_CHAT_NOISE = {
    "搜索", "发送", "输入消息", "说点什么", "聊天", "消息", "表情",
    "文件", "图片", "截图", "发送消息",
}
# Anchored system-message shapes. Deliberately narrow: a user message
# that merely mentions joining/sharing must stay a message (it carries
# a sender prefix and is matched earlier anyway).
_SYSTEM_RES = [
    re.compile(r"^系统\s*[：:]\s*(.+)$"),
    re.compile(r"^(.{1,24}?)(?:加入了?|进入了?|离开了?|退出了?|被移出|被移除出?)"
               r"(?:了)?会议[。.!！]?$"),
    re.compile(r"^(.{1,24}?)(?:开启了?|开始了?|停止了?|结束了?)(?:屏幕)?共享[。.!！]?$"),
    re.compile(r"^(?:主持人|联席主持人)?(?:开启了?|取消了?|解除了?)全体静音[。.!！]?$"),
    re.compile(r"^会议(?:已|已经)?(?:开始|结束|锁定|解锁)[。.!！]?$"),
    re.compile(r"^(.{1,24}?)被(?:主持人)?(?:设为|指定为)(?:联席)?主持人[。.!！]?$"),
    re.compile(r"^(?:录制|云录制|字幕|转写)(?:已|已经)?(?:开始|开启|停止|结束)[。.!！]?$"),
]
_MENTION_RE = re.compile(r"@([\u4e00-\u9fffA-Za-z0-9_\-]{1,24})")
_SENTENCE_PUNCT = set("，。！？、；：,.!?;:\"'“”‘’《》<>|/\\=+*#~`")
_GARBAGE_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9\s\-_·.()（）\[\]@：:，,。！？!?、；;\"'“”‘’%+]")


def _lines(text: Union[str, Iterable[Line], None]) -> List[Dict[str, Any]]:
    """Normalize str | list[str] | list[{text,confidence}] to line dicts."""
    if text is None:
        return []
    raw = text.splitlines() if isinstance(text, str) else list(text)
    out = []
    for i, item in enumerate(raw):
        if isinstance(item, dict):
            t, conf = str(item.get("text", "")), item.get("confidence")
        else:
            t, conf = str(item), None
        out.append({"text": t.strip(), "ocr_confidence": conf, "line_no": i})
    return out


def _clamp(v: float) -> float:
    return round(max(0.05, min(0.95, v)), 3)  # OCR never earns 1.0


def _repair_cjk_spaces(name: str) -> (str, bool):
    """张 大 伟 -> 张大伟 (OCR inserts spaces between Han characters).
    English names keep their spaces: only CJK-CJK gaps are removed."""
    fixed = re.sub(r"(?<=" + _CJK + r")\s+(?=" + _CJK + r")", "", name)
    return fixed, fixed != name


def _name_like(name: str) -> bool:
    """Plausible display name: no sentence punctuation, bounded length,
    at least one CJK/Latin letter, not mostly digits or garbage."""
    if not name or len(name) > 24:
        return False
    if any(ch in _SENTENCE_PUNCT for ch in name):
        return False
    if not re.search(_CJK + r"|[A-Za-z]", name):
        return False
    if re.fullmatch(r"[\d\s\-_.]+", name):
        return False
    if len(_GARBAGE_RE.findall(name)) > max(1, len(name) // 4):
        return False
    # A long pure-CJK string is a sentence, not a name (org-suffixed
    # names use a separator: 张大伟-产品部, 产品部·张大伟).
    if re.fullmatch(_CJK + r"+", name) and len(name) > 8:
        return False
    return True


def _name_score(name: str, repaired: bool) -> float:
    if re.fullmatch(_CJK + r"{2,4}", name):
        s = 1.0
    elif re.fullmatch(r"[A-Za-z][A-Za-z0-9_.\- ]{0,23}", name):
        s = 0.9
    elif re.search(r"[-_·]", name):
        s = 0.85
    else:
        s = 0.75
    return s - (0.2 if repaired else 0.0)


def _norm_time(tok: str) -> (Optional[str], bool):
    """Validate HH:MM[:SS]; repair O->0. Returns (time, repaired)."""
    repaired = bool(re.search(r"[Oo]", tok))
    t = tok.replace("O", "0").replace("o", "0").replace("：", ":")
    parts = t.split(":")
    try:
        h, m = int(parts[0]), int(parts[1])
        s = int(parts[2]) if len(parts) > 2 else None
    except ValueError:
        return None, repaired
    if not (0 <= h <= 23 and 0 <= m <= 59 and (s is None or 0 <= s <= 59)):
        return None, repaired
    return ("%02d:%02d" % (h, m)) + ("" if s is None else ":%02d" % s), repaired


def _join_continuation(prev: str, nxt: str) -> str:
    if not prev:
        return nxt
    if not nxt:
        return prev
    # No space CJK<->CJK or before closing punctuation; space otherwise.
    if re.search(_CJK + r"$", prev) and re.match(_CJK, nxt):
        return prev + nxt
    if nxt[0] in "，。！？、；：,.!?;:）)]》”’%":
        return prev + nxt
    if prev[-1] in "（([《“‘":
        return prev + nxt
    return prev + " " + nxt


# ---------------------------------------------------------------- members
_ROLE_PRIORITY = {"member": 0, "self": 1, "cohost": 2, "host": 3}


def parse_members_detailed(text) -> Dict[str, Any]:
    members: List[Dict[str, Any]] = []
    by_name: Dict[str, Dict[str, Any]] = {}
    dropped, declared = [], None
    for ln in _lines(text):
        raw = ln["text"]
        if not raw:
            continue
        m = _COUNT_RE.match(raw)
        if m:
            declared = int(m.group(1))
            dropped.append({"raw": raw, "reason": "count_line"})
            continue
        if raw in _MEMBER_NOISE or re.fullmatch(r"[^\w\u4e00-\u9fff]+", raw):
            dropped.append({"raw": raw, "reason": "ui_noise"})
            continue
        if len(raw) > 48:
            dropped.append({"raw": raw, "reason": "too_long"})
            continue
        work = raw
        is_self = bool(re.search(r"[\(（]\s*(?:我|me)\s*[\)）]", work, re.I))
        work = re.sub(r"[\(（]\s*(?:我|me)\s*[\)）]", " ", work, flags=re.I)
        # Longest role first: 联席主持人 contains 主持人.
        role = "member"
        if "联席主持人" in work:
            role = "cohost"
            work = work.replace("联席主持人", " ")
        elif "主持人" in work:
            role = "host"
            work = work.replace("主持人", " ")
        hand = True if "举手" in work else None
        work = work.replace("举手", " ")
        speaking = muted = None
        if "正在讲话" in work or "正在发言" in work:
            speaking, muted = True, False
            work = work.replace("正在讲话", " ").replace("正在发言", " ")
        if "未静音" in work or "已解除静音" in work:
            muted = False
            work = work.replace("未静音", " ").replace("已解除静音", " ")
        elif "静音" in work:
            muted = True
            work = work.replace("静音", " ")
        if re.search(r"\bspeaking\b", work, re.I):
            speaking = True
            work = re.sub(r"\bspeaking\b", " ", work, flags=re.I)
        if re.search(r"\bmuted\b", work, re.I):
            muted = True
            work = re.sub(r"\bmuted\b", " ", work, flags=re.I)
        name = re.sub(r"\s+", " ", work).strip(" ·-_|")
        name, repaired = _repair_cjk_spaces(name)
        if not _name_like(name):
            dropped.append({"raw": raw, "reason": "not_name_like"})
            continue
        conf = 0.45 + 0.35 * _name_score(name, repaired)
        if role in ("host", "cohost") or is_self:
            conf += 0.05
        if hand or speaking is not None or muted is not None:
            conf += 0.03
        if ln["ocr_confidence"] is not None:
            conf *= max(0.0, min(1.0, float(ln["ocr_confidence"]))) ** 0.5
        entry = {
            "name": name,
            "role": role if role != "member" else ("self" if is_self else "member"),
            "is_self": is_self, "muted": muted, "speaking": speaking,
            "hand_raised": hand, "source": "region_ocr",
            "confidence": _clamp(conf), "raw": raw, "raw_lines": [raw],
            "line_no": ln["line_no"],
        }
        prev = by_name.get(name.casefold())
        if prev is None:
            by_name[name.casefold()] = entry
            members.append(entry)
        else:  # duplicate row (scroll overlap): merge, keep first position
            prev["raw_lines"].append(raw)
            prev["is_self"] = prev["is_self"] or is_self
            if _ROLE_PRIORITY[entry["role"]] > _ROLE_PRIORITY[prev["role"]]:
                prev["role"] = entry["role"]
            for k in ("muted", "speaking", "hand_raised"):
                if entry[k] is not None:
                    prev[k] = entry[k]
            prev["confidence"] = max(prev["confidence"], entry["confidence"])
    return {"members": members, "declared_count": declared,
            "dropped": dropped, "source": "region_ocr",
            "schema_version": SCHEMA_VERSION}


def parse_members(text) -> List[Dict[str, Any]]:
    return parse_members_detailed(text)["members"]


# ------------------------------------------------------------------- chat
def _sender_ok(name: str, known: Optional[set]) -> (str, bool, bool):
    """Returns (clean_name, ok, repaired)."""
    name = name.strip().lstrip("@").strip()
    name = re.sub(r"[\(（]\s*(?:我|me)\s*[\)）]$", "", name, flags=re.I).strip()
    name, repaired = _repair_cjk_spaces(re.sub(r"\s+", " ", name))
    if known and name.casefold() in known:
        return name, True, repaired
    return name, _name_like(name), repaired


def parse_chat_detailed(text, known_senders: Optional[Sequence[str]] = None
                        ) -> Dict[str, Any]:
    known = {s.casefold() for s in known_senders} if known_senders else None
    msgs: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []
    pending_time: Optional[str] = None   # standalone time divider line
    pending_header: Optional[Dict[str, Any]] = None  # sender+time, no body yet

    def emit(sender, time_, body, kind, base, raw, line_no, ocr_conf,
             repaired=False, extra_raw=None):
        conf = base
        if sender:
            conf += 0.15 * _name_score(sender, repaired)
            if known and sender.casefold() in known:
                conf += 0.08
        if time_:
            conf += 0.05
        if not body:
            conf -= 0.25
        if ocr_conf is not None:
            conf *= max(0.0, min(1.0, float(ocr_conf))) ** 0.5
        msg = {"sender": sender, "time": time_, "text": body, "kind": kind,
               "mentions": _MENTION_RE.findall(body or ""),
               "source": "region_ocr", "confidence": _clamp(conf),
               "raw": raw, "raw_lines": [raw] + (extra_raw or []),
               "line_no": line_no}
        msgs.append(msg)
        return msg

    def flush_header():
        nonlocal pending_header
        if pending_header is not None:
            h, pending_header = pending_header, None
            emit(h["sender"], h["time"], "", "message", 0.45, h["raw"],
                 h["line_no"], h["ocr_confidence"], h["repaired"])

    for ln in _lines(text):
        raw, ocr_conf = ln["text"], ln["ocr_confidence"]
        if not raw:
            continue
        if raw in _CHAT_NOISE or re.fullmatch(r"[^\w\u4e00-\u9fff]+", raw):
            dropped.append({"raw": raw, "reason": "ui_noise"})
            continue
        tm = _TIME_ONLY_RE.match(raw)
        if tm:
            t, _ = _norm_time(tm.group(1))
            if t:
                pending_time = t
                continue
        # 1) explicit / anchored system messages (before sender split,
        #    but patterns are anchored so user text rarely matches).
        sys_body = None
        for pat in _SYSTEM_RES:
            sm = pat.match(raw)
            if sm:
                sys_body = sm.group(1) if pat is _SYSTEM_RES[0] else raw
                break
        # A sender-prefixed line that merely ends like a system line
        # (张三：我加入了会议) must win over the system patterns.
        colon = re.match(r"^(.{1,24}?)\s*[：:]\s*(.+)$", raw)
        colon_sender = _sender_ok(colon.group(1), known) if colon else (None, False, False)
        explicit_system = bool(re.match(r"^系统\s*[：:]", raw))
        if sys_body is not None and (explicit_system or not colon_sender[1]):
            flush_header()
            emit(None, pending_time, sys_body.strip(), "system", 0.7,
                 raw, ln["line_no"], ocr_conf)
            pending_time = None
            continue
        # 2) sender + time + body, both orders, bracketed or not.
        matched = None
        for pat, order in (
            (r"^[\[\(（]\s*(" + _TIME + r")\s*[\]\)）]\s*(.{1,24}?)\s*[：:]?\s+(.+)$", "tsb"),
            (r"^(" + _TIME + r")\s+(.{1,24}?)\s*[：:]?\s+(.+)$", "tsb"),
            (r"^(.{1,24}?)\s+[\[\(（]?\s*(" + _TIME + r")\s*[\]\)）]?\s*[：:]?\s+(.+)$", "stb"),
        ):
            mm = re.match(pat, raw)
            if not mm:
                continue
            if order == "tsb":
                tok, sraw, body = mm.group(1), mm.group(2), mm.group(3)
            else:
                sraw, tok, body = mm.group(1), mm.group(2), mm.group(3)
            sender, ok, repaired = _sender_ok(sraw, known)
            t, trep = _norm_time(tok)
            if ok and t:
                matched = (sender, t, body.strip(), repaired or trep)
                break
        if matched:
            flush_header()
            emit(matched[0], matched[1], matched[2], "message", 0.62,
                 raw, ln["line_no"], ocr_conf, matched[3])
            pending_time = None
            continue
        # 3) sender + time header, body on following line(s)
        #    (the common Tencent Meeting layout).
        hm = re.match(r"^(.{1,24}?)\s+[\[\(（]?\s*(" + _TIME + r")\s*[\]\)）]?$", raw) \
            or re.match(r"^[\[\(（]?\s*(" + _TIME + r")\s*[\]\)）]?\s+(.{1,24}?)$", raw)
        if hm:
            g = hm.groups()
            tok, sraw = (g[1], g[0]) if re.match(r"^" + _TIME + r"$", g[1]) else (g[0], g[1])
            sender, ok, repaired = _sender_ok(sraw, known)
            t, trep = _norm_time(tok)
            if ok and t:
                flush_header()
                pending_header = {"sender": sender, "time": t, "raw": raw,
                                  "line_no": ln["line_no"],
                                  "ocr_confidence": ocr_conf,
                                  "repaired": repaired or trep}
                pending_time = None
                continue
        # 4) sender：body (full/half-width colon). Semicolon is an OCR
        #    colon lookalike but also real punctuation, so it only
        #    splits for a known sender, or at reduced confidence.
        if colon and colon_sender[1]:
            flush_header()
            emit(colon_sender[0], pending_time, colon.group(2).strip(),
                 "message", 0.55, raw, ln["line_no"], ocr_conf, colon_sender[2])
            pending_time = None
            continue
        semi = re.match(r"^(.{1,24}?)\s*[；;]\s*(.+)$", raw)
        if semi:
            sender, ok, repaired = _sender_ok(semi.group(1), known)
            if ok and (known is None or sender.casefold() in known):
                flush_header()
                emit(sender, pending_time, semi.group(2).strip(), "message",
                     0.4, raw, ln["line_no"], ocr_conf, repaired)
                pending_time = None
                continue
        # 5) bare sender line followed by body: only trusted when the
        #    sender is a known member (otherwise 好的 is a "name").
        if known and raw.casefold() in known:
            flush_header()
            pending_header = {"sender": raw, "time": pending_time, "raw": raw,
                              "line_no": ln["line_no"],
                              "ocr_confidence": ocr_conf, "repaired": False}
            pending_time = None
            continue
        # 6) continuation of pending header / previous message / orphan.
        if pending_header is not None:
            h, pending_header = pending_header, None
            emit(h["sender"], h["time"], raw, "message", 0.58, h["raw"],
                 h["line_no"], ocr_conf, h["repaired"], extra_raw=[raw])
        elif msgs and msgs[-1]["kind"] == "message":
            msgs[-1]["text"] = _join_continuation(msgs[-1]["text"], raw)
            msgs[-1]["raw_lines"].append(raw)
            msgs[-1]["mentions"] = _MENTION_RE.findall(msgs[-1]["text"])
            msgs[-1]["confidence"] = _clamp(msgs[-1]["confidence"] - 0.02)
        else:
            emit(None, pending_time, raw, "unknown", 0.25, raw,
                 ln["line_no"], ocr_conf)
            pending_time = None
    flush_header()
    return {"messages": msgs, "dropped": dropped, "source": "region_ocr",
            "schema_version": SCHEMA_VERSION}


def parse_chat(text, known_senders: Optional[Sequence[str]] = None
               ) -> List[Dict[str, Any]]:
    return parse_chat_detailed(text, known_senders)["messages"]


def parse_meeting(members_text=None, chat_text=None) -> Dict[str, Any]:
    """Parse both regions; member names cross-validate chat senders."""
    m = parse_members_detailed(members_text)
    names = [x["name"] for x in m["members"]]
    c = parse_chat_detailed(chat_text, known_senders=names or None)
    return {"members": m["members"], "declared_count": m["declared_count"],
            "chat": c["messages"],
            "dropped": {"members": m["dropped"], "chat": c["dropped"]},
            "source": "region_ocr", "schema_version": SCHEMA_VERSION}
