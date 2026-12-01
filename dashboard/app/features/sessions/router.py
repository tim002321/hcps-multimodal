# -*- coding: utf-8 -*-
"""会话相关端点：只负责解析请求、调 service、格式化响应。"""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Query

from app.features.sessions import service
from app.schemas import SessionCreate, SessionOut

router = APIRouter(prefix='/api/v1/sessions', tags=['sessions'])


@router.post('', response_model=SessionOut, status_code=201,
             summary='创建会话（主程序开始采集时调用一次）')
def create_session(payload: SessionCreate) -> SessionOut:
    return SessionOut(**service.create(payload))


@router.get('', response_model=List[SessionOut], summary='最近会话列表')
def list_sessions(limit: int = Query(default=50, ge=1, le=200),
                  offset: int = Query(default=0, ge=0)) -> List[SessionOut]:
    return [SessionOut(**item) for item in service.list_recent(limit, offset)]


@router.get('/{session_id}', response_model=SessionOut, summary='单个会话详情')
def get_session(session_id: str) -> SessionOut:
    return SessionOut(**service.get(session_id))


@router.post('/{session_id}/finish', response_model=SessionOut, summary='标记会话结束')
def finish_session(session_id: str) -> SessionOut:
    return SessionOut(**service.finish(session_id))


@router.delete('/{session_id}', status_code=204, summary='删除会话及其样本')
def delete_session(session_id: str) -> None:
    service.delete(session_id)
