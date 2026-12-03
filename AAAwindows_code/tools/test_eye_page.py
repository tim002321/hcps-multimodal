#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""眼动页显示口径回归：左眼 / 右眼 / 平均三个框，以及无效值怎么显示。

为什么要测：这三个框的取值口径（各自独立、无效显示 --、平均只按有效眼算）
是验收时会盯的点，写在页面里容易某次重构被改掉。

运行：
    .venv\\Scripts\\python.exe tools/test_eye_page.py
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5 import QtWidgets                                # noqa: E402

from core.config import Config                             # noqa: E402
from ui.buffers import LiveBuffers                         # noqa: E402
from ui.window import MonitorWindow                        # noqa: E402

PASSED = []
FAILED = []


def check(name: str, condition: bool, detail: str = '') -> None:
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


class StubService:
    """假的眼动接收器：只提供页面用到的两个方法。"""

    def __init__(self, left, right, received=100, rate=118.0):
        values = [v for v in (left, right) if v is not None]
        self._pupil = {'left': left, 'right': right,
                       'avg': (sum(values) / len(values)) if values else None}
        self._received = received
        self._rate = rate

    def stats(self):
        return {'transport': 'tcp', 'connected': True, 'host': '192.168.2.98',
                'port': 7901, 'peer': '192.168.2.98:7901', 'received': self._received,
                'parsed': self._received, 'failed': 0, 'written': self._received,
                'write_errors': 0, 'rate': self._rate, 'last_error': ''}

    def latest_pupil(self):
        return dict(self._pupil)

    def latest(self):
        return None


def texts(page):
    return {key: tile.value.text() for key, tile in page.pupil_tiles.items()}


def main() -> int:
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])   # noqa: F841
    window = MonitorWindow(LiveBuffers(),
                           session_info={'db_path': 'X:/demo.db',
                                         'devices': ('ecg', 'bracelet', 'camera', 'eye')},
                           config=Config())
    page = [p for p in window.pages if type(p).__name__ == 'EyePage'][0]

    print('\n[1] 三个框都在')
    check('有 left/right/avg 三个数值框',
          set(page.pupil_tiles) == {'left', 'right', 'avg'}, str(set(page.pupil_tiles)))
    from PyQt5.QtWidgets import QLabel

    titles = [page.pupil_tiles[k].findChildren(QLabel)[0].text() for k in ('left', 'right', 'avg')]
    check('标题分别是左眼/右眼/平均', titles == ['左眼瞳孔', '右眼瞳孔', '平均瞳孔'], str(titles))

    print('\n[2] 双眼都有效：各自显示自己的值')
    window.eye_service = StubService(3.20, 3.30)
    page.on_tick({})
    got = texts(page)
    check('左眼 3.20', got['left'] == '3.20', got['left'])
    check('右眼 3.30', got['right'] == '3.30', got['right'])
    check('平均 3.25（两者均值）', got['avg'] == '3.25', got['avg'])

    print('\n[3] 只剩一只眼：有效的那只照常，另一只显示 --')
    window.eye_service = StubService(3.20, None)
    page.on_tick({})
    got = texts(page)
    check('左眼仍显示 3.20', got['left'] == '3.20', got['left'])
    check('右眼显示 --', got['right'] == '--', got['right'])
    check('平均取有效眼 = 3.20', got['avg'] == '3.20', got['avg'])

    print('\n[4] 双眼都无效：三个框都 --')
    window.eye_service = StubService(None, None)
    page.on_tick({})
    got = texts(page)
    check('三个框都是 --', set(got.values()) == {'--'}, str(got))

    window.close()
    total = len(PASSED) + len(FAILED)
    print('\n{} / {} 通过'.format(len(PASSED), total))
    if FAILED:
        print('失败项：' + '、'.join(FAILED))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
