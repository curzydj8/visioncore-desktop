# 开源桌面感知 / UI Grounding / Computer-Use 调研 — VisionCore 可吸收点

> 日期：2026-12-20（Asia/Shanghai）。方法：`browser.search` 核实公开页面/GitHub 索引摘要，未克隆、未实机运行任何项目。
> 证据等级：下表「近期活跃/许可证」均标注来源口径；搜索摘要互相冲突或只有第三方转述的，标「未核实/有冲突」，不作定论。商用/再分发前必须复核目标仓库 LICENSE 与权重模型卡原文。
> VisionCore 现状（任务给定）：本地中间层，X11 `scrot` 读帧，L0 轮廓跟踪 precision@0.5=0.36、recall@0.8=0，区域 OCR 成员/聊天，Hub 8768 / 中间层 8770 / 8766，缺 Windows agent + UIA，真实会议未证实。

## 一句话结论

VisionCore 的瓶颈不是「再加一个大模型」，而是三层缺位：**① 结构化感知层**（可交互元素表，而非轮廓框）、**② 跨平台执行/读取层**（Windows UIA + Linux AT-SPI，结构化优先、OCR/视觉兜底）、**③ 可复现评测层**（grounding 点入框 + 真实任务执行式评分 + 拒答）。开源生态对这三层都有成熟可借件，优先级：先借接口与评测，再借模型，最后才考虑端到端 agent。

## 总表

| 项目 | 近期活跃（搜索核实） | 许可证 | 核心方法 | 一句话可吸收点 | 对应 VisionCore 缺口 |
|---|---|---|---|---|---|
| OmniParser (Microsoft) | V2 2025-02；README 称 2026/7 重训 YOLOv9-E 检测器并释出权重；第三方称 v2.0.1 2025-09-12（未核实） | 仓库 GitHub 标 CC-BY-4.0（README 徽章称 MIT，有冲突）；权重：新检测/描述模型称 MIT，旧 Ultralytics 检测器 AGPL | YOLO 可交互区检测 + Florence-2 图标功能描述 + OCR，输出编号元素表（set-of-marks） | 把 L0 轮廓框升级为「编号+框+功能描述」元素表，让上层只选编号不猜坐标 | L0 precision 低、recall@0.8=0；点击级 grounding 缺位 |
| UI-TARS / UI-TARS-desktop (ByteDance) | 模型仓 UI-TARS-2 2025-09-04 宣布、1.5-7B 2025-04-16 开源；desktop 仓 Agent TARS v0.3.0 2025-11-05（第三方称 v0.3.1 2026-10，未核实） | Apache-2.0（代码与已释权重） | 单 VLM 端到端：截图→统一动作格式；desktop 含 local/remote computer+browser operator、MCP | 借「统一动作格式 + operator 抽象 + 远程/本地同接口」，模型本身只作可选 grounder 车道 | 缺 Windows agent；动作接口未标准化 |
| OSWorld / OSWorld-Verified / OSWorld-G / OSWorld 2.0 | Verified 2025-07-28；desktop-env-v1.0.3 第三方称 2026-11-10；V2 有 2026.08.08 基准发布（第三方转述，未核实） | Apache-2.0（代码；V2 任务集/资产为 gated，许可另计） | 真实 VM 桌面任务 + 执行式评分函数；OSWorld-G 564 样本分文本匹配/元素识别/布局/精细操作/拒答 | 借评测方法论：任务初始态+执行式判分+分维度 grounding 指标，替代自测通过 | 真实会议未证实；缺可复现验收门 |
| screenpipe | app-v2.7.145 第三方称 2026-11-06，迭代频繁 | **已非开源**：2026-06 起 Screenpipe Commercial License（source-available）；此前版本 MIT | 事件驱动截图（切应用/焦点/点击/滚动/打字停顿）+ 同时间戳无障碍树，空树才 OCR；音频 Whisper；SQLite FTS5 本地检索；MCP | 借「事件驱动采集 + 无障碍优先 OCR 兜底 + 本地时序索引」，不借代码（许可） | scrot 轮询读帧费电/延迟；成员聊天靠区域 OCR；缺时序记忆 |
| Anthropic computer-use demo (claude-quickstarts) | 第三方称 2026-10-29 有 commit、2026-11 仍更新；无 release | MIT（demo 代码；模型 API 闭源付费） | Docker 内 Ubuntu+X11+VNC，截图+键鼠工具集，模型选动作；新工具集形状 computer_toolset_20260801（第三方转述） | 借「工具集契约 + 沙箱隔离 + 截图回环」的接口形状，不依赖其模型 | Hub 工具接口未标准化；真实环境安全隔离 |
| pywinauto | 稳定版 0.6.9 2025-01-06；第三方对 2026 年 commit/beta 说法冲突，未核实 | BSD-3-Clause（0.6.0+） | Win32 与 MS UIA 双后端，按标题/类名/automation_id 定位控件，读文本与状态 | Windows agent 第一版直接用它读 UIA 树+Invoke/Value 模式，坐标点击只兜底 | **缺 Windows agent+UIA（第一优先）** |
| FlaUI / FlaUInspect | v5.0.0 2025-02-25；仓 2026-08 仍有更新（第三方） | MIT | .NET 封装 UIA2/UIA3，FlaUInspect 查看 UIA 树 | 若 Windows agent 用 C# 常驻服务，FlaUI 比 Python COM 更稳；Inspect 思路做调试页 | 同上；缺 UIA 树可视化调试 |
| AT-SPI2 / pyatspi / dogtail | at-spi2-core 稳定版第三方称 2.62.1（2026-10）；dogtail 1.0.8 2026-03-26（PyPI 摘要） | AT-SPI LGPL-2；pyatspi GPLv2（旧配方口径，未核实）；dogtail GPL | D-Bus 无障碍协议：GTK/Qt 暴露 UI 树+事件监听；dogtail 过程式/面向对象自动化；Accerciser 查树 | Linux 侧把 AT-SPI 做 /recognize 第一数据源并监听事件（焦点/文本变化）替代轮询 OCR；Qt 会议应用不暴露树时如实降级 | AT-SPI 只是尝试、腾讯会议 Qt 靠区域 OCR；Wayland 未测 |
| Windows-MCP (CursorTouch) | 2026-12 仍活跃（搜索摘要称 12 月上旬 trending、约 12.7k stars） | MIT | MCP server：原生 UI 元素快照+点击/输入/滚动/窗口/文件/进程，桌面控制门控策略（relaxed/strict、空闲超时、同意倒计时） | 借「快照工具 + 控制权门控」：谁在控制桌面、何时交还，必须是协议一等公民 | Hub 8768/8770/8766 接口与真人共用桌面时的冲突治理 |
| Cua / cua-driver (trycua) | 2026-11 仍有 release（第三方称 cua-spaces-v0.37.2 2026-11-17） | Driver MIT；Spaces FSL-1.1-MIT（source-available）；可选组件另有许可 | Rust 后台 driver：CLI+MCP stdio+SDK，读窗口/无障碍状态、后台投递输入不抢焦点/指针，权限模式 standard/bounded | 借「driver 与 agent 分离 + 后台不抢焦点 + 能力清单不可自扩」——正是中间层定位 | 中间层与上层 AI 耦合；会议中抢焦点风险 |
| ShowUI (Show Lab/Microsoft) | 2025-12-31 释 ShowUI-Aloha/π，2026-02-21 ShowUI-pi 称 CVPR 2026（README 口径） | 仓库 Apache-2.0；权重模型卡有 MIT 说法，有冲突，未核实 | 2B VLA（Qwen2-VL-2B 基座），UI 引导 token 选择（去冗余约 1/3），迭代精修 grounding | 小模型本地 grounder 候选；token 选择思路可降截图 token/延迟 | 本地无 GPU 预算下需轻量感知；L0 太弱 |
| OS-Atlas (OS-Copilot) | 近期活跃未核实（主要为 2024-2025 权重/论文） | Apache-2.0（代码与 Base 权重，第三方口径） | 13M+ UI 元素预训练，4B/7B grounding，输出 0-1000 相对坐标 | 坐标契约用 0-1000 归一化并显式声明分辨率换算，避免像素坐标漂移 | 坐标系未统一（区域 OCR/轮廓/点击各说各话） |
| Agent-S / Agent S3/S4 (Simular) | 2026-11-27 称 v0.3.8 macOS、2026-10-20 S4（README 口径，分数为自报） | Apache-2.0 | 规划模型与 grounding 模型分离：规划只说一句话指称，grounder 只回坐标；Behavior Best-of-N 选轨迹 | 「一句话指称→坐标」的窄接口可直接套到 Hub：上层 AI 永不直接报像素 | 上层与感知耦合；失败轨迹无选择/复盘机制 |
| Magentic-UI / MagenticLite (Microsoft) | v0.2.1 2026-05-21；2026-12-17 仍有 push（第三方） | MIT | 小模型编排+浏览器模型，沙箱、审批策略、可见动作轨迹、人在环接管 | 借「审批+轨迹可见+随时接管」的人在环外壳，套到真实会议模式 | 真实会议自主互动的信任/接管机制缺位 |

## 分项要点

### 1. OmniParser — 最直接补 L0
- 方法：检测器找可交互区、描述模型说功能、OCR 补文本，合成编号元素表并把编号叠回截图；上层 LLM 选编号，系统映射回框中心。V2 自报 ScreenSpot-Pro 约 39.5%（GPT-4o+OmniParser），单模型基线远低——说明「感知与推理分离」本身有增益。
- 吸收：VisionCore L0 输出格式改成 OmniParser 式元素表（id/bbox/role/caption/text/interactable/confidence/source），轮廓跟踪降为跨帧 ID 关联层，不再承担语义。
- 坑：许可分层且口径冲突（仓 CC-BY-4.0 vs MIT 徽章；旧检测权重 AGPL、新权重称 MIT）。只借输出格式与管线结构零风险；引入权重前逐文件核许可，并注意第三方提及的旧版服务端 RCE（CVE-2025-55322，未独立核实）——解析服务绝不裸露网络，8766 已有 token 认证的方向要保持。

### 2. UI-TARS — 借 operator，不必借大脑
- 方法：截图进、动作出，无无障碍树依赖；desktop 版把 local/remote computer 与 browser 做成 operator，另有 MCP 与行为日志。
- 吸收：给 Hub 定义 operator 抽象（screenshot/snapshot/act 三件套，本地与远程同签名），Windows agent、Linux agent、浏览器 operator 都是其实现；UI-TARS-1.5-7B 可作为可选本地/远程 grounder 车道与 OmniParser 对照评测。
- 坑：7B 本地推理对 ai 机（无独显口径见记忆）不现实，默认走远程 API/网关车道并标注；端到端模型会掩盖感知层问题，与「中间层可核查」定位相冲突时以中间层为准。

### 3. OSWorld 家族 — 借验收，不借分数
- 方法：真实桌面 VM + 初始态设置 + 执行式评分；OSWorld-G 把 grounding 拆成文本匹配/元素识别/布局理解/精细操作/拒答五维，564 样本带框标注。
- 吸收：给 VisionCore 建最小验收集：① grounding 集（会议/聊天/桌面截图，点入框判分，分五维报数，含「目标不存在应拒答」样本）；② 任务集（举手、开麦、发聊天、读成员列表等真实动作，执行后读回状态判分）。没有这套，precision@0.5 之类数字无法指导迭代，真实会议也无法证实。
- 坑：各家 OSWorld 分数版本/步数/best-of-N 口径不一（如 Agent S3 72.6% 为 best-of-N、自报），只作方向参考，不作选型依据。

### 4. screenpipe — 借采集纪律，避开许可
- 方法：事件触发而非固定帧率；截图与无障碍树同时间戳配对；树空才 OCR（mac Apple Vision / Windows 原生 OCR / Linux Tesseract）；音频本地转写；SQLite FTS5 可检索时序。
- 吸收：把 scrot 轮询改事件驱动（窗口焦点/标题变化、区域像素差分、AT-SPI 事件）+ 空闲兜底帧；每次感知落一条时序记录（时间/窗口/元素表摘要/OCR 文本），供复盘与「刚才谁说话」类查询。成员/聊天识别优先无障碍文本，OCR 只兜底且标注来源。
- 坑：2026-06 后商业许可，代码不可直接并入；只借设计。持续记录涉及隐私，默认本地、保留期与删除要做成显式设置。

### 5. Anthropic demo / MagenticLite — 借契约与人在环外壳
- Anthropic demo：工具集形状（截图、点击、输入、滚动等成员工具）+ Docker 沙箱。吸收：Hub 工具命名与参数形状向主流 computer-use 工具集对齐，上层换模型不换中间层；危险动作分级。
- MagenticLite：小模型编排、审批策略、动作轨迹可见、随时接管。吸收：真实会议模式加「预置动作清单+一键接管+轨迹回放」，解决 Workshop 翻车暴露的信任问题——自主但可审计、可中断。

### 6. Windows 层：pywinauto / FlaUI / Windows-MCP / Cua Driver
- 这是 VisionCore 第一缺口，四者分工：pywinauto（Python 快速原型，BSD-3）、FlaUI（C# 常驻服务+Inspect 调试，MIT）、Windows-MCP（MCP 快照+控制门控，MIT）、Cua Driver（跨 OS 后台 driver+MCP，MIT，Rust）。
- 吸收顺序建议：先用 pywinauto 在 Windows guest 里跑通 UIA 树读取（窗口/控件/文本/Invoke）并回传 Hub 统一元素表；验证腾讯会议等 Qt 应用的 UIA 暴露程度（不暴露就如实标 OCR 兜底）；再决定常驻实现语言（C#/Rust）与是否直接采用 Cua Driver/Windows-MCP 作传输层。
- 共通纪律：结构化快照优先、坐标点击兜底；控制权门控（真人在用时 agent 只读）；后台投递不抢焦点（会议场景刚需）。

### 7. Linux 层：AT-SPI2 / dogtail
- 方法：D-Bus 协议暴露 UI 树与事件；GTK 原生、Qt 需 QAccessible；dogtail 提供自动化 API 并已适配 Wayland 的 ScreenCast/RemoteDesktop 输入路径（PyPI 摘要口径）。
- 吸收：/recognize 第一数据源切 AT-SPI 事件流（焦点变化、文本插入、窗口激活），轮询 OCR 降兜底；用 Accerciser 式树查看页调试「为什么读不到」；Wayland 路径按 dogtail 的门户（portal）思路预研，不再只写 NOT TESTED。
- 坑：会议类 Qt 应用不暴露无障碍树是已知事实（VisionCore 已实测），AT-SPI 解决的是通用桌面与浏览器，不是会议本身；许可 GPL/LGPL 并入分发前核对。

### 8. 轻量 grounder：ShowUI / OS-Atlas
- ShowUI-2B：小、快、token 选择省算力，适合本地/边缘车道；OS-Atlas-7B：grounding 专长、0-1000 坐标契约清晰。两者 ScreenSpot-Pro 自报/第三方数字都不高（个位数到约 19%），说明高分屏专业软件 grounding 仍是硬骨头——预期管理要诚实。
- 吸收：统一坐标契约（0-1000 归一化 + 原始分辨率 + 换算函数单点实现）；grounder 做成可插拔车道（OmniParser / ShowUI / UI-TARS / 云 VLM），用同一 grounding 验收集选型，不凭论文分数。

### 9. Agent-S — 窄接口范式
- 规划与 grounding 之间只传一句话指称与两个整数坐标，互不见对方输入。吸收：Hub 内部接口就按这个窄度设计——上层 AI 发指称（「举手按钮」），中间层回元素 id+框+置信度或拒答；失败时能定位是规划错还是感知错。Best-of-N 轨迹选择可借到「多车道并行感知、按置信度/一致性选结果」。

## 建议落地顺序（与缺口对应）

- **P0 评测先行**：建 grounding 五维验收集 + 会议动作执行式验收（借 OSWorld-G/OSWorld 方法），先量出现状基线，再谈换模型。对应缺口：真实会议未证实、L0 指标不可比。
- **P0 Windows agent 最小版**：pywinauto UIA 快照→统一元素表→Hub；坐标点击兜底；控制门控。对应缺口：Windows agent+UIA。
- **P1 元素表标准化**：OmniParser 式 set-of-marks 输出 + 0-1000 坐标契约 + 来源标注（UIA/AT-SPI/OCR/视觉），L0 只做跨帧关联。对应缺口：precision/recall、点击级 grounding。
- **P1 事件驱动采集**：焦点/标题/差分/AT-SPI 事件触发 + 时序落库（借 screenpipe 设计）。对应缺口：scrot 轮询延迟与功耗、聊天成员 OCR。
- **P2 grounder 车道对照**：OmniParser 权重（核许可后）/ShowUI-2B/UI-TARS-1.5-7B/云 VLM 同集评测选型。对应缺口：本地感知语义弱。
- **P2 人在环外壳**：审批/接管/轨迹回放（借 MagenticLite/Windows-MCP 门控）。对应缺口：真实会议信任与可中断性。

## 未核实清单

- OmniParser 仓库许可 CC-BY-4.0 与 MIT 徽章冲突；v2.0.1 与 CVE-2025-55322 仅第三方转述。
- UI-TARS-desktop v0.3.1（2026-10）仅第三方景观页转述；UI-TARS-2 权重是否开源未核实（已核实开源的是 1.5-7B）。
- OSWorld desktop-env-v1.0.3 日期、OSWorld 2.0 发布节奏为第三方转述；V2 任务资产许可未核实。
- screenpipe 版本号/定价为第三方摘要；商业许可细节未读原文。
- Anthropic demo 2026 年 commit 与 computer_toolset_20260801 为第三方转述。
- pywinauto 2026 年 beta/commit 说法冲突；稳定版口径以 0.6.9（2025-01-06）为准。
- at-spi2-core 2.62.1、pyatspi 当前许可为二手口径。
- ShowUI 权重 MIT vs 仓库 Apache-2.0 冲突；OS-Atlas 近期活跃未核实。
- Agent S / MagenticLite 分数与版本多为自报或第三方，未独立复现。

## 来源（搜索返回的完整 URL，原文照录）

- https://github.com/microsoft/OmniParser
- https://github.com/bytedance/UI-TARS
- https://github.com/bytedance/UI-TARS-desktop
- https://github.com/xlang-ai/osworld
- https://osworld-grounding.github.io/
- https://github.com/pywinauto/pywinauto
- https://github.com/FlaUI/FlaUI
- https://pypi.org/project/dogtail/1.0.8/
- https://en.wikipedia.org/wiki/Assistive_Technology_Service_Provider_Interface
- https://github.com/CursorTouch/Windows-MCP
- https://github.com/trycua/cua
- https://github.com/showlab/ShowUI
- https://github.com/simular-ai/Agent-S
- https://github.com/microsoft/Magentic-UI
