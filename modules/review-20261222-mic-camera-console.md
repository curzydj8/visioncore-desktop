# VisionCore 新三模块审查 — mic / camera / console（2026-12-22）

审查方式：AMD Radeon API `Qwen4-35B-A3B`（base `https://developer.amd.com.cn/radeon/api/v1`，key 用 `AMD_RADEON_API_KEY_2`，分 mic / camera / console-server / console-index 四路调用；console 合并调用 reasoning 吃满额度返回空，拆开重审）+ till 逐条对源码核对。标记：`[AMD✓]` AMD 提出且核实属实；`[AMD△]` 部分属实（已修正）；`[till补]` AMD 未提、till 核对时发现。未改任何代码。

**结论：P0 = 0，P1 = 16，P2 = 19。** 无可直接利用的鉴权绕过/注入/XSS；主要风险是假成功（后端死了 health 还报 running）、隐私预期落差（console 关摄像头不关流、Web Speech 上云未告知）、已鉴权/已暴露条件下的 DoS 与并发僵尸连接。

先说核实通过的（隐私默认）：mic 构造不采集、`save=False` 默认不落盘（mic.py:556-569）；camera 构造不采集、默认 V4L2 真后端不造假帧、mock 明确标 `ppm`（camera.py:388-402）；console 无 token 且无 `--allow-no-auth` 拒绝启动、默认绑 127.0.0.1、token 用 `hmac.compare_digest`（server.py:384-402, 799-800, 819-822）；前端用户文本全走 `textContent`，无 XSS 汇点（index.html:227-248）；子进程全是 list 形式无 shell 注入（mic.py:211-217, 306-314, 521-524；camera.py:238-262）。

## P0

无。条件性提醒：`--allow-no-auth` 模式下 P1-6（跨站 WebSocket）实际等同 P0——该模式只应在完全可信网络用，且即便绑 loopback 也不安全（见 P1-6）。

## P1

1. **[AMD✓] console WS 接收缓冲区无上限，已鉴权单连接可 OOM。** `console/server.py:686` `buffer += chunk` 无长度上限；`parse_frame` 在整帧未到齐时返回 `None`（server.py:124-126），声明长度可达 2^63-1（只查 MSB，:106-108）；`MAX_WS_MESSAGE` 只在整帧解析完（:747）或分片累积（:719,730）后才查。触发：发一个 `length_code=127` 声明数十 GB 的帧后持续灌数据。后果：内存耗尽；`buffer = buffer[consumed:]`（:698）O(n) 拷贝同时打 CPU。
2. **[AMD✓] console 关摄像头不关流，隐私假保证。** `camera.toggle` 只写状态位 `state["camera"]["on"]`（server.py:238-251, 285-286）；`_camera_frame`/`_camera_stream` 只查 `frame_provider is not None`，从不读 `camera.on`（:543-608，全文件 grep 无帧接口读 `on`）。触发：UI 切到「关」后，任一已鉴权客户端直连 `/camera/stream`。后果：画面持续外流，UI 的「已关」是假的。注：共享 token 模型下持 token 者本可再打开，所以定 P1 非 P0；但 provider 注入方也无从得知 toggle 状态（provider 是无参 callable），集成层必须自己另接一根线，README 未说明。
3. **[AMD✓] console 新连接快照在全局锁内阻塞 sendall。** `_clients_lock.acquire()`（server.py:643）后在锁内 `send_json → sock.sendall`（:649, 665-672）。触发：新客户端 TCP 窗口满/半死。后果：`broadcast`/`register_client`/`unregister_client`/`client_count` 全堵最长 10s（SO_SNDTIMEO，:637），未鉴权 `/health` 也挂——健康检查失真。
4. **[AMD✓] console 广播失败产生僵尸客户端 + 串行阻塞。** `broadcast` 发送失败只 `unregister_client`、不关连接不通知（server.py:349-358）；对端线程仍阻塞在 `recv`（:683），连接看似正常、动作仍改全局状态，但永远收不到广播，UI 与服务端永久分叉。且串行发送，N 个卡住客户端让发起方堵 N×10s。
5. **[AMD✓] console 无连接上限、无读超时（slowloris）。** `ThreadingHTTPServer` 每连接一线程不限并发（server.py:301-302）；WS `sock.settimeout(None)` 后 `recv` 永久阻塞（:678-683）；HTTP `rfile.read(length)` 同样无超时（:481）；`/` 与 `/health` 未鉴权（:415, 434 在鉴权之前）。默认 loopback 时风险低；一旦 `--host 0.0.0.0` 暴露到局域网，任意对端可耗尽线程/FD，未鉴权即可触发。
6. **[till补] console 无 Origin/Host 校验，`--allow-no-auth` 时任意网站可跨站接管。** `_websocket` 只查 token（server.py:615-627），全文件无 `Origin` 检查；`allow_no_auth` 时 `_authorized()` 直接放行（:385-386）。触发：以 `--allow-no-auth` 跑在 loopback，用户浏览器访问任意恶意网页，页面 JS 直连 `ws://127.0.0.1:8772/ws`（WebSocket 不受同源策略限制）即可读写全部状态、拉摄像头流；`POST /action` 无 Content-Type/CSRF 校验，简单请求同样可跨站发。有 token 时此路不通（攻击者不知道 token），故 P1；但「绑 loopback + 无鉴权 = 安全」的直觉是错的，README 应明示。
7. **[AMD✓] console `/camera/stream` 无界无限循环。** `while frame is not None` 无最大时长/帧数/存活探测，每路独占一线程、每 50ms 调一次 provider（server.py:591-608）。叠加 P1-5 即资源耗尽；provider 不变时也重复发同一帧烧带宽。
8. **[AMD✓] mic 后端启动即死 = 假成功。** arecord/pw-record 的 `stderr=DEVNULL`（mic.py:216, 313）吞掉报错；`start()` 只保证 `Popen` 成功（:208-220），设备错/无权限时进程立即退出，`read_chunk` 返回 `None` 与正常 EOF 不可区分（:221-234），`_read_once` 当正常 EOF 处理（:638-640），线程静默 return、不记错误。`health()` 报 `available=True`（只查二进制，reason 里有写「device not probed」，这点诚实）+ `state="running"`，实际零音频零错误。
9. **[AMD✓] mic 线程死后 state 仍报 running，health 不暴露 last_error。** `_thread_loop` 异常后记 `last_error` 并 return，但不改 `state`（mic.py:644-654）；EOF 同样停在 running（文档说是设计，但与「线程已死」外观完全一致，监控无从区分）。`health()` 返回字典里根本没有 `last_error` 字段（:696-705），错误只进 events 队列，没人消费就永远看不见。与 camera 的自动 stopped 不一致。
10. **[AMD✓] mic `events` 无界队列。** `queue.Queue()` 无 maxsize（mic.py:569），采集线程持续 `put`（含完整 PCM segment），消费端慢/退出即内存无限增长直至 OOM。
11. **[AMD✓] mic `stop()` join 超时后留孤儿线程，并发写盘覆盖。** `thread.join(timeout=2.0)` 超时仍继续设 `stopped`（mic.py:667-682），旧线程可能还堵在 whisper 转写（超时上限 120s，:482, 528）；随后立即 `start()` 即双采集线程并发投递。`_emit` 里文件名序号 `index = segments_emitted + 1` 在锁外读、递增在锁内（:608 vs :620），并发 `_emit` 可生成同名 `segment-N.wav` 互相覆盖。另：新 MicModule 实例序号从 0 起，会覆盖同一 `save_dir` 里的旧录音（无时间戳/唯一名）。
12. **[till补] mic EnergyVAD 段 PCM 无上限。** 持续语音（或持续噪声超阈值）时 `_pcm` 一直 `extend`，无 `max_segment_s` 强制切段（mic.py:413-421）。触发：电视/风扇噪声 RMS≥500 整夜。后果：内存无界 + 永不产出 segment（转写也无从下手）。`_pending_silence` 有 hangover 上界，这条只针对 `_pcm`。
13. **[AMD△] camera V4L2 `_buffer` 有 SOI 无 EOI 时无界增长。** AMD 说「无 SOI 也无界」不属实——实测 `extract_jpegs(b'x'*100000)` 返回空尾巴，垃圾被丢弃（camera.py:98-116）；但 SOI 后无 EOI 时尾巴全保留，实测 100002 字节原样留存，`read_frame` 每 `read1` 追加 64KB（:281-288）。触发：故障/恶意设备持续发不完整 JPEG。后果：OOM。
14. **[AMD✓] camera `pump()`/`stop()` 与后端无同步竞态。** `pump` 在锁外调 `backend.read_frame()`（camera.py:452-483），`stop` 在锁外调 `backend.stop()`（:485-499）；V4L2 后端 `_process/_buffer/_pending/stdout` 全无锁（:266-307）。触发：捕获线程/mjpeg 生成器读帧时另一线程 `stop()`。后果：`close(stdout)` 与并发 `read1` 相撞抛 `ValueError/OSError`；同步模式异常直抛调用方，线程模式被吞成误导性 `last_error`；`_buffer/_pending` 竞态丢帧/错帧。OpenCV 后端同理（`_capture.read()` vs `release()`，:368-381）。
15. **[AMD✓] camera ffmpeg 启动即死 = 假成功，health 无失败原因。** `stderr=DEVNULL`（camera.py:259），`start()` Popen 成功即置 `running`（:404-415）。设备在但权限不足/参数不支持时：同步模式 state 永远 `running`、`health().capturing=True` 而后端已死；线程模式转 `stopped` 但 `last_error=None`（EOF 路径不记错误，:438-450），且 `health()` 字典不含 `last_error`（:542-552）——用户只知「停了」，不知为何。与文件头「诚实报告失败」承诺不符。
16. **[till补] index.html Web Speech 识别上云未告知。** `SpeechRecognition` 在 Chrome 等浏览器把麦克风音频发到浏览器厂商云端识别（index.html:359-388），UI 只写「Web Speech API 可用。识别结果会作为 chat.send 同步到所有端」，未提音频出本机。对一个主打隐私默认关的控制台，这是预期落差；至少加一行明示。`speechSynthesis` 本地朗读无此问题。

（P1 共 16 条编号，其中第 16 条为前端隐私告知；按模块计 mic 5、camera 3、console 7、index 1。）

## P2

1. **[AMD✓] console `compare_digest` 非 ASCII 抛 TypeError。** `Authorization: Bearer \xff`（HTTP 头 latin-1 解码）或 token 查询含高位字节时，`hmac.compare_digest` 抛错逃逸出 handler（server.py:402；已实测复现）。本应 401 变连接重置 + stderr 刷栈。fail-closed，但可刷日志噪声。修法：先 `.encode()` 两边再比。
2. **[AMD✓] console token 走 URL query。** `?token=` 进代理日志/浏览器历史/Referer（server.py:396-401；index.html:177, 323, 335）。README 已列为 known limit；WS/img 无法设 header 是固有妥协，保留记录。
3. **[AMD✓] console `/health` 恒报 ok 且未鉴权泄漏 clients 数。** `camera_provider` 只反映 `is not None`，provider 持续抛错也报健康（server.py:434-443）。监控侧看不见摄像头故障。
4. **[AMD✓] console provider 异常原文进 503 响应。** `str(exc)` 直写响应体（server.py:550, 576），内部路径/实现细节泄漏给已鉴权客户端。
5. **[AMD✓] console HTTP `origin` 可伪造。** WS 路径强制剥离 origin 用 client_id（:772），HTTP 路径保留调用方任意 origin 并广播（:493）。已鉴权者可冒充他人 client_id 误导归属判断。另：chat `role` 可任意填 `system`/`assistant`（:192-195），共享 token 下无身份区分，属模型内问题，记录备查。
6. **[AMD✓] console `allow_no_auth` 静默覆盖已设 token。** 两者同时给时鉴权直接放行（server.py:385-386, 799），运维误以为 token 还在生效。应启动时报错或警告。
7. **[AMD✓] console 未掩码客户端帧被接受、非法 UTF-8 不关连接。** RFC 6455 要求服务端对未掩码帧关连接，此处照常处理（README 已承认）；文本帧非法 UTF-8 回 error JSON 而非 1007 关闭（server.py:752-757）；1 字节 close payload 被当空处理而非 1002（:706-709）。协议严格性问题，浏览器客户端不触发。
8. **[AMD✓] console 日志策略矛盾。** `log_message` 全抑制（server.py:365-367），状态变更无审计；`handle_error` 未覆写，异常栈带路径打 stderr。既无审计又漏内部信息。
9. **[AMD△] console 快照 seq/state 非原子。** `store.seq` 与 `store.snapshot()` 两次独立加锁（server.py:668-670），并发 apply 时可得 `seq=N` 配 `state=S_{N+1}`。AMD 称影响增量应用——实际前端全量渲染且 seq 先读，后续 N+1 广播 `seq>lastSeq` 仍会应用，后果基本无害。属实但影响夸大，降 P2 末位。
10. **[AMD✓] camera `mjpeg_chunks` 中途停机抛异常断流。** 生成器迭代中状态变 stopped 时 `pump` 抛 `InvalidStateError`（camera.py:554-574），HTTP 流以未处理异常中断而非干净结束；`pump(1)`+`latest_frame()` 非原子，并发 pump 时重复/跳帧。
11. **[till补] camera `extract_jpegs` 被 EXIF 缩略图截断。** SOI/EOI 扫描不解析 JPEG 结构，APP1 里嵌的缩略图自带 `FFD9` 会被当帧尾。实测：含缩略图的帧被截成缩略图部分、主数据被丢弃。部分摄像头/ffmpeg 输出带 EXIF 时帧损坏。修法：解析 marker 段跳过 APPn，或要求 EOI 后紧跟 SOI/流尾校验。
12. **[AMD✓] camera health 分辨率是配置值非实际值。** `width/height` 取 backend 属性（camera.py:546-547），OpenCV 实际分辨率可不同（帧里用 `frame.shape`，:375-376）；V4L2 ffmpeg 也可能协商到别的尺寸。`capturing` 仅等于 `state=="running"`（:551），同步模式启动未 pump 也报采集。
13. **[AMD✓] camera 停机后旧帧仍可取。** `stop()` 不清 `_latest`（camera.py:485-499，README 明示「latest frame remains available」），`snapshot_bytes()`/`snapshot()` 停机后仍返回/落盘陈旧帧——隐私上「关了还能拿到最后一帧」需集成方知情；console 若用它做 provider，关摄像头后 `/camera/frame` 还能拿到旧图（与 P1-2 叠加）。
14. **[AMD✓] camera `last_error` 不重置、health 不暴露。** `start()` 不清 `last_error`（camera.py:404-424），重启后残留过期错误；且 health 不含该字段（见 P1-15）。mic 同样 health 无 `last_error`（见 P1-9）。
15. **[till补] camera 后端重复 start 泄漏进程/句柄。** `V4L2Backend.start()` 不停旧进程直接覆盖 `_process`（camera.py:231-264），`OpenCVBackend.start()` 不 release 旧 capture（:341-366）；mic 两个后端都做了先 stop（mic.py:208-210, 300-302），camera 没做。CameraModule 状态机挡住正常路径，但 auto-stop 后 `_thread` 未清（:438-450）、直接调 backend 或异常路径可触发 ffmpeg 孤儿进程继续占摄像头——隐私相关：以为停了其实还在采。
16. **[AMD✓] mic whisper 临时 WAV 强杀残留。** `NamedTemporaryFile(delete=False)` 写 `/tmp`、finally 删除（mic.py:509-545）；SIGKILL/断电时含语音文件残留，与文档「always deleted」不符。文件默认 0600，风险有限。另：转写失败时 `on_segment` 回调只收到 `transcript=None`、拿不到 error（:592-632），回调方无法区分「没配转写器」与「转写失败」。
17. **[AMD✓] index 重连计时器不清理 + 轮询状态说谎。** `connect()` 不 `clearTimeout(reconnectTimer)`（index.html:172-207），断开已排重连时手动点连接，旧计时器稍后触发多余重连（断开在途动作、摄像头重启）。`startPolling` 不重置 `cam-img.onload/onerror`（:311-336），轮询帧加载触发流处理器把状态改回「MJPEG 流播放中」；且独立 `Image` 探测后同 URL 再赋给 `cam-img`，`/camera/frame` 是 `no-store`，每帧两次请求、provider 被调两次；慢响应晚到的 onload 还能覆盖 error 态。
18. **[AMD✓] index 朗读无 onerror/并发保护、applyState 无校验、全量重建 DOM。** `utter` 只注册 `onend`（index.html:392-400），合成失败/连点时 `voice.state` 卡 `speaking` 或重复发 idle。`applyState` 不校验字段即访问 `state.voice.level.toFixed` 等（:220-248），服务端异常消息可让 UI 半更新。每次广播全量重建聊天 DOM（:227-240），长对话卡顿。
19. **[AMD✓] mic/camera 参数未校验。** VAD `threshold_rms/hangover_s/sample_rate`、后端 `chunk_ms/device`、camera `width/height/fps` 均不验范围（mic.py:343-355；camera.py:195-205）；`sample_rate=0` 除零、负尺寸让 ffmpeg/arecord 报错（再叠加 P1-8/15 的静默）。`device` 以 `-` 开头时是子进程选项注入面（list 形式下仍可被 arecord/ffmpeg 当 flag 解析），调用方传外部输入时需注意。`MockCamera` 巨大宽高 `make_ppm` 直接分配 `w*h*3`（camera.py:66-93），测试代码传错参数即 OOM。

## AMD 说法不属实 / 夸大（已核对，不采纳或已修正）

- **camera「无 SOI 数据也让 _buffer 无界增长」— 不属实。** 实测无 SOI 垃圾被 `extract_jpegs` 丢弃（只留尾部单个 `0xFF`）。只有 SOI 无 EOI 才无界，已修正为 P1-13。
- **console/camera「MJPEG 每 part 带 Content-Length 不规范、无终止边界 `--frame--`」— 夸大。** `multipart/x-mixed-replace` 带 Content-Length 是主流摄像头/ffmpeg 的通行做法，浏览器与常见解析器都接受；无终止边界是 MJPEG 流常态。不构成问题，未采纳。
- **camera「snapshot(path) 路径穿越/任意文件写」— 语境夸大。** `snapshot` 是本地 Python API，path 由调用方代码给，不接网络输入（camera.py:505-512）；只有集成方把外部输入直传才成漏洞。未单列，仅在 P2-13 记录停机旧帧问题。
- **camera「stop() 非幂等抛异常」— 已文档化的设计。** README 明示 auto-stop 后 `stop()` 抛 `InvalidStateError`。仅 `_thread` 未清是小瑕疵，已并入 P2-15。
- **console「快照 seq/state 错配致增量重复生效」— 影响夸大。** 见 P2-9，全量渲染下基本无害。
- **console「deepcopy 在锁内串行化」— 属实但微不足道。** 状态上限约 200×4000 字，拷贝毫秒级，未单列。
- **console「SO_SNDTIMEO 在 Windows 不生效」— 属实但目标平台是 Linux**（ai 机/6ix9ine），未单列；若将来移植 Windows 需注意 `struct.pack("ll",10,0)`（server.py:637）。

## 修复优先级建议（供排期，未执行）

1. 先修假成功三件套：mic/camera 后端启动后探活（进程存活/首帧首块超时）、stderr 尾巴进 `last_error`、health 暴露 `last_error` 且线程死后 state 转 stopped（P1-8/9/15）。
2. console 隐私线：帧接口查 `camera.on`（P1-2）、README 明示 allow-no-auth 跨站风险或加 Origin 检查（P1-6）、index 明示 Web Speech 上云（P1-16）。
3. DoS 上界：WS buffer 按声明长度预检（P1-1）、events 队列 maxsize+丢弃策略（P1-10）、VAD 最大段长（P1-12）、camera _buffer 上限（P1-13）、连接上限+读超时（P1-5/7）。
4. 并发：broadcast 僵尸清理关连接（P1-4）、快照发送移出全局锁（P1-3）、mic stop 等转写或标记代际丢弃孤儿事件（P1-11）、camera pump/stop 后端级锁（P1-14）。
