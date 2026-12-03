# -*- coding: utf-8 -*-
"""会话库导出：把一次采集的原始数据按模态拆成 CSV / Excel，并附一份 meta。

协议 1.2a-7/10/11 要「结构化存储、结构化查看、结构化导出」「原始数据导出」。
库里存的是 `(time, value)`，value 是 JSON —— 直接给甲方等于没整理。这里做一层展开：

    <输出目录>/<会话名>/
        ├─ ecg_data.csv         一行一个采样包，列 = 时间 + 字段（数组仍以 JSON 留在单元格）
        ├─ bracelet_ppg_data.csv
        ├─ eye_data.csv
        ├─ ...
        ├─ session.xlsx         每张表一个 sheet（超过 xlsx_max_rows 截断并记在 meta）
        └─ meta.json            表清单、行数、起止时间、字段、行速率、导出时间

为什么数组不拆列：心电一包 80 点，拆成 80 列既不好读也没法分析；需要逐点时用 CSV 再展开。
Excel 上限 1048576 行/表，48 小时的 eye_data 会远超，所以默认每表最多导 10 万行并明确告知。
"""
from __future__ import annotations

import csv
import json
import os
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

EXPORT_VERSION = 1
# Excel 单表行数上限的保守值：越过 100 万行 Excel 会直接打不开，这里留足余量
XLSX_MAX_ROWS = 100000
# 常见表的导出顺序（不在这里的表按字母序跟在后面）
TABLE_ORDER = [
    'ecg_data', 'breath_data', 'triaxial_data', 'temperature_data',
    'bracelet_ppg_data', 'bracelet_accel_data', 'bracelet_gsr_data',
    'bracelet_skin_temp', 'bracelet_battery',
    'eye_data', 'yawn_events', 'time_sync',
    'camera_frames', 'camera_sessions', 'camera_videos',
]
TIME_FORMAT = '%Y-%m-%d %H:%M:%S.%f'


def _table_names(conn: sqlite3.Connection) -> List[str]:
    names = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    ordered = [name for name in TABLE_ORDER if name in names]
    ordered += sorted(name for name in names if name not in ordered)
    return ordered


def _parse(value: Any) -> Any:
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return ''
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            return float(text)
        except ValueError:
            return text


def _cell(value: Any) -> Any:
    """写 CSV/Excel 用的单元格：标量原样，数组/对象转紧凑 JSON。"""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return value


def _rows_of_table(conn: sqlite3.Connection, table: str) -> Tuple[List[str], List[List[Any]], Dict[str, Any]]:
    """读一张表 → (列名, 数据行, 概况)。列按首次出现顺序合并。"""
    columns: List[str] = ['time']
    seen = set(columns)
    rows: List[List[Any]] = []
    first_time = last_time = ''
    try:
        cursor = conn.execute('SELECT time, value FROM "{}" ORDER BY rowid'.format(table))
    except sqlite3.Error as exc:
        return columns, rows, {'error': str(exc)}

    for ts, value in cursor:
        parsed = _parse(value)
        row: List[Any] = [ts]
        if isinstance(parsed, dict):
            for key, item in parsed.items():
                if key not in seen:
                    seen.add(key)
                    columns.append(key)
                row.append(_cell(item))
        elif isinstance(parsed, list):
            if 'value' not in seen:
                seen.add('value')
                columns.append('value')
            row.append(_cell(parsed))
        else:
            if 'value' not in seen:
                seen.add('value')
                columns.append('value')
            row.append(parsed)
        # 前面行短（列后出现）时补空，保证矩阵等宽
        rows.append(row)
        if not first_time:
            first_time = ts
        last_time = ts

    for row in rows:
        if len(row) < len(columns):
            row.extend([''] * (len(columns) - len(row)))

    span = 0.0
    try:
        span = (datetime.strptime(last_time, TIME_FORMAT)
                - datetime.strptime(first_time, TIME_FORMAT)).total_seconds()
    except (ValueError, TypeError):
        span = 0.0
    profile = {
        'rows': len(rows),
        'first_time': first_time,
        'last_time': last_time,
        'span_sec': round(span, 3),
        # 按行估，不是"设备采样率"：一包心电 80 点，行速率 ≠ 采样率，meta 里写清楚
        'rows_per_sec': round(len(rows) / span, 2) if span > 0 else None,
    }
    return columns, rows, profile


def _write_csv(path: str, columns: List[str], rows: List[List[Any]]) -> None:
    with open(path, 'w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)


def _xlsx_cell(value: Any) -> Any:
    """Excel 单元格口径：去掉控制字符（openpyxl 会抛 IllegalCharacter）、超长截断。

    现场 AOI 名称、备注里出现过 \x00/\x01（设备固件写坏），一条脏字符串
    会让整份 xlsx 导出失败；Excel 单元格上限 32767 字符，超了也会打不开。
    """
    if isinstance(value, str):
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        return ILLEGAL_CHARACTERS_RE.sub('', value)[:32767]
    return value


def _write_xlsx(path: str, tables: Dict[str, Tuple[List[str], List[List[Any]]]]) -> List[str]:
    """每表一个 sheet；超行数的按 XLSX_MAX_ROWS 截断，返回被截断的表名。"""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    book = Workbook(write_only=True)
    truncated: List[str] = []
    for name, (columns, rows) in tables.items():
        rows = rows[:XLSX_MAX_ROWS]
        if len(rows) >= XLSX_MAX_ROWS:
            truncated.append(name)
        sheet = book.create_sheet(title=name[:31])
        header = []
        for text in columns:
            cell = WriteOnlyCell(sheet, value=_xlsx_cell(text))
            header.append(cell)
        sheet.append(header)
        for row in rows:
            sheet.append([_xlsx_cell(_cell(value)) for value in row])
    book.save(path)
    return truncated


def list_export_tables(db_path: str) -> List[Tuple[str, str, int]]:
    """列出可导出的表 [(表名, 中文名, 行数)]，供界面勾选。

    中文名只覆盖常见表，其余直接显示表名——不猜，避免猜错比不写更糟。
    """
    labels = {
        'ecg_data': '心电', 'breath_data': '呼吸', 'triaxial_data': '三轴',
        'temperature_data': '体温', 'bracelet_ppg_data': 'PPG', 'bracelet_accel_data': '腕部三轴',
        'bracelet_gsr_data': '皮电', 'bracelet_skin_temp': '肤温', 'bracelet_battery': '电量',
        'eye_data': '眼动（瞳孔）', 'yawn_events': '哈欠事件', 'time_sync': '时钟状态',
        'latency_stats': '延时统计', 'camera_frames': '摄像头帧',
    }
    if not db_path or not os.path.exists(db_path):
        return []
    conn = sqlite3.connect('file:{}?mode=ro'.format(db_path.replace(os.sep, '/')), uri=True)
    try:
        result = []
        for name in _table_names(conn):
            try:
                count = conn.execute('SELECT COUNT(*) FROM "{}"'.format(name)).fetchone()[0]
            except sqlite3.Error:
                continue
            result.append((name, labels.get(name, name), int(count)))
        return result
    finally:
        conn.close()


def export_session(db_path: str, out_dir: str,
                   formats: Tuple[str, ...] = ('csv', 'xlsx'),
                   progress=None, include: Optional[List[str]] = None) -> Dict[str, Any]:
    """导出一次会话，返回报告（也写进 meta.json）。

    `progress(done, total, table)` 可选，界面用它显示进度。
    """
    if not db_path or not os.path.exists(db_path):
        raise FileNotFoundError(db_path)

    session_name = os.path.splitext(os.path.basename(db_path))[0]
    target = os.path.join(out_dir, session_name)
    os.makedirs(target, exist_ok=True)

    conn = sqlite3.connect('file:{}?mode=ro'.format(db_path.replace(os.sep, '/')), uri=True)
    report: Dict[str, Any] = {
        'export_version': EXPORT_VERSION,
        'source_db': os.path.abspath(db_path),
        'exported_at': datetime.now().strftime(TIME_FORMAT),
        'output_dir': os.path.abspath(target),
        'formats': list(formats),
        'time_basis': 'time 列为采集时的本机时间（与各模态同一时钟）；设备原始时间见 ts_unix/ts_raw',
        'tables': {},
        'truncated_xlsx': [],
    }
    try:
        names = _table_names(conn)
        if include is not None:
            wanted = set(include)
            names = [name for name in names if name in wanted]
        collected: Dict[str, Tuple[List[str], List[List[Any]]]] = {}
        for index, name in enumerate(names, start=1):
            if progress:
                progress(index, len(names), name)
            columns, rows, profile = _rows_of_table(conn, name)
            if not rows:
                report['tables'][name] = dict(profile, exported=False, note='空表，未导出')
                continue
            collected[name] = (columns, rows)
            report['tables'][name] = dict(profile, exported=True, columns=columns)
            if 'csv' in formats:
                _write_csv(os.path.join(target, '{}.csv'.format(name)), columns, rows)
    finally:
        conn.close()

    if 'xlsx' in formats and collected:
        report['truncated_xlsx'] = _write_xlsx(os.path.join(target, 'session.xlsx'), collected)
        report['xlsx_max_rows'] = XLSX_MAX_ROWS

    with open(os.path.join(target, 'meta.json'), 'w', encoding='utf-8') as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    return report


def summary_line(report: Dict[str, Any]) -> str:
    """给界面用的一句话：导出了几张表、多少行、有没有截断。"""
    tables = report.get('tables') or {}
    exported = [name for name, item in tables.items() if item.get('exported')]
    rows = sum((tables[name].get('rows') or 0) for name in exported)
    text = '导出 {} 张表、{} 行 → {}'.format(len(exported), rows, report.get('output_dir', ''))
    if report.get('truncated_xlsx'):
        text += '（Excel 截断：{}，完整数据见 CSV）'.format('、'.join(report['truncated_xlsx']))
    return text
