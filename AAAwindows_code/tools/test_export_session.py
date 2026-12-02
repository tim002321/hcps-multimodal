#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话导出回归：CSV / Excel / meta 三样都要对得上。

关键口径：
  * CSV 每模态一张，列 = 时间 + 字段并集，数组保留为 JSON（不拆列）；
  * Excel 每表一个 sheet，超 XLSX_MAX_ROWS 截断并在 meta 里记；
  * meta.json 要有行数、起止时间、行速率、列名，事后能对着原始库核对。

运行：
    .venv\\Scripts\\python.exe tools/test_export_session.py
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from core.db_storage import SensorDB                       # noqa: E402
from core.export_session import export_session, summary_line  # noqa: E402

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
    storage = SensorDB(data_dir=tmp, session_subdir='A/导出_20261202_160000')
    base = '2026-12-02 16:00:00.'
    for i in range(5):
        storage.insert('ecg_data', {'ECG': {'ECG': [float(i), float(i + 1)], '体温': 36.5}}, base + '%06d' % (i * 320))
    for i in range(4):
        storage.insert('eye_data', {'left_pupil': 3.1 + i * 0.01, 'right_pupil': 3.2,
                                    'source': 'tcp'}, base + '%06d' % (i * 8500))
    storage.insert('bracelet_ppg_data', {'PPG': [{'PPG1': 1, 'PPG2': 2}]}, base + '000001')
    storage.commit()
    return storage.db_path


def main() -> int:
    tmp = tempfile.mkdtemp(prefix='hcp_export_')
    try:
        db_path = make_db(tmp)
        out_dir = os.path.join(tmp, 'out')

        print('\n[1] 导出 CSV + Excel + meta')
        report = export_session(db_path, out_dir, formats=('csv', 'xlsx'))
        target = report['output_dir']
        check('建了输出目录', os.path.isdir(target), target)
        for name in ('ecg_data', 'eye_data', 'bracelet_ppg_data'):
            check('{} CSV 存在'.format(name),
                  os.path.exists(os.path.join(target, name + '.csv')))
        check('session.xlsx 存在', os.path.exists(os.path.join(target, 'session.xlsx')))
        check('meta.json 存在', os.path.exists(os.path.join(target, 'meta.json')))

        print('\n[2] CSV 内容：列头 + 行数 + 数组保留为 JSON')
        with open(os.path.join(target, 'ecg_data.csv'), encoding='utf-8-sig') as handle:
            rows = list(csv.reader(handle))
        check('ecg 表 5 行数据 + 1 行列头', len(rows) == 6, str(len(rows)))
        check('列头第一列是 time', rows[0][0] == 'time', str(rows[0]))
        check('列头包含 ECG 字段', 'ECG' in rows[0], str(rows[0]))
        cell = rows[1][rows[0].index('ECG')]
        check('ECG 单元格保留为 JSON（不拆列）', cell.startswith('{') and '"ECG"' in cell, cell)

        with open(os.path.join(target, 'eye_data.csv'), encoding='utf-8-sig') as handle:
            eye_rows = list(csv.reader(handle))
        check('eye 表 4 行', len(eye_rows) == 5, str(len(eye_rows)))
        check('eye 表有 left_pupil 列', 'left_pupil' in eye_rows[0], str(eye_rows[0]))

        print('\n[3] meta.json 可信')
        meta = json.load(open(os.path.join(target, 'meta.json'), encoding='utf-8'))
        check('有来源库路径', meta['source_db'].endswith(os.path.basename(db_path)))
        check('ecg 行数记为 5', meta['tables']['ecg_data']['rows'] == 5,
              str(meta['tables']['ecg_data']))
        check('ecg 有时间跨度', meta['tables']['ecg_data']['span_sec'] > 0,
              str(meta['tables']['ecg_data'].get('span_sec')))
        check('ecg 有行速率', meta['tables']['ecg_data']['rows_per_sec'] is not None)
        check('eye 列里有 left_pupil', 'left_pupil' in meta['tables']['eye_data']['columns'])
        check('说明了时间基准', '本机时间' in meta['time_basis'], meta['time_basis'])

        print('\n[4] Excel 与 CSV 同名同表')
        from openpyxl import load_workbook
        book = load_workbook(os.path.join(target, 'session.xlsx'), read_only=True)
        names = set(book.sheetnames)
        check('sheet 含 ecg_data', 'ecg_data' in names, str(names))
        check('sheet 含 eye_data', 'eye_data' in names, str(names))
        book.close()

        print('\n[5] 汇总句')
        line = summary_line(report)
        check('汇总句里有表数与行数', '张表' in line and '行' in line, line)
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
