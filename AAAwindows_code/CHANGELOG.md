# CHANGELOG — AAAwindows_code

本文件记录**基线之后**的变化。基线为 `dist/HcpsMonitor/HcpsMonitor.exe`（构建于 2026-11-15 15:55，
对应源码状态，zip 封装于 2026-11-17 09:46）。

只记录对源码、配置、文档的实质改动；运行期产生的 `data/`、`dist/`、`build/` 不在范围内。

---

## 2026-12-02

### 源码回退到 2026-11-15 打包基线

整份代码回到 `pack-20261115`（提交 `58887f9`，即现场在用的 `HcpsMonitor.exe` 对应源码），
试验机线上的重构、`dashboard`、`ppg_pipeline`、`eye_tool` 等子项目不再出现在本分支，
需要时用标签 `trial-20261201` 取回。

### 新增：运行中切换会话（换人不重启，设备与摄像头不断）

从试验机线回植（原提交 `0ee18b6`），按基线的照片/视频落盘方式重写。

| 改动 | 说明 |
|---|---|
| `core/writer_thread.py` | 新增 `SensorWriter.drain()`：队尾插哨兵，等到它执行完说明前面的入库任务都已落地，切换会话前必须调，否则关旧库时队列里那批会丢 |
| `devices/camera_receiver.py` | `CameraWriter` 拆出 `_open_session()` / 保留 `_finish()`，新增 `switch_session()`：只挂待切换标记，写库线程在批次边界收尾旧会话（回填 `camera_sessions`、关旧 mp4、关库）再开新库；`CameraService.switch_session()` 按新库路径重新推导 `frames/`、`video/` |
| `ui/window.py` | 顶栏新增「切换会话」（仅采集段显示）→ 复用 `ProfileDialog` 填新的人员/任务 → 热切换并弹窗告知新目录；底部「库路径 \| 被试 \| 总线」改为 `_refresh_session_info()` 可刷新；切换后清空实时曲线并重记采集基线 |
| `tools/camera/test_switch_session.py` | 新增回归测试 15 项：两个会话的帧索引、`camera_sessions` 收尾、照片与 mp4 分目录、存储换库不串写 |

**关键约束**：切换只换「往哪里存」，不换「从哪里取」。BLE 接收线程与摄像头采集线程全程不重启，
换库动作提交进同一个写库队列，天然与入库串行，不会写串库；摄像头不重开设备，避免 DShow 独占导致 1~6 秒空档。

**验证**：`tools/camera/test_switch_session.py` 15/15；`tools/db/test_empty_db.py` 27/27；
离屏构造主窗口并连续切换，旧库 5 行、新库 5 行，互不覆盖。

---

## 2026-12-02

### 新增：眼动仪 TCP 接入 + 眼动页只显示瞳孔直径

现场眼动仪是 **aSeeStudio 当服务端、主程序主动连 7901**（不是往本机 UDP 转发），
原实现只有 UDP 路线，等于接不上。这次补 TCP 客户端，并把眼动页收成一个数。

| 改动 | 说明 |
|---|---|
| `devices/eye_tcp_receiver.py` | 新增。TCP 客户端：连 `192.168.2.98:7901`，拆「JSON 对象连写、无分隔符」的流（`raw_decode` + 半包拼接），映射 26 字段 → `eye_data` 行；断线 1→2→5→10 秒退避重连；`latest_pupil()` 给界面用 |
| `core/db_storage.py` | 新增 `record_eye_tcp()`，与 UDP 路线共用 `eye_data` 表和键名（`left_pupil` / `right_pupil` / `gaze_x` / `gaze_y`），额外存 `source='tcp'` 与 acc/gyro/mag |
| `ui/pages_extra.py` | 眼动页只保留「瞳孔直径」一个数值块（左右平均，单位 mm，小字给左/右与帧率）；原来的收包/解析/字段表收进「显示连接诊断」复选框，默认收起 |
| `ui/window.py` | 眼动页改为常驻注册（不再依赖登录时的设备勾选），接收由 `eye_enabled` 独立控制 |
| `run_monitor.py` | 按 `eye_transport` 选 `EyeTcpReceiver`（tcp）或 `EyeReceiver`（udp） |
| `config.ini` | 新增 `eye_transport=tcp`、`eye_tcp_host`、`eye_tcp_port`；`eye_enabled` 置 true |
| `tools/eye/test_eye_tcp.py` | 新增 14 项：`-1` 当无效、毫秒→秒、IMU 保留、**故意把一帧劈两半发**验证半包拼接、端到端入库行数 |

**字段口径**（实测）：`timestamp` 毫秒；`-1` 表示该项无效；这台设备只吐瞳孔与 IMU，
`gaze2d` / 视线方向 / 眼球原点常年全 `-1`。

**验证**：`tools/eye/test_eye_tcp.py` 14/14；`tools/test_eye_protocol.py` 42/42；
真实窗口接本机假服务端，页面显示 `3.55 mm`、左 3.48 / 右 3.63、32.7 帧/秒、状态「收包中」。

### 新增：网络设置（眼动仪地址 + 服务器地址，就在眼动页改）

两处地址以前只能改 `config.ini`（服务器地址还只在登录页临时生效、不落盘），
现场换网段要退程序。现在在「眼动仪」页的地址表单里改，点「应用」立即生效并写回配置。

| 改动 | 说明 |
|---|---|
| `ui/pages_extra.py` | 眼动页瞳孔下方加「地址」卡片：眼动仪 地址/端口、服务器 地址/端口 + 「应用」；校验空值/空格，保存后提示「已保存，眼动仪正在重连…」 |
| `ui/window.py` | 新增 `apply_network(values)`：写盘 → 换新 Config（frozen dataclass）→ 刷状态栏「总线」→ 调 `eye_restart` 重连；不再放对话框与设备准备页入口 |
| `ui/network.py` | 纯工具：`update_ini_values()` 按行改 ini、`save_network()`、`with_network()` |
| `run_monitor.py` | `restart_eye(host, port)`：停旧线程 → `replace(cfg, ...)` → 按新地址起新线程 |
| `tools/test_network_settings.py` | 20 项：改值生效、注释行数不变、其余键不动、重复修改不产生重复键、缺键补在该段末尾、`with_network` 与重新读盘一致 |

**为什么不用 configparser 回写**：`config.ini` 每条都带中文注释（阈值、退避间隔为什么这么设），
configparser 写一遍会把注释全丢掉。所以写回是「按行替换目标键」，注释与顺序原样保留。

**验证**：`tools/test_network_settings.py` 20/20；页面级联调（临时配置文件）确认
`cfg`/状态栏/ini 三处同步、真实 config 未被改动、注释 72 行不变；对话框与页面布局截图核对过。

### 回放支持瞳孔直径 + 眼动入库改走写库队列

两件事一起做，因为都动到眼动这条链路。

**1）回放与选段能看到瞳孔**

| 改动 | 说明 |
|---|---|
| `ui/replay.py` | `REPLAY_SOURCES` 新增 `('eye', '瞳孔直径', 'eye_data', '眼动仪')`；新增 `_pupil_of()`：一行 JSON 取 `left_pupil`/`right_pupil` 的有效值求平均，两眼都无效（设备给 -1）就丢弃；`load_db_packets` 产出 `kind='eye'` 的包；播放器分发到 `publish_eye` |
| `ui/buffers.py` | 新增 `pupil` 缓冲（120 Hz × 12 s）、`publish_eye()`、`pupil_samples` 计数、`snapshot['pupil']`、`reset()` 清理 |
| `ui/window.py` | `REPLAY_CHARTS` 新增「瞳孔直径 / mm」；`PlaybackPage.on_data` 按实际帧率估算时间轴（沿用 GSR 那套 `rate/end_time` 口径，倍速自动折算）；`_on_tick` 增加 `pupil` 速率 |
| `tools/test_replay_eye.py` | 新增 11 项：选段列表能列出、载入 3 包（无效帧丢弃）、左右取平均、不勾不载、建图与喂数不抛异常 |

**2）眼动不再自己直连 SQLite**

`EyeTcpReceiver` / `EyeReceiver` 新增 `writer` 参数：给了就把每帧 `submit` 进写库队列，与心电/手环串行执行；没给（工具、测试）才退回直写。
原因有两个：118 Hz 直写会与写库线程抢同一个连接（`SensorDB.insert` 无锁、共享 `_conn`）；
「切换会话」时旧库在写库线程里 `close()`，眼动线程若正好写入会 `_connect()` 回旧库，把数据写进已关闭的会话。

**验证**：`test_eye_tcp` 17/17（新增「写入队列落库 20 行」）、`test_replay_eye` 11/11、
`test_eye_protocol` 42/42、`test_network_settings` 20/20、`test_empty_db` 27/27、`test_switch_session` 15/15；
真实窗口回放一段合成瞳孔数据，曲线与右上角读数（2.92 mm）正常。

### 眼动页：瞳孔拆成「左眼 / 右眼 / 平均」三个框

原来只有一个平均值的框，左右眼挤在下方小字里；现场要看单眼，改成三个并排的数值块。

| 口径 | 规则 |
|---|---|
| 左眼 / 右眼 | 各取各的值；该眼为 -1（入库 None）时显示 `--`，不拿另一只顶替 |
| 平均 | 只按**有效**的眼算：双眼有效取均值，单眼有效等于该眼，都无效显示 `--` |
| 刷新 | 每秒一次（跟页面 tick 同频），不是每帧刷 |
| 单位 | 有值时显示 `mm`，无值时隐藏单位（避免「-- mm」） |
| 帧率 | 只在「平均瞳孔」下方给一行，不占三个框 |

同时修掉顶部重复的地址：`TCP 192.168.2.98:7901` 后面紧跟 `已连接`，
不再把 `stats` 里的 host:port 再印一遍（那是连接对端，不是目标）。

**验证**：新增 `tools/test_eye_page.py` 9 项——三框存在、双眼有效各显示各的、
单眼有效时另一只 `--` 且平均取有效眼、双眼无效三框全 `--`；真实窗口截图核对。

### 协议 1.2a：输出参数档位 / 时钟核查 / 会话导出 / 422 转发

按技术协议补四块（4、6、7、8 条），全部离线可测。

**1）输出参数档位（1.2a-4）**

| 档 | 心电 | PPG | GSR |
|---|---|---|---|
| 基础（时域为主） | 心跳数、bpm、SDNN、RMSSD | 脉率、脉间期均值 | 皮电均值、SCL |
| 标准（时域 + 频域） | +pNN50、SD1、SD2、LF、HF、LF/HF | +波数、间期标准差、幅度 | +动态范围、标准差、SCR 次数与频率 |
| 完整 | 当前算出来的全部保留 | 同左 | 同左 |

口径：档位只裁**输出哪些键**，不改计算；换档位重算一次表格。实现在
`analysis/features.py`（`FEATURE_PRESETS` / `filter_features`），分析页加「输出参数」下拉。

**2）本机时钟核查（1.2a-6）**

新增 `core/clock_sync.py`：`w32tm /query /status` 取 源 / 相位偏移 / 上次同步时间，
启动时写一条 `time_sync` 记录进会话库，设备准备页显示一行（超 `[time] offset_warn_sec` 标红）。
取不到就明说（服务未启动会给 0x80070426 的可操作提示），**不编 0**。
眼动 TCP 每帧同时算设备时间与本机的差（指数平滑），超过阈值在眼动页提示。

**3）会话导出（1.2a-7/10/11）**

新增 `core/export_session.py`：每张表导一个 CSV（时间 + 字段并集，数组保留 JSON），
再出一个 `session.xlsx`（每表一个 sheet，超 10 万行截断并写进 meta），附 `meta.json`
（来源库、导出行数、起止时间、行速率、列名、时间基准）。入口在「回放与选段」的「导出…」。

**4）422 串口转发（1.2a-8）**

新增 `devices/serial_forward.py`：自定义帧格式 v1（帧头 `A5 5A` / 版本 / 类型 / 序号 uint16 /
epoch 毫秒低 32 位 / 载荷长度 / 通道化 float32 载荷 / CRC16-CCITT），
限速 `[forward] hz`、队列满即丢并计数。挂在 `MonitorRecorder` 与眼动接收器旁路，
不阻塞采集。默认 `enabled=false`，帧格式等甲方 ICD 后只改 `encode_frame()` 一处。

**验证**：新增四个测试全绿——`test_feature_presets` 13/13、`test_clock_sync` 15/15、
`test_export_session` 21/21（含 CSV/Excel/meta 三样核对）、`test_forward_frame` 18/18
（编解码可逆、CRC 篡改返回 None、空载荷不发、通道映射、队列满丢弃计数）；
其余回归 `test_replay_eye` 11/11、`test_eye_page` 9/9、`test_eye_tcp` 17/17、
`test_eye_protocol` 42/42、`test_network_settings` 20/20、`test_empty_db` 27/27、
`test_switch_session` 15/15。

### 验收补强：以太网转发 / 延时统计 / 三类特征 / 组合导出 / 校时 / 抽稀

按检测结果表能靠软件补的部分逐条落实（肌电、采样率按要求暂不处理）。

| 协议条款 | 原来 | 现在 |
|---|---|---|
| 1.2a-8 422/以太网转发 | 只有 422 串口 | `FrameForwarder` 支持 `serial / udp / tcp`，同一帧格式；`[forward] link/host/net_port` 可配 |
| 1.2a-9 延时 <50 ms | 无任何打点 | `core/latency.py`：写库排队、写库耗时、眼动链路、转发投递四段 p50/p95/max；准备页实时显示，每 30 秒写一行 `latency_stats` |
| 1.2a-12 特征分析 | 只有心电/PPG/皮电 | 新增眼动（瞳孔均值/标准差/变异系数/变化速率/帧率）、表情（哈欠次数/总时长/频次）、体温（均值/斜率/波动）；分析页 6 个模态分区 |
| 1.2a-7 结构化导出 | 只能整库导 | 导出前勾选模态，只出选中表的 CSV/Excel |
| 1.2a-6 授时 | 只能读偏差 | 增加「立即校时」（`w32tm /resync`），失败原因原样提示（服务未启动/无权限） |
| 1.2b-12 48h 存储 | 118 Hz 逐帧入库 | `[devices] eye_store_hz=30` 抽稀入库（界面仍全帧刷新），眼动 48h 由约 3.7 GB 降到约 1/4 |

**口径必须写进测试记录**：延时统计只覆盖平台内部（入队 → 写库 / 投递 → 写出），
不含设备采集、无线传输与机载记录系统处理；眼动抽稀只影响入库，不影响显示与转发。

**验证**：新增 `tools/test_acceptance_v2.py` 18 项（眼动/表情/体温数值、哈欠「无记录 vs 0 次」、
组合导出、延时统计、抽稀步长）；全量回归 226 项通过（12 个测试文件）。

### 十轮稳定性回归 + 两处修正

| 改动 | 说明 |
|---|---|
| `core/latency.py` | **修缺陷**：`time.strftime('%f')` 在 Windows 抛 ValueError，导致 `latency_stats` 永远写不进去；改用 `datetime.now()` |
| `tools/test_forward_link.py` | 新增 13 项：UDP/TCP 真实收发、帧可解析、限速生效（10 Hz 下 10 帧 ≥0.3 s） |
| `tools/test_acceptance_v2.py` | 补「延时统计可写入会话库」断言（正是它抓到了上面的缺陷），19 项 |
| `_qa/run_10x.py` | 10 轮批量执行与汇总（通过轮次、耗时 min/中位/max、不稳定用例） |

**结果**：14 个测试文件 × 10 轮 = 140 次执行、2630 次断言，**0 失败、0 抖动**；
单轮约 14 秒。端到端/边界/界面各 3 轮一致，启动冒烟 3 轮无异常、未产生空会话库。
详见 `测试记录_十轮回归_20261202.md`。

### 本机 IP 可在登录页配置（真改系统）+ 准备页网络卡 + 删「服务器」行

按现场要求：本机地址在启动前配好，运行中只显示不给改；改之前必须确认。

| 位置 | 行为 |
|---|---|
| 登录页「本机 IP」 | 默认填当前网卡地址；改动后点「开始」会弹确认框（网卡名 / 旧→新 / 掩码 / 网关 / 断网提醒），选「是」才执行 `netsh` 改址，选「否」还原输入 |
| 掩码与网关 | **沿用当前网卡的值**，不凭空造；确认框里标出来源 |
| 启动权限 | 打包 spec 加 `uac_admin=True`；脚本运行由 `ensure_admin()` 用 runas 重新拉起，用户拒绝则降级运行并提示 |
| 设备准备页 | 新增「网络与眼动地址」卡：本机 IP 只读显示、眼动仪地址/端口可改并重连；**删除「服务器」行**（原 `[server]` 只是展示用，实际转发走 `[forward]`） |
| 眼动接入准备流程 | 登录勾选眼动后，准备页多一张设备卡、连接流程多「⑤ 连接眼动仪（TCP）」，点「开始连接」即发起连接 |
| 底部状态栏 | 去掉「总线 xxx」段（界面已无配置入口） |

**同时补交**上一提交 `8074b27` 遗漏的文件（`analysis/features.py`、`devices/serial_forward.py`、
`core/latency.py`、`core/export_session.py`、`core/writer_thread.py` 等）：上一条 `git add`
带了不存在的路径导致整批未入暂存区，提交信息与实际内容不符，这里补齐。

**验证**：新增 `tools/test_local_ip.py` 20/20（校验、改址计划、确认三态、准备页只读）；
核心回归 acceptance 19 / network 20 / eye_page 9 / export 21 / switch_session 15 /
clock 15 / forward_link 13 / eye_tcp 17 / empty_db 27 全通过。

### 设备准备页收敛：眼动卡按需出现、本机 IP 只读；修校时一直失败

| 改动 | 说明 |
|---|---|
| 眼动地址卡 | 未勾选眼动时**整卡不出现**；勾选后出现，标题「眼动地址」，含本机 IP（灰色只读）与眼动仪地址+端口，去掉灰色副标题 |
| 数据转发行 / 延时统计行 | 从准备页移除（后台能力保留：`[forward] enabled=true` 仍起线程，延时仍每 30 秒写 `latency_stats`） |
| 校时 | 根因两条：① `w32tm /query /status` 不带 `/verbose` 时没有「相位偏移」行，界面只能显示"未给偏差"；② `w32tm /resync` 在"没有可用时间数据"时**返回码仍为 0**，且不带 `/nowait` 会阻塞到超时。改为读 `/verbose`、调用 `/resync /nowait`（实测 0.0 秒返回），成功后 3 秒自动刷新偏差，失败时给出换源与排查命令 |

**现场诊断记录（本机）**：源 `time.windows.com,0x9`、Leap 指示符 3（未同步）、
上次成功同步 15:38:16、上次同步错误 1（没有可用的时间数据）；
`stripchart` 实测偏差 -33 ms，说明 123/UDP 可达，问题在服务侧未完成有效同步。

**验证**：`test_local_ip` 24/24（新增"本机 IP 只读""未勾选不出现卡片"）、
`test_clock_sync` 15/15；实机截图确认时钟行显示「time.windows.com,0x9，偏差 -34 ms」。

---

## 2026-11-21

### 新增：心电贴诊断与检测工具（独立运行，不改主程序）

| 文件 | 用途 |
|---|---|
| `tools/ble/diag_ecg.py` | 六阶段分级诊断：扫描 → 建链 → 服务发现 → 定位特征 → 下发命令 → 统计收包。每阶段独立超时，用于定位「一直显示正在连接」卡在哪一步 |
| `tools/ble/ecg_probe_gui.py` | Tk 图形检测工具：实时波形、包速率、丢包率、体温、MTU、逐次掉线记录、指数退避自动重连；支持 `--auto` 自动连、`--demo` 合成数据自检 |

**实测结论（E1220511000212，固件 1.3.1_rougu_r3）**

- 全链路可通：MTU 247，单包 244 字节，约 3.1 包/秒（250 Hz × 80 点/包）
- 第 4 字节起的包号实际是 **uint16 小端**（实测 245 → 271，差 26，收 27 包，0 丢包）
- offset 10 的状态字节在贴身前后恒为 `0x80`，**不是电极脱落标志**；判断贴合与否应看体温与峰峰值
- 刚贴上后 30～60 秒是放大器基线恢复期，峰峰值可达 6 万（满量程回绕），属正常现象

---

## 2026-11-17

### 新增：眼动独立采集工具链（不接入主程序）

| 文件 | 用途 |
|---|---|
| `receive_tcp_5001.py` | 眼动数据独立采集，客户端模式连接 `192.168.2.98:7901`，支持 26 键 JSON 报文 |
| `tools/eye/eye_live_gui.py` | 实时入库界面：目录探测、按数据增长判定会话、迟滞锁定、grace 拦截 |
| `tools/eye/import_eye_csv.py` | CSV → 会话库 `eye_data`，按整帧去重、幂等写入、支持传会话目录自动配对 |
| `tools/eye/replay_eye_csv.py` | CSV 按原节奏回放成 TCP 流，用于离线验证 |
| `tools/eye/eye_toolkit_gui.py` | 单窗口四页签工具箱（实时入库 / 录制 CSV / 导入到库 / 回放测试） |
| `tools/eye/.eye_live_gui.json` | 工具箱设置：设备地址、端口、默认数据目录 |

关键行为：CSV 默认勾选并自动命名（`眼动数据_YYYYMMDD_HHMMSS.csv`），写入走独立线程，
队列满时丢帧并计数；同名文件追加、不覆盖。

### 已回滚：主程序眼动 TCP 接入

曾尝试把眼动数据直接接入主程序采集流程，随后按要求**完整回滚**，主程序恢复为打包时的状态。

回滚涉及文件（当前内容已与「含 TCP 版本」的备份不同，TCP 痕迹为 0）：

```
ui/window.py             ui/pages_extra.py      run_monitor.py
core/config.py           config.ini
devices/eye_receiver.py  devices/eye_protocol.py
```

验证方式：`grep -ci tcp devices/eye_receiver.py ui/window.py` 结果均为 0；
打包期特征仍在位（`CAPTURE_FPS = 15.0`、`face_only=true`、`camera_videos` 建表、分析页「项目/数值」两列）。

### 文档

- `README.md`：补充眼动工具链的调用方式与数据口径说明

---

## 未纳入基线的独立产物

| 目录 | 说明 |
|---|---|
| `eye_build/` | EyeToolbox 单文件打包产物（约 28 MB），由 `tools/eye/` 构建，独立于主程序 |
| `face_tool/` | 面部 ROI 离线处理工具（独立程序，含 3.9 GB 打包产物），不属于主程序 |

---

## 已知问题（待修）

以下问题均位于 `devices/ecg_receiver.py`，尚未修改：

1. **包号宽度读错**：按 4 字节大端读（`>I`），实际为 uint16 小端，导致每包增量恒为 16,777,216，
   丢包统计完全不可用。
2. **硬编码 GATT 句柄失效**：`HANDLE_ENABLE_1/2`（20/25）、`HANDLE_DATA`（22）在该固件上均不存在，
   依赖回退匹配才能工作；回退失败时走静默 `continue`，界面永久停在「正在连接」。
3. **三处 await 无超时**：`client.services`、`write_gatt_char(response=True)`、`start_notify`，
   设备不回应时不会抛异常，状态既不转红也不打日志。
4. **重连策略**：固定 3 秒、不区分失败类型、不重新扫描设备对象、无退避。
5. **多设备混数据**：`ecg_data` 表只有 `time` / `value` 两列，无设备列；配置里 14 个设备名任一匹配
   即建连接任务，多片同时开机时数据会混进同一张表且无法区分。

---

## 说明

基线之后的改动尚未提交到版本库（仓库 HEAD 停在 2026-11-03），本文件作为第一份提交引入。
