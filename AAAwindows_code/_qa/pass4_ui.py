"""QA 第四轮：界面层全页面巡检（离屏）+ 采集/回放/导出联动。"""
import math
import os
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta

sys.path.insert(0, os.path.abspath('.'))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5 import QtWidgets
app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

from core.config import Config
from core.db_storage import SensorDB
from ui.buffers import LiveBuffers
from ui.window import MonitorWindow

FIND = []
def rec(status, name, detail=''):
    FIND.append((status, name, detail))
    print('  [%s] %-42s %s' % (status, name, detail))

# ---- 造一个 8 秒的全模态库，给回放页/分析页用 ----
tmp = tempfile.mkdtemp(prefix='qa_ui_')
db = SensorDB(data_dir=tmp, session_subdir='A/UI_20261202_200000')
t0 = datetime(2026, 12, 2, 20, 0, 0)
fs, spf = 250.0, 80
for p in range(int(8 * fs) // spf):
    ts = (t0 + timedelta(seconds=p * spf / fs)).strftime('%Y-%m-%d %H:%M:%S.%f')
    samples = [2048 + 600 * math.sin((p * spf + k) / fs * 2 * math.pi * 1.3) for k in range(spf)]
    db.insert_many('ecg_data', samples, ts)
    db.insert('temperature_data', 36.5, ts)
for i in range(8 * 25):
    ts = (t0 + timedelta(seconds=i / 25.0)).strftime('%Y-%m-%d %H:%M:%S.%f')
    db.insert_many('bracelet_ppg_data',
                   [{'PPG1': 1.0, 'PPG2': 2.0, 'PPG3': 3.0, 'PPG4': 4.0}] * 10, ts)
for i in range(8 * 10):
    ts = (t0 + timedelta(seconds=i / 10.0)).strftime('%Y-%m-%d %H:%M:%S.%f')
    db.insert('bracelet_gsr_data', 1.2 + 0.01 * i, ts)
for i in range(8 * 118):
    ts = (t0 + timedelta(seconds=i / 118.0)).strftime('%Y-%m-%d %H:%M:%S.%f')
    db.insert('eye_data', {'left_pupil': 3.2, 'right_pupil': 3.3}, ts)
db.commit(); db.close()
db_path = db.db_path

buffers = LiveBuffers()
window = MonitorWindow(buffers,
                       session_info={'db_path': db_path, 'subject': 'QA / 巡检',
                                     'devices': ('ecg', 'bracelet', 'camera', 'eye')},
                       config=Config())
window.resize(1400, 880)
window.show()
app.processEvents()

# ---- 1. 所有页面 on_tick / on_data 空快照 ----
print('\n[1] 所有页面 on_tick / on_data（空快照）')
snapshot = buffers.snapshot()
for page in window.pages:
    name = type(page).__name__
    try:
        page.on_tick(snapshot)
        app.processEvents()
        rec('OK', 'on_tick ' + name)
    except Exception as exc:
        rec('FAIL', 'on_tick ' + name, '%s: %s' % (type(exc).__name__, exc))
    try:
        page.on_data(snapshot)
        rec('OK', 'on_data ' + name)
    except Exception as exc:
        rec('FAIL', 'on_data ' + name, '%s: %s' % (type(exc).__name__, exc))

# ---- 2. 喂真实回放数据后再刷一遍 ----
print('\n[2] 用真实包喂缓冲后再刷（含瞳孔/PPG/GSR）')
from ui.replay import load_db_packets, ReplayPlayer
packets = load_db_packets(db_path)
player = ReplayPlayer(packets, buffers, speed=30.0)
player.start()
while player.is_alive():
    app.processEvents()
    time.sleep(0.02)
player.stop()
snap = buffers.snapshot()
print('    缓冲：ecg=%d ppg1=%d gsr=%d pupil=%d' % (
    len(snap['ecg']), len(snap['ppg']['PPG1']), len(snap['gsr']), len(snap['pupil'])))
for page in window.pages:
    name = type(page).__name__
    try:
        page.on_tick(snap)
        page.on_data(snap)
        app.processEvents()
        rec('OK', '实数据刷新 ' + name)
    except Exception as exc:
        rec('FAIL', '实数据刷新 ' + name, '%s: %s' % (type(exc).__name__, exc))

# ---- 3. 阶段切换 ----
print('\n[3] 阶段门控 0→3')
for stage in (0, 1, 2, 3):
    try:
        ok = window.goto_stage(stage, force=True)
        app.processEvents()
        rec('OK', 'goto_stage(%d)' % stage, '当前=%d' % window.stage)
    except Exception as exc:
        rec('FAIL', 'goto_stage(%d)' % stage, '%s: %s' % (type(exc).__name__, exc))

# ---- 4. 回放页两张图对比 ----
print('\n[4] 回放页建图（含眼动）')
try:
    window.goto_stage(2, force=True)
    window.review_selection = {'path': db_path, 'start': t0.timestamp(),
                               'end': t0.timestamp() + 8, 'include': ['ecg', 'eye', 'gsr']}
    window.playback_page.replay()
    for _ in range(60):
        app.processEvents()
        time.sleep(0.02)
    rec('OK', '回放页 replay', str(list(window.playback_page._charts)))
except Exception as exc:
    rec('FAIL', '回放页 replay', '%s: %s' % (type(exc).__name__, exc))

# ---- 5. 眼动页两种 style 的 service ----
print('\n[5] 眼动页：UDP 风格 / TCP 风格 / 无服务')
class UdpStub:
    def stats(self):
        return {'bound': True, 'listen_ok': True, 'port': 8003, 'peer': '127.0.0.1:5000',
                'received': 10, 'parsed': 10, 'failed': 0, 'written': 10,
                'write_errors': 0, 'rate': 60.0, 'last_error': ''}
    def latest(self):
        class F:
            timestamp = 1794907160.3
            gaze_valid = True
            gaze_x = 0.4
            gaze_y = 0.5
            left_valid = True
            right_valid = True
            left_x = 0.4
            left_y = 0.5
            right_x = 0.41
            right_y = 0.51
            left_pupil = 3.2
            right_pupil = 3.3
            left_event = 0.0
            right_event = 0.0
            aois = ('仪表',)
        return F()
    def latest_pupil(self):
        return {'left': 3.2, 'right': 3.3, 'avg': 3.25}

class TcpStub(UdpStub):
    def stats(self):
        return {'transport': 'tcp', 'connected': True, 'ever_connected': True,
                'host': '192.168.2.98', 'port': 7901, 'peer': '192.168.2.98:7901',
                'received': 100, 'parsed': 100, 'failed': 0, 'written': 100,
                'write_errors': 0, 'rate': 118.0, 'clock_offset': 2.5, 'last_error': ''}

eye_page = [p for p in window.pages if type(p).__name__ == 'EyePage'][0]
for label, service in (('UDP', UdpStub()), ('TCP', TcpStub()), ('无', None)):
    window.eye_service = service
    try:
        eye_page.on_tick({})
        app.processEvents()
        rec('OK', '眼动页 ' + label, '左=%s 右=%s 均=%s' % (
            eye_page.pupil_tiles['left'].value.text(),
            eye_page.pupil_tiles['right'].value.text(),
            eye_page.pupil_tiles['avg'].value.text()))
    except Exception as exc:
        rec('FAIL', '眼动页 ' + label, '%s: %s' % (type(exc).__name__, exc))

# ---- 6. 摄像头热切换（假设备，不真开摄像头） ----
print('\n[6] 摄像头：假设备启动 → 切会话 → 停止')
try:
    import numpy as np
    import cv2
    class FakeCap:
        def __init__(self):
            self.n = 0
        def isOpened(self):
            return True
        def read(self):
            self.n += 1
            img = np.zeros((48, 64, 3), np.uint8)
            img[:, :, 1] = self.n % 255
            return True, img
        def release(self):
            pass
        def get(self, prop):
            return 0
        def set(self, prop, value):
            return True
    window.camera_factory = lambda index, backend: FakeCap()
    window.camera_config = {'index': 0, 'width': 64, 'height': 48, 'fps': 10.0,
                            'video': False, 'camera': 'usb0'}
    window.start_camera(window.camera_config)
    time.sleep(1.0)
    stats = window.camera_service.stats()
    rec('OK', '假摄像头启动', '帧=%s 写入=%s' % (stats.get('frames'), stats.get('written')))
    new_db = os.path.join(tmp, 'switch', 's2.db')
    window.camera_service.switch_session(new_db)
    time.sleep(0.8)
    rec('OK', '摄像头切库', window.camera_service.db_path[-40:])
    window.stop_camera()
except Exception as exc:
    rec('FAIL', '摄像头链路', '%s: %s' % (type(exc).__name__, exc))
    traceback.print_exc()

window.close()
app.processEvents()

print('\n汇总：')
fails = [f for f in FIND if f[0] == 'FAIL']
for status, name, detail in fails:
    print('  FAIL', name, '|', detail)
print('  共 %d 项，失败 %d' % (len(FIND), len(fails)))
