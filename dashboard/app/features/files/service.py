# -*- coding: utf-8 -*-
"""文件上传的业务逻辑：流式落盘、限大小、算 sha256、防路径穿越。

安全要点：
* 文件名只取 basename，并过滤掉控制字符；落盘用 uuid 前缀，原名只进数据库。
* 大小在**写入过程中**累计，超限立即中断并删除半截文件，不靠 Content-Length
  判断（那个头客户端可以随便填）。
* 按扩展名白名单收，避免被当成任意文件存放点。
"""
from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import SETTINGS
from app.db import read_tx, write_tx
from app.errors import NotFound, PayloadTooLarge, UnsupportedMedia
from app.features.files import repo
from app.jsonlog import log_event
from app.utils import safe_filename

ALLOWED_EXT = {'.mp4', '.avi', '.mov', '.mkv', '.csv', '.json', '.jsonl',
               '.png', '.jpg', '.jpeg', '.webp', '.txt', '.zip', '.db'}

CHUNK = 1 << 20            # 1 MB


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class UploadWriter:
    """边收边写：内存里只留一个块，大文件也不会吃爆内存。"""

    def __init__(self, filename: str, content_type: str, session_id: Optional[str]):
        clean = safe_filename(filename)
        ext = Path(clean).suffix.lower()
        if ext not in ALLOWED_EXT:
            raise UnsupportedMedia(
                '不支持的文件类型：%s' % (ext or '(无扩展名)'),
                {'allowed': sorted(ALLOWED_EXT)})

        self.upload_id = uuid.uuid4().hex
        self.filename = clean
        self.content_type = content_type or 'application/octet-stream'
        self.session_id = session_id or None
        self.size = 0
        self._hash = hashlib.sha256()
        self._limit = SETTINGS.max_upload_mb * 1024 * 1024

        folder = SETTINGS.upload_dir / (session_id or '_unassigned')
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / ('%s_%s' % (self.upload_id[:8], clean))
        self._fh = open(self.path, 'wb')

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > self._limit:
            self.abort()
            raise PayloadTooLarge(
                '文件超过上限 %d MB' % SETTINGS.max_upload_mb,
                {'limit_mb': SETTINGS.max_upload_mb})
        self._hash.update(chunk)
        self._fh.write(chunk)

    def abort(self) -> None:
        try:
            self._fh.close()
        except Exception:                                  # noqa: BLE001
            pass
        try:
            os.unlink(self.path)          # 半截文件不能留着占空间
        except OSError:
            pass

    def finish(self) -> Dict[str, Any]:
        try:
            self._fh.flush()
            os.fsync(self._fh.fileno())
        finally:
            self._fh.close()
        if self.size == 0:
            self.abort()
            raise UnsupportedMedia('空文件')

        record = {
            'id': self.upload_id,
            'session_id': self.session_id,
            'filename': self.filename,
            'stored_path': str(self.path),
            'content_type': self.content_type,
            'size_bytes': self.size,
            'sha256': self._hash.hexdigest(),
            'uploaded_at': _now_iso(),
        }
        with write_tx() as conn:
            repo.insert(conn, record)
        log_event('info', 'file_uploaded', upload_id=self.upload_id,
                  filename=self.filename, size=self.size,
                  session_id=self.session_id)
        return {key: record[key] for key in
                ('id', 'session_id', 'filename', 'content_type',
                 'size_bytes', 'sha256', 'uploaded_at')}


def list_files(session_id: Optional[str], limit: int = 50,
               offset: int = 0) -> List[Dict[str, Any]]:
    with read_tx() as conn:
        rows = repo.list_recent(conn, session_id, limit, offset)
    return [dict(row) for row in rows]


def get_file(upload_id: str) -> Dict[str, Any]:
    with read_tx() as conn:
        row = repo.get(conn, upload_id)
    if row is None:
        raise NotFound('文件不存在：%s' % upload_id, {'upload_id': upload_id})
    data = dict(row)
    path = Path(data['stored_path'])
    if not path.is_file():
        # 库里有记录但磁盘没了：如实报错，不要让下载接口 500
        raise NotFound('文件记录存在但磁盘上找不到：%s' % data['filename'],
                       {'upload_id': upload_id})
    data['_path'] = path
    return data
