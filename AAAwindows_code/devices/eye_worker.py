# -*- coding: utf-8 -*-
"""眼动分析后台线程：从摄像头帧里算瞳孔直径、眨眼频率、眼睑开合比。

线程模型与 `vision/yawn_monitor.py` 一致（这也是本项目所有推理线程的约定）：

    摄像头采集线程（15fps，JPEG 入库）
        └─ CameraService.latest_frame() → (jpeg, index, stamp)
              └─ EyeWorker 线程（默认 10Hz）
                    imdecode → EyePipeline（SCRFD 人脸 + FaceMesh 虹膜）
                        ├─ storage.insert('eye_data', {...}, ts)   入库
                        └─ EyeSnapshot（加锁）←── GUI 每秒读一次

三条规矩（照抄哈欠线程的注释，都是踩过的坑）：
  * 线程里**不出现任何 Qt 对象**（跨线程碰控件会崩）；
  * 推理慢于采集没关系，永远只取"最新一帧"，旧帧自然被丢弃；
  * 推理出错不打断采集，写进 `EyeSnapshot.error` 让界面显示。

算法直接复用 `eye_tool/eyetool/`，不复制一份——那边的管线已经调好了：
虹膜锚定测瞳（`瞳孔mm = 瞳孔px × 11.7 / 虹膜px`，实测波动 0.8%）、
相对本人基线的开合比判眨眼。两边算法一旦分叉，读数就对不上。
"""
from __future__ import annotations

import os
import queue
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

# eye_tool 与 AAAwindows_code 同级，直接加进 sys.path 复用它的算法。
# 注意必须在 import 之前把路径定好：mediapipe 在中文路径下会报
# "path does not exist"，eye_tool/eyetool/iris_pupil.py 里用目录连接解决了，
# 而它的处理依赖"先确定 sys.path、再 import"这个顺序。
_HERE = os.path.dirname(os.path.abspath(__file__))          # AAAwindows_code/devices
_ROOT = os.path.dirname(_HERE)                              # AAAwindows_code
_WORKSPACE = os.path.dirname(_ROOT)                         # 试飞院二期
_EYE_TOOL = os.path.join(_WORKSPACE, 'eye_tool')


def _ensure_eye_tool() -> None:
    """让 `import eyetool` 可用：开发态走 ../eye_tool，打包态由 PyInstaller 直接提供。"""
    try:
        import eyetool                                       # noqa: F401
        return
    except Exception:                                        # noqa: BLE001
        pass
    if os.path.isdir(_EYE_TOOL) and _EYE_TOOL not in sys.path:
        sys.path.insert(0, _EYE_TOOL)


_ensure_eye_tool()


@dataclass
class EyeSnapshot:
    """给界面读的一次快照（纯数据）。"""

    running: bool = False
    loading: bool = False
    fps: float = 0.0
    face_ok: bool = False
    pupil_mm: float = float('nan')
    baseline_mm: float = float('nan')
    delta_pct: float = float('nan')
    open_ratio: float = float('nan')
    closed: bool = False
    blinks: int = 0
    bpm: float = float('nan')
    frames: int = 0
    last_ms: float = 0.0                 # 最近一帧的算法耗时
    error: str = ''
    provider: str = ''
    updated_at: float = 0.0


class EyeWorker(threading.Thread):
    """摄像头帧 → 眼动指标。daemon 线程，随采集启停。"""

    def __init__(self, camera, sink=None, table: str = 'face_metrics',
                 interval: float = 0.1, provider: str = 'auto',
                 pipe=None) -> None:
        """camera  : CameraService（取 latest_frame）
        sink     : sink(payload: dict, ts: str)，由调用方决定怎么落库。
                   主程序传的是 writer.submit 包一层——所有写库都走单线程队列，
                   否则眼动线程和摄像头写索引线程会抢同一个 SQLite（实测报
                   "database is locked"）。
        pipe     : 复用上一轮的 EyePipeline（调用方保留实例）。给了就只 reset
                   状态、不再重建模型：onnxruntime + CUDA 每重建一次，
                   进程线程 +16、内存 +17 MB，而 gc 回收不掉，反复启停会一直涨。
        """
        super().__init__(name='eye-worker', daemon=True)
        self.camera = camera
        self.sink = sink
        self.table = table
        self.interval = max(0.02, float(interval))
        self.provider = provider
        self._shared_pipe = pipe

        self._lock = threading.Lock()
        self._pending: queue.Queue = queue.Queue(maxsize=1)   # 只留最新一帧
        # 注意不能叫 _stop：threading.Thread 内部有同名方法，覆盖后 join() 会报
        # "TypeError: 'Event' object is not callable"
        self._stop_event = threading.Event()
        self._snap = EyeSnapshot(loading=True)
        self.pipe = None
        self._last_index = -1
        self._t0 = None                      # 首帧的绝对时间，作为管线的时间零点
        self._error_printed = False

    # ------------------------------------------------------------------ 状态
    def snapshot(self) -> EyeSnapshot:
        with self._lock:
            return EyeSnapshot(**self._snap.__dict__)

    def _update(self, **kw) -> None:
        with self._lock:
            for key, value in kw.items():
                if hasattr(self._snap, key):
                    setattr(self._snap, key, value)
            self._snap.updated_at = time.time()

    # ------------------------------------------------------------------ 生命周期
    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=timeout)

    def run(self) -> None:
        started = time.perf_counter()
        try:
            if self._shared_pipe is not None:
                # 复用上一场的管线：只清状态，不重新加载模型（见 __init__ 注释）
                self._shared_pipe.reset()
                self.pipe = self._shared_pipe
                self._update(provider=str(getattr(self.pipe.detector,
                                                  'active_provider', '')))
                print('[眼动] 复用已加载的模型（省掉一次重建）', flush=True)
            else:
                self._build_pipeline()
        except Exception as exc:                          # noqa: BLE001
            msg = self._explain(exc)
            self._update(loading=False, running=False, error=msg)
            print('[眼动] 模型加载失败：{}'.format(msg), flush=True)
            return
        print('[眼动] 模型就绪：provider=%s，耗时 %.1fs' % (
            self._snap.provider, time.perf_counter() - started), flush=True)

        self._update(loading=False, running=True)
        # 试过把线程降到 BELOW_NORMAL：结果推理被饿，单帧从 6.8ms 涨到 36ms，
        # 总帧率反而没提升。保持默认优先级。
        n = 0
        t0 = time.perf_counter()
        # 队列驱动：摄像头出帧直接 push 进来，这里阻塞等，零轮询。
        # 之前用「定时去取 latest_frame」在 Windows 上会踩 sleep 粒度（15.6ms），
        # 15fps 的摄像头只能处理到 7~9Hz；改成队列后能做到和帧率一致。
        while not self._stop_event.is_set():
            try:
                item = self._pending.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if self._tick(item):
                    n += 1
                    self._update(fps=n / max(1e-6, time.perf_counter() - t0))
            except Exception as exc:                      # noqa: BLE001
                self._update(error=self._explain(exc))
                if not self._error_printed:
                    print('[眼动] 推理异常：{!r}'.format(exc), flush=True)
                    self._error_printed = True
        self._update(running=False)

    def _build_pipeline(self) -> None:
        from eyetool.params import Params
        from eyetool.pipeline import EyePipeline

        params = Params()
        params.detect.provider = self.provider
        params = params.resolve_paths(_EYE_TOOL)
        # 模型走主程序自己的资源目录：源码运行时是 AAAwindows_code/models/，
        # 打包后是 _MEIPASS/models/。不指定的话 eye_tool 只会去 ../eye_tool/models
        # 找，打包环境下那个目录不存在。
        try:
            from core.paths import resource
            model = resource('models', 'det_500m.onnx')
            if os.path.isfile(model):
                params.detect.face_model = model
        except Exception:                                 # noqa: BLE001
            pass
        # 这里必须**保留**哈欠子系统：MAR（内唇开合比）是挂在它下面的，
        # 关掉之后 res 里就没有 mouth_mar，模型的人脸组（ear+mouth）永远凑不齐。
        # 代价是多加载一份 9.4 MB 模型、每 0.15 秒一次推理；
        # 主程序 vision/ 那套哈欠判定仍在跑，两者互不影响，只是各算各的。
        params.yawn.enabled = True
        full_frame = not os.path.isfile(params.detect.face_model or '')
        self.pipe = EyePipeline(params, full_frame_iris=full_frame)
        provider = 'MediaPipe FaceMesh' if full_frame else getattr(self.pipe.detector, 'active_provider', '')
        self._update(provider=str(provider))

    @staticmethod
    def _explain(exc: Exception) -> str:
        text = str(exc).strip() or exc.__class__.__name__
        low = text.lower()
        if 'mediapipe' in low or 'face_mesh' in low or 'facemesh' in low:
            return ('mediapipe 不可用：{}。安装方式：'
                    'pip install mediapipe==0.10.14'.format(text[:160]))
        if 'det_500m' in low or 'no such file' in low or 'cannot find' in low:
            return ('人脸模型缺失：{}。放到 AAAwindows_code/models/det_500m.onnx '
                    '或 eye_tool/models/'.format(text[:160]))
        return text[:200]

    # ------------------------------------------------------------------ 供摄像头调用
    def push(self, jpeg: bytes, width: int = 0, height: int = 0,
             index: int = 0, stamp: Any = None) -> None:
        """摄像头每帧往这里推一次（挂 CameraService 的 frame_hook）。

        只保留最新一帧：处理慢于采集时丢掉旧帧，绝不排队积压。
        队列容量 1 + 非阻塞写入，调用方（摄像头线程）不会被拖住。
        """
        try:
            self._pending.get_nowait()          # 丢掉还没处理的旧帧
        except queue.Empty:
            pass
        try:
            self._pending.put_nowait((jpeg, int(index or 0), stamp))
        except queue.Full:
            pass

    # ------------------------------------------------------------------ 单帧
    def _tick(self, item) -> bool:
        import cv2
        import numpy as np

        jpeg, index, stamp = item
        if index and index == self._last_index:
            return False                                  # 没有新帧，省一次推理
        self._last_index = index

        frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            return False

        # 时间轴：整条管线用的是**相对开始的秒数**（从 0 起），因为眨眼频率按
        # "最近 60 秒事件数 / 实际时长" 算，喂绝对时间戳（1.7e9 秒）会让窗口全错。
        # 存储则用采集线程给的绝对时间字符串，保证与心电/手环同期。
        abs_t = _stamp_seconds(stamp)
        if self._t0 is None:
            self._t0 = abs_t
        started = time.perf_counter()
        res = self.pipe.process(frame, abs_t - self._t0)
        self._last_ms = (time.perf_counter() - started) * 1000.0

        with self._lock:
            self._snap.face_ok = bool(res.get('face_ok'))
            self._snap.pupil_mm = float(res.get('d_mean', float('nan')))
            self._snap.baseline_mm = float(res.get('baseline', float('nan')))
            self._snap.delta_pct = float(res.get('delta_pct', float('nan')))
            self._snap.open_ratio = float(res.get('open_ratio', float('nan')))
            self._last_mar = float(res.get('mouth_mar', float('nan')))
            self._snap.closed = bool(res.get('closed'))
            self._snap.blinks = int(res.get('blinks') or 0)
            self._snap.bpm = float(res.get('bpm', float('nan')))
            self._snap.frames += 1
            self._snap.last_ms = float(getattr(self, '_last_ms', 0.0))
            self._snap.error = ''

        if self.sink is not None:
            # 与其它传感器同样两列结构：时间 + JSON。字段名与 eye_tool 的 CSV 对齐，
            # 分析脚本两边通用。时间直接用采集线程那串，不做二次换算。
            payload = {
                'pupil_mm': _round(self._snap.pupil_mm, 3),
                'pupil_base_mm': _round(self._snap.baseline_mm, 3),
                'pupil_delta_pct': _round(self._snap.delta_pct, 2),
                'open_ratio': _round(self._snap.open_ratio, 4),
                'mouth_mar': _round(getattr(self, '_last_mar', float('nan')), 4),
                'closed': int(self._snap.closed),
                'blinks': self._snap.blinks,
                'bpm': _round(self._snap.bpm, 2),
                'face_ok': int(self._snap.face_ok),
            }
            # The threshold-based camera fallback measures pixels; only iris fits give mm.
            payload['source'] = 'camera'
            payload['unit'] = res.get('unit', 'px')
            for side, key in (('left', 'L'), ('right', 'R')):
                eye = res.get('eyes', {}).get(key, {})
                payload[side + 'PupilDiameter'] = _round(eye.get('d_mm'), 3)
                payload[side + 'Confidence'] = _round(eye.get('conf'), 3) if eye.get('ok') else 0
            try:
                self.sink(payload, str(stamp) if stamp else _stamp_text(abs_t))
            except Exception as exc:                      # noqa: BLE001
                self._update(error='入库失败：{}'.format(str(exc)[:120]))
        return True


def _round(value: Any, nd: int) -> Optional[float]:
    import math
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return round(out, nd) if math.isfinite(out) else None


def _stamp_seconds(stamp: Any) -> float:
    """采集时间戳 → 秒（float）。它其实是字符串，不是数字。"""
    if isinstance(stamp, (int, float)):
        return float(stamp)
    text = str(stamp or '')
    try:
        from datetime import datetime
        return datetime.strptime(text[:26], '%Y-%m-%d %H:%M:%S.%f').timestamp()
    except Exception:                                     # noqa: BLE001
        return time.time()


def _stamp_text(ts: float) -> str:
    """与主程序其它表一致的时间文本（本地时间，微秒精度）。"""
    from datetime import datetime
    return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S.%f')
