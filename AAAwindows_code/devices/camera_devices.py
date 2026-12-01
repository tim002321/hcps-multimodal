# -*- coding: utf-8 -*-
"""枚举本机摄像头：**设备名 + OpenCV 索引**。

为什么需要这一层
----------------
config.ini 里的 ``[camera] index`` 是 DirectShow 的枚举序号。插拔一次 USB、
换个口、接上笔记本自带摄像头，序号就可能变；而界面上只显示「设备号 0/1」，
用户分不清哪个才是对着自己的那台。所以这里把「名字」也取出来。

两个来源，按可靠性排序
----------------------
1. **ffmpeg -list_devices**（首选）
   能拿到真名字，顺序就是 DirectShow 的枚举顺序，与 ``cv2.CAP_DSHOW`` 的
   index 一一对应；只在枚举瞬间打开一次 DShow，**不会独占总线很久**，
   采集进行中也能列。
2. **逐个 index 探测**（兜底）
   没装 ffmpeg 时用：逐个 ``cv2.VideoCapture(i, CAP_DSHOW)`` 试着打开，
   能开就算一个。名字只能写「摄像头 N」，而且探测期间会短暂占用设备
   （正在采集时探测会失败，所以采集状态下不要刷新）。

偏好持久化
----------
**不写 config.ini**：configparser 回写会把里面整段中文注释全丢掉（见
ui/profile.py 同样的取舍）。选择结果单独存 ``data/camera_prefs.json``，
只有 index 和名字两个字段，坏了删掉即可。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from typing import Dict, List, Optional

from core import paths

# 枚举结果缓存：ffmpeg 列一遍约 0.3~1 秒，翻页/切页时不想每次都跑
_CACHE_TTL = 8.0
_cache: Dict[str, object] = {'at': 0.0, 'items': []}

PREFS_PATH = paths.app_path('data', 'camera_prefs.json')

# ffmpeg 输出里视频设备是这一行：  [dshow @ 0000] "4K AutoFocus Webcam" (video)
_VIDEO_RE = re.compile(r'\[dshow[^\]]*\]\s+"([^"]+)"\s+\(video\)')
_ANY_RE = re.compile(r'\[(?:dshow|in#0)[^\]]*\]\s+"([^"]+)"')


def find_ffmpeg() -> str:
    """找一个能用的 ffmpeg.exe：环境变量 > PATH > 常见位置。找不到返回 ''。"""
    env = os.environ.get('HCP_FFMPEG') or os.environ.get('EYE_FFMPEG')
    if env and os.path.isfile(env):
        return env
    hit = shutil.which('ffmpeg')
    if hit:
        return hit
    for cand in (r'C:\ffmpeg\bin\ffmpeg.exe',
                 r'C:\Program Files\ffmpeg\bin\ffmpeg.exe',
                 r'C:\Users\lenovo\anaconda3\Library\bin\ffmpeg.exe'):
        if os.path.isfile(cand):
            return cand
    return ''


def _names_from_ffmpeg(ffmpeg: str, timeout: float = 8.0) -> List[str]:
    """用 ffmpeg 列 DirectShow 视频设备名；失败返回空列表。"""
    if not ffmpeg:
        return []
    try:
        out = subprocess.run([ffmpeg, '-hide_banner', '-list_devices', 'true',
                              '-f', 'dshow', '-i', 'dummy'],
                             capture_output=True, text=True, timeout=timeout,
                             encoding='utf-8', errors='replace').stderr or ''
    except Exception:                                     # noqa: BLE001
        return []
    names = _VIDEO_RE.findall(out)
    if not names:
        # 老版本 ffmpeg 不带 (video) 标记，退一步：去掉明显是音频的设备名
        names = [n for n in _ANY_RE.findall(out)
                 if '麦克风' not in n and 'microphone' not in n.lower()
                 and 'line in' not in n.lower() and '立体声' not in n]
    # 去重保序（有些驱动会把自己的虚拟设备列两次）
    seen, uniq = set(), []
    for name in names:
        if name not in seen:
            seen.add(name)
            uniq.append(name)
    return uniq


def _probe_indices(max_index: int) -> List[Dict[str, object]]:
    """没 ffmpeg 时兜底：逐个 index 试着打开，能开就算一个。

    DSHOW 打不开的再试 MSMF —— 少数只注册了 Media Foundation 的设备
    （部分新笔记本的 IR 摄像头、虚拟摄像头）在 DSHOW 下是空的，
    但对 MSMF 完全正常。返回的 backend 会一路带到采集线程。
    """
    try:
        import cv2
    except Exception:                                     # noqa: BLE001
        return []
    found: List[Dict[str, object]] = []
    for index in range(max(0, max_index)):
        for backend, name in ((cv2.CAP_DSHOW, 'dshow'), (cv2.CAP_MSMF, 'msmf')):
            cap = cv2.VideoCapture(index, backend)
            opened = cap.isOpened()
            cap.release()
            if opened:
                found.append({'index': index, 'backend': name})
                break
    return found


def _pnp_camera_names(timeout: float = 8.0) -> List[str]:
    """[已弃用] 从设备管理器借名字。

    实测在受限环境里被拦（禁止从进程里拉起 PowerShell），而且中文名的
    编码在不同系统上不稳定，拿不到就退化成「摄像头 N」，不值得依赖。
    保留函数只为兼容旧调用，正常路径不会走到。
    """
    return []


def list_cameras(max_index: int = 8, probe: bool = True,
                 use_cache: bool = True) -> List[Dict[str, object]]:
    """列出可用摄像头。

    返回 ``[{'index': 0, 'name': '4K AutoFocus Webcam', 'probed': False}, ...]``

    * ``name`` 为空字符串表示只探到序号、拿不到名字；
    * ``probed=True`` 表示这一条是逐 index 探测出来的（没装 ffmpeg）。
    """
    now = time.time()
    if use_cache and _cache['items'] and now - float(_cache['at']) < _CACHE_TTL:
        return list(_cache['items'])                     # type: ignore[arg-type]

    names = _names_from_ffmpeg(find_ffmpeg())
    items: List[Dict[str, object]] = [
        {'index': i, 'name': name, 'probed': False, 'backend': 'dshow'}
        for i, name in enumerate(names)]

    if not items and probe:
        # ffmpeg 不可用 / 列不出设备时的兜底：逐 index 探测（DSHOW 优先，再 MSMF），
        # 名字从设备管理器借用（数量对得上才按位对应）
        probed = _probe_indices(max_index)
        sys_names = _pnp_camera_names() if probed else []
        for pos, hit in enumerate(probed):
            items.append({'index': int(hit['index']),
                          'name': sys_names[pos] if pos < len(sys_names) else '',
                          'probed': True,
                          'backend': str(hit['backend'])})

    _cache['at'] = now
    _cache['items'] = list(items)
    return items


def clear_cache() -> None:
    _cache['at'] = 0.0
    _cache['items'] = []


def display_name(item: Dict[str, object]) -> str:
    """下拉框里显示的文字：'0 · 4K AutoFocus Webcam'。"""
    index = item.get('index', 0)
    name = str(item.get('name') or '').strip()
    if not name:
        name = '摄像头 {}（探测）'.format(index) if item.get('probed') else '摄像头 {}'.format(index)
    return '{} · {}'.format(index, name)


def probe_resolutions(device: str, timeout: float = 12.0) -> List[Dict[str, object]]:
    """问这台摄像头**实际支持**哪些分辨率与帧率。

    界面原来写死 640×480 / 1280×720 / 1920×1080 三档，选了设备不支持的那档
    ffmpeg 只会报 "Could not set video options"。这里按设备真实能力列，
    列表里出现的就是能用的。

    返回（按像素数降序）：[{'width': 1280, 'height': 720, 'fps': 30.0, 'pix_fmt': 'yuyv422'}]
    找不到 ffmpeg / 设备被占用时返回空列表，调用方退回固定表。
    """
    import re

    ffmpeg = find_ffmpeg()
    if not ffmpeg or not device:
        return []
    try:
        out = subprocess.run([ffmpeg, '-hide_banner', '-list_options', 'true',
                              '-f', 'dshow', '-i', 'video={}'.format(device)],
                             capture_output=True, text=True, timeout=timeout,
                             encoding='utf-8', errors='replace').stderr or ''
    except Exception:                                     # noqa: BLE001
        return []

    pattern = re.compile(
        r'pixel_format=(\w+)\s+min s=(\d+)x(\d+) fps=([\d.]+)\s+'
        r'max s=(\d+)x(\d+) fps=([\d.]+)')
    modes: Dict[tuple, tuple] = {}
    for match in pattern.finditer(out):
        pix, w1, h1, f1, w2, h2, f2 = match.groups()
        for w, h, fps in ((w1, h1, f1), (w2, h2, f2)):
            key = (int(w), int(h))
            value = (float(fps), pix)
            if key not in modes or value[0] > modes[key][0]:
                modes[key] = value

    items = [{'width': w, 'height': h, 'fps': v[0], 'pix_fmt': v[1]}
             for (w, h), v in modes.items()]
    items.sort(key=lambda item: int(item['width']) * int(item['height']), reverse=True)
    return items


# 放在下拉里的标准档位（大 → 小）。960×540 / 848×480 / 352×288 这类中间产物
# 不列：采集页要的是"能用的几档"，不是设备能力清单。
STANDARD_SIZES = ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720))


def recommend_mode(modes: List[Dict[str, object]], min_fps: float = 15.0):
    """设备能跑到的最优一档：像素最多且帧率 ≥ min_fps（低帧率撑不住哈欠检测）。"""
    usable = [m for m in (modes or []) if float(m.get('fps') or 0) >= min_fps]
    if not usable:
        usable = list(modes or [])
    if not usable:
        return None
    return max(usable, key=lambda m: int(m['width']) * int(m['height']))


# 探测结果缓存：default_camera_config 每次启动都要问一遍，
# ffmpeg 一次 0.3~1 秒，不缓存会让"点开始采集"明显卡一下。
_SIZE_CACHE: Dict[str, tuple] = {}
_SIZE_CACHE_TTL = 300.0


def probe_resolutions_cached(device: str, ttl: float = _SIZE_CACHE_TTL):
    """带缓存的 probe_resolutions（同一台设备 5 分钟内不重复问）。"""
    import time as _time
    now = _time.time()
    hit = _SIZE_CACHE.get(device)
    if hit and now - hit[1] < ttl:
        return hit[0]
    modes = probe_resolutions(device)
    _SIZE_CACHE[device] = (modes, now)
    return modes


def best_size_for(device: str, want: tuple, modes=None) -> tuple:
    """这台设备不支持 want 时，换成**面积最接近**的可用档。

    为什么要换：分辨率写死在 config 里，换一台摄像头就可能开不了
    （报 Could not set video options），而用户此时还没进摄像头页、看不到下拉。
    这里在启动前按设备真实能力校正一次，采集参数永远落在它能用的档上。

    探测失败（ffmpeg 不在 / 设备被占用）就原样返回，让上层去报真实错误。
    """
    try:
        if not device:
            return want
        modes = modes if modes is not None else probe_resolutions_cached(device)
        if not modes:
            return want
        sizes = [(int(m['width']), int(m['height'])) for m in modes]
        if tuple(want) in sizes:
            return tuple(want)
        target = int(want[0]) * int(want[1])
        return min(sizes, key=lambda s: abs(s[0] * s[1] - target))
    except Exception:                                     # noqa: BLE001
        return want


def pick_display_modes(modes: List[Dict[str, object]], keep=None,
                       min_fps: float = 15.0, limit: int = 4) -> List[Dict[str, object]]:
    """探测结果 → 下拉里真正要显示的几档。

    与 eye_tool 那版不同：这里**必须保留当前档**（keep）。采集页默认 640×480
    是有意的——帧小、一场 100 分钟的图少一半；不能因为探测到 720p 就自动升上去。

    规则：最高档 + 标准档（4K/1440p/1080p/720p）+ 当前档，最多 limit 项。
    """
    usable = [m for m in (modes or []) if float(m.get('fps') or 0) >= min_fps]
    if not usable:
        usable = list(modes or [])
    if not usable:
        return []

    picked = {}
    best = recommend_mode(usable, min_fps=0)
    if best:
        picked[(int(best['width']), int(best['height']))] = best
    wanted = set(STANDARD_SIZES)
    if keep:
        try:
            wanted.add((int(keep[0]), int(keep[1])))
        except (TypeError, ValueError, IndexError):
            pass
    for size in wanted:
        for mode in usable:
            if (int(mode['width']), int(mode['height'])) == size:
                picked[size] = mode
                break

    out = sorted(picked.values(),
                 key=lambda m: int(m['width']) * int(m['height']), reverse=True)
    if keep and len(out) > limit:
        target = None
        try:
            target = (int(keep[0]), int(keep[1]))
        except (TypeError, ValueError, IndexError):
            target = None
        if target and all((int(m['width']), int(m['height'])) != target for m in out[:limit]):
            for mode in out[limit:]:
                if (int(mode['width']), int(mode['height'])) == target:
                    out = out[:limit - 1] + [mode]
                    break
    return out[:limit]



def backend_of(items: List[Dict[str, object]], index: int, default: str = 'dshow') -> str:
    """这台设备是用哪个后端探到的：dshow / msmf。

    只注册 Media Foundation 的设备（部分新笔记本的 IR 摄像头）用 DSHOW 打不开，
    采集时必须换成 msmf，否则界面上看着"选到了但没画面"。
    """
    for item in items:
        if int(item['index']) == int(index):              # type: ignore[arg-type]
            return str(item.get('backend') or default)
    return default


def resolve_index(items: List[Dict[str, object]], wanted_index: Optional[int] = None,
                  wanted_name: str = '') -> int:
    """在一份枚举结果里挑出该选哪个 index。

    优先按名字匹配（插拔后序号会漂，名字不会），其次按序号，最后取第一个。
    """
    if wanted_name:
        for item in items:
            if str(item.get('name') or '') == wanted_name:
                return int(item['index'])                # type: ignore[arg-type]
    if wanted_index is not None:
        for item in items:
            if int(item['index']) == int(wanted_index):  # type: ignore[arg-type]
                return int(wanted_index)
    if items:
        return int(items[0]['index'])                    # type: ignore[arg-type]
    return int(wanted_index or 0)


# ---------------------------------------------------------------- 偏好读写
def load_choice() -> Dict[str, object]:
    """读上次选的摄像头：{'index': 0, 'name': '...'}；没有/坏了返回空字典。"""
    try:
        with open(PREFS_PATH, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return {'index': int(data.get('index', 0) or 0),
                    'name': str(data.get('name') or '')}
    except Exception:                                     # noqa: BLE001 - 读不到就用默认
        pass
    return {}


def save_choice(index: int, name: str = '') -> None:
    """记住这次的选择。写不进去也不能影响采集，所以异常一律吞掉。"""
    try:
        os.makedirs(os.path.dirname(PREFS_PATH), exist_ok=True)
        with open(PREFS_PATH, 'w', encoding='utf-8') as fh:
            json.dump({'index': int(index), 'name': str(name or '')}, fh,
                      ensure_ascii=False, indent=2)
    except Exception:                                     # noqa: BLE001
        pass


if __name__ == '__main__':
    """自检：python -m devices.camera_devices

    现场「搜不到摄像头」时先跑这个，能分清是哪一层出的问题：
      * ffmpeg 不存在 / 版本太老   → 名字列不出来，只能拿到「摄像头 N」
      * 一个都没有                → 设备没被系统识别（看设备管理器）或被独占
      * 有设备但打不开            → 隐私设置 / 驱动 / USB 供电
    """
    _ff = find_ffmpeg()
    print('ffmpeg     :', _ff or '（找不到，只能靠逐个序号探测）')
    print('偏好记录   :', load_choice() or '（未设置）')
    print('枚举结果   :')
    _items = list_cameras(use_cache=False)
    if not _items:
        print('   （一个都没有）')
        print('   排查：① 设备管理器 → 照相机，看设备是否「正常」；')
        print('        ② Windows 设置 → 隐私和安全性 → 相机，确认允许桌面应用访问；')
        print('        ③ 关掉相机 App / 会议软件 / 其它眼动工具实例后重试。')
    for _item in _items:
        print('   {}  [{}]'.format(display_name(_item), _item.get('backend')))
    print('\n提示：如果设备管理器里明明有这台、这里却没有，多半是 ffmpeg 版本太老')
    print('      （新版 ffmpeg 才认某些 USB 摄像头），换 gyan.dev 的 essentials 版即可。')
