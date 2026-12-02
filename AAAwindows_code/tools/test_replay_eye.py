#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回放瞳孔通道回归：库里的 eye_data 能不能被选段列出来、载入、画出来。

覆盖三处：
  1. `list_db_sources()` 能列出「瞳孔直径」这一项（否则选段页勾不到）；
  2. `load_db_packets(include={'eye'})` 产出 kind='eye' 的包，左右眼取平均；
  3. `PlaybackPage` 拿到这一路数据不报错，曲线进缓冲。

运行：
    .venv\\Scripts\\python.exe tools/test_replay_eye.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5 import QtWidgets                                    # noqa: E402

from core.db_storage import SensorDB                           # noqa: E402
from ui.buffers import LiveBuffers                             # noqa: E402
from ui.replay import list_db_sources, load_db_packets         # noqa: E402
from ui.window import MonitorWindow                            # noqa: E402
from core.config import Config                                 # noqa: E402

PASSED = []
FAILED = []


def check(name: str, condition: bool, detail: str = '') -> None:
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


def make_db(tmp: str) -> str:
    """造一个只有眼动数据的会话库：3 帧有效 + 1 帧双眼无效。"""
    storage = SensorDB(data_dir=tmp, session_subdir='A/测试_20261202_150000')
    rows = [
        ('2026-12-02 15:00:00.100000', {'left_pupil': 3.10, 'right_pupil': 3.30}),
        ('2026-12-02 15:00:00.108000', {'left_pupil': 3.14, 'right_pupil': 3.34}),
        ('2026-12-02 15:00:00.116000', {'left_pupil': 3.18, 'right_pupil': 3.38}),
        ('2026-12-02 15:00:00.124000', {'left_pupil': None, 'right_pupil': None}),
    ]
    for ts, value in rows:
        storage.insert('eye_data', value, ts)
    storage.commit()
    return storage.db_path


def test_sources(db_path: str) -> None:
    print('\n[1] 选段页能列出「瞳孔直径」')
    sources = list_db_sources(db_path)
    eye = [item for item in sources if item[0] == 'eye']
    check('列表里有 eye 这一项', bool(eye), str(sources))
    if eye:
        key, group, name, count = eye[0]
        check('分组是「眼动仪」', group == '眼动仪', group)
        check('名称是「瞳孔直径」', name == '瞳孔直径', name)
        check('行数 = 4', count == 4, str(count))


def test_load(db_path: str) -> None:
    print('\n[2] 载入：只取 eye，左右取平均，无效帧丢弃')
    packets = load_db_packets(db_path, include={'eye'})
    eye = [item for item in packets if item[1] == 'eye']
    check('产出 3 个 eye 包（无效帧被丢）', len(eye) == 3, str(len(eye)))
    check('全部是 eye 类型', all(p[1] == 'eye' for p in eye), str(set(p[1] for p in packets)))
    values = [round(p[2]['PUPIL'], 2) for p in eye]
    check('取左右平均 3.20 / 3.24 / 3.28', values == [3.20, 3.24, 3.28], str(values))

    only_ecg = load_db_packets(db_path, include={'ecg'})
    check('不勾 eye 时不载入眼动', not [p for p in only_ecg if p[1] == 'eye'],
          str(len(only_ecg)))


def test_page() -> None:
    print('\n[3] 回放页：建图与喂数不报错')
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = MonitorWindow(LiveBuffers(), session_info={'db_path': 'X:/demo.db'},
                           config=Config())
    page = window.playback_page
    page._build_charts(['eye'])
    check('瞳孔图已建出来', 'eye' in page._charts, str(list(page._charts)))

    snapshot = window.buffers.snapshot()
    window.buffers.publish_eye({'PUPIL': 3.52})
    snapshot = window.buffers.snapshot()
    snapshot['rates'] = {'pupil': 118.0}
    snapshot['counters']['pupil_samples'] = 1
    try:
        page.on_data(snapshot)
        ok = True
        detail = ''
    except Exception as exc:                        # noqa: BLE001
        ok = False
        detail = repr(exc)
    check('on_data 不抛异常', ok, detail)
    check('缓冲里记下了瞳孔点', snapshot['pupil'][-1] == 3.52, str(snapshot['pupil'][-3:]))
    window.close()


def main() -> int:
    tmp = tempfile.mkdtemp(prefix='hcp_eye_replay_')
    try:
        db_path = make_db(tmp)
        test_sources(db_path)
        test_load(db_path)
        test_page()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    total = len(PASSED) + len(FAILED)
    print('\n{} / {} 通过'.format(len(PASSED), total))
    if FAILED:
        print('失败项：' + '、'.join(FAILED))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
