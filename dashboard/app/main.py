# -*- coding: utf-8 -*-
"""应用装配：中间件 → 路由 → 静态前端。

启动顺序：先装日志 → 建/迁移库 → 再对外服务。迁移失败就不要起来，
带病运行比直接失败更难排查。
"""
from __future__ import annotations

import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import BASE_DIR, SETTINGS
from app.db import close_thread_connection, read_tx
from app.errors import register_exception_handlers
from app.features.files.router import router as files_router
from app.features.metrics.router import router as metrics_router
from app.features.sessions.router import router as sessions_router
from app.jsonlog import RequestContextMiddleware, log_event, setup_logging
from app.migrate import apply_pending

VERSION = '0.1.0'
STARTED_AT = time.time()
STATIC_DIR = BASE_DIR / 'static'


@asynccontextmanager
async def lifespan(_app: FastAPI):
    setup_logging(SETTINGS.log_level)
    applied = apply_pending()
    log_event('info', 'app_started', version=VERSION,
              db=str(SETTINGS.db_path), migrations=applied,
              upload_dir=str(SETTINGS.upload_dir))
    try:
        yield
    finally:
        close_thread_connection()
        log_event('info', 'app_stopped', uptime_sec=round(time.time() - STARTED_AT, 1))


app = FastAPI(
    title=SETTINGS.app_name,
    version=VERSION,
    lifespan=lifespan,
    docs_url='/api/docs',
    openapi_url='/api/openapi.json',
)

# CORS 用显式来源：只允许本机看板自己，不给通配符
app.add_middleware(
    CORSMiddleware,
    allow_origins=SETTINGS.cors_origins,
    allow_credentials=False,
    allow_methods=['GET', 'POST', 'DELETE', 'OPTIONS'],
    allow_headers=['*'],
    expose_headers=['x-request-id'],
)
app.add_middleware(RequestContextMiddleware)

register_exception_handlers(app)

app.include_router(sessions_router)
app.include_router(metrics_router)
app.include_router(files_router)


@app.get('/health', tags=['ops'], summary='存活探针')
def health() -> JSONResponse:
    try:
        with read_tx() as conn:
            conn.execute('SELECT 1').fetchone()
        db_state = 'ok'
        status = 'ok'
    except Exception as exc:                        # noqa: BLE001
        db_state = 'error: %s' % exc.__class__.__name__
        status = 'degraded'
    return JSONResponse(status_code=200 if status == 'ok' else 503, content={
        'status': status, 'db': db_state,
        'uptime_sec': round(time.time() - STARTED_AT, 1), 'version': VERSION,
    })


@app.get('/ready', tags=['ops'], summary='就绪探针（迁移完成、目录可写）')
def ready() -> JSONResponse:
    checks = {'db': False, 'uploads': False, 'migrations': False}
    try:
        with read_tx() as conn:
            conn.execute('SELECT 1 FROM sessions LIMIT 1')
        checks['db'] = True
        with read_tx() as conn:
            row = conn.execute('SELECT MAX(version) AS v FROM schema_version').fetchone()
        checks['migrations'] = bool(row and row['v'])
    except Exception:                               # noqa: BLE001
        pass
    # 真写一个文件再删掉，比 is_dir() 更能证明"能落盘"（只读挂载会在这里露馅）
    try:
        upload_dir = Path(SETTINGS.upload_dir)
        upload_dir.mkdir(parents=True, exist_ok=True)
        probe = upload_dir / '.ready_probe'
        probe.write_text('ok', encoding='utf-8')
        probe.unlink()
        checks['uploads'] = True
    except Exception:                               # noqa: BLE001
        checks['uploads'] = False
    ok = all(checks.values())
    return JSONResponse(status_code=200 if ok else 503,
                        content={'ready': ok, 'checks': checks})


@app.get('/', include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / 'index.html')


# 放在最后：/api/* 优先匹配，其余交给静态目录
app.mount('/', StaticFiles(directory=str(STATIC_DIR), html=True), name='static')
