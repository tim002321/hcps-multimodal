#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""转发链路端到端：UDP 与 TCP 真的把帧发出去、对端能解回来。

之前只测了 encode/decode 与队列，没测「链路」这一层。这里在本机起一个 UDP/TCP
接收端，让 FrameForwarder 真发，校验帧头、CRC、序号与通道值。

运行：.venv\\Scripts\\python.exe tools/test_forward_link.py
"""
from __future__ import annotations

import os
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from devices.serial_forward import (CH_ECG, CH_PUPIL_AVG, TYPE_ECG,  # noqa: E402
                                    TYPE_EYE, FrameForwarder, decode_frame)

PASSED, FAILED = [], []


def check(name, condition, detail=''):
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


def read_frame(sock, timeout=3.0):
    """按帧头 + 长度字段读一帧（流式链路用）。"""
    deadline = time.time() + timeout
    buf = b''
    while time.time() < deadline:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            continue
        if not chunk:
            break
        buf += chunk
        if len(buf) >= 12:
            if buf[:2] != b'\xA5\x5A':
                return None
            length = int.from_bytes(buf[10:12], 'little')
            if len(buf) >= 12 + length + 2:
                return buf[:12 + length + 2]
    return None


def test_udp():
    print('\n[1] UDP 链路')
    recv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    recv.bind(('127.0.0.1', 0))
    recv.settimeout(3.0)
    port = recv.getsockname()[1]

    fwd = FrameForwarder(link='udp', host='127.0.0.1', net_port=port, hz=0)
    fwd.start()
    ok = fwd.offer(TYPE_EYE, {CH_PUPIL_AVG: [3.42]})
    check('入队成功', ok is True)
    try:
        data, _addr = recv.recvfrom(4096)
    except socket.timeout:
        data = b''
    frame = decode_frame(data) if data else None
    fwd.stop()
    recv.close()

    check('收到一帧', bool(data), '{} 字节'.format(len(data)))
    check('帧可解析', frame is not None)
    check('类型 = 眼动', frame and frame['kind'] == TYPE_EYE, str(frame and frame['kind']))
    check('瞳孔值 = 3.42',
          frame and abs(frame['channels'][CH_PUPIL_AVG][0] - 3.42) < 1e-3,
          str(frame and frame['channels']))
    stats = fwd.stats()
    check('统计：已发 1 帧', stats['sent'] == 1, str(stats['sent']))
    check('target 显示 UDP', 'UDP' in stats['target'], stats['target'])


def test_tcp():
    print('\n[2] TCP 链路')
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(('127.0.0.1', 0))
    server.listen(1)
    server.settimeout(5.0)
    port = server.getsockname()[1]

    fwd = FrameForwarder(link='tcp', host='127.0.0.1', net_port=port, hz=0)
    fwd.start()
    conn = None
    try:
        conn, _addr = server.accept()
        conn.settimeout(3.0)
        fwd.offer(TYPE_ECG, {CH_ECG: [1.0, 2.0]})
        frame_bytes = read_frame(conn)
    except socket.timeout:
        frame_bytes = None
    frame = decode_frame(frame_bytes) if frame_bytes else None
    fwd.stop()
    if conn is not None:
        conn.close()
    server.close()

    check('TCP 连接建立并收到帧', bool(frame_bytes), '{} 字节'.format(len(frame_bytes or b'')))
    check('帧可解析', frame is not None)
    check('类型 = 心电', frame and frame['kind'] == TYPE_ECG, str(frame and frame['kind']))
    check('心电两点一致',
          frame and [round(v, 2) for v in frame['channels'][CH_ECG]] == [1.0, 2.0],
          str(frame and frame['channels'].get(CH_ECG)))


def test_rate_limit():
    print('\n[3] 限速：hz 生效（10 帧至少要 0.3 秒）')
    recv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    recv.bind(('127.0.0.1', 0))
    recv.settimeout(3.0)
    port = recv.getsockname()[1]
    fwd = FrameForwarder(link='udp', host='127.0.0.1', net_port=port, hz=10)
    fwd.start()
    started = time.monotonic()
    got = 0
    for _ in range(10):
        fwd.offer(TYPE_EYE, {CH_PUPIL_AVG: [3.3]})
    deadline = time.time() + 4
    while got < 10 and time.time() < deadline:
        try:
            recv.recvfrom(4096)
            got += 1
        except socket.timeout:
            break
    elapsed = time.monotonic() - started
    fwd.stop()
    recv.close()
    check('收到 10 帧', got == 10, str(got))
    check('10 Hz 下限速耗时 ≥0.3 s', elapsed >= 0.3, '{:.2f}s'.format(elapsed))


if __name__ == '__main__':
    test_udp()
    test_tcp()
    test_rate_limit()
    total = len(PASSED) + len(FAILED)
    print('\n{} / {} 通过'.format(len(PASSED), total))
    raise SystemExit(0 if not FAILED else 1)
