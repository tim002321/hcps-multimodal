"""QA 第五轮：规模与性能（10 万级眼动 + 25 万点心电），并外推 48 小时。"""
import os, sys, tempfile, time
from datetime import datetime, timedelta
sys.path.insert(0, os.path.abspath('.'))
from core.db_storage import SensorDB
from core.export_session import export_session
from ui.replay import load_db_packets, list_db_sources
from analysis.features import analyze_packets

tmp = tempfile.mkdtemp(prefix='qa_perf_')
db = SensorDB(data_dir=tmp, session_subdir='A/PERF_20261202_210000')
t0 = datetime(2026, 12, 2, 21, 0, 0)
EYE_N = 100000
ECG_N = 250000
print('生成 %d 帧眼动 / %d 点心电' % (EYE_N, ECG_N))
t = time.time()
for i in range(EYE_N):
    ts = (t0 + timedelta(seconds=i / 118.0)).strftime('%Y-%m-%d %H:%M:%S.%f')
    db.insert('eye_data', {'left_pupil': 3.2, 'right_pupil': 3.3, 'source': 'tcp'}, ts)
eye_insert = time.time() - t
t = time.time()
spf = 80
for p in range(ECG_N // spf):
    ts = (t0 + timedelta(seconds=p * spf / 250.0)).strftime('%Y-%m-%d %H:%M:%S.%f')
    db.insert_many('ecg_data', [2048.0 + (k % 7) for k in range(spf)], ts)
ecg_insert = time.time() - t
db.commit(); db.close()
size_mb = os.path.getsize(db.db_path) / 1024 / 1024
print('写入：眼动 %.1f s（%.0f 行/秒），心电 %.1f s，库 %.1f MB，平均每行 %.0f 字节' % (
    eye_insert, EYE_N / eye_insert, ecg_insert, size_mb, size_mb * 1024 * 1024 / (EYE_N + ECG_N)))

t = time.time(); src = list_db_sources(db.db_path); print('list_db_sources %.3f s, %d 项' % (time.time() - t, len(src)))
t = time.time(); pk = load_db_packets(db.db_path); load_s = time.time() - t
print('load_db_packets %.2f s, %d 包' % (load_s, len(pk)))
t = time.time(); pk_eye = load_db_packets(db.db_path, include={'eye'}); print('只载眼动 %.2f s, %d 包' % (time.time() - t, len(pk_eye)))
t = time.time(); res = analyze_packets(pk, preset='full'); print('analyze_packets %.2f s, 心电=%s 眼动=%s' % (time.time() - t, res['心电']['状态'], res['眼动']['状态']))
t = time.time(); rep = export_session(db.db_path, os.path.join(tmp, 'out'), formats=('csv',)); print('导出 CSV %.1f s, %d 行' % (time.time() - t, sum(v.get('rows', 0) for v in rep['tables'].values())))
t = time.time(); rep2 = export_session(db.db_path, os.path.join(tmp, 'out2')); print('导出 CSV+XLSX %.1f s, 截断表=%s' % (time.time() - t, rep2.get('truncated_xlsx')))
print('导出目录大小 %.1f MB' % (sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(os.path.join(tmp, 'out2')) for f in fs) / 1024 / 1024))
print('\n外推 48 小时（仅眼动，按实测比例）：')
per_hour = size_mb * 1024 * 1024 / (EYE_N / 118.0) * 3600
print('  每行约 %.0f 字节 → 48 h 约 %.1f GB' % (size_mb * 1024 * 1024 / (EYE_N + ECG_N), per_hour * 48 / 1024 ** 3))
print('  行数约 %.0f 万' % (118 * 3600 * 48 / 10000))
print('  按当前 load 速度外推：全量载入约 %.0f 秒' % (load_s * (118 * 3600 * 48) / (EYE_N + ECG_N)))
