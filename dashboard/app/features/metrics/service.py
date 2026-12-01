# -*- coding: utf-8 -*-
"""样本写入与查询的业务逻辑。

写入后立刻通过 HUB 广播，前端 SSE 才能实时看到新点。
广播放在事务提交**之后**：写失败就不该推送，否则看板会显示库里没有的数据。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.db import read_tx, write_tx
from app.features.metrics import repo
from app.features.sessions import service as session_service
from app.realtime import HUB
from app.schemas import IngestRequest, IngestResult, SummaryItem


def ingest(session_id: str, payload: IngestRequest) -> IngestResult:
    session_service.ensure_exists(session_id)

    rows = [(item.ts, item.channel, item.value) for item in payload.samples]
    with write_tx() as conn:
        accepted = repo.insert_many(conn, session_id, rows)

    duplicated = len(rows) - accepted
    channels = sorted({item.channel for item in payload.samples})

    # 提交之后再推送，看板看到的点一定已经在库里
    if accepted:
        by_channel: Dict[str, List[List[float]]] = {}
        for item in payload.samples:
            by_channel.setdefault(item.channel, []).append([item.ts, item.value])
        HUB.publish(session_id, {
            'type': 'samples',
            'session_id': session_id,
            'channels': by_channel,
            'accepted': accepted,
        })

    return IngestResult(accepted=accepted, duplicated=duplicated, channels=len(channels))


def query(session_id: str, channels: Optional[List[str]], ts_from: Optional[float],
          ts_to: Optional[float], limit: int = 5000) -> Dict[str, Any]:
    session_service.ensure_exists(session_id)
    with read_tx() as conn:
        rows = repo.query(conn, session_id, channels, ts_from, ts_to, limit)
    series: Dict[str, List[List[float]]] = {}
    for row in rows:
        series.setdefault(row['channel'], []).append([float(row['ts']), float(row['value'])])
    return {'session_id': session_id, 'series': series, 'points': len(rows)}


def summary(session_id: str) -> List[SummaryItem]:
    session_service.ensure_exists(session_id)
    with read_tx() as conn:
        items = repo.summary(conn, session_id)
    return [SummaryItem(**item) for item in items]


def channels(session_id: str) -> List[str]:
    session_service.ensure_exists(session_id)
    with read_tx() as conn:
        return repo.channels(conn, session_id)
