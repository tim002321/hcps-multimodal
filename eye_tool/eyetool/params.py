# -*- coding: utf-8 -*-
"""默认参数。所有可调项集中在这里，命令行可以覆盖。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from .yawn import YawnParams


def find_ffmpeg(base: str = '') -> str:
    """找一个能用的 ffmpeg.exe。

    优先级：环境变量 EYE_FFMPEG > 工具目录下的 bin/ffmpeg.exe > PATH > 常见安装位置。
    把 ffmpeg.exe 直接丢进 eye_tool/bin/ 就能用，不用配环境变量——
    拷给别人时这一条最省事（对方不一定愿意动 PATH）。
    """
    env = os.environ.get('EYE_FFMPEG')
    if env and os.path.isfile(env):
        return env
    root = base or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for cand in (os.path.join(root, 'bin', 'ffmpeg.exe'),
                 os.path.join(root, 'ffmpeg.exe')):
        if os.path.isfile(cand):
            return cand
    from shutil import which
    hit = which('ffmpeg')
    if hit:
        return hit
    for cand in (r'C:\Users\lenovo\anaconda3\Library\bin\ffmpeg.exe',
                 r'C:\ffmpeg\bin\ffmpeg.exe',
                 r'C:\Program Files\ffmpeg\bin\ffmpeg.exe'):
        if os.path.isfile(cand):
            return cand
    return 'ffmpeg'


def list_devices(ffmpeg: str) -> list:
    """列出 DirectShow 视频设备名。换摄像头后用来核对 device 字段。"""
    import re
    import subprocess
    try:
        out = subprocess.run([ffmpeg, '-hide_banner', '-list_devices', 'true',
                              '-f', 'dshow', '-i', 'dummy'],
                             capture_output=True, text=True, timeout=15).stderr or ''
    except Exception:                                      # noqa: BLE001
        return []
    names = re.findall(r'\[(?:dshow|in#0)[^\]]*\]\s+"([^"]+)"', out)
    # 只有 video 段落里的才是摄像头；音频设备名里通常带“麦克风”
    return [n for n in names if '麦克风' not in n and 'Microphone' not in n.lower()]


def probe_pixel_formats(ffmpeg: str, device: str, timeout: float = 12.0) -> list:
    """列出这台摄像头支持的像素格式（例如 ['yuyv422'] 或 ['mjpeg', 'yuyv422']）。

    为什么需要它：ffmpeg 的 dshow 输入默认按我们指定的 `-vcodec` 去协商，
    不支持就直接报 “Could not set video options / I/O error”，一句话看不出是格式问题。
    笔记本内置摄像头往往**只有 yuyv422、没有 MJPG**，而 4K/1080P 那种 USB 摄像头两者都有。
    设备拿不到（被占用 / 名字不对）时返回空列表，调用方保持原设置、失败后再降级。
    """
    import re
    import subprocess
    try:
        out = subprocess.run([ffmpeg, '-hide_banner', '-list_options', 'true',
                              '-f', 'dshow', '-i', 'video={}'.format(device)],
                             capture_output=True, text=True, timeout=timeout,
                             encoding='utf-8', errors='replace').stderr or ''
    except Exception:                                      # noqa: BLE001
        return []
    found = re.findall(r'pixel_format=(\w+)', out)
    seen, order = set(), []
    for item in found:
        if item not in seen:
            seen.add(item)
            order.append(item)
    return order


def probe_resolutions(ffmpeg: str, device: str, timeout: float = 12.0) -> list:
    """列出这台摄像头**实际支持**的分辨率与帧率。

    为什么不再写死一张表：不同摄像头差别很大。笔记本内置摄像头只有
    1280×720 / 960×540 / 848×480 / 640×480 这几档，而 4K 那台是
    3840×2160 / 2688×1512 / 2560×1440 / 2304×1296 / 1920×1080。
    列一堆设备根本不支持的分辨率，用户选了什么也不会发生（ffmpeg 直接报
    "Could not set video options"）。

    返回（按像素数降序）：
        [{'width': 1280, 'height': 720, 'fps': 30.0, 'pix_fmt': 'mjpeg'}, ...]

    设备拿不到（被占用 / 名字不对）时返回空列表，调用方退回固定表。
    """
    import re
    import subprocess
    try:
        out = subprocess.run([ffmpeg, '-hide_banner', '-list_options', 'true',
                              '-f', 'dshow', '-i', 'video={}'.format(device)],
                             capture_output=True, text=True, timeout=timeout,
                             encoding='utf-8', errors='replace').stderr or ''
    except Exception:                                      # noqa: BLE001
        return []

    # 每行长这样：
    #   pixel_format=yuyv422  min s=1280x720 fps=10 max s=1280x720 fps=30
    pattern = re.compile(
        r'pixel_format=(\w+)\s+min s=(\d+)x(\d+) fps=([\d.]+)\s+'
        r'max s=(\d+)x(\d+) fps=([\d.]+)')
    modes = {}
    for match in pattern.finditer(out):
        pix, w1, h1, f1, w2, h2, f2 = match.groups()
        for w, h, fps in ((w1, h1, f1), (w2, h2, f2)):
            key = (int(w), int(h))
            value = (float(fps), pix)
            if key not in modes or value[0] > modes[key][0]:
                modes[key] = value

    items = [{'width': w, 'height': h, 'fps': v[0], 'pix_fmt': v[1]}
             for (w, h), v in modes.items()]
    items.sort(key=lambda item: item['width'] * item['height'], reverse=True)
    return items


# 值得出现在下拉里的标准档位（大 → 小）。其余（960×540、848×480、352×288…）
# 是设备能力的中间产物，对眼动没有意义，列出来只会让人挑花眼。
STANDARD_SIZES = ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720))


def recommend_mode(modes, min_fps: float = 15.0):
    """这台设备「能跑到」的最高一档：像素最多、且帧率不低于 min_fps。

    帧率下限是必要的：有些设备最高分辨率只有 5~10 fps，选上去等于不能测眨眼
    （眨眼 100 ms，10 fps 只落 1 帧）。
    """
    usable = [m for m in (modes or []) if float(m.get('fps') or 0) >= min_fps]
    if not usable:
        usable = list(modes or [])
    if not usable:
        return None
    return max(usable, key=lambda m: int(m['width']) * int(m['height']))


def pick_display_modes(modes, min_fps: float = 15.0, limit: int = 4):
    """探测结果 → 下拉里真正要显示的几档（最多 limit 项）。

    规则：设备能跑的最高档 + 标准档（4K/1440p/1080p/720p）里它支持的。
    * 内置摄像头（最高 1280×720）→ 只剩 1 项，不会再出现 8 行
    * 4K 相机 → 3840×2160 / 2560×1440 / 1920×1080 三档
    """
    usable = [m for m in (modes or []) if float(m.get('fps') or 0) >= min_fps]
    if not usable:
        usable = list(modes or [])
    if not usable:
        return []

    keep = {}
    best = recommend_mode(usable, min_fps=0)
    if best:
        keep[(int(best['width']), int(best['height']))] = best
    for width, height in STANDARD_SIZES:
        for mode in usable:
            if (int(mode['width']), int(mode['height'])) == (width, height):
                keep[(width, height)] = mode
                break

    out = sorted(keep.values(),
                 key=lambda m: int(m['width']) * int(m['height']), reverse=True)
    return out[:limit]



@dataclass
class CaptureParams:
    # 这台 4K 自动对焦相机的实测能力（ffmpeg -list_options）：
    #   1920x1080@30 / 2304x1296@30 / 2560x1440@30 / 2688x1512@30 /
    #   3840x2160@30 / 3840x2880@30，MJPG；YUYV 只到 640x480@30、800x600@20。
    # 驱动虽报了 1080p60，实际只交付 30 fps，所以按 30 配。
    # 默认值只是兜底：真实分辨率由 probe_resolutions + pick_display_modes 探出来。
    # 之前默认写 3840×2160，插着内置摄像头时每次启动都先报一句"3840×2160 不被
    # 支持，已改为 1280×720"，看着像出错。默认改成最常见的一档，避免误报。
    device: str = '4K AutoFocus Webcam'
    width: int = 1280
    height: int = 720
    fps: int = 30
    auto_device: bool = True            # 配置的设备不在时自动挑第一个可用摄像头
    # 管道格式：
    #   mjpeg = 直接传送摄像头原始的 MJPG 码流，Python 侧 cv2.imdecode 解成彩色
    #           （实测 3.5 MB/s、54 fps，解码 4.5 ms；原来灰度 rawvideo 要 102 MB/s）
    #   gray  = ffmpeg 转灰度后传 rawvideo（2 MB/帧，1080p60 时占满管道）
    #   bgr24 = 传彩色 rawvideo（6 MB/帧，实测只有 30 fps，带宽不够）
    pipe: str = 'mjpeg'
    ffmpeg: str = ''                   # 留空自动找


@dataclass
class DetectParams:
    face_model: str = ''               # 留空则用默认相对路径
    face_conf: float = 0.50
    provider: str = 'auto'             # auto / cuda / cpu
    providers: object = None           # 由 resolve_paths 填成实际列表
    eye_pad_w: float = 0.85            # 眼框半宽 / 单眼宽
    eye_pad_h: float = 0.55            # 眼框半高 / 单眼宽
    upscale: int = 2                   # 检测前把眼框放大，改善拟合
    interval: int = 2                  # 每 N 帧做一次人脸检测，中间帧复用
    use_iris: bool = True              # 用 MediaPipe 虹膜锚定法测瞳孔（不可用自动退回阈值法）


@dataclass
class PupilParams:
    # 阈值取 ROI 灰度分位数，比固定阈值更抗光照变化
    dark_percentile: float = 6.0
    min_area_ratio: float = 0.010      # 瞳孔面积 / 眼框面积 下限（小瞳孔很小）
    max_area_ratio: float = 0.60
    min_circularity: float = 0.30     # 仅作参考（轮廓带尾巴会偏低）
    min_aspect: float = 0.45          # 椭圆轴比下限；眼睑压住时会压扁到 0.5 左右
    min_diameter_px: float = 4.0
    # 找不到瞳孔时，用前一帧位置做局部搜索（眨眼时不会乱跳）
    use_last_center: bool = True


@dataclass
class BlinkParams:
    close_ratio: float = 0.45          # （阈值法用）瞳孔直径低于基线这个比例算闭合中
    # （虹膜法用）眼睑开合比 = 上下睑距 / 眼宽。
    # 不写死绝对值：每个人睁眼时的开合比从 0.25 到 0.45 都有，个体差异很大，
    # 所以按"本人基线的百分比"判——低于基线 55% 算闭眼，回到 75% 才算睁开。
    open_ratio_enter: float = 0.45     # 低于 基线×此比例 → 进入闭眼（要够深，浅凹陷是眼睑下垂不是眨眼）
    open_ratio_exit: float = 0.85      # 回到 基线×此比例以上 → 重新睁眼
                                       # 退出阈值必须高：0.72 时一次 3 秒的长闭眼会被
                                       # 反复"睁开—闭上"切成好几段，错记成多次眨眼
    min_duration_ms: float = 40.0
    max_duration_ms: float = 500.0
    merge_gap_ms: float = 100.0


@dataclass
class OutputParams:
    out_dir: str = ''
    save_video: bool = False
    save_snapshot: bool = True


@dataclass
class Params:
    capture: CaptureParams = field(default_factory=CaptureParams)
    detect: DetectParams = field(default_factory=DetectParams)
    pupil: PupilParams = field(default_factory=PupilParams)
    blink: BlinkParams = field(default_factory=BlinkParams)
    output: OutputParams = field(default_factory=OutputParams)
    yawn: YawnParams = field(default_factory=YawnParams)

    def resolve_paths(self, here: str):
        """把留空的模型路径补成默认值。here = eye_tool 目录。"""
        if not self.detect.face_model:
            cands = [
                os.path.join(here, 'models', 'det_500m.onnx'),
                os.path.join(here, '..', 'AAAwindows_code', 'models', 'det_500m.onnx'),
            ]
            for c in cands:
                if os.path.isfile(c):
                    self.detect.face_model = os.path.abspath(c)
                    break
        if not self.yawn.model_path:
            # 分发包里模型在 eye_tool/models/；同仓库开发时退回主程序那份
            cands = [
                os.path.join(here, 'models', 'yawn_model_80.onnx'),
                os.path.join(here, '..', 'AAAwindows_code', 'models', 'yawn_model_80.onnx'),
            ]
            for c in cands:
                if os.path.isfile(c):
                    self.yawn.model_path = os.path.abspath(c)
                    break
        if not self.capture.ffmpeg:
            self.capture.ffmpeg = find_ffmpeg()
        if self.detect.providers is None:
            self.detect.providers = pick_providers(self.detect.provider)
        if self.yawn.providers is None:
            self.yawn.providers = self.detect.providers
        return self


def pick_providers(mode: str = 'auto'):
    """按可用后端挑 provider 列表。

    实测（RTX 4060 Laptop + det_500m.onnx）：CUDA 5.99 ms / CPU 5.74 ms，
    GPU 并没有优势——模型太小，传输开销吃掉收益。所以默认仍是 CPU，
    把 provider 留成可选项，等换成 RITnet 这类分割网再用。
    """
    want = (mode or 'auto').lower()
    # auto 优先 CUDA：本机 RTX 4060。单帧推理上 GPU 与 CPU 基本持平
    # （9.6 vs 9.9 ms，差在噪声内），但后续换成 RITnet 分割网后 GPU 才会真正发力。
    if want == 'cpu':
        return ['CPUExecutionProvider']
    try:
        import onnxruntime as ort
        avail = ort.get_available_providers()
    except Exception:                                      # noqa: BLE001
        return ['CPUExecutionProvider']
    if 'CUDAExecutionProvider' in avail:
        return ['CUDAExecutionProvider', 'CPUExecutionProvider']
    if want == 'cuda':
        print('[眼动] 本机没有 CUDA provider，退回 CPU')
    return ['CPUExecutionProvider']
