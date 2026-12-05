"""Final physiological classifier. One SessionScorer per subject and acquisition."""
from collections import deque
from functools import lru_cache
from pathlib import Path

import numpy as np

from core.paths import resource

MODEL_FILE = "全数据_生理模型.joblib"
CHANNELS = ("ear", "mouth", "pupil", "eda", "hr")
LABELS = ("清醒", "中度疲劳", "重度疲劳")
BASELINE_SECONDS = 300
WINDOW = 180
FEATURES = tuple(f"{ch}_{stat}" for ch in CHANNELS for stat in ("median", "late_minus_early"))
GROUP_NAMES = ("人脸", "眼动", "生理")


def groups(valid):
    return (bool(valid[0] and valid[1]), bool(valid[2]), bool(valid[3] or valid[4]))


def decide(prob, threshold):
    return (1 if prob[1] >= prob[2] else 2) if prob[1] + prob[2] > threshold else 0


@lru_cache(maxsize=1)
def load_model():
    import joblib
    from sklearn import __version__

    path = Path(resource("models", MODEL_FILE))
    bundle = joblib.load(path)
    if (bundle["model_name"] != "生理模型" or tuple(bundle["feature_names"]) != FEATURES
            or set(bundle["pipeline"].classes_) != {0, 1, 2}
            or not 0 <= bundle["threshold"] <= 1 or not bundle["requires_personal_calibration"]):
        raise ValueError("模型文件与五通道个人校准模型不匹配")
    if __version__ != bundle["sklearn_version"]:
        raise ValueError(f"该模型需要 scikit-learn {bundle['sklearn_version']}，当前为 {__version__}")
    return bundle


def predict_window(z, model):
    """Input is an already calibrated 180 x 5 grid, missing seconds = NaN."""
    import pandas as pd

    z = np.asarray(z, dtype=float)
    if z.shape != (WINDOW, len(CHANNELS)):
        raise ValueError("模型需要 180 秒 × 5 通道")
    valid = np.isfinite(z)
    enough = valid.sum(axis=0) >= 144
    available = groups(enough)
    if sum(available) < 2:
        return available, None
    features = []
    for i in range(len(CHANNELS)):
        col = z[:, i]
        first, last = col[:60][valid[:60, i]], col[-60:][valid[-60:, i]]
        features.extend((np.median(col[valid[:, i]]) if enough[i] else np.nan,
                         np.median(last) - np.median(first) if min(len(first), len(last)) >= 48 else np.nan))
    pipeline = model["pipeline"]
    values = pd.DataFrame([features], columns=FEATURES)
    prob = pipeline.predict_proba(values)[0]
    return available, [float(prob[list(pipeline.classes_).index(i)]) for i in range(3)]


class SessionScorer:
    def __init__(self, model, name):
        self.model = model
        self.name = name
        self.start = None
        self.previous = None
        self.reference = []
        self.window = deque(maxlen=WINDOW)
        self.center = np.full(len(CHANNELS), np.nan)
        self.scale = self.center.copy()
        self.counts = np.zeros(len(CHANNELS), dtype=int)

    def _freeze(self):
        data = np.asarray(self.reference)
        for i in range(len(CHANNELS)):
            values = data[:, i][np.isfinite(data[:, i])]
            self.counts[i] = len(values)
            if len(values) < 180:
                continue
            center = np.median(values)
            scale = 1.4826 * np.median(abs(values - center))
            if scale <= 1e-12:
                scale = values.std(ddof=1)
            if scale > 1e-12:
                self.center[i], self.scale[i] = center, scale
        self.reference.clear()

    def step(self, second, values):
        if self.start is None:
            self.start = second
        if self.previous is not None and second != self.previous + 1:
            raise ValueError("逐秒时间轴必须连续；缺秒应传入空值")
        self.previous = second
        t = int(second - self.start)
        row = dict(session=self.name, t=t, second=second, window_start=None, window_end=None,
                   status="", modalities="", score=None, level=None, label=None,
                   p_clear=None, p_moderate=None, p_severe=None, threshold=float(self.model["threshold"]))
        if t < BASELINE_SECONDS:
            self.reference.append(values)
            row["status"] = f"个人基线采集中 {t+1}/300 秒"
            if t + 1 == BASELINE_SECONDS:
                self._freeze()
            return row
        self.window.append((np.asarray(values) - self.center) / self.scale)
        if sum(groups(np.isfinite(self.scale))) < 2:
            missing = [ch + (f" {n}/180秒" if n < 180 else " 恒定")
                       for ch, n, scale in zip(CHANNELS, self.counts, self.scale) if not np.isfinite(scale)]
            row["status"] = "起始5分钟基线不足：" + "、".join(missing)
            return row
        if len(self.window) < WINDOW:
            row["status"] = f"预测窗口积累中 {len(self.window)}/180 秒"
            return row
        row.update(window_start=t+1-WINDOW, window_end=t+1)
        available, prob = predict_window(self.window, self.model)
        row["modalities"] = "、".join(name for name, ok in zip(GROUP_NAMES, available) if ok)
        if prob is None:
            row["status"] = "当前窗口有效模态不足（需要两组）"
        else:
            level = decide(prob, row["threshold"])
            row.update(status="已预测", p_clear=prob[0], p_moderate=prob[1], p_severe=prob[2],
                       score=100 * (prob[1] + prob[2]), level=level, label=LABELS[level])
        return row

