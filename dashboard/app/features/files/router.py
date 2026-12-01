# -*- coding: utf-8 -*-
"""文件上传 / 列表 / 下载。

上传是 async 端点（要 await 读分块），落盘用同步的小块写 —— 一次 1 MB，
不会长时间占住事件循环；真正的大文件也不会读进内存。
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, File, Form, Query, UploadFile
from fastapi.responses import FileResponse

from app.errors import UnsupportedMedia
from app.features.files import service
from app.schemas import UploadOut

router = APIRouter(prefix='/api/v1/files', tags=['files'])


@router.post('', response_model=UploadOut, status_code=201,
             summary='上传文件（视频 / CSV / 图片等）')
async def upload(file: UploadFile = File(...),
                 session_id: Optional[str] = Form(default=None)) -> UploadOut:
    writer = service.UploadWriter(file.filename or 'file',
                                  file.content_type or '', session_id)
    try:
        while True:
            chunk = await file.read(service.CHUNK)
            if not chunk:
                break
            writer.write(chunk)
        record = writer.finish()
    except Exception:
        writer.abort()
        raise
    finally:
        await file.close()
    return UploadOut(**record)


@router.get('', response_model=List[UploadOut], summary='文件列表')
def list_files(session_id: Optional[str] = Query(default=None),
               limit: int = Query(default=50, ge=1, le=200),
               offset: int = Query(default=0, ge=0)) -> List[UploadOut]:
    return [UploadOut(**item) for item in service.list_files(session_id, limit, offset)]


@router.get('/{upload_id}/download', summary='下载原文件')
def download(upload_id: str) -> FileResponse:
    record = service.get_file(upload_id)
    return FileResponse(
        path=record['_path'],
        media_type=record['content_type'] or 'application/octet-stream',
        filename=record['filename'],
    )
