#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话热切换回归测试：确认「换人不重启」时两套写入都不串会话。

覆盖两条链路（都是运行中切换，不重开设备）：

1. **摄像头**：`CameraWriter.switch_session()` 只是挂标记，写库线程在批次边界
   收尾旧会话（ended_at / frame_count / 关 mp4）→ 开新库 → 继续写。
   断言：旧库有旧会话的帧且已收尾，新库只有新会话的帧，两边视频各自独立。
2. **存储**：`writer.drain()` + 在写库线程里换 `recorder.storage`。
   断言：切换前的数据只进旧库，切换后的数据只进新库。

运行：
    .venv\\Scripts\\python.exe tools/camera/test_switch_session.py
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

import cv2                                                     # noqa: E402
import numpy as np                                             # noqa: E402

from core import media_paths as media                          # noqa: E402
from core.db_storage import SensorDB                           # noqa: E402
from core.writer_thread import SensorWriter                    # noqa: E402
from devices.camera_receiver import CameraWriter                # noqa: E402

PASSED = []
FAILED = []


def check(name: str, condition: bool, detail: str = '') -> None:
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


def jpeg(color: int) -> bytes:
    img = np.full((48, 64, 3), color % 255, np.uint8)
    ok, buf = cv2.imencode('.jpg', img)
    assert ok
    return buf.tobytes()


def session_rows(db_path: str):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            'SELECT id, started_at, ended_at, frame_count FROM camera_sessions'
        ).fetchall()
    finally:
        conn.close()


def table_count(db_path: str, table: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute('SELECT COUNT(*) FROM "{}"'.format(table)).fetchone()[0]
    finally:
        conn.close()


def test_camera_switch(tmp: str) -> None:
    print('\n[1] 摄像头：批次边界热切换')
    db1 = os.path.join(tmp, 'A', 's1.db')
    db2 = os.path.join(tmp, 'B', 's2.db')
    writer = CameraWriter(db1, frames_dir=media.frames_dir(db1),
                          video_dir=media.video_dir(db1),
                          video_fps=10.0, frame_size=(64, 48))
    writer.start()
    try:
        time.sleep(0.3)
        for i in range(10):
            writer.submit(('2026-12-02 13:00:00.%06d' % (i * 1000), 'usb0', i, 64, 48, jpeg(i)))
            time.sleep(0.04)
        time.sleep(0.6)
        writer.switch_session(db2, frames_dir=media.frames_dir(db2),
                              video_dir=media.video_dir(db2))
        time.sleep(0.3)
        for i in range(10, 16):
            writer.submit(('2026-12-02 13:01:00.%06d' % (i * 1000), 'usb0', i, 64, 48, jpeg(i)))
            time.sleep(0.04)
        time.sleep(0.6)
    finally:
        writer.stop()
        time.sleep(0.2)

    rows1 = session_rows(db1)
    rows2 = session_rows(db2)
    check('旧库只有 1 个摄像头会话', len(rows1) == 1, str(rows1))
    check('旧会话已收尾（ended_at 非空）', bool(rows1 and rows1[0][2]), str(rows1))
    check('旧会话帧数 = 10', bool(rows1 and rows1[0][3] == 10), str(rows1))
    check('新库只有 1 个摄像头会话', len(rows2) == 1, str(rows2))
    check('新会话帧数 = 6', bool(rows2 and rows2[0][3] == 6), str(rows2))
    check('旧库帧索引 10 行', table_count(db1, 'camera_frames') == 10)
    check('新库帧索引 6 行', table_count(db2, 'camera_frames') == 6)
    check('旧库 1 个视频', table_count(db1, 'camera_videos') == 1)
    check('新库 1 个视频', table_count(db2, 'camera_videos') == 1)

    files1 = os.listdir(media.frames_dir(db1))
    files2 = os.listdir(media.frames_dir(db2))
    check('照片分目录落盘', len(files1) == 10 and len(files2) == 6,
          '{} / {}'.format(len(files1), len(files2)))
    video1 = os.listdir(media.video_dir(db1))
    video2 = os.listdir(media.video_dir(db2))
    check('两个会话各有一个非空 mp4',
          len(video1) == 1 and len(video2) == 1
          and os.path.getsize(os.path.join(media.video_dir(db1), video1[0])) > 0
          and os.path.getsize(os.path.join(media.video_dir(db2), video2[0])) > 0,
          '{} / {}'.format(video1, video2))


def test_storage_switch(tmp: str) -> None:
    print('\n[2] 存储：drain + 换 recorder.storage')

    class Rec:
        def __init__(self, storage):
            self.storage = storage

        def store(self, table, values):
            self.storage.insert(table, values)

        def flush(self):
            self.storage.commit()

    old = SensorDB(data_dir=tmp, session_subdir='A/张三_20261202_120000')
    new = SensorDB(data_dir=tmp, session_subdir='A/李四_20261202_130000')
    recorder = Rec(old)
    writer = SensorWriter(recorder, flush_interval=0.2)
    writer.start()
    try:
        for i in range(5):
            writer.submit(lambda i=i: recorder.store('ecg_data', [i]))
        check('drain() 等到队列清空', writer.drain())

        def swap():
            old.commit()
            old.close()
            recorder.storage = new

        writer.submit(swap)
        writer.drain()
        for i in range(5):
            writer.submit(lambda i=i: recorder.store('ecg_data', [i + 100]))
        writer.drain()
        time.sleep(0.6)
    finally:
        writer.stop()

    check('旧库 5 行', table_count(old.db_path, 'ecg_data') == 5)
    check('新库 5 行', table_count(new.db_path, 'ecg_data') == 5)
    check('旧库不再被写入（仍是 5 行）', table_count(old.db_path, 'ecg_data') == 5)


def main() -> int:
    tmp = tempfile.mkdtemp(prefix='hcp_switch_')
    try:
        test_camera_switch(tmp)
        test_storage_switch(tmp)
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
