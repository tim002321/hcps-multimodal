# 眼动分析工具（eye_tool）

用**普通 USB 摄像头**（不需要眼动仪）实时测两件事：

- **眨眼频率**（次/分）、单次眨眼时长、闭眼占比
- **瞳孔直径**（毫米）、相对基线的变化百分比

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
- `分辨率 [下拉]`：3840×2160 / 2560×1440 / 1920×1080 / 1280×720。切到非 4K 摄像头时会自动降到 1080p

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

快捷键：`空格` 开始/停止，`S` 截图，`Q` 退出。

停止采集时自动把本次数据写成 `out\gui\live_<时间>.csv`。

### 2.2 输出文件

都写在 `out\` 下：

```
out\gui\live_20261125_1530.csv      实时采集
out\gui\shot_153012.png             截图（画面）
out\gui\shot_153012_ui.png          截图（整个界面）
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
| `bpm` | 眨眼频率（次/分） |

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

**3. 报"Could not set video options"**
这台设备不支持当前分辨率。换成 1920×1080 或 1280×720 再开。

**4. mediapipe 报 "The path does not exist"**
MediaPipe 的 C++ 层打不开含中文的路径。工具会自动在 `%LOCALAPPDATA%\mp_ascii\mediapipe` 建一个目录连接（不需要管理员权限）绕过去；如果还是失败（比如系统禁止 junction），把整个 `eye_tool` 挪到纯英文路径（如 `D:\eye_tool`）即可。

**5. CUDA 相关警告**
默认 `auto`：有 GPU 就用，没有就退 CPU，功能不受影响。人脸模型只有 2.4 MB，实测 GPU 与 CPU 基本持平（6.0 ms vs 5.7 ms）。想强制 CPU 加 `--provider cpu`。

**6. 提示"当前不是项目 venv 的解释器"**
用系统 Python 而不是 `.venv` 时会缺库。双击 `启动眼动工具.bat` 就自动用 `.venv`。

**7. 眨眼数明显偏多/偏少**
先跑 `check_blink.py --seconds 30 --expect <你自己数的次数>`。它会打印每次眨眼的时长，并画"开合比曲线 + 闭眼区间"，能直接看出是漏检（曲线没掉下去）还是误检（说话/眯眼被算成闭眼）。
阈值在 `eyetool\params.py` 的 `BlinkParams` 里：`open_ratio_enter=0.45`（低于基线的 45% 算闭眼）、`open_ratio_exit=0.85`（回到 85% 才算睁开）。

---

## 五、原理（一句话版）

```
ffmpeg 读摄像头(MJPG 透传) → cv2.imdecode
        ↓
SCRFD(det_500m.onnx，ONNX Runtime) 找人脸
        ↓
MediaPipe FaceMesh(478 点，含虹膜 5 点) 在脸框内定位眼睛
        ↓
虹膜圆内做自适应阈值 + 椭圆拟合 → 瞳孔直径(px)
瞳孔 mm = 瞳孔 px × 11.7 / 虹膜 px      ← 虹膜横径近似常数，抵消距离差异
        ↓
眼睑开合比(上下睑距/眼宽) 按本人基线判闭眼 → 眨眼计数
```

为什么不用阈值法直接找瞳孔：眼睑阴影、睫毛、眉毛和瞳孔一样暗，虹膜（深棕）和瞳孔灰度差又很小，阈值一松就连成一片，直径虚高 2 倍。用虹膜当"圈"把搜索范围压进去，噪声进不来，而且能换算成毫米。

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
├── bin\                       放 ffmpeg.exe（需自己下载，见第一步）
└── eyetool\                   算法与采集
    ├── capture.py             ffmpeg 管道 / 图片目录 / 视频文件三种源
    ├── params.py              全部可调参数集中在这里
    ├── scrfd.py               人脸检测（ONNX）
    ├── eye_roi.py             眼框定位
    ├── iris_pupil.py          虹膜锚定 + 瞳孔子像素测量（主路径）
    ├── pupil.py               阈值椭圆法（回退）
    ├── blink.py               眨眼判定
    ├── metrics.py             基线、有效率、闭眼占比
    └── pipeline.py            串起来 + 画标注
```

运行产物（`out\`）、本地偏好（`out\camera_prefs.json`）都会自动生成，删掉不影响使用。

---

## 七、许可与第三方

| 组件 | 许可 / 说明 |
|---|---|
| 本工具代码 | 内部使用 |
| `det_500m.onnx` | InsightFace 的 SCRFD 检测模型，**原项目限非商业研究用途**；商用请先确认授权 |
| MediaPipe | Apache-2.0（`pip install mediapipe` 附带 FaceMesh 模型） |
| ONNX Runtime | MIT |
| ffmpeg | LGPL/GPL（**本包未附带**，需自行下载，注意所下载构建的许可） |

---

有任何跑不起来的地方，把 `out\` 下最新的 `error_*.log`（工具会自动写完整堆栈）发回来即可。
