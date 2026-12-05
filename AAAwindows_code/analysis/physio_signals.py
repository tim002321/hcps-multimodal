"""Timestamped packets to a causal 1 Hz grid, shared by live acquisition and raw files."""
import math
from collections import defaultdict, deque
from datetime import datetime
from statistics import median

import numpy as np
from scipy import signal

from analysis.physio_model import CHANNELS

NAN = float("nan")
ALIASES = (("ear", "ear_mean", "face_ear"), ("mouth", "mar_inner", "face_mar"),
           ("pupil", "pupil_mm"), ("eda", "eda_scl", "scl"), ("hr", "heart_rate"))
FLAGS = ("face_ok", "face_ok", "eye_ok", "eda_ok", "ecg_ok")
RANGES = ((0, .8), (0, 2), (1, 9), (0, float("inf")), (40, 180.2))


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else NAN
    except (TypeError, ValueError):
        return NAN


def stamp(value):
    n = number(value)
    if math.isfinite(n):
        return n
    return datetime.fromisoformat(str(value)).timestamp()


def good(value):
    return str(value).strip().lower() in ("true", "1", "1.0", "yes") or number(value) >= .5


def grid_values(row):
    result = []
    for channel, aliases, flag, (low, high) in zip(CHANNELS, ALIASES, FLAGS, RANGES):
        value = next((number(row[k]) for k in aliases if k in row), NAN)
        checks = [k for k in (flag, channel + "_valid", channel + "_coverage") if k in row]
        if channel in ("ear", "mouth") and "face_valid_frac" in row:
            checks.append("face_valid_frac")
        if channel == "pupil" and "pupil_valid_frac" in row:
            checks.append("pupil_valid_frac")
        if not low <= value <= high or any(not good(row[k]) for k in checks) or (channel == "eda" and value <= 0):
            value = NAN
        result.append(value)
    return result


def eye_values(row):
    if row.get("source") == "camera" and (row.get("unit") != "mm" or not good(row.get("face_ok"))
                                           or good(row.get("closed", 0))):
        return NAN
    if "leftPupilDiameter" in row or "rightPupilDiameter" in row:
        pupils = [number(row.get(side+"PupilDiameter")) for side in ("left", "right")]
        if all(1 <= x <= 9 for x in pupils) and all(good(row.get(s+"Confidence")) for s in ("left", "right")):
            return sum(pupils) / 2
        return NAN
    if row.get("unit", "mm") != "mm" or not good(row.get("face_ok", 1)) or good(row.get("closed", 0)):
        return NAN
    value = number(row.get("pupil_mm"))
    return value if 1 <= value <= 9 else NAN


def weighted_second(samples, sec, cap):
    if not samples:
        return NAN
    good_time = weighted = 0.
    ordered = sorted(samples, key=lambda item: item[0])
    for i, (when, val) in enumerate(ordered):
        end = ordered[i+1][0] if i+1 < len(ordered) else sec+1
        dt = min(end-when, cap)
        if math.isfinite(val):
            good_time += dt
            weighted += dt*val
    return weighted/good_time if good_time >= .5 else NAN


class RawReducer:
    """Consume timestamp buckets once. Missing packets are never carried into a new second."""
    def __init__(self):
        self.pending = defaultdict(list)
        self.ecg = deque(maxlen=10)
        self.eda_filter = signal.butter(3, .35, fs=1, output="sos")
        self.ecg_filter = signal.butter(3, [5, 35], fs=250, btype="bandpass", output="sos")
        self.eda_state = None
        self.eda_since = None

    def add(self, when, kind, payload):
        self.pending[math.floor(when)].append((when, kind, payload))

    def _heart_rate(self, sec, packets):
        self.ecg.append((sec, packets))
        if len(self.ecg) < 10 or not packets:
            return NAN
        all_packets = [p for _, block in self.ecg for p in block]
        times = np.array([p[0] for p in all_packets])
        if times.size < 2 or np.diff(times).max() >= 1 or times[0] > sec-8 or times[-1] < sec:
            return NAN
        values = np.asarray([x for _, seq in all_packets for x in seq], dtype=float)
        if not 2250 <= len(values) <= 2750 or not np.isfinite(values).all():
            return NAN
        filtered = signal.sosfiltfilt(self.ecg_filter, values)
        magnitude = abs(filtered)
        prominence = max(1., 3*np.median(abs(filtered-np.median(filtered))), .2*np.quantile(magnitude,.95))
        peaks = signal.find_peaks(magnitude, distance=75, prominence=prominence)[0]
        rr = np.diff(peaks)/250
        if len(rr) < 5:
            return NAN
        valid = (rr >= .333) & (rr <= 1.5) & (abs(rr-np.median(rr)) <= .2*np.median(rr))
        beats = [filtered[p-25:p+38] for p in peaks if p >= 25 and p+38 <= len(filtered)]
        if valid.mean() < .9 or len(beats) < 4:
            return NAN
        shapes = np.array(beats)
        shapes -= shapes.mean(axis=1, keepdims=True)
        shapes /= np.maximum(np.linalg.norm(shapes, axis=1, keepdims=True), 1e-12)
        template = np.median(shapes, axis=0)
        if np.median(shapes @ template)/max(np.linalg.norm(template),1e-12) < .8:
            return NAN
        return 60/np.median(rr[valid])

    def second(self, sec):
        ear, mouth, pupil, skin, ecg = [], [], [], [], []
        pupil_cap = .2
        for when, kind, payload in sorted(self.pending.pop(sec, []), key=lambda e: e[0]):
            if kind == "ecg":
                ecg.append((when, payload))
            elif kind == "eda":
                if payload:
                    skin.append(median(payload))
            elif kind == "eye":
                pupil.append((when, eye_values(payload)))
                if "leftPupilDiameter" in payload and payload.get("source") != "camera":
                    pupil_cap = .05
            if kind in ("face", "eye") and ("ear_mean" in payload or "mar_inner" in payload):
                a, b = grid_values(payload)[:2]
                if (payload.get("status", "ok") != "ok" or not good(payload.get("lm_valid", 1))
                        or not good(payload.get("face_conf", 1)) or good(payload.get("is_blurry", 0))
                        or number(payload.get("over_ratio", 0)) > .2 or number(payload.get("under_ratio", 0)) > .2):
                    a = b = NAN
                ear.append((when, a))
                mouth.append((when, b))
        eda = NAN
        value = median(skin) if skin else NAN
        if math.isfinite(value) and value > 0:
            if self.eda_state is None:
                self.eda_state = signal.sosfilt_zi(self.eda_filter)*value
                self.eda_since = sec
            out, self.eda_state = signal.sosfilt(self.eda_filter, [value], zi=self.eda_state)
            if sec-self.eda_since >= 60:
                eda = float(out[0])
        else:
            # BLE packet intervals straddle second boundaries; allow one missing second.
            if self.eda_since is not None and sec-getattr(self, "last_skin", sec) >= 2:
                self.eda_state = None
        if skin:
            self.last_skin = sec
        return [weighted_second(ear, sec, .2), weighted_second(mouth, sec, .2),
                weighted_second(pupil, sec, pupil_cap), eda, self._heart_rate(sec, ecg)]

