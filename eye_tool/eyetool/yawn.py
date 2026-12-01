# -*- coding: utf-8 -*-
"""打哈欠检测：张嘴分类器 + 时序判定 + 嘴部可见性门控。

和主程序 `vision/` 里那套算法同源，但**自包含**——eye_tool 是独立分发包，
不能 import 主程序的模块，所以分类器与状态机都在这里重新实现一份。

三件事分开看：

1. **分类器**（MouthClassifier）
   模型 `models/yawn_model_80.onnx`（HippoYD，Apache-2.0，YawDD 数据集训练）。
   输入是**整张脸**灰度 100×100，不是嘴部小块——这个口径改了分布就变，别动。
   输出 0~1 的张嘴概率。

2. **时序判定**（YawnDetector）
   单帧张嘴不算哈欠：说话、张嘴呼吸全会命中。规则是「连续张嘴 ≥1.5 秒」+ 冷却，
   中间允许 0.3 秒的概率跌落（模型抖动），超过就算打断重新计时。

3. **门控**（mouth_visible）
   低头时脸框会框进头发、衣领，模型把深色横带当成张开的嘴（主程序实测：
   整脸框 59% 的帧 ≥0.5、最长连续 10.4 秒）。所以先判「嘴到底看不看得见」，
   看不见就报 mouth_hidden，不给概率也不计数。
   eye_tool 有 478 点关键点，能直接算 MAR，比主程序当年用 5 点粗判准得多。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

import cv2
import numpy as np

# FaceMesh 的嘴部点（与 iris_pupil.py 同一套索引约定）
MOUTH_LEFT = 61          # 左嘴角
MOUTH_RIGHT = 291        # 右嘴角
LIP_UPPER = 13           # 上唇内中点
LIP_LOWER = 14           # 下唇内中点

STATE_NO_FACE = 'no_face'
STATE_NORMAL = 'normal'
STATE_OPEN = 'open'
STATE_YAWNING = 'yawning'
STATE_HIDDEN = 'mouth_hidden'

STATE_TEXT = {
    STATE_NO_FACE: '无人脸',
    STATE_NORMAL: '正常',
    STATE_OPEN: '张嘴中',
    STATE_YAWNING: '打哈欠',
    STATE_HIDDEN: '低头·嘴不可见',
}


@dataclass
class YawnParams:
    model_path: str = ''
    enabled: bool = True
    # 0.30 是主程序用本地素材标定过的值：一段 69 秒实测里，阈值 0.5 时
    # ≥阈值只占 6.5%、最长连续 1.0 秒，判不出哈欠；0.30 时占 11.4%、最长 2.67 秒。
    # 换人换机位要重新标定。
    threshold: float = 0.30
    min_sec: float = 1.5          # 连续张嘴多久算一次哈欠
    cooldown_sec: float = 5.0     # 一次哈欠后的冷却
    dip_grace: float = 0.3        # 概率短暂跌落多久内不打断计时
    no_face_sec: float = 1.0      # 连续多久没人脸才切「无脸」态
    interval: float = 0.15        # 推理间隔（秒），约 6~7 Hz
    mar_open: float = 0.35        # MAR 超过它算"嘴是张着的"（仅用于展示，不参与计数）
    mouth_low_ratio: float = 0.95  # 嘴角超出脸框高度的这个比例 → 判低头
    providers: object = None      # 由 resolve_paths 填成 onnxruntime provider 列表


class MouthClassifier:
    """整脸 → 张嘴概率。优先 cv2.dnn（轻），失败退 onnxruntime。"""

    def __init__(self, model_path: str, providers=None):
        self.model_path = model_path
        self._providers = providers
        self._net = None
        self._session = None
        self._input_name = ''
        self._output_name = ''
        self.engine = ''
        self.last_ms = 0.0

    def load(self) -> 'MouthClassifier':
        if self._net is not None or self._session is not None:
            return self
        if not os.path.isfile(self.model_path):
            raise RuntimeError('缺少张嘴模型：{}'.format(self.model_path))

        # cv2.dnn 更轻（不额外加载一套原生库）；OpenCV 4.10+ 解析这个 Keras 导出
        # 的 ONNX 可能报 unsupported op，那就退到 onnxruntime（eye_tool 本来就在用）
        try:
            self._net = cv2.dnn.readNetFromONNX(self.model_path)
            self.engine = 'cv2.dnn'
            return self
        except Exception:                                   # noqa: BLE001
            self._net = None
        import onnxruntime as ort
        options = ort.SessionOptions()
        options.log_severity_level = 3
        self._session = ort.InferenceSession(
            self.model_path, sess_options=options,
            providers=self._providers or ['CPUExecutionProvider'])
        self._input_name = self._session.get_inputs()[0].name
        self._output_name = self._session.get_outputs()[0].name
        self.engine = 'onnxruntime'
        return self

    @staticmethod
    def preprocess(face_bgr: np.ndarray) -> np.ndarray:
        """人脸 ROI → (1,100,100,1) float32。逐行对齐上游脚本，别改。

        插值用默认的 INTER_LINEAR（不要换成 INTER_AREA）：主程序那份实现就是
        cv2.resize 的默认值，两边必须逐位一致，否则同一张脸会给出不同概率。
        """
        gray = cv2.cvtColor(face_bgr, cv2.COLOR_BGR2GRAY) if face_bgr.ndim == 3 else face_bgr
        if gray.shape[1] != 100 or gray.shape[0] != 100:
            gray = cv2.resize(gray, (100, 100))
        return (gray[:, :, np.newaxis].astype(np.float32) / 255.0)[None, ...]

    def predict(self, face_bgr: np.ndarray) -> float:
        import time
        if self._net is None and self._session is None:
            self.load()
        blob = self.preprocess(face_bgr)
        t0 = time.perf_counter()
        if self._net is not None:
            self._net.setInput(blob)
            prob = float(np.asarray(self._net.forward()).reshape(-1)[0])
        else:
            out = self._session.run([self._output_name], {self._input_name: blob})[0]
            prob = float(np.asarray(out).reshape(-1)[0])
        self.last_ms = (time.perf_counter() - t0) * 1000.0
        return prob


class YawnDetector:
    """概率序列 → 哈欠事件。纯状态机，不依赖模型，方便单测。"""

    def __init__(self, params: YawnParams):
        self.p = params
        self.count = 0
        self.state = STATE_NO_FACE
        self.mouth_prob = float('nan')
        self._open_since: Optional[float] = None
        self._last_above: float = 0.0
        self._no_face_since: Optional[float] = None
        self._cooldown_until: float = 0.0
        self.last_event: Optional[dict] = None

    def update(self, t: float, prob: Optional[float], visible: bool = True) -> dict:
        """喂一次判定结果，返回当前状态。

        prob=None 表示这一轮没有可用的人脸（不是概率 0）；
        visible=False 表示脸在、但嘴被遮住（低头/侧脸/太远）。
        """
        if not visible:
            self._open_since = None
            self.state = STATE_HIDDEN
            self.mouth_prob = float('nan')
            return self._snapshot()

        if prob is None or not np.isfinite(prob):
            if self._no_face_since is None:
                self._no_face_since = t
            self._open_since = None
            self.mouth_prob = float('nan')
            self.state = (STATE_NO_FACE if t - self._no_face_since >= self.p.no_face_sec
                          else self.state)
            return self._snapshot()

        self._no_face_since = None
        self.mouth_prob = float(prob)

        if t < self._cooldown_until:
            self.state = STATE_YAWNING if prob >= self.p.threshold else STATE_NORMAL
            return self._snapshot()

        if prob >= self.p.threshold:
            self._last_above = t
            if self._open_since is None:
                self._open_since = t
            held = t - self._open_since
            if held >= self.p.min_sec:
                self.count += 1
                self._cooldown_until = t + self.p.cooldown_sec
                self.last_event = {'time': t, 'duration': held, 'prob': float(prob)}
                self._open_since = None
                self.state = STATE_YAWNING
            else:
                self.state = STATE_OPEN
            return self._snapshot()

        # 概率掉到阈值以下：dip_grace 内当作没掉（吸收模型抖动）
        if self._open_since is not None and (t - self._last_above) <= self.p.dip_grace:
            self.state = STATE_OPEN
            return self._snapshot()
        self._open_since = None
        self.state = STATE_NORMAL
        return self._snapshot()

    def _snapshot(self) -> dict:
        return {'state': self.state, 'count': self.count,
                'prob': self.mouth_prob, 'event': self.last_event}


def mouth_geometry(landmarks, face_box) -> dict:
    """从 FaceMesh 的 478 点里算嘴部几何与可见性。

    landmarks: (478, 2) 原图坐标；face_box: (x1, y1, x2, y2)。
    返回 {'visible': bool, 'mar': float, 'ratio_y': float, 'reason': str}。

    MAR（上下唇距 / 嘴角距）用来判断"嘴是不是张着"，但**不参与哈欠计数**
    ——说话时 MAR 也会上去，最终仍以模型概率 + 持续时间为准。
    """
    out = {'visible': False, 'mar': 0.0, 'ratio_y': 1.0, 'reason': ''}
    if landmarks is None or len(landmarks) < 300 or face_box is None:
        out['reason'] = 'no_landmarks'
        # 没有关键点时不做门控：交给上层用 5 点粗判或直接放行
        out['visible'] = True
        return out

    left = landmarks[MOUTH_LEFT]
    right = landmarks[MOUTH_RIGHT]
    upper = landmarks[LIP_UPPER]
    lower = landmarks[LIP_LOWER]

    width = float(np.linalg.norm(right - left))
    if width < 2.0:
        out['reason'] = 'too_small'
        return out
    mar = float(np.linalg.norm(lower - upper) / width)

    x1, y1, x2, y2 = [float(v) for v in face_box]
    box_h = max(1.0, y2 - y1)
    # 嘴角相对脸框的高度比：低头时嘴会贴近框底甚至出框
    ratio_y = float(((left[1] + right[1]) / 2.0 - y1) / box_h)
    inside = (x1 - 0.1 * (x2 - x1) <= left[0] <= x2 + 0.1 * (x2 - x1)
              and x1 - 0.1 * (x2 - x1) <= right[0] <= x2 + 0.1 * (x2 - x1))

    out.update(mar=mar, ratio_y=ratio_y)
    if not inside:
        out['reason'] = 'out_of_box'
    elif ratio_y > 0.98:
        out['reason'] = 'mouth_below_box'
    else:
        out['visible'] = True
    return out
