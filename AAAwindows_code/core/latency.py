# -*- coding: utf-8 -*-
"""端到端延时统计（协议 1.2a-9：通讯延时 < 50 ms 要能举证）。

口径说明（写进界面提示与报告，避免各说各话）：

    writer_wait  采集回调 submit 到写库线程真正执行之间的排队时间
    db_write     一条记录写进 SQLite 的耗时（含批量提交的分摊）
    eye_pipe     眼动一帧从收到字节到落库完成的总时间（≈ 上面两项 + 解析）
    forward      一帧从投递到转发链路写完的时间

**不含**设备采集、无线传输与机载记录系统的处理时间——那一段要设备侧配合才能测，
报告里必须写明，不能把平台内部延时冒充端到端延时。

统计只留滑动窗口（默认最近 5000 个样本），周期性把 p50/p95/max 写一行进
`latency_stats` 表，事后能对着测试记录复算。
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from collections import deque
from typing import Any, Deque, Dict, List, Optional

WINDOW = 5000
TIME_FORMAT = '%Y-%m-%d %H:%M:%S.%f'


class LatencyTracker:
    """按通道收集毫秒级延时，线程安全。"""

    def __init__(self, window: int = WINDOW):
        self._lock = threading.Lock()
        self._samples: Dict[str, Deque[float]] = {}
        self._window = int(window)
        self._started = time.time()

    def mark(self, channel: str, milliseconds: float) -> None:
        if milliseconds is None or milliseconds < 0:
            return
        with self._lock:
            series = self._samples.get(channel)
            if series is None:
                series = deque(maxlen=self._window)
                self._samples[channel] = series
            series.append(float(milliseconds))

    def channel(self, channel: str) -> List[float]:
        with self._lock:
            return list(self._samples.get(channel, ()))

    @staticmethod
    def _percentile(sorted_values: List[float], ratio: float) -> float:
        if not sorted_values:
            return 0.0
        index = min(len(sorted_values) - 1, int(round((len(sorted_values) - 1) * ratio)))
        return sorted_values[index]

    def summary(self) -> Dict[str, Any]:
        """每个通道的 计数 / p50 / p95 / max（毫秒，保留 1 位）。"""
        with self._lock:
            snapshot = {name: list(series) for name, series in self._samples.items()}
        result: Dict[str, Any] = {'uptime_sec': round(time.time() - self._started, 1)}
        for name, values in snapshot.items():
            if not values:
                continue
            ordered = sorted(values)
            result[name] = {
                'count': len(ordered),
                'p50_ms': round(self._percentile(ordered, 0.50), 1),
                'p95_ms': round(self._percentile(ordered, 0.95), 1),
                'max_ms': round(ordered[-1], 1),
            }
        return result

    def worst_p95(self) -> Optional[float]:
        """所有通道里最大的 p95，界面上一行显示用。"""
        values = [item['p95_ms'] for key, item in self.summary().items()
                  if isinstance(item, dict) and 'p95_ms' in item]
        return max(values) if values else None

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()
            self._started = time.time()


# 进程级单例：写库线程、眼动线程、转发线程都往这里记
LATENCY = LatencyTracker()


def record_to(storage, table: str = 'latency_stats') -> bool:
    """把当前统计写一行进会话库（窗口每 30 秒调一次）。"""
    if storage is None:
        return False
    summary = LATENCY.summary()
    # 注意：time.strftime 不支持 %f（Windows 上直接 ValueError），必须用 datetime
    summary['sampled_at'] = datetime.now().strftime(TIME_FORMAT)
    try:
        storage.insert(table, summary)
        return True
    except Exception as exc:                     # noqa: BLE001 - 统计失败不该影响采集
        print('[延时] 写 latency_stats 失败：{}'.format(exc), flush=True)
        return False


def describe(summary: Optional[Dict[str, Any]] = None, limit_ms: float = 50.0) -> str:
    """界面一行：平台内各段延时的 p95，超阈值标红由调用方决定。"""
    summary = summary or LATENCY.summary()
    parts = []
    for key, label in (('writer_wait', '写库排队'), ('db_write', '写库耗时'),
                       ('eye_pipe', '眼动链路'), ('forward', '转发')):
        item = summary.get(key)
        if isinstance(item, dict):
            parts.append('{} p95 {:.1f} ms'.format(label, item['p95_ms']))
    if not parts:
        return '延时统计：等待数据（开始采集后按 30 秒统计一次）'
    return '延时统计（平台内）：' + '　·　'.join(parts) + '（阈值 {:.0f} ms）'.format(limit_ms)
