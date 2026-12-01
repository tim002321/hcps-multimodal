# -*- coding: utf-8 -*-
"""样本数据访问。

`INSERT OR IGNORE` 配合复合主键 (session_id, channel, ts) 实现幂等：
主程序重试同一批数据不会写进重复点，返回的 rowcount 就是真正新增的行数。
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Tuple


def insert_many(conn: sqlite3.Connection, session_id: str,
                rows: Iterable[Tuple[float, str, float]]) -> int:
    payload = [(session_id, ts, channel, value) for ts, channel, value in rows]
    cur = conn.executemany(
        "INSERT OR IGNORE INTO metric_samples (session_id, ts, channel, value) "
        "VALUES (?, ?, ?, ?)",
        payload,
    )
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


def query(conn: sqlite3.Connection, session_id: str, channels: Optional[List[str]],
          ts_from: Optional[float], ts_to: Optional[float], limit: int) -> List[sqlite3.Row]:
    sql = ("SELECT ts, channel, value FROM metric_samples WHERE session_id = ?")
    params: List[Any] = [session_id]
    if channels:
        marks = ','.join('?' * len(channels))
        sql += ' AND channel IN (%s)' % marks
        params.extend(channels)
    if ts_from is not None:
        sql += ' AND ts >= ?'
        params.append(ts_from)
    if ts_to is not None:
        sql += ' AND ts <= ?'
        params.append(ts_to)
    sql += ' ORDER BY ts ASC LIMIT ?'
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def channels(conn: sqlite3.Connection, session_id: str) -> List[str]:
    rows = conn.execute(
        "SELECT DISTINCT channel FROM metric_samples WHERE session_id = ? ORDER BY channel",
        (session_id,),
    ).fetchall()
    return [row['channel'] for row in rows]


def summary(conn: sqlite3.Connection, session_id: str) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT channel, COUNT(*) AS n, MIN(ts) AS first_ts, MAX(ts) AS last_ts, "
        "       MIN(value) AS min_v, MAX(value) AS max_v, AVG(value) AS mean_v "
        "FROM metric_samples WHERE session_id = ? GROUP BY channel ORDER BY channel",
        (session_id,),
    ).fetchall()
    result = []
    for row in rows:
        last = conn.execute(
            "SELECT value FROM metric_samples WHERE session_id = ? AND channel = ? "
            "ORDER BY ts DESC LIMIT 1",
            (session_id, row['channel']),
        ).fetchone()
        result.append({
            'channel': row['channel'],
            'count': int(row['n']),
            'first_ts': float(row['first_ts']),
            'last_ts': float(row['last_ts']),
            'min': float(row['min_v']),
            'max': float(row['max_v']),
            'mean': float(row['mean_v']),
            'last': float(last['value']) if last else float(row['mean_v']),
        })
    return result


def count(conn: sqlite3.Connection, session_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM metric_samples WHERE session_id = ?", (session_id,)
    ).fetchone()
    return int(row['n']) if row else 0
