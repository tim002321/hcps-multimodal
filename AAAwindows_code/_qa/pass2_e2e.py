"""QA 第二轮：全模态模拟数据端到端（写库 → 回放载入 → 分析 → 导出）。"""
import json
import math
import os
import shutil
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta

sys.path.insert(0, os.path.abspath('.'))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from core.db_storage import SensorDB
from core.export_session import export_session, summary_line
from ui.replay import list_db_sources, load_db_packets
from analysis.features import analyze_packets

OUT = []
def say(*a):
    line = ' '.join(str(x) for x in a)
    print(line, flush=True)
    OUT.append(line)

T0 = datetime(2026, 12, 2, 17, 0, 0)
def ts(sec):
    return (T0 + timedelta(seconds=sec)).strftime('%Y-%m-%d %H:%M:%S.%f')

tmp = tempfile.mkdtemp(prefix='qa_e2e_')
db = SensorDB(data_dir=tmp, session_subdir='A/QA_20261202_170000')

spf = 80                      # 每包心电点数
fs = 250.0
seconds = 30
packets = int(seconds * fs / spf)

say('[生成] %d 秒，心电 %d 包，PPG %d 包，眼动 %d 帧' % (seconds, packets, seconds * 25, seconds * 118))
start = time.time()
beat = [0.78, 0.82]           # 交替 RR，让 HRV 有东西可算
for i in range(packets):
    base = i * spf
    ecg = []
    for k in range(spf):
        n = base + k
        t = n / fs
        period = beat[(n // int(0.8 * fs)) % 2]
        phase = t % period
        v = 0.0
        if phase < 0.03:           # QRS 尖峰
            v = 800.0 * math.sin(phase / 0.03 * math.pi)
        v += 5.0 * math.sin(2 * math.pi * 0.3 * t)
        ecg.append(round(v + 2048, 1))
    # 与 DataRecorder.record 一致：心电逐点入库（80 行同一时间戳）
    db.insert_many('ecg_data', ecg, ts(i * spf / fs))
    db.insert('temperature_data', 36.5 + 0.01 * math.sin(i / 10), ts(i * spf / fs))
    if i % 8 == 0:                 # 每 0.256 s 一包三轴/呼吸
        db.insert_many('triaxial_data', [{'x': 0.01, 'y': -0.02, 'z': 0.99}],
                       ts(i * spf / fs))
        db.insert_many('breath_data', [round(100 + 10 * math.sin(i / 5), 2)], ts(i * spf / fs))

# 与 DataRecorder.record_bracelet 一致：25 包/秒，每包 10 个采样点（dict 各一行）
for i in range(seconds * 25):
    t = i / 25.0
    points = []
    for k in range(10):
        tt = t + k / 250.0
        points.append({f'PPG{j}': round(100000 + 3000 * math.sin(2 * math.pi * 1.25 * tt + j), 1)
                       for j in range(1, 5)})
    db.insert_many('bracelet_ppg_data', points, ts(t))
    if i % 5 == 0:
        db.insert('bracelet_accel_data', {'x': 0.01, 'y': 0.02, 'z': 0.98}, ts(t))

for i in range(seconds * 10):
    t = i / 10.0
    db.insert('bracelet_gsr_data', round(1.2 + 0.3 * math.sin(t / 4) + 0.01 * i, 4), ts(t))
    if i % 10 == 0:
        db.insert('bracelet_skin_temp', 33.5, ts(t))

for i in range(seconds * 118):
    t = i / 118.0
    db.insert('eye_data', {'left_pupil': round(3.2 + 0.2 * math.sin(t), 3),
                           'right_pupil': round(3.3 + 0.2 * math.sin(t + 0.1), 3),
                           'source': 'tcp'}, ts(t))

for i in range(3):
    db.insert('yawn_events', {'start': ts(5 + i * 8), 'duration': 4.0, 'level': '轻度'}, ts(5 + i * 8))

db.commit()
db.close()
db_path = db.db_path
say('[写库] 完成，耗时 %.2f s，库 %.1f KB' % (time.time() - start, os.path.getsize(db_path) / 1024))

say('\n[回放] 数据源清单')
t = time.time()
sources = list_db_sources(db_path)
say('  耗时 %.3f s，%d 项' % (time.time() - t, len(sources)))
for key, group, name, count in sources:
    say('   %-8s %-6s %-10s %d 行' % (key, group, name, count))

say('\n[回放] load_db_packets（全选）')
t = time.time()
packets_loaded = load_db_packets(db_path)
say('  耗时 %.3f s，%d 个包' % (time.time() - t, len(packets_loaded)))
kinds = {}
for _ts, kind, _dec in packets_loaded:
    kinds[kind] = kinds.get(kind, 0) + 1
say('  按类型:', kinds)
gaps = [round(packets_loaded[i + 1][0] - packets_loaded[i][0], 4)
        for i in range(min(200, len(packets_loaded) - 1))]
say('  前 200 个间隔 最小/最大: %.4f / %.4f s' % (min(gaps), max(gaps)))

say('\n[分析] 三档对比')
for preset in ('basic', 'standard', 'full'):
    t = time.time()
    res = analyze_packets(packets_loaded, preset=preset)
    ecg = res.get('心电', {})
    ppg = res.get('手环PPG', {})
    gsr = res.get('皮电GSR', {})
    say('  %-8s %.2fs 心电=%s(%d项) PPG=%s(%d项) GSR=%s(%d项) 眼动=%s' % (
        preset, time.time() - t, ecg.get('状态'), len(ecg.get('特征') or {}),
        ppg.get('状态'), len(ppg.get('特征') or {}),
        gsr.get('状态'), len(gsr.get('特征') or {}),
        res.get('眼动', {}).get('状态')))
    if preset == 'full':
        say('    心电 bpm=%s sdnn=%s lf/hf=%s' % (
            (ecg.get('特征') or {}).get('bpm'), (ecg.get('特征') or {}).get('sdnn'),
            (ecg.get('特征') or {}).get('lf/hf')))
        say('    PPG 脉率=%s   GSR SCL=%s SCR=%s' % (
            (ppg.get('特征') or {}).get('脉率'), (gsr.get('特征') or {}).get('基线(SCL)'),
            (gsr.get('特征') or {}).get('反应次数(SCR)')))

say('\n[导出] CSV + XLSX + meta')
t = time.time()
report = export_session(db_path, os.path.join(tmp, 'out'))
say('  耗时 %.2f s' % (time.time() - t))
say('  ' + summary_line(report))
for name, item in report['tables'].items():
    if item.get('exported'):
        say('   %-22s %6d 行  %.2f 秒  行速率 %s' % (
            name, item['rows'], item['span_sec'], item['rows_per_sec']))
say('  文件:', ', '.join(sorted(os.listdir(report['output_dir']))))

say('\n[回放播放] ReplayPlayer 实际喂缓冲')
from ui.buffers import LiveBuffers
from ui.replay import ReplayPlayer
buffers = LiveBuffers()
player = ReplayPlayer(packets_loaded, buffers, speed=50.0)
player.start()
deadline = time.time() + 20
while player.is_alive() and time.time() < deadline:
    time.sleep(0.05)
player.stop()
snap = buffers.snapshot()
say('  ecg 点=%d ppg=%s gsr=%d 瞳孔=%d 计数=%s' % (
    len(snap['ecg']), {k: len(v) for k, v in snap['ppg'].items()},
    len(snap['gsr']), len(snap['pupil']),
    {k: v for k, v in snap['counters'].items() if v}))

keep = os.path.join('_qa', 'e2e')
shutil.rmtree(keep, ignore_errors=True)
shutil.copytree(report['output_dir'], os.path.join(keep, 'export'))
with open(os.path.join('_qa', 'e2e_result.txt'), 'w', encoding='utf-8') as fh:
    fh.write('\n'.join(OUT))
print('\n产物: _qa/e2e/export, _qa/e2e_result.txt')
