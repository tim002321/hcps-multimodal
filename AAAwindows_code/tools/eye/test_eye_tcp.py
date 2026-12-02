#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TCP 眼动接收回归测试：拆帧、瞳孔映射、入库，全离线（本机假服务端）。

为什么要有这个测试：aSeeStudio 的报文是**对象连写、没有分隔符**，一个 64 KB 的
recv 里可能正好切在两个对象中间。拆帧写错时表现为「收包数够、入库数少一半」，
现场很难看出来，所以用「故意把一帧劈成两半发」来固定这个行为。

运行：
    .venv\\Scripts\\python.exe tools/eye/test_eye_tcp.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

from core.db_storage import SensorDB                      # noqa: E402
from core.writer_thread import SensorWriter               # noqa: E402
from devices.eye_tcp_receiver import EyeTcpReceiver, frame_of  # noqa: E402

PASSED = []
FAILED = []


def check(name: str, condition: bool, detail: str = '') -> None:
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


def frame(left: float, right: float, ts_ms: int) -> dict:
    """照实测字段拼一帧：gaze 与 3D 量全 -1，只有瞳孔和 IMU 有值。"""
    obj = {key: -1 for key in (
        'gaze2dX', 'gaze2dY',
        'leftGazeDirectionX', 'leftGazeDirectionY', 'leftGazeDirectionZ',
        'leftGazeOriginX', 'leftGazeOriginY', 'leftGazeOriginZ',
        'rightGazeDirectionX', 'rightGazeDirectionY', 'rightGazeDirectionZ',
        'rightGazeOriginX', 'rightGazeOriginY', 'rightGazeOriginZ')}
    obj.update({'timestamp': ts_ms, 'leftPupil': left, 'rightPupil': right,
                'accelerometerX': 0.966, 'accelerometerY': 0.087, 'accelerometerZ': -0.285,
                'gyroX': -2.62, 'gyroY': -0.67, 'gyroZ': -2.13,
                'magnetometerX': -115.05, 'magnetometerY': 39.15, 'magnetometerZ': -114.6})
    return obj


def test_frame_mapping() -> None:
    print('\n[1] 字段映射：-1 当无效，瞳孔取得到')
    row = frame_of(frame(3.16, 3.31, 1794907160312))
    check('left_pupil = 3.16', abs(row['left_pupil'] - 3.16) < 1e-6, str(row['left_pupil']))
    check('right_pupil = 3.31', abs(row['right_pupil'] - 3.31) < 1e-6, str(row['right_pupil']))
    check('gaze 为 -1 → None 且 gaze_valid=False',
          row['gaze_x'] is None and row['gaze_valid'] is False)
    check('ts_unix 按毫秒换算', abs(row['ts_unix'] - 1794907160.312) < 1e-3, str(row.get('ts_unix')))
    check('IMU 三个向量带上', row.get('acc') == [0.966, 0.087, -0.285]
          and len(row.get('gyro') or []) == 3 and len(row.get('mag') or []) == 3)
    check('source = tcp', row.get('source') == 'tcp')

    blank = frame_of({'timestamp': 1794907160313, 'leftPupil': -1, 'rightPupil': -1})
    check('双眼都 -1 → 两个瞳孔都 None',
          blank['left_pupil'] is None and blank['right_pupil'] is None)


class FakeServer(threading.Thread):
    """发 N 帧，其中第一帧被劈成两半（模拟 TCP 粘包/半包）。"""

    def __init__(self, count: int = 30):
        super().__init__(name='fake-eye-server', daemon=True)
        self.count = count
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()

    def run(self) -> None:
        try:
            conn, _addr = self.sock.accept()
        except OSError:
            return
        try:
            payload = b''
            for i in range(self.count):
                payload += json.dumps(frame(3.0 + i * 0.01, 3.1 + i * 0.01,
                                            1794907160312 + i * 8)).encode('utf-8')
            # 故意劈开：前 40 字节单独发，剩下的再发
            conn.sendall(payload[:40])
            time.sleep(0.05)
            conn.sendall(payload[40:])
            while not self._stop.is_set():
                time.sleep(0.05)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def test_writer_queue(tmp: str) -> None:
    """眼动入库要走写库队列：118 Hz 直写会和心电/手环抢同一个连接。"""
    print('\n[3] 写入队列：数据由 writer 线程落库，收流线程不碰 SQLite')
    storage = SensorDB(data_dir=tmp, session_subdir='eye/队列_20261202')

    class Recorder:
        def __init__(self, db):
            self.storage = db

        def record_eye_tcp(self, row, ts=None, enqueued_at=None):
            self.storage.insert('eye_data', dict(row), ts)

        def flush(self):
            self.storage.commit()

    recorder = Recorder(storage)
    writer = SensorWriter(recorder, flush_interval=0.2)
    writer.start()

    server = FakeServer(count=20)
    server.start()
    receiver = EyeTcpReceiver(recorder=recorder, writer=writer,
                              host='127.0.0.1', port=server.port)
    receiver.start()
    deadline = time.time() + 8
    while time.time() < deadline and receiver.stats()['received'] < 20:
        time.sleep(0.1)
    stats = receiver.stats()
    writer.drain()
    writer.stop()
    receiver.stop()
    server.stop()

    check('收满 20 帧', stats['received'] == 20, str(stats['received']))
    check('提交了 20 次入库', stats['written'] == 20, str(stats['written']))
    storage.commit()
    conn = sqlite3.connect(storage.db_path)
    try:
        rows = conn.execute('SELECT COUNT(*) FROM eye_data').fetchone()[0]
    finally:
        conn.close()
    check('队列落库 20 行', rows == 20, str(rows))


def test_receiver_end_to_end(tmp: str) -> None:
    print('\n[2] 端到端：半包拼接 + 入库行数')
    storage = SensorDB(data_dir=tmp, session_subdir='eye/测试_20261202')

    class Recorder:
        def __init__(self, db):
            self.storage = db

        def record_eye_tcp(self, row, ts=None, enqueued_at=None):
            self.storage.insert('eye_data', dict(row), ts)

    recorder = Recorder(storage)
    server = FakeServer(count=30)
    server.start()

    receiver = EyeTcpReceiver(recorder=recorder, host='127.0.0.1', port=server.port,
                              idle_warn_sec=5.0)
    receiver.start()
    deadline = time.time() + 8
    while time.time() < deadline and receiver.stats()['received'] < 30:
        time.sleep(0.1)
    time.sleep(0.3)

    stats_before = receiver.stats()
    pupil = receiver.latest_pupil()
    receiver.stop()
    server.stop()

    check('收到 30 帧（半包没丢）', stats_before['received'] == 30, str(stats_before['received']))
    check('没有拆帧失败', stats_before['failed'] == 0, str(stats_before['failed']))
    check('入库 30 行', stats_before['written'] == 30, str(stats_before['written']))
    check('最新瞳孔是第 30 帧的值',
          pupil['avg'] is not None and abs(pupil['avg'] - (3.29 + 3.39) / 2) < 1e-6,
          str(pupil))

    if not os.path.exists(storage.db_path):
        check('会话库已落盘', False, storage.db_path)
        return
    storage.commit()                     # 正常运行时由写库线程定期提交，这里手动落盘再读
    conn = sqlite3.connect(storage.db_path)
    try:
        rows = conn.execute('SELECT time, value FROM eye_data').fetchall()
    finally:
        conn.close()
    check('库里 30 行 eye_data', len(rows) == 30, str(len(rows)))
    sample = json.loads(rows[0][1]) if rows else {}
    check('库里的行带 left_pupil', sample.get('left_pupil') is not None, str(sample)[:80])
    check('time 列是本机时间（形如 2026-.. )', bool(rows) and rows[0][0].startswith('20'),
          rows[0][0] if rows else '')


def main() -> int:
    tmp = tempfile.mkdtemp(prefix='hcp_eye_tcp_')
    try:
        test_frame_mapping()
        test_receiver_end_to_end(tmp)
        test_writer_queue(tmp)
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
