# -*- coding: utf-8 -*-
"""眼动数据落库（SQLite）。

## 为什么是宽表，不是主程序那种 (time, value)

主程序 `core/db_storage.py` 里传感器表只有两列：`time TEXT, value TEXT`，
多通道就把 JSON 塞进 value。那是为了"加新传感器不用改表结构"。

眼动不一样：字段是固定的 15 个，而且分析几乎全是聚合查询——
PERCLOS、基线漂移、眨眼间隔分布、哈欠时段。宽表可以直接
`AVG(pupil_mm) GROUP BY ...`，两列结构得先把每行 JSON 解开，
SQLite 里做不了（没有 json_each 的聚合版本）。

## 时间怎么存

`t_rel` 是相对开始的秒数（分析用），`ts` 是绝对时间文本，
格式与主程序一致：`2026-12-01 14:28:00.123456`。
两者都存，所以：

* 单独分析眼动 → 用 `t_rel`，不受系统时间跳变影响
* 与心电/手环对齐 → `ATTACH` 主程序库，按 `ts` 做区间 JOIN
  （主程序是 250 Hz 逐点入库，眼动 30 Hz，只能按时间区间聚合）

## 写入策略

30 fps 一小时 10.8 万行。逐行 commit 在机械盘上要 100 秒以上，
所以：WAL + `synchronous=NORMAL` + 攒批（200 行或 0.5 秒）。
掉电最多丢最后半秒，对眼动这种连续信号可以接受。
"""
from __future__ import annotations

import math
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS eye_sessions (
    id              TEXT PRIMARY KEY,   -- 20261201_142800_live
    started_at      TEXT NOT NULL,      -- 绝对时间，与主程序同格式
    ended_at        TEXT,
    source          TEXT,               -- live / video / images
    device          TEXT,
    width           INTEGER,
    height          INTEGER,
    fps             REAL,
    provider        TEXT,               -- cuda / cpu
    frame_count     INTEGER DEFAULT 0,
    duration_sec    REAL,
    blink_count     INTEGER,
    long_closures   INTEGER,
    yawn_count      INTEGER,
    blink_bpm       REAL,
    mean_pupil_mm   REAL,
    closed_fraction REAL,
    note            TEXT
);

CREATE TABLE IF NOT EXISTS eye_samples (
    session_id      TEXT NOT NULL,
    seq             INTEGER NOT NULL,   -- 处理序号（1 起）
    frame_idx       INTEGER,            -- 设备帧号（丢帧时与 seq 不同）
    t_rel           REAL NOT NULL,      -- 相对开始的秒
    ts              TEXT NOT NULL,      -- 绝对时间
    face_ok         INTEGER NOT NULL,
    eye_w           REAL,               -- 眼框宽（px），距离变化的代理量
    pupil_mm        REAL,
    pupil_base_mm   REAL,               -- 本人睁眼基线（用于算相对变化）
    pupil_delta_pct REAL,
    open_ratio      REAL,               -- 上下睑距 / 眼宽
    open_base       REAL,
    closed          INTEGER,
    blinks          INTEGER,            -- 累计眨眼次数
    bpm             REAL,
    mouth_prob      REAL,
    yawn_state      TEXT,
    yawns           INTEGER,
    PRIMARY KEY (session_id, seq)
);

CREATE TABLE IF NOT EXISTS eye_events (
    session_id      TEXT NOT NULL,
    kind            TEXT NOT NULL,      -- blink / long_closure / yawn
    seq             INTEGER NOT NULL,   -- 事件落在哪一帧之后（去重用）
    t_rel           REAL NOT NULL,
    ts              TEXT NOT NULL,
    duration_ms     REAL,
    value           REAL,               -- 眨眼为空；哈欠存当时的张嘴概率
    PRIMARY KEY (session_id, kind, seq)
);

CREATE INDEX IF NOT EXISTS idx_samples_t ON eye_samples(session_id, t_rel);
CREATE INDEX IF NOT EXISTS idx_events_t  ON eye_events(session_id, kind, t_rel);
"""


def _num(value: Any) -> Optional[float]:
    """NaN / inf / 非数值一律写 NULL。

    不能写 NaN：SQLite 存的 NaN 读出来还是 NaN，但 `AVG()` 会把它当 0 参与
    计算，均值和有效率会一起错，而且错得看不出来。
    """
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _stamp(dt: datetime) -> str:
    """与主程序一致的时间文本：2026-12-01 14:28:00.123456"""
    return dt.strftime('%Y-%m-%d %H:%M:%S.%f')


class EyeStore:
    """一个会话的写入器。线程内使用（GUI 里由 Worker 线程持有）。"""

    def __init__(self, path: str, source: str = 'live', device: str = '',
                 width: int = 0, height: int = 0, fps: float = 0.0,
                 provider: str = '', note: str = '',
                 batch_rows: int = 200, flush_sec: float = 0.5,
                 session_id: Optional[str] = None):
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        self.source = source
        self.device = device
        self.width = int(width or 0)
        self.height = int(height or 0)
        self.fps = float(fps or 0)
        self.provider = provider
        self.note = note
        self.batch_rows = max(1, int(batch_rows))
        self.flush_sec = max(0.05, float(flush_sec))
        self.session_id = session_id or '%s_%s' % (
            datetime.now().strftime('%Y%m%d_%H%M%S'), source)
        self._fixed_id = bool(session_id)

        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._buf: List[tuple] = []
        self._last_flush = time.monotonic()
        self._start_dt = datetime.now()
        self._end_dt: Optional[datetime] = None
        self._seq = 0
        self._rows = 0
        self._events = 0
        self._closed = False
        # 事件去重：pipeline 每帧都会带最后一次事件，同一个事件会重复喂进来
        self._blink_ends: set = set()
        self._yawn_times: set = set()
        self._long_done = 0
        self._last_t = 0.0
        self._open()

    # ---------------------------------------------------------------- 生命周期
    def _open(self) -> None:
        conn = sqlite3.connect(self.path, timeout=10.0)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.executescript(SCHEMA)
        # 同一秒里重启采集会撞 id（换设备会重建 Worker），撞了加后缀，
        # 否则 INSERT OR REPLACE 会把上一段会话连同统计一起盖掉
        if not self._fixed_id:
            base, n = self.session_id, 1
            while conn.execute('SELECT 1 FROM eye_sessions WHERE id=?',
                               (self.session_id,)).fetchone():
                n += 1
                self.session_id = '%s_r%d' % (base, n)
        conn.execute(
            'INSERT OR REPLACE INTO eye_sessions'
            ' (id, started_at, source, device, width, height, fps, provider, note)'
            ' VALUES (?,?,?,?,?,?,?,?,?)',
            (self.session_id, _stamp(self._start_dt), self.source, self.device,
             self.width, self.height, self.fps, self.provider, self.note))
        conn.commit()
        self._conn = conn

    def close(self, stats: Optional[Dict[str, Any]] = None) -> str:
        """收尾：落盘剩余行、回填会话统计。返回库文件路径。"""
        with self._lock:
            if self._closed:
                return self.path
            self._closed = True
            self._flush_locked()
            stats = stats or {}
            self._end_dt = datetime.now()
            duration = stats.get('duration_sec')
            if duration is None and self._rows:
                duration = self._last_t
            self._conn.execute(
                'UPDATE eye_sessions SET ended_at=?, frame_count=?, duration_sec=?,'
                ' blink_count=?, long_closures=?, yawn_count=?, blink_bpm=?,'
                ' mean_pupil_mm=?, closed_fraction=? WHERE id=?',
                (_stamp(self._end_dt), self._rows, _num(duration),
                 stats.get('blink_count'), stats.get('long_closures'),
                 stats.get('yawn_count'), _num(stats.get('blink_bpm')),
                 _num(stats.get('mean_pupil_mm')),
                 _num(stats.get('closed_fraction')), self.session_id))
            self._conn.commit()
            self._conn.close()
            self._conn = None
        return self.path

    @property
    def session(self) -> str:
        return self.session_id

    # ---------------------------------------------------------------- 写入
    def add_sample(self, frame_idx: int, t_rel: float, res: Dict[str, Any]) -> None:
        """写一帧。res 就是 EyePipeline.process 的返回值。"""
        if self._closed:
            return
        with self._lock:
            self._seq += 1
            self._rows += 1
            self._last_t = float(t_rel)
            ts = _stamp(self._start_dt + timedelta(seconds=float(t_rel)))
            eyes = res.get('eyes') or {}
            eye_w = max([v.get('eye_w', 0) for v in eyes.values()] or [0])
            self._buf.append((
                self.session_id, self._seq, int(frame_idx or 0),
                round(float(t_rel), 4), ts,
                int(bool(res.get('face_ok'))),
                _num(eye_w),
                _num(res.get('d_mean')), _num(res.get('baseline')),
                _num(res.get('delta_pct')),
                _num(res.get('open_ratio')), _num(res.get('open_base')),
                int(bool(res.get('closed'))),
                int(res.get('blinks') or 0), _num(res.get('bpm')),
                _num(res.get('mouth_prob')), str(res.get('yawn_state') or ''),
                int(res.get('yawns') or 0),
            ))
            self._collect_events(res, t_rel, ts)
            if len(self._buf) >= self.batch_rows or \
                    (time.monotonic() - self._last_flush) >= self.flush_sec:
                self._flush_locked()

    def _collect_events(self, res: Dict[str, Any], t_rel: float, ts: str) -> None:
        """把 pipeline 里的事件转成 eye_events 行。

        pipeline 的语义是"每帧都带上最后一次事件"，所以要按已有数量去重，
        否则一次眨眼会被写成几百行。
        """
        ev = res.get('blink_event')
        if ev is not None:
            end = _num(getattr(ev, 'end', None))
            if end is not None and end not in self._blink_ends:
                self._blink_ends.add(end)
                self._events += 1
                self._buf_event(('blink', self._seq, round(end, 4), ts,
                                 _num(getattr(ev, 'duration_ms', None)), None))

        long_now = int(res.get('long_closures') or 0)
        if long_now > self._long_done:
            for _ in range(long_now - self._long_done):
                self._events += 1
                self._buf_event(('long_closure', self._seq, round(float(t_rel), 4),
                                 ts, None, None))
            self._long_done = long_now

        snap = res.get('yawn') or {}
        event = snap.get('event') if isinstance(snap, dict) else None
        if isinstance(event, dict):
            when = _num(event.get('time'))
            if when is not None and when not in self._yawn_times:
                self._yawn_times.add(when)
                held = _num(event.get('duration'))
                self._events += 1
                self._buf_event(('yawn', self._seq, round(when, 4), ts,
                                 held * 1000.0 if held is not None else None,
                                 _num(event.get('prob'))))

    def _buf_event(self, row: tuple) -> None:
        self._conn.execute(
            'INSERT OR IGNORE INTO eye_events'
            ' (kind, seq, t_rel, ts, duration_ms, value, session_id)'
            ' VALUES (?,?,?,?,?,?,?)', row + (self.session_id,))

    def _flush_locked(self) -> None:
        if self._buf:
            self._conn.executemany(
                'INSERT OR REPLACE INTO eye_samples VALUES'
                ' (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', self._buf)
            self._buf.clear()
        self._conn.commit()
        self._last_flush = time.monotonic()


# -------------------------------------------------------------------- 查询助手
def summary(path: str, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """会话级汇总（命令行自检和演示用）。"""
    conn = sqlite3.connect('file:%s?mode=ro' % path.replace('\\', '/'), uri=True)
    conn.row_factory = sqlite3.Row
    sql = ('SELECT s.*, '
           ' (SELECT COUNT(*) FROM eye_samples e WHERE e.session_id=s.id) AS samples,'
           ' (SELECT COUNT(*) FROM eye_events v WHERE v.session_id=s.id AND v.kind=\'blink\') AS blinks,'
           ' (SELECT COUNT(*) FROM eye_events v WHERE v.session_id=s.id AND v.kind=\'yawn\') AS yawns'
           ' FROM eye_sessions s')
    args: tuple = ()
    if session_id:
        sql += ' WHERE s.id=?'
        args = (session_id,)
    sql += ' ORDER BY s.started_at'
    rows = [dict(r) for r in conn.execute(sql, args)]
    conn.close()
    return rows


if __name__ == '__main__':
    import sys
    target = sys.argv[1] if len(sys.argv) > 1 else os.path.join('out', 'eye.db')
    if not os.path.isfile(target):
        print('没有这个库：', target)
        raise SystemExit(1)
    for row in summary(target):
        print('%-24s %-6s %6d 帧  %5.1f s  眨眼 %3s  哈欠 %2s  瞳孔 %.2f mm' % (
            row['id'], row['source'], row['samples'], row['duration_sec'] or 0,
            row['blinks'], row['yawns'], row['mean_pupil_mm'] or 0))
