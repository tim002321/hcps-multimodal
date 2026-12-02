#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验收补强回归：眼动/表情/体温特征、组合导出、延时统计、眼动抽稀。

对应协议 1.2a 第 7/9 条与「按模态导出」：
  * 眼动统计只按有效帧算，帧率与变化速率用真实时间戳；
  * 哈欠「没有记录」与「0 次」必须区分；
  * 导出可按表勾选，未勾的表不出文件；
  * 延时统计有样本、p95 可读；
  * 眼动入库抽稀（118→30 Hz）只影响写库，不影响计数。

运行：.venv\\Scripts\\python.exe tools/test_acceptance_v2.py
"""
from __future__ import annotations

import math
import os
import shutil
import sys
import tempfile
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from analysis.features import analyze_packets                  # noqa: E402
from core.db_storage import SensorDB                           # noqa: E402
from core.export_session import export_session, list_export_tables  # noqa: E402
from core.latency import LATENCY, describe                     # noqa: E402
from core.writer_thread import SensorWriter                    # noqa: E402
from devices.eye_tcp_receiver import EyeTcpReceiver            # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=''):
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


def make_packets():
    base = datetime(2026, 12, 2, 18, 30, 0).timestamp()
    packets = [(base + i * 0.1, 'ecg',
                {'ECG': {'ECG': [2048.0] * 80, '体温': 36.5 + 0.001 * i}})
               for i in range(300)]
    packets += [(base + i / 118.0, 'eye',
                 {'PUPIL': 3.2 + 0.15 * math.sin(i / 50.0)}) for i in range(3540)]
    return base, packets


def test_features():
    print('\n[1] 眼动 / 表情 / 体温特征')
    base, packets = make_packets()
    yawns = [{'time': '2026-12-02 18:30:05.000000', 'duration': 4.2},
             {'time': '2026-12-02 18:30:15.000000', 'duration': 3.6}]
    result = analyze_packets(packets, preset='full', yawn_events=yawns)
    eye = result['眼动']
    check('眼动算出来了', eye['状态'] == 'ok', eye['状态'])
    check('平均瞳孔 ≈ 3.20', abs(eye['特征']['平均瞳孔'] - 3.202) < 0.01,
          str(eye['特征'].get('平均瞳孔')))
    check('帧率 ≈ 118', abs(eye['特征']['帧率'] - 118.0) < 1.5, str(eye['特征'].get('帧率')))
    check('有效帧数 3540', eye['特征']['有效帧数'] == 3540)

    face = result['表情']
    check('哈欠 2 次', face['特征']['哈欠次数'] == 2, str(face['特征']))
    check('频次 = 4 次/分', abs(face['特征']['哈欠频次'] - 4.0) < 0.2,
          str(face['特征'].get('哈欠频次')))

    temp = result['体温']
    check('体温斜率 ≈ 0.6 ℃/分', abs(temp['特征']['体温斜率'] - 0.6) < 0.05,
          str(temp['特征'].get('体温斜率')))

    none_face = analyze_packets(packets, preset='full', yawn_events=None)['表情']
    check('没有哈欠表 → n/a（不是 0 次）', none_face['状态'] == 'n/a', none_face['状态'])
    zero_face = analyze_packets(packets, preset='full', yawn_events=[])['表情']
    check('有表但 0 次 → ok 且为 0', zero_face['状态'] == 'ok'
          and zero_face['特征']['哈欠次数'] == 0)


def test_export_include(tmp):
    print('\n[2] 组合导出：只导勾选的表')
    db = SensorDB(data_dir=tmp, session_subdir='A/EXP')
    for i in range(20):
        db.insert('ecg_data', 2048.0, '2026-12-02 19:00:%02d.%06d' % (i // 10, i))
    for i in range(10):
        db.insert('eye_data', {'left_pupil': 3.2}, '2026-12-02 19:00:%02d.%06d' % (i // 10, i))
    db.commit()
    tables = [name for name, _title, _n in list_export_tables(db.db_path)]
    check('列出的表含 ecg/eye', 'ecg_data' in tables and 'eye_data' in tables, str(tables))
    report = export_session(db.db_path, os.path.join(tmp, 'out_inc'),
                            formats=('csv', 'xlsx'), include=['eye_data'])
    check('只导出 eye_data', list(report['tables']) == ['eye_data'], str(list(report['tables'])))
    check('未勾的表没有 CSV',
          not os.path.exists(os.path.join(report['output_dir'], 'ecg_data.csv')))


def test_latency(tmp):
    print('\n[3] 延时统计')
    db = SensorDB(data_dir=tmp, session_subdir='A/LAT')

    class Recorder:            # 写库线程要求 recorder 有 flush()
        def __init__(self, storage):
            self.storage = storage

        def flush(self):
            self.storage.commit()

    writer = SensorWriter(Recorder(db), flush_interval=0.05)
    writer.start()
    for _ in range(100):
        writer.submit(lambda: db.insert('ecg_data', 1.0, '2026-12-02 19:10:00.000000'))
    writer.drain()
    writer.stop()
    summary = LATENCY.summary()
    check('有 writer_wait 样本', 'writer_wait' in summary, str(list(summary)))
    check('p95 可读', isinstance(summary['writer_wait']['p95_ms'], float))
    check('描述句含阈值', '阈值 50 ms' in describe(summary), describe(summary))

    from core.latency import record_to
    record_to(db)
    db.commit()
    import sqlite3
    conn = sqlite3.connect(db.db_path)
    rows = conn.execute('SELECT COUNT(*) FROM latency_stats').fetchone()[0]
    conn.close()
    check('延时统计可写入会话库', rows == 1, str(rows))


def test_eye_decimation():
    print('\n[4] 眼动入库抽稀')
    class Rec:
        def __init__(self):
            self.rows = []

        def record_eye_tcp(self, row, ts=None, enqueued_at=None):
            self.rows.append(row)
            return True

    rec = Rec()
    rx = EyeTcpReceiver(recorder=rec, store_hz=30.0, source_hz=118.0)
    check('步长 4', rx._store_step == 4, str(rx._store_step))
    for i in range(40):
        rx._handle({'timestamp': 1794907160000 + i * 8, 'leftPupil': 3.2, 'rightPupil': 3.3})
    check('40 帧入库 10 帧', len(rec.rows) == 10, str(len(rec.rows)))
    check('跳过 30 帧', rx.skipped == 30, str(rx.skipped))


def main() -> int:
    tmp = tempfile.mkdtemp(prefix='hcp_acc_')
    try:
        test_features()
        test_export_include(tmp)
        test_latency(tmp)
        test_eye_decimation()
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
