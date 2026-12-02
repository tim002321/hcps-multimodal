"""QA 第三轮：边界与异常（空库、坏数据、时间断层、超长值、缺表）。"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import traceback
from datetime import datetime, timedelta

sys.path.insert(0, os.path.abspath('.'))
from analysis.features import analyze_packets
from core.db_storage import SensorDB
from core.export_session import export_session
from ui.replay import list_db_sources, load_db_packets

FIND = []
def case(name):
    def deco(fn):
        try:
            detail = fn()
            FIND.append(('OK', name, detail or ''))
            print('  [OK]   %-38s %s' % (name, detail or ''))
        except Exception as exc:
            FIND.append(('FAIL', name, '%s: %s' % (type(exc).__name__, exc)))
            print('  [FAIL] %-38s %s: %s' % (name, type(exc).__name__, exc))
            traceback.print_exc()
        return fn
    return deco

tmp = tempfile.mkdtemp(prefix='qa_edge_')

# ---------------- 1. 空库 ----------------
@case('空库：list_db_sources')
def _():
    db = SensorDB(data_dir=tmp, session_subdir='empty/a')
    os.makedirs(db.session_dir, exist_ok=True)
    conn = sqlite3.connect(db.db_path)
    conn.execute('CREATE TABLE ecg_data (time TEXT, value TEXT)')
    conn.commit(); conn.close()
    src = list_db_sources(db.db_path)
    assert src == [], src
    return '空表不列出'

@case('空库：load_db_packets')
def _():
    db = SensorDB(data_dir=tmp, session_subdir='empty/b')
    os.makedirs(db.session_dir, exist_ok=True)
    conn = sqlite3.connect(db.db_path)
    conn.execute('CREATE TABLE ecg_data (time TEXT, value TEXT)')
    conn.commit(); conn.close()
    pk = load_db_packets(db.db_path)
    assert pk == [], len(pk)
    return '返回空列表'

@case('空库：analyze_packets')
def _():
    res = analyze_packets([])
    assert res['心电']['状态'] == 'n/a'
    return res['眼动']['说明']

@case('空库：export_session')
def _():
    db = SensorDB(data_dir=tmp, session_subdir='empty/c')
    os.makedirs(db.session_dir, exist_ok=True)
    conn = sqlite3.connect(db.db_path)
    conn.execute('CREATE TABLE ecg_data (time TEXT, value TEXT)')
    conn.commit(); conn.close()
    rep = export_session(db.db_path, os.path.join(tmp, 'out_empty'))
    exported = [k for k, v in rep['tables'].items() if v.get('exported')]
    assert exported == [], exported
    return '0 张表导出，meta 仍生成'

# ---------------- 2. 只有眼动的库 ----------------
@case('只有眼动：分析各模态状态')
def _():
    db = SensorDB(data_dir=tmp, session_subdir='eye_only/a')
    for i in range(50):
        ts = (datetime(2026, 12, 2, 18, 0, 0)
              + timedelta(milliseconds=i * 8.5)).strftime('%Y-%m-%d %H:%M:%S.%f')
        db.insert('eye_data', {'left_pupil': 3.2, 'right_pupil': 3.3}, ts)
    db.commit()
    pk = load_db_packets(db.db_path)
    res = analyze_packets(pk)
    return '心电=%s PPG=%s GSR=%s 眼动=%s' % (
        res['心电']['状态'], res['手环PPG']['状态'], res['皮电GSR']['状态'],
        res['眼动']['状态'])

# ---------------- 3. 时间字符串非法 ----------------
@case('坏时间串：排序是否被破坏')
def _():
    db = SensorDB(data_dir=tmp, session_subdir='badtime/a')
    conn = db.conn
    conn.execute('CREATE TABLE IF NOT EXISTS ecg_data (time TEXT, value TEXT)')
    for i, t in enumerate(['2026-12-02 18:00:00.000000', 'NOT_A_TIME',
                           '2026-12-02 18:00:02.000000']):
        conn.execute('INSERT INTO ecg_data (time, value) VALUES (?,?)', (t, str(i)))
    conn.commit(); conn.close()
    pk = load_db_packets(db.db_path)
    order = [p[2]['ECG']['ECG'][0] for p in pk]
    return '读回顺序值=%s（应保持 0,1,2 或按解析后时间排）' % order

# ---------------- 4. value 不是合法 JSON ----------------
@case('坏 JSON：回放与导出是否兜住')
def _():
    db = SensorDB(data_dir=tmp, session_subdir='badjson/a')
    conn = db.conn
    conn.execute('CREATE TABLE IF NOT EXISTS ecg_data (time TEXT, value TEXT)')
    conn.execute("INSERT INTO ecg_data VALUES ('2026-12-02 18:00:00.000000','{oops')")
    conn.execute("INSERT INTO ecg_data VALUES ('2026-12-02 18:00:00.004000','12.5')")
    conn.commit(); conn.close()
    pk = load_db_packets(db.db_path, include={'ecg'})
    rep = export_session(db.db_path, os.path.join(tmp, 'out_badjson'))
    return '回放 %d 包，导出 %d 行' % (len(pk), rep['tables']['ecg_data']['rows'])

# ---------------- 5. 时间断层 ----------------
@case('时间断层 5 分钟：HRV 是否照算')
def _():
    import math
    fs = 250.0
    db = SensorDB(data_dir=tmp, session_subdir='gap/a')
    t0 = datetime(2026, 12, 2, 19, 0, 0)
    spf = 80
    for seg_start, seg_len in ((0, 20), (320, 20)):   # 中间断 5 分钟
        for p in range(int(seg_len * fs) // spf):
            samples = [2048 + 500 * math.sin((p * spf + k) / fs * 2 * math.pi * 1.25)
                       for k in range(spf)]
            ts = (t0 + timedelta(seconds=seg_start + p * spf / fs)).strftime(
                '%Y-%m-%d %H:%M:%S.%f')
            db.insert_many('ecg_data', samples, ts)
    db.commit()
    pk = load_db_packets(db.db_path, include={'ecg'})
    res = analyze_packets(pk, preset='full')
    f = res['心电']['特征']
    return '状态=%s bpm=%s sdnn=%s 采样率=%s' % (
        res['心电']['状态'], f.get('bpm'), f.get('sdnn'), res['心电']['采样率'])

# ---------------- 6. 超长 value（Excel 单元格上限） ----------------
@case('超长 JSON（4 万字符）：导出 Excel 是否崩')
def _():
    db = SensorDB(data_dir=tmp, session_subdir='longval/a')
    big = {'ECG': list(range(4000))}
    db.insert('ecg_data', big, '2026-12-02 19:30:00.000000')
    db.commit(); db.close()
    rep = export_session(db.db_path, os.path.join(tmp, 'out_long'))
    return '导出成功，行数 %d' % rep['tables']['ecg_data']['rows']

# ---------------- 7. 非法控制字符 ----------------
@case('含控制字符：Excel 是否报 IllegalCharacter')
def _():
    db = SensorDB(data_dir=tmp, session_subdir='ctrl/a')
    db.insert('ecg_data', {'note': 'a\x00b\x01c'}, '2026-12-02 19:40:00.000000')
    db.commit(); db.close()
    rep = export_session(db.db_path, os.path.join(tmp, 'out_ctrl'))
    return '导出成功'

# ---------------- 8. 缺表（老库没有 eye_data） ----------------
@case('老库缺 eye_data：回放/导出/分析')
def _():
    db = SensorDB(data_dir=tmp, session_subdir='old/a')
    conn = db.conn
    conn.execute('CREATE TABLE IF NOT EXISTS ecg_data (time TEXT, value TEXT)')
    conn.execute("INSERT INTO ecg_data VALUES ('2026-12-02 20:00:00.000000','1.0')")
    conn.commit(); conn.close()
    pk = load_db_packets(db.db_path, include={'eye'})
    rep = export_session(db.db_path, os.path.join(tmp, 'out_old'))
    return 'eye 包 %d，导出表 %s' % (len(pk), list(rep['tables']))

print('\n汇总：')
for status, name, detail in FIND:
    if status == 'FAIL':
        print('  FAIL', name, '|', detail)
print('  共 %d 项，失败 %d' % (len(FIND), sum(1 for s in FIND if s[0] == 'FAIL')))
