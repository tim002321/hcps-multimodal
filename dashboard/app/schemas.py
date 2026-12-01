# -*- coding: utf-8 -*-
"""接口的入参与出参模型。校验全部在边界完成，服务层默认拿到的是干净数据。"""
from __future__ import annotations

import math
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

CHANNEL_PATTERN = r'^[A-Za-z0-9_.\-]{1,64}$'


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: Optional[str] = Field(default=None, max_length=64,
                              description='留空由服务端生成；主程序可以传自己的会话号')
    subject: str = Field(default='', max_length=64)
    task: str = Field(default='', max_length=128)
    source: str = Field(default='pyqt_main', max_length=64)

    @field_validator('subject', 'task', 'source')
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


class SessionOut(BaseModel):
    model_config = ConfigDict(extra='forbid')

    id: str
    subject: str
    task: str
    source: str
    started_at: str
    ended_at: Optional[str] = None
    created_at: str
    sample_count: int = 0
    channel_count: int = 0


class SampleIn(BaseModel):
    model_config = ConfigDict(extra='forbid')

    ts: float = Field(ge=0, description='会话内相对时间（秒）')
    channel: str = Field(pattern=CHANNEL_PATTERN)
    value: float

    @field_validator('value')
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError('value 必须是有限数（不能是 NaN / inf）')
        return value

    @field_validator('ts')
    @classmethod
    def _finite_ts(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError('ts 必须是有限数')
        return value


class IngestRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    samples: List[SampleIn] = Field(min_length=1, max_length=20000)


class IngestResult(BaseModel):
    accepted: int
    duplicated: int
    channels: int


class SummaryItem(BaseModel):
    channel: str
    count: int
    first_ts: float
    last_ts: float
    min: float
    max: float
    mean: float
    last: float


class UploadOut(BaseModel):
    id: str
    session_id: Optional[str] = None
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    uploaded_at: str


class HealthOut(BaseModel):
    status: str
    db: str
    uptime_sec: float
    version: str
