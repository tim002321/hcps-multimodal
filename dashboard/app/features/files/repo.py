# -*- coding: utf-8 -*-
"""上传文件的数据访问。文件本体在磁盘，库里只有元数据。"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional


def insert(conn: sqlite3.Connection, row: Dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO uploads (id, session_id, filename, stored_path, content_type, "
        "                     size_bytes, sha256, uploaded_at) "
        "VALUES (:id, :session_id, :filename, :stored_path, :content_type, "
        "        :size_bytes, :sha256, :uploaded_at)",
        row,
    )


def list_recent(conn: sqlite3.Connection, session_id: Optional[str],
                limit: int, offset: int) -> List[sqlite3.Row]:
    if session_id:
        return conn.execute(
            "SELECT * FROM uploads WHERE session_id = ? "
            "ORDER BY uploaded_at DESC LIMIT ? OFFSET ?",
            (session_id, limit, offset),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM uploads ORDER BY uploaded_at DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()


def get(conn: sqlite3.Connection, upload_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM uploads WHERE id = ?", (upload_id,)).fetchone()


def total_bytes(conn: sqlite3.Connection, session_id: Optional[str] = None) -> int:
    if session_id:
        row = conn.execute(
            "SELECT COALESCE(SUM(size_bytes), 0) AS n FROM uploads WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    else:
        row = conn.execute("SELECT COALESCE(SUM(size_bytes), 0) AS n FROM uploads").fetchone()
    return int(row['n']) if row else 0
