# meeting-structure（模块 C）

把**已裁剪**的成员区 / 聊天区 OCR 文本行解析成结构化 `members[]` / `chat[]`。
纯文本、标准库、确定性、无 IO。两区语法不同，必须分开喂，禁止喂全屏 OCR 文本。

状态：本地开发，合成样本测试通过；**未真机验**（ai 机不可达，无真实腾讯会议
OCR 样本）。规则初稿与样本初稿由 AMD Token Factory `Qwen4-35B-A3B` 生成
（2026-12-20，关 thinking 后 4377 completion tokens），本地集成时修正了
下述偏差，不要把 AMD 初稿当已验证结论。

## 接口

```python
import sys; sys.path.insert(0, "modules/meeting-structure")  # 目录名带连字符，非包
from meeting_structure import parse_members, parse_chat, parse_meeting

parse_members(text)                       # -> list[dict]
parse_chat(text, known_senders=[...])     # -> list[dict]，known 提升置信/解锁裸发送者行
parse_meeting(members_text, chat_text)    # 成员名自动交叉校验聊天发送者
# *_detailed 版本额外返回 declared_count / dropped[{raw,reason}] / schema_version
```

输入：`str`（多行）| `list[str]` | `list[{"text":..., "confidence":0..1}]`
（带每行 OCR 置信度时以 sqrt 因子并入最终 confidence）。

members 字段：`name, role(host/cohost/self/member), is_self, muted,
speaking, hand_raised, source, confidence, raw, raw_lines, line_no`。
未知状态一律 `None`（含 hand_raised；旧 recognize.py 给 False，是语义差异，
接入时注意）。host+self 时 role=host 且 is_self=True（旧实现丢 self）。
chat 字段：`sender, time(HH:MM[:SS]|None), text, kind(message/system/unknown),
mentions, source, confidence, raw, raw_lines, line_no`。

## 规则要点

- 成员：计数行提取 declared_count；UI 噪声/乱码/长句丢弃并记 reason；
  联席主持人先于主持人匹配；`(我)` 才算 self（名字含「我」不算，旧实现
  末 3 字含「我」即 self 是误判源）；静音/未静音/正在讲话/举手；
  中文名内 OCR 空格修复（张 大 伟→张大伟，英文名空格保留）；同名去重合并。
- 聊天优先级：UI 噪声 → 独立时间行（挂到下一条）→ 锚定系统消息
  （加入/离开/被移出/共享/全体静音/会议开始/系统：…）→ 发送者+时间+正文
  （两种顺序、方括号）→ 发送者+时间表头行+下一行正文（腾讯会议常见版式）
  → 发送者：正文 → 分号冒号误读（有 known_senders 时只认已知发送者，
  防「努力；坚持」被切）→ 已知成员裸名表头 → 续行合并 / 孤行 unknown。
- 发送者必须 name-like（无句读、≤24 字、纯中文 >8 字判句子），正文里的
  冒号/时间不二次切分；时间做范围校验，`14:3O` 的 O→0 修复并降置信；
  续行拼接中文不加空格、英文加空格、标点前不加空格。
- confidence 是可计算的启发分（格式完整度+名字合理性+时间+已知成员+
  OCR 置信），钳制 [0.05, 0.95]：OCR 结果永不给 1.0。它不是概率，
  接入方只能用它排序/过滤，不能当准确率汇报。

相对 AMD 初稿的修正：role 默认 member 而非 unknown（兼容旧字段）；
系统消息改为锚定句式且发送者前缀优先（「张三：我加入了会议」不判系统）；
分号切分加 known 限制；裸发送者行只认已知成员；时间非法值拒绝；
置信上限 0.95；未知状态 None 不臆测 False。

## 测试

```bash
cd modules/meeting-structure && python3 -m unittest test_meeting_structure -v
# 23 tests OK（2026-12-20 本地）；样本在 samples.py（合成，非真实 OCR）
```

## 缺口 / 接入前必须做

1. 真实样本：ai 机恢复后采真实成员/聊天区 OCR 文本（脱敏）回放，
   统计 sender/time/text 字段级准确率，再调阈值；现在所有数字都是合成的。
2. 版式假设未证：发送者与正文分离、时间位置、系统消息文案均按常见
   腾讯会议版式推测，真实客户端版本可能不同（头像行、表情/图片消息、
   撤回提示、引用回复均未覆盖，只会落 unknown/续行）。
3. 未接入 recognize.py（本轮只读审查约束下不改现有代码）；接入方式见
   `../review-20261220.md` 的最小改造顺序第 4 步，接入时保留旧函数作回退。
4. 同名成员、改名、超长组织名前缀（>24 字）会被丢弃或合并，需真实样本定夺。
