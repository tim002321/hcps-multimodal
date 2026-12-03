# -*- coding: utf-8 -*-
"""特征提取层：从已经入库的原始序列算出可解释的生理指标。

设计约束：
  * **只用 numpy**。主程序 `requirements.txt` 里没有 scipy / biosppy，
    所以这里不复制 `load_analyze/ecg_process.py` 那套（它依赖 biosppy + hrvanalysis），
    而是给一份自包含的轻量实现，保证 `pip install -r requirements.txt` 就能跑；
  * **算不出来就返回 None + 原因**，不要瞎填数字。界面据此显示 `n/a`
    （电极没贴时设备照样推 ±1 噪声，硬算会报出 190+ 的假心率）。

对外接口：
    extract_hrv(ecg, fs)          -> (dict | None, 说明)
    extract_pulse(ppg, fs)        -> (dict | None, 说明)
    analyze_packets(packets, t0, t1) -> 分析结果字典
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# 通用信号工具
# ---------------------------------------------------------------------------

def _moving_average(x: np.ndarray, size: int) -> np.ndarray:
    """滑动均值。两端用边缘值延拓，避免 `convolve(mode='same')` 零填充造成的边沿尖峰
    （零填充会让首尾几百个点的"基线"掉到 0，去直流后变成巨大的假幅度，
    后面按分位数取阈值时整段信号就废了）。"""
    size = max(1, int(size))
    if size == 1:
        return x.copy()
    pad = size // 2
    padded = np.pad(x, (pad, pad), mode='edge')
    kernel = np.ones(size) / size
    return np.convolve(padded, kernel, mode='same')[pad:pad + x.size]


def bandpass_emph(x: np.ndarray, fs: float, fast_sec: float, slow_sec: float) -> np.ndarray:
    """差分移动平均近似带通：压掉基线漂移和高频噪声，突出 QRS / 脉搏波主频。

    与前端的 `estimate_heart_rate` 用的是同一套思路，参数可按信号调整。
    """
    x = np.asarray(x, dtype=float)
    if x.size < 4:
        return x
    fast = max(2, int(fast_sec * fs))
    slow = max(fast + 2, int(slow_sec * fs))
    return _moving_average(x, fast) - _moving_average(x, slow)


def find_peaks(y: np.ndarray, fs: float, min_interval_sec: float,
               rel_threshold: float = 0.45) -> np.ndarray:
    """一阶导式找峰：局部极大 + 最小间隔（不应期）。

    阈值取 |y| 的 99 分位的 `rel_threshold` 倍，自适应不同幅度的信号；
    幅值太小（< 1e-9）直接返回空，避免把噪声当峰。
    """
    y = np.asarray(y, dtype=float)
    if y.size < 3:
        return np.array([], dtype=int)
    amplitude = float(np.percentile(np.abs(y), 99))
    if not np.isfinite(amplitude) or amplitude < 1e-9:
        return np.array([], dtype=int)

    threshold = rel_threshold * amplitude
    refractory = max(1, int(min_interval_sec * fs))
    peaks: List[int] = []
    last = -refractory
    for index in range(1, y.size - 1):
        if y[index] > threshold and y[index] >= y[index - 1] and y[index] >= y[index + 1]:
            if index - last > refractory:
                peaks.append(index)
                last = index
    return np.array(peaks, dtype=int)


def signal_quality(x: np.ndarray, min_span: float = 50.0, saturate_ratio: float = 32000.0) -> str:
    """粗判信号可用性：ok / weak / bad / wait。"""
    arr = np.asarray(x, dtype=float)
    if arr.size < 100:
        return 'wait'
    if np.mean(np.abs(arr) > saturate_ratio) > 0.02:
        return 'bad'
    if np.percentile(arr, 99.5) - np.percentile(arr, 0.5) < min_span:
        return 'weak'
    return 'ok'


def estimate_fs(timestamps: Sequence[float], count: int,
                fallback: float = 250.0) -> float:
    """按「样本数 / 时间跨度」估采样率，估不出来用标称值。"""
    if count <= 1 or len(timestamps) < 2:
        return fallback
    span = float(timestamps[-1]) - float(timestamps[0])
    if span <= 0:
        return fallback
    fs = count / span
    if not (10.0 <= fs <= 5000.0):
        return fallback
    return float(fs)


# ---------------------------------------------------------------------------
# 心率变异性（HRV）
# ---------------------------------------------------------------------------

def _rr_from_ecg(ecg: np.ndarray, fs: float) -> np.ndarray:
    """ECG → RR 间期（毫秒），已剔除明显异常值。"""
    filtered = bandpass_emph(ecg, fs, fast_sec=0.012, slow_sec=0.08)
    peaks = find_peaks(filtered, fs, min_interval_sec=0.25)
    if peaks.size < 3:
        return np.array([])
    rr = np.diff(peaks) / fs * 1000.0
    # 剔除 300~2000ms 之外的间期（与 hrv-analysis 的推荐区间一致）
    return rr[(rr >= 300.0) & (rr <= 2000.0)]


def _freq_domain(rr_ms: np.ndarray, fs_interp: float = 4.0):
    """把 RR 间期序列插值成等间隔序列后做 FFT，取 VLF/LF/HF 功率。"""
    if rr_ms.size < 8:
        return None
    times = np.cumsum(rr_ms) / 1000.0
    times -= times[0]
    if times[-1] <= 0:
        return None
    grid = np.arange(0.0, times[-1], 1.0 / fs_interp)
    if grid.size < 8:
        return None
    interp = np.interp(grid, times, rr_ms)
    interp = interp - interp.mean()

    spectrum = np.abs(np.fft.rfft(interp * np.hanning(interp.size))) ** 2
    freqs = np.fft.rfftfreq(interp.size, d=1.0 / fs_interp)

    def power(low: float, high: float) -> float:
        mask = (freqs >= low) & (freqs < high)
        if not mask.any():
            return 0.0
        df = freqs[1] - freqs[0] if freqs.size > 1 else 1.0
        return float(np.sum(spectrum[mask]) * df)

    vlf = power(0.0033, 0.04)
    lf = power(0.04, 0.15)
    hf = power(0.15, 0.4)
    total = lf + hf
    return {
        'vlf': vlf,
        'lf': lf,
        'hf': hf,
        'lf_hf': (lf / hf) if hf > 1e-12 else None,
        'lf_nu': (lf / total * 100.0) if total > 1e-12 else None,
    }


def extract_hrv(ecg: Sequence[float], fs: float) -> Tuple[Optional[Dict[str, Any]], str]:
    """心电 → HRV 指标。返回 (特征字典, 说明)；算不出来时字典为 None。"""
    arr = np.asarray(ecg, dtype=float)
    if arr.size < fs * 5:
        return None, f'心电数据太短（{arr.size / max(fs, 1):.1f} 秒，至少 5 秒）'

    quality = signal_quality(arr)
    if quality == 'bad':
        return None, '心电饱和（电极可能脱落）'
    if quality == 'weak':
        return None, '心电信号过弱（n/a）'
    if quality == 'wait':
        return None, '心电数据不足（n/a）'

    rr = _rr_from_ecg(arr, fs)
    if rr.size < 4:
        return None, '未检出足够的 R 峰（n/a）'
    if rr.std() / max(rr.mean(), 1e-6) > 0.5:
        return None, 'RR 间期过于不齐，不像窦性心律（n/a）'

    # 覆盖率：被采纳的 RR 间期总时长 / 整段时长。
    # 电极半脱落时只会在零星片段检出 R 峰，这时中位数算出来的 bpm 会离谱
    # （实测出现过 291 秒里只覆盖 73 秒、却报 178bpm 的情况），必须拒报。
    duration_ms = arr.size / max(fs, 1e-6) * 1000.0
    coverage = float(rr.sum()) / duration_ms if duration_ms > 0 else 0.0
    if coverage < 0.5:
        return None, 'R 峰检出覆盖率仅 {:.0f}%，信号不连续（n/a）'.format(coverage * 100)

    diff = np.diff(rr)
    bpm = 60000.0 / float(np.median(rr))
    if not (30.0 <= bpm <= 220.0):
        # 落在人类心率之外，说明检出的多半是噪声峰而不是 QRS
        return None, f'心率 {bpm:.0f} bpm 不合理，判定为噪声（n/a）'
    features: Dict[str, Any] = {
        '心跳数': int(rr.size + 1),
        'bpm': round(bpm, 1),
        'sdnn': round(float(np.std(rr, ddof=1)), 2),
        'rmssd': round(float(np.sqrt(np.mean(diff ** 2))), 2) if diff.size else None,
        'pnn50': round(float(np.mean(np.abs(diff) > 50) * 100.0), 1) if diff.size else None,
        'sd1': round(float(np.sqrt(0.5) * np.std(diff, ddof=1)), 2) if diff.size > 1 else None,
        'sd2': round(float(np.sqrt(max(2 * np.var(rr, ddof=1) - 0.5 * np.var(diff, ddof=1), 0.0))), 2)
        if diff.size > 1 else None,
    }

    freq = _freq_domain(rr)
    if freq:
        features.update({
            'vlf': round(freq['vlf'], 1),
            'lf': round(freq['lf'], 1),
            'hf': round(freq['hf'], 1),
            'lf/hf': round(freq['lf_hf'], 2) if freq['lf_hf'] is not None else None,
        })
    return features, 'ok'


# ---------------------------------------------------------------------------
# PPG 脉搏
# ---------------------------------------------------------------------------

def extract_pulse(ppg: Sequence[float], fs: float) -> Tuple[Optional[Dict[str, Any]], str]:
    """单通道 PPG → 脉搏率 / 脉间期 / 幅度。输入应是**未去直流**的原始值。"""
    arr = np.asarray(ppg, dtype=float)
    if arr.size < fs * 5:
        return None, f'PPG 数据太短（{arr.size / max(fs, 1):.1f} 秒，至少 5 秒）'

    # 24bit 原始值的直流分量有上百万，先做交流耦合再检测
    ac = arr - _moving_average(arr, max(3, int(fs * 0.8)))
    span = float(np.percentile(ac, 99) - np.percentile(ac, 1))
    if span < 1e-6:
        return None, 'PPG 无脉搏信号（未贴合 / 无接触，n/a）'

    filtered = bandpass_emph(ac, fs, fast_sec=0.05, slow_sec=0.35)
    peaks = find_peaks(filtered, fs, min_interval_sec=0.33, rel_threshold=0.35)
    if peaks.size < 3:
        return None, '未检出脉搏波（n/a）'

    ppi = np.diff(peaks) / fs * 1000.0
    ppi = ppi[(ppi >= 300.0) & (ppi <= 2000.0)]
    if ppi.size < 2:
        return None, '脉间期数量不足（n/a）'

    amplitude = float(np.mean(np.abs(filtered[peaks])))
    return {
        '脉搏波个数': int(peaks.size),
        '脉率': round(60000.0 / float(np.median(ppi)), 1),
        '脉间期均值': round(float(ppi.mean()), 1),
        '脉间期标准差': round(float(ppi.std(ddof=1)), 1),
        '脉搏幅度': round(amplitude, 1),
    }, 'ok'


# ---------------------------------------------------------------------------
# 面向「已入库片段」的整段分析
# ---------------------------------------------------------------------------

def _collect(packets, kind: str, key_path: Sequence[str], t0: float, t1: float):
    """从回放包里挑出 [t0, t1] 内某类信号的数值序列与时间戳。"""
    values: List[float] = []
    stamps: List[float] = []
    for ts, pkt_kind, decoded in packets:
        if pkt_kind != kind or ts < t0 or ts > t1:
            continue
        node: Any = decoded
        for step in key_path:
            if not isinstance(node, dict) or step not in node:
                node = None
                break
            node = node[step]
        if node is None:
            continue
        if isinstance(node, (list, tuple)):
            values.extend(float(v) for v in node)
        else:
            values.append(float(node))
        stamps.append(float(ts))
    return values, stamps


def _collect_ppg(packets, start: float, end: float,
                 channel: str = 'PPG1') -> Tuple[List[float], List[float]]:
    """手环 PPG 包是 `{'PPG': [{PPG1..PPG4}, …]}`，按通道展开成单条序列。"""
    values: List[float] = []
    stamps: List[float] = []
    for ts, kind, decoded in packets:
        if kind != 'bracelet' or ts < start or ts > end:
            continue
        for point in (decoded.get('PPG') or []):
            if channel in point:
                values.append(float(point[channel]))
                stamps.append(float(ts))
    return values, stamps


# ---------------------------------------------------------------------------
# 皮肤电（EDA / GSR）
# ---------------------------------------------------------------------------

def _quant_step(arr: np.ndarray) -> float:
    """估信号的量化阶（最小非零相邻差）。全常数返回 0。"""
    diff = np.abs(np.diff(np.unique(arr)))
    diff = diff[diff > 1e-12]
    return float(diff.min()) if diff.size else 0.0


def extract_eda(gsr: Sequence[float], fs: float,
                duration: Optional[float] = None
                ) -> Tuple[Optional[Dict[str, Any]], str]:
    """皮肤电特征（只依赖 numpy）。

    没有 scipy，所以不做完整的 EDA 分解：用 1 秒滑动均值近似 tonic（皮肤电导水平
    SCL），再从「快变分量」里数皮肤电反应（SCR）的峰。

    **单位说明**：设备给的是未标定的原始刻度（实测 0~2.3，量化阶 0.001），
    没有 μS 换算系数，所以这里的数值一律标「原始刻度」，不冒充物理单位。

    质量闸门用相对量：很多会话的皮电全程恒定（实测 9 个库里 3 个只有 1~2 个
    不同取值），绝对阈值会把正常的弱信号也判死。
    """
    arr = np.asarray(gsr, dtype=float)
    if arr.size == 0:
        return None, '区间内没有皮电数据'
    if not np.isfinite(arr).all():
        bad = float(np.mean(~np.isfinite(arr)))
        if bad > 0.01:
            return None, '皮电含无效值（{:.0%}）'.format(bad)
        arr = arr[np.isfinite(arr)]
    if arr.size < 20:
        return None, '皮电数据太短（{} 个点，至少需要 20 秒）'.format(arr.size)

    span = float(np.percentile(arr, 99.5) - np.percentile(arr, 0.5))
    step = _quant_step(arr)
    if step > 0 and span < 2.0 * step:
        return None, '皮电无变化（全程恒定，可能未贴合或未标定）'
    unique = int(np.unique(arr).size)
    if unique < 5:
        return None, '皮电几乎恒定（只有 {} 个不同取值）'.format(unique)

    if duration is None or duration <= 0:
        duration = arr.size / max(fs, 1e-6)

    fs = float(fs)
    # tonic ≈ 1 秒滑动均值；phasic = 原始 - tonic
    tonic = _moving_average(arr, max(2, int(fs * 1.0)))
    phasic = arr - tonic
    # SCR：0.05~0.5Hz 的快变分量（一次皮肤电反应通常 1~3 秒上升）
    fast = bandpass_emph(arr, fs, fast_sec=1.5, slow_sec=10.0)
    peaks = find_peaks(fast, fs, min_interval_sec=1.5, rel_threshold=0.5)

    seconds = np.arange(arr.size) / max(fs, 1e-6)
    slope = 0.0
    if arr.size >= 4:
        try:
            slope = float(np.polyfit(seconds / 60.0, arr, 1)[0])   # 每分钟变化量
        except (np.linalg.LinAlgError, ValueError):
            slope = 0.0

    amplitude = None
    peak_max = None
    if peaks.size:
        values = np.abs(fast[peaks])
        amplitude = round(float(values.mean()), 4)
        peak_max = round(float(values.max()), 4)

    features: Dict[str, Any] = {
        '皮电均值': round(float(arr.mean()), 4),
        '基线(SCL)': round(float(np.median(arr)), 4),
        '动态范围': round(span, 4),
        '标准差': round(float(arr.std(ddof=1)) if arr.size > 1 else 0.0, 4),
        '斜率(/分)': round(slope, 4),
        '反应次数(SCR)': int(peaks.size),
        '相位功率': round(float(np.mean(fast ** 2)), 6),
    }
    if duration >= 20.0:
        features['反应频率(次/分)'] = round(peaks.size * 60.0 / duration, 2)
    if amplitude is not None:
        features['反应幅度均值'] = amplitude
        features['反应幅度峰值'] = peak_max
    return features, 'ok'


# ---------------------------------------------------------------------------
# 眼动 / 表情 / 体温
# ---------------------------------------------------------------------------

def extract_pupil(values: Sequence[float], timestamps: Sequence[float]
                  ) -> Tuple[Optional[Dict[str, Any]], str]:
    """瞳孔直径（mm）：水平统计 + 变异性 + 变化速率。

    只做「有效瞳孔值」的统计：设备给 -1 的帧在采集端就被丢了，所以这里拿到的是
    有效序列。变异性用变异系数（SD/均值），比 SD 更好跨被试比较。
    """
    arr = np.asarray(values, dtype=float)
    ts = np.asarray(timestamps, dtype=float)
    if arr.size < 30:
        return None, '眼动数据太短（{} 帧，至少 30 帧）'.format(arr.size)
    span = float(ts[-1] - ts[0]) if ts.size > 1 else 0.0
    if span < 2.0:
        return None, '眼动时长不足（{:.1f} 秒，至少 2 秒）'.format(span)

    mean = float(arr.mean())
    sd = float(arr.std(ddof=1)) if arr.size > 1 else 0.0
    diff = np.abs(np.diff(arr))
    features = {
        '平均瞳孔': round(mean, 3),
        '标准差': round(sd, 3),
        '变异系数': round(sd / mean * 100.0, 2) if mean > 1e-9 else None,
        '最小值': round(float(arr.min()), 3),
        '最大值': round(float(arr.max()), 3),
        '变化速率': round(float(diff.sum()) / span, 4) if span > 0 else None,
        '有效帧数': int(arr.size),
        '帧率': round((arr.size - 1) / span, 1) if span > 0 else None,
    }
    return features, 'ok'


def extract_face(events: Optional[Sequence[Dict[str, Any]]], start: float,
                 end: float) -> Tuple[Optional[Dict[str, Any]], str]:
    """表情（当前可量化的是哈欠）：次数 / 总时长 / 频次。

    `events=None` 与 `events=[]` 含义不同：前者是**根本没记录**（旧库或没开检测），
    后者是记录了但一次没打——不能都报 0 次，否则等于把"没测"说成"没发生"。
    """
    if events is None:
        return None, '该会话没有哈欠记录（未开启检测或旧版本录制）'
    inside = []
    for item in events:
        stamp = item.get('time') if isinstance(item, dict) else None
        if isinstance(stamp, str):
            try:
                stamp = datetime.strptime(stamp, '%Y-%m-%d %H:%M:%S.%f').timestamp()
            except ValueError:
                stamp = None
        if stamp is None or start <= float(stamp) <= end:
            inside.append(item)
    duration = max(1e-6, end - start)
    total = 0.0
    for item in inside:
        try:
            total += float(item.get('duration') or 0.0)
        except (TypeError, ValueError):
            continue
    count = len(inside)
    features = {
        '哈欠次数': count,
        '哈欠总时长': round(total, 1),
        '哈欠频次': round(count / duration * 60.0, 2),
        '平均单次时长': round(total / count, 2) if count else None,
    }
    return features, 'ok'


def extract_temperature(values: Sequence[float], timestamps: Sequence[float]
                        ) -> Tuple[Optional[Dict[str, Any]], str]:
    """体温：均值 / 斜率（℃/分）/ 波动范围。斜率用最小二乘，抗单点毛刺。"""
    arr = np.asarray(values, dtype=float)
    ts = np.asarray(timestamps, dtype=float)
    if arr.size < 5:
        return None, '体温数据太少（{} 点，至少 5 点）'.format(arr.size)
    span = float(ts[-1] - ts[0]) if ts.size > 1 else 0.0
    slope = None
    if span >= 5.0:
        x = ts - ts[0]
        slope = float(np.polyfit(x, arr, 1)[0] * 60.0)
    features = {
        '体温均值': round(float(arr.mean()), 2),
        '波动范围': round(float(arr.max() - arr.min()), 2),
        '体温斜率': round(slope, 3) if slope is not None else None,
        '采样点数': int(arr.size),
    }
    return features, 'ok'


def _collect_eye(packets, start: float, end: float) -> Tuple[List[float], List[float]]:
    values: List[float] = []
    stamps: List[float] = []
    for ts, kind, decoded in packets:
        if kind != 'eye' or ts < start or ts > end:
            continue
        value = decoded.get('PUPIL')
        if isinstance(value, (int, float)):
            values.append(float(value))
            stamps.append(float(ts))
    return values, stamps


def _collect_temperature(packets, start: float, end: float) -> Tuple[List[float], List[float]]:
    values: List[float] = []
    stamps: List[float] = []
    for ts, kind, decoded in packets:
        if kind != 'ecg' or ts < start or ts > end:
            continue
        temp = (decoded.get('ECG') or {}).get('体温')
        if isinstance(temp, (int, float)):
            values.append(float(temp))
            stamps.append(float(ts))
    return values, stamps


# ---------------------------------------------------------------------------
# 输出参数（特征）档位
# ---------------------------------------------------------------------------
# 协议 1.2a-4 要求「输出参数（时域/频域特征组合）可配置」。这里不做逐项勾选
# （几十个字段勾起来太碎），做成三档：基础 / 标准 / 完整。
# 口径：档位只影响**输出哪些键**，不影响计算；所以同一段数据换档位，数值不会变。
FEATURE_PRESETS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    'basic': {
        '心电': ('心跳数', 'bpm', 'sdnn', 'rmssd'),
        '手环PPG': ('脉率', '脉间期均值'),
        '皮电GSR': ('皮电均值', '基线(SCL)'),
        '体温': ('体温均值',),
        '眼动': ('平均瞳孔', '标准差'),
        '表情': ('哈欠次数', '哈欠总时长'),
    },
    'standard': {
        '心电': ('心跳数', 'bpm', 'sdnn', 'rmssd', 'pnn50', 'sd1', 'sd2',
                 'lf', 'hf', 'lf/hf'),
        '手环PPG': ('脉搏波个数', '脉率', '脉间期均值', '脉间期标准差', '脉搏幅度'),
        '皮电GSR': ('皮电均值', '基线(SCL)', '动态范围', '标准差',
                    '反应次数(SCR)', '反应频率(次/分)'),
        '体温': ('体温均值', '波动范围', '体温斜率', '采样点数'),
        '眼动': ('平均瞳孔', '标准差', '变异系数', '最小值', '最大值',
                 '变化速率', '有效帧数', '帧率'),
        '表情': ('哈欠次数', '哈欠总时长', '哈欠频次', '平均单次时长'),
    },
    # full = 全给（当前实现算出来的都留着）
    'full': {},
}

PRESET_LABELS: Tuple[Tuple[str, str], ...] = (
    ('basic', '基础（时域为主）'),
    ('standard', '标准（时域 + 频域）'),
    ('full', '完整（全部指标）'),
)


def filter_features(block: Dict[str, Any], preset: str, section: str) -> Dict[str, Any]:
    """按档位裁掉不输出的特征键；状态/说明/采样率等元信息一律保留。"""
    if preset == 'full' or not block:
        return block
    allowed = FEATURE_PRESETS.get(preset, {}).get(section)
    if not allowed:
        return block
    features = block.get('特征') or {}
    kept = {key: features[key] for key in allowed if key in features}
    return dict(block, 特征=kept)


# ---------------------------------------------------------------------------
# 统一的 block 结构
# ---------------------------------------------------------------------------

def _block(ok: bool, note: str, features: Optional[Dict[str, Any]] = None,
           fs: Optional[float] = None, points: Optional[int] = None,
           status: Optional[str] = None) -> Dict[str, Any]:
    """一路信号的统一结果块。

    所有出口都走这里，避免出现"早退分支少了 采样率/采样点 键，界面取值时 KeyError"。
    """
    return {
        '状态': status or ('ok' if ok else 'n/a'),
        '说明': note,
        '特征': features or {},
        '采样率': None if fs is None else round(float(fs), 1),
        '采样点': 0 if points is None else int(points),
    }


def analyze_packets(packets, start: Optional[float] = None,
                    end: Optional[float] = None,
                    preset: str = 'standard',
                    yawn_events: Optional[Sequence[Dict[str, Any]]] = None
                    ) -> Dict[str, Any]:
    """对一段会话数据做特征提取。

    参数 `packets` 是 `ui.replay.load_packets()` 的返回值；`start/end` 为 epoch 秒，
    不传则用全部数据。返回结构供界面直接渲染：

        {
          '区间': (start, end, 时长秒),
          '心电':    {'状态': 'ok'|'n/a', '说明': str, '特征': {...}, '采样率', '采样点'},
          '手环PPG': {...同构...},
          '皮电GSR': {...同构，数值为原始刻度...},
          '眼动':    {'状态': 'n/a', '说明': '眼动仪未接入'},
          '表情':    {'状态': 'n/a', '说明': 'YOLO 模型未接入'},
        }
    """
    if not packets:
        return {'区间': (0, 0, 0),
                '心电': _block(False, '没有数据'),
                '手环PPG': _block(False, '没有数据'),
                '皮电GSR': _block(False, '没有数据'),
                '体温': _block(False, '没有数据'),
                '眼动': _block(False, '没有数据'),
                '表情': _block(False, '没有数据')}

    first = packets[0][0]
    last = packets[-1][0]
    start = first if start is None else max(first, start)
    end = last if end is None else min(last, end)
    if end <= start:
        return {'区间': (start, end, 0),
                '心电': _block(False, '时间区间为空'),
                '手环PPG': _block(False, '时间区间为空'),
                '皮电GSR': _block(False, '时间区间为空'),
                '体温': _block(False, '没有数据'),
                '眼动': _block(False, '没有数据'),
                '表情': _block(False, '没有数据')}

    result: Dict[str, Any] = {'区间': (start, end, end - start)}

    ecg, ecg_ts = _collect(packets, 'ecg', ('ECG', 'ECG'), start, end)
    ecg_fs = estimate_fs(ecg_ts, len(ecg), fallback=250.0)
    hrv, note = extract_hrv(ecg, ecg_fs) if ecg else (None, '区间内没有心电数据')
    result['心电'] = _block(bool(hrv), note, hrv, ecg_fs, len(ecg))

    ppg, ppg_ts = _collect_ppg(packets, start, end)
    ppg_fs = estimate_fs(ppg_ts, len(ppg), fallback=250.0)
    pulse, pulse_note = extract_pulse(ppg, ppg_fs) if ppg else (None, '区间内没有 PPG 数据')
    result['手环PPG'] = _block(bool(pulse), pulse_note, pulse, ppg_fs, len(ppg))

    # 皮电：packets 里是 `('bracelet', {'GSR': [每包 10 个值]})`，
    # _collect 会把 list 展平成一条序列；每个包只记一次时间戳，
    # 所以采样率要用「样本数 / 首末包跨度」估，跨度用时间戳而不是 len/fs。
    gsr, gsr_ts = _collect(packets, 'bracelet', ('GSR',), start, end)
    gsr_fs = estimate_fs(gsr_ts, len(gsr), fallback=10.0)
    gsr_seconds = (float(gsr_ts[-1]) - float(gsr_ts[0])) + 1.0 if len(gsr_ts) > 1 else 0.0
    if gsr and not (8.0 <= gsr_fs <= 12.0):
        # estimate_fs 把 10.0 当下界，1Hz 的数据会被静默回退成 10Hz，
        # 后续所有时间常数差 10 倍 —— 宁可报 n/a 也不出错误数字。
        result['皮电GSR'] = _block(
            False, '皮电采样率异常（估到 {:.1f} Hz，期望约 10 Hz）'.format(gsr_fs),
            None, gsr_fs, len(gsr))
    else:
        eda, eda_note = (extract_eda(gsr, gsr_fs, gsr_seconds) if gsr
                         else (None, '区间内没有皮电数据'))
        result['皮电GSR'] = _block(bool(eda), eda_note, eda, gsr_fs, len(gsr))

    # 眼动：瞳孔统计（TCP/UDP 两条路线落库的键已统一，这里不区分）
    eye_values, eye_ts = _collect_eye(packets, start, end)
    pupil, eye_note = (extract_pupil(eye_values, eye_ts) if eye_values
                       else (None, '区间内没有眼动数据'))
    result['眼动'] = _block(bool(pupil), eye_note, pupil,
                            fs=round(1.0 / np.median(np.diff(eye_ts)), 1) if len(eye_ts) > 2 else None,
                            points=len(eye_values))

    # 体温：来自心电贴的体温通道
    temp_values, temp_ts = _collect_temperature(packets, start, end)
    temp, temp_note = (extract_temperature(temp_values, temp_ts) if temp_values
                       else (None, '区间内没有体温数据'))
    result['体温'] = _block(bool(temp), temp_note, temp, points=len(temp_values))

    # 表情：哈欠事件由调用方从 yawn_events 表读进来（None = 该库没有这张表）
    face, face_note = extract_face(yawn_events, start, end)
    result['表情'] = _block(bool(face), face_note, face)

    if preset != 'full':
        for section in ('心电', '手环PPG', '皮电GSR', '体温', '眼动', '表情'):
            result[section] = filter_features(result[section], preset, section)
        result['档位'] = preset
    else:
        result['档位'] = 'full'
    return result
