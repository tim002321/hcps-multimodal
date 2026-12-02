"""验证 HRV 计算：用已知 RR 序列合成心电，看算出来对不对。"""
import math, os, sys, tempfile
sys.path.insert(0, os.path.abspath('.'))
from datetime import datetime, timedelta
from core.db_storage import SensorDB
from analysis.features import analyze_packets
from ui.replay import load_db_packets

fs = 250.0
seconds = 40
beats = []
t = 0.3
i = 0
while t < seconds - 0.5:
    beats.append(t)
    t += 0.78 if i % 2 == 0 else 0.82
    i += 1

n_total = int(seconds * fs)
sig = [2048.0] * n_total
for b in beats:
    start = int(b * fs)
    for k in range(int(0.03 * fs)):
        if start + k < n_total:
            sig[start + k] += 800.0 * math.sin(k / (0.03 * fs) * math.pi)

tmp = tempfile.mkdtemp(prefix='qa_hrv_')
db = SensorDB(data_dir=tmp, session_subdir='A/HRV_20261202_180000')
t0 = datetime(2026, 12, 2, 18, 0, 0)
spf = 80
for p in range(len(sig) // spf):
    ts = (t0 + timedelta(seconds=p * spf / fs)).strftime('%Y-%m-%d %H:%M:%S.%f')
    db.insert_many('ecg_data', sig[p * spf:(p + 1) * spf], ts)
db.commit(); db.close()

packets = load_db_packets(db.db_path, include={'ecg'})
res = analyze_packets(packets, preset='full')
feat = res['心电']['特征']
rr = [0.78 if i % 2 == 0 else 0.82 for i in range(len(beats) - 1)]
mean = sum(rr) / len(rr)
sd = (sum((r - mean) ** 2 for r in rr) / (len(rr) - 1)) ** 0.5
rmssd = (sum((rr[i + 1] - rr[i]) ** 2 for i in range(len(rr) - 1)) / (len(rr) - 1)) ** 0.5
print('注入 beat 数 =', len(beats), ' 期望 bpm = %.1f' % (60 / mean))
print('期望 SDNN = %.1f ms  期望 RMSSD = %.1f ms' % (sd * 1000, rmssd * 1000))
print('算出 bpm = %s  SDNN = %s  RMSSD = %s  LF/HF = %s' % (
    feat.get('bpm'), feat.get('sdnn'), feat.get('rmssd'), feat.get('lf/hf')))
print('心跳数 =', feat.get('心跳数'), '（注入 %d 个 R 峰）' % len(beats))
