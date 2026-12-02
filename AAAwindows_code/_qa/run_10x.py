"""连跑 N 轮全量测试：统计每轮通过率、耗时、不稳定用例。

输出：每轮逐项结果 + 汇总（每文件通过轮次、耗时 min/中位/max、用例数）。
"""
import os
import re
import statistics
import subprocess
import sys
import time

ROOT = os.path.abspath(os.path.dirname(__file__) + '/..')
PY = os.path.join(os.path.dirname(ROOT), '.venv', 'Scripts', 'python.exe')
RUNS = 10

TESTS = [
    'tools/test_acceptance_v2.py',
    'tools/test_feature_presets.py',
    'tools/test_export_session.py',
    'tools/test_forward_frame.py',
    'tools/test_forward_link.py',
    'tools/test_clock_sync.py',
    'tools/test_replay_eye.py',
    'tools/test_eye_page.py',
    'tools/eye/test_eye_tcp.py',
    'tools/test_eye_protocol.py',
    'tools/test_network_settings.py',
    'tools/db/test_empty_db.py',
    'tools/camera/test_switch_session.py',
    'tools/test_yawn_pipeline.py',
]

RE_A = re.compile(r'(\d+)\s*/\s*(\d+)\s*通过')                 # "18 / 18 通过"
RE_B = re.compile(r'共\s*(\d+)\s*项.*?通过\s*(\d+)\s*项')       # "共 23 项，通过 23 项"
RE_C = re.compile(r'通过\s*(\d+)\s*/\s*(\d+)')                 # "通过 42/42"


def parse_counts(text):
    match = RE_A.search(text)
    if match:
        return int(match.group(1)), int(match.group(2))
    match = RE_B.search(text)
    if match:
        return int(match.group(2)), int(match.group(1))
    match = RE_C.search(text)
    if match:
        return int(match.group(1)), int(match.group(2))
    return 0, 0


rows = []
for run in range(1, RUNS + 1):
    print('===== 第 %d/%d 轮 =====' % (run, RUNS), flush=True)
    for rel in TESTS:
        path = os.path.join(ROOT, rel)
        if not os.path.exists(path):
            rows.append((rel, run, None, 0, 0, 0.0, '文件不存在'))
            print('  SKIP %-38s 文件不存在' % rel, flush=True)
            continue
        started = time.monotonic()
        try:
            proc = subprocess.run([PY, path], cwd=ROOT, capture_output=True,
                                  text=True, timeout=300, encoding='utf-8',
                                  errors='replace')
            out = (proc.stdout or '') + (proc.stderr or '')
            code = proc.returncode
        except subprocess.TimeoutExpired:
            out, code = '', 124
        seconds = time.monotonic() - started
        passed, total = parse_counts(out)
        ok = (code == 0) and (passed == total if total else True)
        note = ''
        if not ok:
            tail = [line for line in out.strip().splitlines() if line.strip()][-3:]
            note = ' | '.join(tail)[:200]
        rows.append((rel, run, ok, passed, total, seconds, note))
        print('  %-4s %-38s %s  %5.2fs  %s' % (
            'OK' if ok else 'FAIL', rel, '%d/%d' % (passed, total), seconds, note),
            flush=True)

print('\n===== 汇总 =====')
by_test = {}
for rel, run, ok, passed, total, seconds, note in rows:
    by_test.setdefault(rel, []).append((ok, passed, total, seconds, note))

for rel, items in by_test.items():
    runs = [item for item in items if item[0] is not None]
    if not runs:
        print('%-38s SKIP' % rel)
        continue
    ok_count = sum(1 for item in runs if item[0])
    times = [item[3] for item in runs]
    totals = sorted({item[2] for item in runs if item[2]})
    print('%-38s %2d/%2d 轮通过  用时 min/中位/max %5.2f/%5.2f/%5.2f s  用例数 %s' % (
        rel, ok_count, len(runs), min(times), statistics.median(times), max(times), totals))

fails = [(rel, note) for rel, run, ok, passed, total, seconds, note in rows if ok is False]
print('\n失败轮次：%d' % len(fails))
for rel, note in fails[:10]:
    print('  ', rel, note)
