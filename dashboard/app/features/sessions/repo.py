# -*- coding: utf-8 -*-
"""会话的数据访问：只写 SQL，不做业务判断。"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional


def insert(conn: sqlite3.Connection, row: Dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO sessions (id, subject, task, source, started_at, created_at) "
        "VALUES (:id, :subject, :task, :source, :started_at, :created_at)",
        row,
    )


def get(conn: sqlite3.Connection, session_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()


def list_recent(conn: sqlite3.Connection, limit: int, offset: int) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT s.*, "
        "  (SELECT COUNT(*) FROM metric_samples m WHERE m.session_id = s.id) AS sample_count, "
        "  (SELECT COUNT(DISTINCT m.channel) FROM metric_samples m WHERE m.session_id = s.id) "
        "    AS channel_count "
        "FROM sessions s ORDER BY s.created_at DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()


def get_with_counts(conn: sqlite3.Connection, session_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT s.*, "
        "  (SELECT COUNT(*) FROM metric_samples m WHERE m.session_id = s.id) AS sample_count, "
        "  (SELECT COUNT(DISTINCT m.channel) FROM metric_samples m WHERE m.session_id = s.id) "
        "    AS channel_count "
        "FROM sessions s WHERE s.id = ?",
        (session_id,),
    ).fetchone()


def set_ended(conn: sqlite3.Connection, session_id: str, ended_at: str) -> None:
    conn.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (ended_at, session_id))


def delete(conn: sqlite3.Connection, session_id: str) -> int:
    cur = conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    return cur.rowcount


def exists(conn: sqlite3.Connection, session_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sessions WHERE id = ? LIMIT 1", (session_id,)
    ).fetchone() is not None
