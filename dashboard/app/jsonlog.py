# -*- coding: utf-8 -*-
"""结构化 JSON 日志，每一行都带 request_id，方便把一次请求的所有输出串起来。

用标准 logging + 自定义 formatter，不引第三方依赖。开发时人眼看 JSON 也能懂，
线上直接喂给采集器。
"""
from __future__ import annotations

import json
import logging
import sys
import time
from contextvars import ContextVar
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

_request_id: ContextVar[str] = ContextVar('request_id', default='-')
_logger = logging.getLogger('dashboard')


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            'ts': time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(record.created)),
            'level': record.levelname.lower(),
            'event': record.getMessage(),
            'request_id': getattr(record, 'request_id', None) or _request_id.get(),
        }
        extra = getattr(record, 'extra_fields', None)
        if extra:
            payload.update(extra)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(level: str = 'INFO') -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level, logging.INFO))
    # uvicorn 自己的访问日志太吵且不是 JSON，关掉，用我们的请求日志代替
    logging.getLogger('uvicorn.access').disabled = True


def get_request_id() -> str:
    return _request_id.get()


def log_event(level: str, event: str, **fields: Any) -> None:
    """业务日志入口：log_event('info', 'samples_ingested', count=120)。"""
    record = _logger.makeRecord(
        _logger.name, getattr(logging, level.upper(), logging.INFO), __file__, 0,
        event, None, None)
    record.extra_fields = fields
    _logger.handle(record)


class RequestContextMiddleware(BaseHTTPMiddleware):
    """给每个请求分配 request_id 并记录耗时。

    SSE 是长连接，不记 200 的耗时（会一直挂着），只记建立和断开。
    """

    async def dispatch(self, request: Request, call_next):
        rid = request.headers.get('x-request-id') or '%d-%04x' % (
            int(time.time() * 1000) % 100000, id(request) % 0xFFFF)
        token = _request_id.set(rid)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            log_event('error', 'request_failed', method=request.method,
                      path=request.url.path,
                      ms=round((time.perf_counter() - started) * 1000, 1))
            raise
        finally:
            _request_id.reset(token)

        response.headers['x-request-id'] = rid
        if not request.url.path.endswith('/stream'):
            log_event('info', 'request', method=request.method, path=request.url.path,
                      status=response.status_code,
                      ms=round((time.perf_counter() - started) * 1000, 1))
        return response


def request_id_of(request_id: str) -> str:
    """给后台任务（不经过中间件）也能挂上请求号。"""
    return request_id or '-'
