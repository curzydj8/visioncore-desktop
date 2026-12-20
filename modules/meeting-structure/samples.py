# -*- coding: utf-8 -*-
"""Synthetic region-OCR samples. Draft set generated with AMD Token
Factory (Qwen4-35B-A3B, 2026-12-20), corrected/extended locally.
These are hand-built strings, NOT real Tencent Meeting OCR output."""
MEMBER_SAMPLES = [
    ("standard", "搜索\n成员(5)\n张三 (我)\n李四 主持人\n王五\nFBI-dave\nTheresa"),
    ("states", "参会者 8人\n赵六 正在讲话\n钱七 静音\n孙八 举手\n周九 联席主持人"),
    ("cjk_space_ocr", "欧 阳 锋\n司马 相如\n李 明"),
    ("noise_garbage", "搜索\n邀请\n成员(3)\n张三\n⋯\n李四\n▒▓▒\n王五\n这是一句很长的中文句子不应该被当成成员名字啊"),
    ("dup_and_merge", "张三\n李四 静音\n张三 主持人 (我)\n李四 举手"),
    ("self_not_substring", "张小我\n我爱罗\n王五 (我)"),
]
CHAT_SAMPLES = [
    ("formats", "张三 14:32 大家好\n李四 14:33 你好张三\n王五：今天天气不错\n14:35 赵六 收到\n[14:36] 钱七: 第一条"),
    ("header_body_split", "张三 14:32:05\n这是一条很长的消息内容\n被OCR拆成了两行\n李四 14:33:10\n好的收到"),
    ("system", "张三加入了会议\n李四离开了会议\n系统：全体静音已开启\n王五被移出会议\n会议已开始\n赵六开启了屏幕共享"),
    ("ocr_errors", "张三 14:3O 你好\n李四；收到"),
    ("colon_in_body", "张三 14:32 会议时间:14:30开始\n李四：我的时间是 15:00:00"),
    ("mentions_mixed", "Theresa 14:33 @李四 好的\nFBI-dave：I agree with @Theresa"),
    ("continuation_mixed", "张三 14:32 Hello world\n这是续行中文\nanother english line\n李四 14:33 OK"),
    ("time_divider", "14:32\n张三：第一条\n李四：第二条"),
    ("orphan_and_noise", "发送\n这行没有发送者\n张三：正式消息"),
    ("empty_header", "张三 14:32\n李四 14:33\n有内容"),
    ("sender_says_systemlike", "张三：我加入了会议\n李四：会议已开始了吗？"),
]
