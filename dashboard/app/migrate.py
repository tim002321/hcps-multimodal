# -*- coding: utf-8 -*-
"""极简迁移器：按文件名顺序执行 migrations/*.sql，记在 schema_version 里。

不用 Alembic：这个项目只有 SQLite 和几张表，Alembic 的目录与依赖成本大于收益。
每次启动都跑一遍 apply_pending()，已应用的直接跳过（幂等），
新增的迁移文件按数字前缀排序执行，失败即中断并抛错。
"""
from __future__ import annotations

import re
from pathlib import Path

from app.db import write_tx
from app.jsonlog import log_event

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / 'migrations'
_FILE_RE = re.compile(r'^(\d+)_(.+)\.sql$')


def _applied_versions() -> set[int]:
    from app.db import read_tx
    with read_tx() as conn:
        try:
            rows = conn.execute('SELECT version FROM schema_version').fetchall()
        except Exception:                        # 第一次启动，表还不存在
            return set()
    return {int(row['version']) for row in rows}


def apply_pending() -> list[int]:
    """返回本次实际执行的版本号列表。"""
    files = []
    for path in sorted(MIGRATIONS_DIR.glob('*.sql')):
        match = _FILE_RE.match(path.name)
        if not match:
            continue
        files.append((int(match.group(1)), path))

    applied = _applied_versions()
    done: list[int] = []
    for version, path in files:
        if version in applied:
            continue
        sql = path.read_text(encoding='utf-8')
        with write_tx() as conn:
            # executescript 会隐式提交，所以这里自己管语句拆分
            for statement in _split(sql):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES (?, datetime('now'))", (version,))
        done.append(version)
        log_event('info', 'migration_applied', version=version, file=path.name)
    return done


def _split(sql: str) -> list[str]:
    """按分号切语句，忽略 `--` 注释行。迁移文件里没有存储过程，够用。"""
    cleaned = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith('--') or not stripped:
            continue
        cleaned.append(line)
    body = '\n'.join(cleaned)
    return [part.strip() for part in body.split(';') if part.strip()]


if __name__ == '__main__':
    print('applied:', apply_pending())
