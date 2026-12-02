#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""时钟状态回归：偏差怎么显示、超阈值怎么标、记进库的是什么。

协议 1.2a-6 要「可核查」。这里的口径是：取不到就明说取不到（不编 0），
偏差超阈值标红；写库只写一条 time_sync，不改别的表。

运行：
    .venv\\Scripts\\python.exe tools/test_clock_sync.py
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from core import clock_sync                                  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=''):
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


print('\n[1] 描述口径')
text, level = clock_sync.describe(None)
check('没有信息时给「未检测」', '未检测' in text and level == 'unknown', text)

text, level = clock_sync.describe({'available': False, 'error': '时间服务未启动'})
check('不可用时把原因说出来', '时间服务未启动' in text and level == 'unknown', text)

text, level = clock_sync.describe({'available': True, 'source': 'time.windows.com,0x9',
                                   'offset_sec': 0.012}, warn_sec=1.0)
check('正常偏差 → ok', level == 'ok', text)
check('显示成毫秒整数', '12 ms' in text.replace('+', ''), text)

text, level = clock_sync.describe({'available': True, 'source': 'ntp.aliyun.com',
                                   'offset_sec': -2.5}, warn_sec=1.0)
check('超阈值 → bad', level == 'bad', text)
check('带正负号', '-2500 ms' in text, text)

text, level = clock_sync.describe({'available': True, 'source': 'local'}, warn_sec=1.0)
check('没给偏差时不算坏', level == 'ok' and '未给偏差' in text, text)

print('\n[2] 写库')


class StubStorage:
    def __init__(self):
        self.rows = []

    def insert(self, table, value, ts=None):
        self.rows.append((table, value, ts))


storage = StubStorage()
ok = clock_sync.record(storage, {'available': True, 'source': 'time.windows.com',
                                 'offset_sec': 0.0123}, table='time_sync')
check('写入成功', ok is True)
check('表名是 time_sync', storage.rows and storage.rows[0][0] == 'time_sync')
row = storage.rows[0][1]
check('带了 offset_ms', abs(row.get('offset_ms') - 12.3) < 1e-6, str(row.get('offset_ms')))
check('带了 checked_at', bool(row.get('checked_at')), str(row))
check('原始字段保留（source）', row.get('source') == 'time.windows.com')

print('\n[3] probe 的形状（不假设本机一定有 w32tm）')
info = clock_sync.probe()
check('返回必需字段', set(info) >= {'available', 'source', 'offset_sec', 'error'}, str(info.keys()))
check('available 是布尔', isinstance(info['available'], bool))
check('offsets 不是字符串', info['offset_sec'] is None or isinstance(info['offset_sec'], float))

total = len(PASSED) + len(FAILED)
print('\n{} / {} 通过'.format(len(PASSED), total))
raise SystemExit(0 if not FAILED else 1)
