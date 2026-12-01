# -*- coding: utf-8 -*-
"""会话的业务逻辑：生成 id、防重复、组装返回。

不引用任何 HTTP 类型（Request / Response），方便直接单测和复用。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.db import read_tx, write_tx
from app.errors import Conflict, NotFound
from app.features.sessions import repo
from app.jsonlog import log_event
from app.schemas import SessionCreate


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _row_to_dict(row) -> Dict[str, Any]:
    data = dict(row)
    data['sample_count'] = int(data.get('sample_count') or 0)
    data['channel_count'] = int(data.get('channel_count') or 0)
    return data


def create(payload: SessionCreate) -> Dict[str, Any]:
    session_id = (payload.id or uuid.uuid4().hex[:12]).strip()
    if not session_id:
        session_id = uuid.uuid4().hex[:12]
    started_at = _now_iso()
    record = {
        'id': session_id,
        'subject': payload.subject,
        'task': payload.task,
        'source': payload.source,
        'started_at': started_at,
        'created_at': started_at,
    }
    with write_tx() as conn:
        if repo.exists(conn, session_id):
            # 主程序重试创建同一个会话是常见情况，明确告诉它"已存在"而不是静默覆盖
            raise Conflict('会话已存在：%s' % session_id,
                           {'session_id': session_id})
        repo.insert(conn, record)
    log_event('info', 'session_created', session_id=session_id,
              subject=payload.subject, source=payload.source)
    return {'id': session_id, 'subject': record['subject'], 'task': record['task'],
            'source': record['source'], 'started_at': started_at, 'ended_at': None,
            'created_at': started_at, 'sample_count': 0, 'channel_count': 0}


def get(session_id: str) -> Dict[str, Any]:
    with read_tx() as conn:
        row = repo.get_with_counts(conn, session_id)
    if row is None:
        raise NotFound('会话不存在：%s' % session_id, {'session_id': session_id})
    return _row_to_dict(row)


def list_recent(limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    with read_tx() as conn:
        rows = repo.list_recent(conn, limit, offset)
    return [_row_to_dict(row) for row in rows]


def ensure_exists(session_id: str) -> None:
    with read_tx() as conn:
        if not repo.exists(conn, session_id):
            raise NotFound('会话不存在：%s' % session_id, {'session_id': session_id})


def finish(session_id: str) -> Dict[str, Any]:
    with write_tx() as conn:
        if not repo.exists(conn, session_id):
            raise NotFound('会话不存在：%s' % session_id, {'session_id': session_id})
        repo.set_ended(conn, session_id, _now_iso())
    return get(session_id)


def delete(session_id: str) -> None:
    with write_tx() as conn:
        removed = repo.delete(conn, session_id)
    if not removed:
        raise NotFound('会话不存在：%s' % session_id, {'session_id': session_id})
    log_event('info', 'session_deleted', session_id=session_id)
