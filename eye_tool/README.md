# 眼动分析工具（eye_tool）

用**普通 USB 摄像头**（不需要眼动仪）实时测三件事：

- **眨眼频率**（次/分）、单次眨眼时长、闭眼占比
- **瞳孔直径**（毫米）、相对基线的变化百分比
- **打哈欠**：张嘴概率、哈欠次数、低头时自动报「嘴不可见」不误判

附带离线分析（图片目录 / 视频）、取景检查、眨眼对拍四个入口。Windows 10/11，Python 3.11。

---

## 一、先看这个：三步跑起来

假设解压到 `D:\eye_tool`，路径**最好是纯英文**（含中文也能跑，但 mediapipe 需要走一层目录连接绕开，见「常见问题 4」）。

### 1. 装 Python 3.11（64 位）

<https://www.python.org/downloads/windows/> → 选 **Python 3.11.x → Windows installer (64-bit)**。

安装第一屏务必勾上 **Add python.exe to PATH**。

> 3.10 也能用。3.12 及以上暂时不要用：mediapipe 0.10.14 没有对应轮子。

### 2. 装依赖（双击 `安装依赖.bat`）

它会自动建一个 `.venv` 虚拟环境并把依赖装进去，几分钟。手工等价命令：

```bat
cd /d D:\eye_tool
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 3. 装 ffmpeg（必须，工具用它读摄像头）

任选一种，**推荐第一种**：

| 方式 | 做法 |
|---|---|
| 放进来（最省事） | 下载 <https://www.gyan.dev/ffmpeg/builds/>（`ffmpeg-release-essentials.zip`），把里面的 `bin\ffmpeg.exe` 复制到 `D:\eye_tool\bin\` |
| winget | 管理员 PowerShell 里 `winget install ffmpeg`，然后重开窗口 |
| 手动配 PATH | 下载后把 `...\bin` 加进系统 PATH |

验证：`ffmpeg -version` 能打印版本就对了。代码的查找顺序是
`环境变量 EYE_FFMPEG` → `eye_tool\bin\ffmpeg.exe` → `PATH` → 几个常见安装位置。

### 4. 启动

双击 **`启动眼动工具.bat`**（等同 `python run_gui.py`）。

首次启动会加载两个模型，约 3~5 秒，界面左上角先显示"正在初始化模型"。

> 这个 bat 会自动挑解释器：优先 `eye_tool\.venv`，其次同级 `..\shifeiyuantwo`（原项目虚拟环境），都没有就用 PATH 里的 `python`。所以同一个包在这台机器和你那边都能直接用。

---

## 二、四个入口

| 入口 | 命令 | 用途 |
|---|---|---|
| 实时界面 | `启动眼动工具.bat` | 边看边测，出曲线和 CSV |
| 眨眼对拍 | `python check_blink.py --seconds 30 --expect 12` | 录一段，把数出来的次数和你自己数的对比 |
| 取景检查 | `python check_view.py` | 单帧判断距离/瞳孔大小，输出 `OK` / `TOO FAR` / `PUPIL SMALL` |
| 离线分析 | `python run_offline.py --input D:\videos\a.mp4` | 视频或图片目录 → CSV + 摘要 + 标注图 |

`python` 指 `.venv\Scripts\python.exe`；用 bat 的话把参数接在后面即可，例如
`启动眼动工具.bat --width 1920 --height 1080`。

### 2.1 实时界面怎么用

底部两行：

- `开始 / 截图`：开始采集；截图把当前画面和整个界面各存一张 PNG
- `摄像头 [下拉] [刷新]`：列出本机所有 UVC 摄像头（DirectShow 名字）。**采集过程中也能换**，换完自动停流重开
- `分辨率 [下拉]`：**自动列出这台摄像头实际支持的档位**（切设备会重新探测，约 1 秒）。
  笔记本内置摄像头通常只有 1280×720 / 960×540 / 848×480 / 640×480 这几档，
  4K 那台才有 3840×2160 / 2688×1512 等。原来写死的 4 档里有设备不支持的，
  选了 ffmpeg 只会报 `Could not set video options`；现在列表里出现的都能用。
  原来的分辨率不被支持时会自动选面积最接近的一档并提示

右侧指标：

| 指标 | 含义 |
|---|---|
| 处理帧率 | 实际处理速度，1080p 约 28~30 fps |
| 人脸 | 当前帧有没有检测到脸 |
| 眼宽 | 眼框宽度（像素），用于判断距离 |
| 瞳孔直径 | 虹膜锚定换算出的毫米值 |
| 基线 | 开始后前若干秒的中位数，代表"本人静息瞳孔" |
| 相对变化 | 相对基线的百分比，**跨人比较看这个，不要比绝对值** |
| 眨眼次数 / 频率 | 累计次数、次/分 |
| 平均时长 / 闭眼占比 | 单次眨眼毫秒数、闭眼帧占比（PERCLOS 的原料） |
| 眼睑开合 | 上下睑距 / 眼宽，睁眼 0.25~0.45（个体差异大），闭眼趋近 0；悬停看本人基线与百分比 |
| 张嘴概率 | 0~1，来自打哈欠模型；嘴被遮住时显示 `--` |
| 哈欠次数 | 连续张嘴超过 1.5 秒才计一次，之后再计要等 5 秒冷却 |

快捷键：`空格` 开始/停止，`S` 截图，`Q` 退出。

停止采集时自动把本次数据写成 `out\gui\live_<时间>.csv`。

### 2.2 输出文件

都写在 `out\` 下：

```
out\gui\live_20261125_1530.csv      实时采集
out\gui\shot_153012.png             截图（画面）
out\gui\shot_153012_ui.png          截图（整个界面）
out\eye.db                          数据库（实时 + 离线共用，累积保存）
out\blink\blink_20261125_1530.csv   眨眼对拍数据 + .png 曲线图
out\<输入名>_<时间>\                离线分析：frames.csv / summary.txt / frames\*.png
```

实时 CSV 的列（离线 CSV 多了左右眼分开的 `d_a/d_b` 与置信度）：

| 列 | 含义 |
|---|---|
| `frame` | 帧号 |
| `t` | 相对开始的时间（秒） |
| `face_ok` | 1=有脸，0=没脸 |
| `eye_w` | 眼框宽（像素） |
| `d_mean` | 瞳孔直径（mm，虹膜法） |
| `baseline` | 当前基线 |
| `delta` | 相对变化 % |
| `closed` | 1=判定闭眼 |
| `blinks` | 累计眨眼次数 |
| `open_ratio` | 眼睑开合比（上下睑距 / 眼宽），闭眼趋近 0 |
| `open_base` | 本人的睁眼基线（最近 300 帧的 90 分位） |
| `mouth_prob` | 张嘴概率（0~1），空表示这一轮嘴不可见 |
| `yawn_state` | `normal` / `open` / `yawning` / `mouth_hidden` / `no_face` |
| `yawns` | 累计哈欠次数 |
| `bpm` | 眨眼频率（次/分） |

### 2.3 数据库（SQLite，默认开着）

实时界面和离线分析都会把同一份数据写进 `out\eye.db`——**多次运行累积在
同一个库里，每次采集是一个 session**。CSV 仍然照写，两者不冲突。

```
out\eye.db
├── eye_sessions   每次采集一行：设备、分辨率、帧数、时长、眨眼数、哈欠数、统计
├── eye_samples    每帧一行（宽表，15 个字段）
└── eye_events     事件表：blink / long_closure / yawn
```

用命令看：

```bat
python tools\query_eye_db.py                        :: 列出所有会话
python tools\query_eye_db.py --session <会话id>      :: 概况 + 每 5 秒聚合 + 事件
python tools\query_eye_db.py --bucket 10            :: 聚合窗口改 10 秒
python tools\query_eye_db.py --sql "SELECT kind, COUNT(*) FROM eye_events GROUP BY kind"
```

不想写库就加 `--no-db`（实时界面和 `run_offline.py` 都支持），要换路径用
`--db D:\data\eye.db`。

**为什么是宽表，不是主程序那种 `(time, value)`**

主程序的传感器表只有两列，多通道塞 JSON，好处是加新传感器不用改结构。
眼动字段固定，而且分析几乎全是聚合（PERCLOS、基线漂移、眨眼间隔分布），
宽表能直接 `AVG(pupil_mm) GROUP BY ...`；两列结构在 SQLite 里没法聚合 JSON。

**两个时间列，各有各的用处**

| 列 | 用途 |
|---|---|
| `t_rel` | 相对开始的秒数。分析用这个，不受系统时间跳变影响 |
| `ts` | 绝对时间，格式与主程序一致（`2026-12-01 14:28:00.123456`） |

要和心电/手环对齐时挂上主程序的库，按 `ts` 做区间聚合（眼动 30 Hz，心电
250 Hz，只能按时间窗统计，不能逐点 JOIN）：

```sql
ATTACH 'C:\...\AAAwindows_code\data\20261201_142800.db' AS m;

SELECT CAST(e.t_rel / 10 AS INT) * 10 AS 起秒,
       AVG(e.pupil_mm)                  AS 瞳孔mm,
       100.0 * SUM(e.closed) / COUNT(*) AS 闭眼pct,
       (SELECT AVG(CAST(json_extract(x.value, '$.ECG') AS REAL))
          FROM m.ecg_data x
         WHERE x.time BETWEEN MIN(e.ts) AND MAX(e.ts)) AS 心电均值
FROM eye_samples e
WHERE e.session_id = '20261201_142800_live'
GROUP BY 起秒;
```

**注意 `pupil_mm IS NULL` 不等于没检测到人**

`face_ok=1` 只说明 SCRFD 找到脸了；瞳孔为空说明虹膜/瞳孔那块测不出来
（闭眼、侧脸、太远、反光）。示例库里就有一段是「有脸 100%、有瞳孔 38%」，
这类帧计入 `closed` 但不算有效瞳孔。算均值时 NULL 不进 `AVG()`，所以不会
把均值拖低——但也别拿帧数当有效样本数。

---

## 三、怎么读这些数

- **眨眼频率**：静息 15~20 次/分。疲劳时先变快后变慢，长时间 <10 次/分或 >30 次/分都值得注意。
- **单次眨眼**：正常 100~400 ms。>500 ms 记为"长闭眼"，不计入眨眼，单独统计。
- **瞳孔直径**：成人静息 2~8 mm，明暗差别很大。**本工具绝对值系统性偏大约 25%**（FaceMesh 给的虹膜点比真实虹膜略小，分母偏小 → 结果偏大），所以：看**相对变化**和**趋势**，不要拿绝对值跟别人的设备比。同一台机器、同一个人、同一光照下的一致性很好。
- **闭眼占比**：闭眼帧 / 有效帧。PERCLOS（单位时间内闭眼时间占比）类疲劳指标就是在这个基础上按时间窗算的。

实测精度（本机 1080p / 4K 素材）：

| 指标 | 结果 |
|---|---|
| 瞳孔直径（虹膜锚定） | 6.23 ± 0.05 mm，**波动 0.8%**，有效帧 100% |
| 瞳孔直径（阈值椭圆法，回退用） | 63.5 ± 4.22 px，波动 6.6% |
| 眨眼 | 45 秒 12 次 ≈ **16 次/分**，时长 67~400 ms |
| 帧率 | 1080p / 1440p / 4K 均 28~30 fps（不含首帧建图 3~4 秒） |

**已知局限**：低头、眯眼、手挡脸时上眼睑确实会盖住眼球，会被判成闭眼。测试时保持**坐正、平视镜头**，脸占画面高度 1/3 以上。戴眼镜可以，但镜片反光正对虹膜时测不到瞳孔（会显示"无效帧"，不会乱报）。

---

## 四、常见问题

**1. 报"打不开摄像头"**
- 摄像头被别的程序独占：相机 App、Teams/Zoom、另一个眼动工具实例都会占住。关掉再试。
- 这台机器上已经有本工具在跑（做了单实例保护，第二次启动会直接提示）。
- 点下拉旁边的「刷新」，确认设备还在列表里。

**2. 画面一直是黑的 / 很久才出画面**
4K 摄像头在 DirectShow 下**首帧就要 6 秒左右**（普通内置摄像头 1.8 秒），不是卡死。等 8 秒。

**3. 报"Could not set video options"或"I/O error"**

最常见的原因不是分辨率，而是**像素格式**：笔记本内置摄像头通常只支持 `yuyv422`，不支持 `MJPG`，而工具默认按 MJPG 透传去协商。现在的版本会先探测设备支持哪些格式，不支持就自动改用 rawvideo，日志里会看到：

```
[眼动] 设备不支持 MJPG（只有 yuyv422），已改用 rawvideo
```

如果改完还是打不开，才是分辨率超出设备范围，换 1280×720 或 640×480。

**3.1 内置摄像头别用 1080p**

rawvideo 是未压缩的：1080p@30 要 186 MB/s，管道吃不下，实测掉到 **14 fps**（首帧还会超时）。1280×720 是 83 MB/s，能跑满 30 fps，测眨眼和瞳孔完全够用。选 1080p 时状态栏会提示你降分辨率。

**4. mediapipe 报 "The path does not exist"**
MediaPipe 的 C++ 层打不开含中文的路径。工具会自动在 `%LOCALAPPDATA%\mp_ascii\mediapipe` 建一个目录连接（不需要管理员权限）绕过去；如果还是失败（比如系统禁止 junction），把整个 `eye_tool` 挪到纯英文路径（如 `D:\eye_tool`）即可。

**5. CUDA 相关警告**
默认 `auto`：有 GPU 就用，没有就退 CPU，功能不受影响。人脸模型只有 2.4 MB，实测 GPU 与 CPU 基本持平（6.0 ms vs 5.7 ms）。想强制 CPU 加 `--provider cpu`。

**6. 提示"当前不是项目 venv 的解释器"**
用系统 Python 而不是 `.venv` 时会缺库。双击 `启动眼动工具.bat` 就自动用 `.venv`。

**7. 眨眼数明显偏多/偏少**
先跑 `check_blink.py --seconds 30 --expect <你自己数的次数>`。它会打印每次眨眼的时长，并画"开合比曲线 + 闭眼区间"，能直接看出是漏检（曲线没掉下去）还是误检（说话/眯眼被算成闭眼）。
阈值在 `eyetool\params.py` 的 `BlinkParams` 里：`open_ratio_enter=0.45`（低于基线的 45% 算闭眼）、`open_ratio_exit=0.85`（回到 85% 才算睁开）。

**8. 哈欠判不出来 / 一直误报**

先看「张嘴概率」这个指标：
- 打哈欠时应该能到 **0.6 以上**，如果峰值只有 0.2~0.3，说明阈值太高，把 `eyetool\params.py` 里 `YawnParams.threshold` 往下调（默认 0.30）
- 如果说话时也一直跳 0.8+，往上调到 0.35~0.4
- 如果一直显示 `--`，是「嘴不可见」在工作：人低头了，或者离镜头太远导致嘴部关键点没取到。抬头正对镜头即可

阈值必须**用你自己的机位标定**：默认 0.30 是在本项目素材上定的（阈值 0.5 时 69 秒里最长连续张嘴只有 1.0 秒，判不出来）。

---

## 五、原理（一句话版）

```
ffmpeg 读摄像头(MJPG 透传 / YUYV 转 rawvideo) → cv2.imdecode
        ↓
SCRFD(det_500m.onnx，ONNX Runtime) 找人脸
        ↓
MediaPipe FaceMesh(478 点，含虹膜 5 点) 在脸框内定位眼睛
        ↓
虹膜圆内做自适应阈值 + 椭圆拟合 → 瞳孔直径(px)
瞳孔 mm = 瞳孔 px × 11.7 / 虹膜 px      ← 虹膜横径近似常数，抵消距离差异
        ↓
眼睑开合比(上下睑距/眼宽) 按本人基线判闭眼 → 眨眼计数
        ↓（同一张脸框，不额外检测）
整脸灰度 100×100 → yawn_model_80.onnx → 张嘴概率
嘴部关键点算 MAR 判"看不看得见嘴" → 连续张嘴 ≥1.5 s 记一次哈欠
```

**为什么不两套分开跑**：眨眼/瞳孔和哈欠用的是同一张脸框、同一帧、同一个时间戳。
分开跑要检测两次人脸，还得事后对时；合在一起每帧只多一次 100×100 的小推理
（约 1 ms，0.15 秒一次），时间轴天然对齐。

为什么不用阈值法直接找瞳孔：眼睑阴影、睫毛、眉毛和瞳孔一样暗，虹膜（深棕）和瞳孔灰度差又很小，阈值一松就连成一片，直径虚高 2 倍。用虹膜当"圈"把搜索范围压进去，噪声进不来，而且能换算成毫米。

**哈欠判定为什么不能只看单帧**：说话、唱歌、张嘴呼吸都会让模型输出高概率。
所以规则是「连续张嘴 ≥1.5 秒」，中间允许 0.3 秒的概率跌落（模型抖动），
计数后冷却 5 秒避免一次哈欠被拆成多次。低头时脸框会框进头发和衣领，
模型容易把深色横带当成张开的嘴——所以先用嘴部关键点判「嘴还在不在画面里」，
判不出来就报 `mouth_hidden`，不给概率也不计数。

---

## 六、文件清单

```
eye_tool\
├── README.md                  ← 本文件
├── requirements.txt
├── 安装依赖.bat               ← 建 .venv 并装依赖
├── 启动眼动工具.bat           ← 实时界面（run_gui.bat 是同一个东西）
├── run_gui.py                 实时界面
├── run_offline.py             图片目录 / 视频离线分析
├── check_view.py              取景检查
├── check_blink.py             眨眼对拍（可选 matplotlib 画曲线）
├── models\det_500m.onnx       人脸检测模型（SCRFD-500m，2.4 MB）
├── models\yawn_model_80.onnx  打哈欠模型（HippoYD，9.4 MB）
├── bin\                       放 ffmpeg.exe（需自己下载，见第一步）
├── tests\test_yawn.py         哈欠状态机的单元测试（7 条）
├── tests\test_store.py        数据库写入的单元测试（16 条）
├── tools\query_eye_db.py      查库工具（列会话 / 聚合 / 自定义 SQL）
└── eyetool\                   算法与采集
    ├── capture.py             ffmpeg 管道 / 图片目录 / 视频文件三种源
    ├── params.py              全部可调参数集中在这里
    ├── scrfd.py               人脸检测（ONNX）
    ├── eye_roi.py             眼框定位
    ├── iris_pupil.py          虹膜锚定 + 瞳孔子像素测量（主路径）
    ├── pupil.py               阈值椭圆法（回退）
    ├── blink.py               眨眼判定
    ├── yawn.py                张嘴分类器 + 哈欠状态机 + 嘴部门控
    ├── metrics.py             基线、有效率、闭眼占比
    ├── store.py               SQLite 落库（宽表 + 事件表，WAL 攒批写）
    └── pipeline.py            串起来 + 画标注
```

运行产物（`out\`）、本地偏好（`out\camera_prefs.json`）都会自动生成，删掉不影响使用。

---

## 七、许可与第三方

| 组件 | 许可 / 说明 |
|---|---|
| 本工具代码 | 内部使用 |
| `det_500m.onnx` | InsightFace 的 SCRFD 检测模型，**原项目限非商业研究用途**；商用请先确认授权 |
| `yawn_model_80.onnx` | HippoYD（Apache-2.0），YawDD 打哈欠数据集训练；商用前同样建议确认 |
| MediaPipe | Apache-2.0（`pip install mediapipe` 附带 FaceMesh 模型） |
| ONNX Runtime | MIT |
| ffmpeg | LGPL/GPL（**本包未附带**，需自行下载，注意所下载构建的许可） |

---

有任何跑不起来的地方，把 `out\` 下最新的 `error_*.log`（工具会自动写完整堆栈）发回来即可。
