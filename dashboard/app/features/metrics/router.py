# -*- coding: utf-8 -*-
"""样本与实时流的端点。"""
from __future__ import annotations

import asyncio
from typing import List, Optional

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

from app.features.metrics import service
from app.jsonlog import log_event
from app.realtime import HUB, format_sse
from app.schemas import IngestRequest, IngestResult, SummaryItem

router = APIRouter(prefix='/api/v1/sessions', tags=['metrics'])

HEARTBEAT_SEC = 15.0


@router.post('/{session_id}/samples', response_model=IngestResult,
             summary='批量写入样本（主程序用，幂等）')
def ingest_samples(session_id: str, payload: IngestRequest) -> IngestResult:
    result = service.ingest(session_id, payload)
    log_event('info', 'samples_ingested', session_id=session_id,
              accepted=result.accepted, duplicated=result.duplicated)
    return result


@router.get('/{session_id}/samples', summary='按时间范围取样本，按通道分组')
def query_samples(session_id: str,
                  channel: Optional[List[str]] = Query(default=None,
                                                       description='可重复传，多个通道'),
                  ts_from: Optional[float] = Query(default=None, ge=0),
                  ts_to: Optional[float] = Query(default=None, ge=0),
                  limit: int = Query(default=5000, ge=1, le=200000)) -> dict:
    return service.query(session_id, channel, ts_from, ts_to, limit)


@router.get('/{session_id}/summary', response_model=List[SummaryItem],
            summary='各通道的统计摘要')
def summary(session_id: str) -> List[SummaryItem]:
    return service.summary(session_id)


@router.get('/{session_id}/channels', response_model=List[str], summary='会话里有哪些通道')
def channels(session_id: str) -> List[str]:
    return service.channels(session_id)


@router.get('/{session_id}/stream', summary='SSE 实时推送（该会话的新样本）')
async def stream(session_id: str) -> StreamingResponse:
    """长连接：先发一条 hello，之后有新样本就推，15 秒没数据发一次心跳。"""
    from app.features.sessions import service as session_service
    session_service.ensure_exists(session_id)
    queue = HUB.subscribe(session_id)

    async def event_source():
        try:
            yield format_sse('hello', {'session_id': session_id,
                                       'subscribers': HUB.subscriber_count(session_id)})
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SEC)
                except asyncio.TimeoutError:
                    # 注释行当心跳：浏览器收到但不会触发 onmessage
                    yield ': ping\n\n'
                    continue
                yield format_sse(event.get('type', 'message'), event)
        except asyncio.CancelledError:              # 页面关闭 / 客户端断开
            raise
        finally:
            HUB.unsubscribe(session_id, queue)
            log_event('info', 'stream_closed', session_id=session_id)

    return StreamingResponse(
        event_source(),
        media_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no',      # 关掉反向代理缓冲，否则实时性全丢
        },
    )
