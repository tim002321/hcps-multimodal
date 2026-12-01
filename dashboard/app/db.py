# -*- coding: utf-8 -*-
"""SQLite 连接与事务。

三条规矩：
1. **每线程一个连接**（threading.local）。sqlite3 连接不能跨线程用；
   FastAPI 的同步路由跑在线程池里，所以连接跟着线程走最省事。
2. **写操作串行**：SQLite 同一时刻只允许一个写者。这里用一把全局锁 +
   `BEGIN IMMEDIATE`，避免两个线程同时升级锁时撞 "database is locked"。
3. **WAL + busy_timeout**：让读不被写阻塞；主程序那边也在写自己的库，
   两个库互不影响，但看板内部仍然要守上面两条。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.config import SETTINGS

_local = threading.local()
_write_lock = threading.Lock()


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=8000')
    return conn


def get_connection() -> sqlite3.Connection:
    conn = getattr(_local, 'conn', None)
    if conn is None:
        conn = _connect(SETTINGS.db_path)
        _local.conn = conn
    return conn


@contextmanager
def read_tx() -> Iterator[sqlite3.Connection]:
    conn = get_connection()
    yield conn


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """写事务：进程内串行 + IMMEDIATE，失败自动回滚。"""
    conn = get_connection()
    with _write_lock:
        conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
        except Exception:
            conn.execute('ROLLBACK')
            raise
        else:
            conn.execute('COMMIT')


def close_thread_connection() -> None:
    conn = getattr(_local, 'conn', None)
    if conn is not None:
        conn.close()
        _local.conn = None
