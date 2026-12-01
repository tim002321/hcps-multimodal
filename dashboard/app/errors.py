# -*- coding: utf-8 -*-
"""类型化错误 + 全局处理器。

客户端只会看到统一的错误结构，永远拿不到堆栈或内部细节：
    {"error": {"code": "not_found", "message": "...", "request_id": "..."}}
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.jsonlog import get_request_id, log_event


class AppError(Exception):
    """业务错误的基类：带 HTTP 状态码与稳定的机器可读 code。"""

    status_code = 500
    code = 'internal_error'

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class NotFound(AppError):
    status_code = 404
    code = 'not_found'


class Conflict(AppError):
    status_code = 409
    code = 'conflict'


class InvalidPayload(AppError):
    status_code = 422
    code = 'invalid_payload'


class PayloadTooLarge(AppError):
    status_code = 413
    code = 'payload_too_large'


class UnsupportedMedia(AppError):
    status_code = 415
    code = 'unsupported_media_type'


def _body(code: str, message: str, details: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        'error': {
            'code': code,
            'message': message,
            'request_id': get_request_id(),
        }
    }
    if details:
        payload['error']['details'] = details
    return payload


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_request: Request, exc: AppError) -> JSONResponse:
        log_event('warn', 'app_error', code=exc.code, message=exc.message,
                  status=exc.status_code)
        return JSONResponse(status_code=exc.status_code,
                            content=_body(exc.code, exc.message, exc.details))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic 的原始错误里有内部字段路径，只暴露位置和原因，够用且不泄露实现
        problems = [
            {'loc': '/'.join(str(p) for p in err.get('loc', [])),
             'msg': err.get('msg', 'invalid')}
            for err in exc.errors()
        ]
        log_event('warn', 'validation_failed', problems=len(problems))
        return JSONResponse(status_code=422,
                            content=_body('invalid_payload', '请求参数不合法',
                                          {'fields': problems[:20]}))

    @app.exception_handler(Exception)
    async def _unhandled(_request: Request, exc: Exception) -> JSONResponse:
        # 堆栈只进日志，不给客户端
        log_event('error', 'unhandled_exception', error=exc.__class__.__name__,
                  detail=str(exc)[:500])
        return JSONResponse(status_code=500,
                            content=_body('internal_error', '服务内部错误，请查看服务日志'))
