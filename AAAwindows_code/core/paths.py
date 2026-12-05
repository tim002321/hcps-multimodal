# -*- coding: utf-8 -*-
"""只读资源的路径解析（从模型版精简而来，只保留 resource）。

本地目录约定：所有只读资源（models/、ui/assets/、config.ini 模板）都在
AAAwindows_code/ 下；运行数据在 data/（见 core/config.py 的 DATA_DIR）。
"""
from __future__ import annotations

import os

# AAAwindows_code/ 的绝对路径
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# 运行数据目录（与 core/config.py 的 DATA_DIR 一致）
DATA_DIR = os.path.join(APP_DIR, 'data')


def resource(*parts: str) -> str:
    """只读资源路径，例如 resource('models', '全数据_生理模型.joblib')。"""
    return os.path.join(APP_DIR, *parts)
