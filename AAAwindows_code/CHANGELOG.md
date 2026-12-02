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

### 新增：网络设置（眼动仪地址 + 服务器地址）

两处地址以前只能改 `config.ini`（服务器地址还只在登录页临时生效、不落盘），
现场换网段要退程序。现在界面里就能改，改完立即生效并写回配置文件。

| 改动 | 说明 |
|---|---|
| `ui/network.py` | 新增。`NetworkDialog` 四个输入项（眼动仪地址/端口、服务器地址/端口）+ `update_ini_values()` 按行改 ini + `with_network()` 生成新 Config |
| `ui/window.py` | 新增 `open_network_settings()`：保存后更新 `session_info['server']` 刷状态栏、调 `eye_restart` 让眼动仪按新地址重连；设备准备页横幅加「网络设置」按钮 |
| `ui/pages_extra.py` | 眼动页顶部加「改地址」按钮，就地打开同一个对话框 |
| `run_monitor.py` | 新增 `restart_eye(host, port)`：停旧线程 → `replace(cfg, ...)` → 起新线程，返回新服务对象给窗口 |
| `tools/test_network_settings.py` | 新增 20 项：改值生效、**注释行数不变**、其余键不动、重复修改不产生重复键、缺键补在该段末尾、`with_network` 与重新读盘一致 |

**为什么不用 configparser 回写**：`config.ini` 每条都带中文注释（阈值、退避间隔为什么这么设），
configparser 写一遍会把注释全丢掉。所以写回是「按行替换目标键」，注释与顺序原样保留。

**验证**：`tools/test_network_settings.py` 20/20；其余回归 `test_eye_protocol` 42/42、
`test_eye_tcp` 14/14、`test_empty_db` 27/27、`test_switch_session` 15/15；对话框真实窗口截图核对过。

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
