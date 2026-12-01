# -*- coding: utf-8 -*-
"""零散的小工具。"""
from __future__ import annotations

import os
import re

_UNSAFE = re.compile(r'[\x00-\x1f<>:"|?*]')


def safe_filename(name: str, max_len: int = 120) -> str:
    """把客户端给的文件名收敛成安全的形式。

    只取 basename（去掉 `../` 这类路径穿越），替换 Windows 不允许的字符，
    去掉结尾的点和空格（Windows 会静默截断，导致文件名对不上）。
    """
    base = os.path.basename((name or '').replace('\\', '/')).strip()
    base = _UNSAFE.sub('_', base).strip('. ')
    if not base:
        base = 'file'
    stem, ext = os.path.splitext(base)
    if len(stem) > max_len:
        stem = stem[:max_len]
    return stem + ext[:16]
