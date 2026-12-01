# -*- coding: utf-8 -*-
"""集中配置：全部来自环境变量，启动时一次性校验，不合法就快速失败。

不放任何密钥或路径默认值到代码里之外的地方；`.env` 不提交，只提交 `.env.example`。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent


def _env_str(key: str, default: str) -> str:
    value = os.environ.get(key, default)
    return value.strip()


def _env_int(key: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(key)
    if raw is None or raw.strip() == '':
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError('%s 必须是整数，当前是 %r' % (key, raw)) from exc
    if not low <= value <= high:
        raise RuntimeError('%s 必须在 %d~%d 之间，当前是 %d' % (key, low, high, value))
    return value


def _env_list(key: str, default: str) -> List[str]:
    raw = os.environ.get(key, default)
    return [item.strip() for item in raw.split(',') if item.strip()]


@dataclass(frozen=True)
class Settings:
    app_name: str
    db_path: Path
    upload_dir: Path
    max_upload_mb: int
    cors_origins: List[str]
    stream_queue_size: int
    log_level: str
    sample_retention_hours: int

    # ---------------------------------------------------------------- 校验
    def validate(self) -> 'Settings':
        """目录能建出来、容量参数说得通，否则直接抛错，不要带病启动。"""
        for path in (self.db_path.parent, self.upload_dir):
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise RuntimeError('目录不可写：%s（%s）' % (path, exc)) from exc
        if self.max_upload_mb < 1:
            raise RuntimeError('DASH_MAX_UPLOAD_MB 至少为 1')
        if not self.cors_origins:
            raise RuntimeError('DASH_CORS_ORIGINS 不能为空；生产环境请写明确的来源')
        return self


def load_settings() -> Settings:
    db_path = Path(_env_str('DASH_DB_PATH', str(BASE_DIR / 'data' / 'dashboard.db')))
    upload_dir = Path(_env_str('DASH_UPLOAD_DIR', str(BASE_DIR / 'data' / 'uploads')))
    settings = Settings(
        app_name=_env_str('DASH_APP_NAME', '实时数据看板'),
        db_path=db_path,
        upload_dir=upload_dir,
        max_upload_mb=_env_int('DASH_MAX_UPLOAD_MB', 512, 1, 8192),
        # 默认只放行本机：看板给主程序上报用，不需要暴露给外网
        cors_origins=_env_list('DASH_CORS_ORIGINS',
                               'http://127.0.0.1:8000,http://localhost:8000'),
        stream_queue_size=_env_int('DASH_STREAM_QUEUE', 2000, 100, 100000),
        log_level=_env_str('DASH_LOG_LEVEL', 'INFO').upper(),
        sample_retention_hours=_env_int('DASH_RETENTION_HOURS', 0, 0, 24 * 365),
    )
    return settings.validate()


SETTINGS = load_settings()
