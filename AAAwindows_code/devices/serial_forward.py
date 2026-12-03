# -*- coding: utf-8 -*-
"""422 串口转发：把采集到的生理数据封装成帧，按配置速率发给机载记录系统。

协议 1.2a-8 要「通过 422 串口/以太网把封装后的生理数据转发给机载记录系统，转发速率可配」。
物理层按 422 串口实现（RS-422 全双工，接 USB-422 转换器即插即用）；**帧格式是自定义 v1**，
等甲方给出 ICD 后只改 `encode_frame()` 一处，采集与分析链路不用动。

## 帧格式 v1（小端）

    偏移  长度  字段
    0     2     帧头  A5 5A
    2     1     版本  0x01
    3     1     类型  0x01 心电包 / 0x02 手环包 / 0x03 眼动 / 0x7F 心跳
    4     2     序号  uint16，逐帧 +1，回绕
    6     4     时间  本机 epoch 毫秒的低 32 位
    10    2     载荷长度 uint16
    12    N     载荷
    12+N  2     CRC16-CCITT-FALSE（覆盖版本..载荷末尾，多项式 0x1021，初值 0xFFFF）

    载荷 = 1 字节通道数 c，随后 c 组：
           1 字节通道号 + 2 字节点数 n + n × float32

通道号：1 心电 / 2 呼吸 / 3-5 心电三轴 / 6 体温
        10-13 PPG1-4 / 14 皮电 / 15 肤温
        20 左瞳孔 / 21 右瞳孔 / 22 平均瞳孔

速率：`hz` 是**每秒最多发多少帧**，超出的直接丢并在统计里计数（不排队，避免越积越慢）。
"""
from __future__ import annotations

import queue
import socket
import struct
import threading
import time
from typing import Any, Dict, List, Optional

HEADER = b'\xA5\x5A'
VERSION = 0x01
TYPE_ECG = 0x01
TYPE_BRACELET = 0x02
TYPE_EYE = 0x03
TYPE_HEARTBEAT = 0x7F

CH_ECG = 1
CH_RESP = 2
CH_AX, CH_AY, CH_AZ = 3, 4, 5
CH_TEMP = 6
CH_PPG = (10, 11, 12, 13)
CH_GSR = 14
CH_SKIN_TEMP = 15
CH_PUPIL_L, CH_PUPIL_R, CH_PUPIL_AVG = 20, 21, 22


def crc16(data: bytes) -> int:
    """CRC16-CCITT-FALSE：多项式 0x1021，初值 0xFFFF，不反射。"""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc & 0xFFFF


def encode_payload(channels: Dict[int, List[float]]) -> bytes:
    """{通道号: [float...]} → 载荷。没有点的通道跳过。"""
    items = []
    for channel, values in channels.items():
        points = [float(value) for value in values if value is not None]
        if not points:
            continue
        items.append((int(channel), points))
    if not items:
        return b''
    out = bytearray([len(items)])
    for channel, points in items:
        out += struct.pack('<BH', channel, len(points))
        out += struct.pack('<{}f'.format(len(points)), *points)
    return bytes(out)


def encode_frame(kind: int, seq: int, ts_ms: int, channels: Dict[int, List[float]]) -> bytes:
    """一帧完整报文；载荷为空时返回空字节（下游不发送空帧）。"""
    payload = encode_payload(channels)
    if not payload:
        return b''
    body = struct.pack('<BBHI', VERSION, kind & 0xFF, seq & 0xFFFF, ts_ms & 0xFFFFFFFF)
    body += struct.pack('<H', len(payload)) + payload
    return HEADER + body + struct.pack('<H', crc16(body))


def decode_frame(frame: bytes) -> Optional[Dict[str, Any]]:
    """反向解析（自检与联调用）。CRC 不对返回 None。"""
    if len(frame) < 14 or frame[:2] != HEADER:
        return None
    body = frame[2:-2]
    if struct.unpack('<H', frame[-2:])[0] != crc16(body):
        return None
    version, kind, seq, ts_ms = struct.unpack('<BBHI', body[:8])
    length = struct.unpack('<H', body[8:10])[0]
    payload = body[10:10 + length]
    channels: Dict[int, List[float]] = {}
    if payload:
        count = payload[0]
        index = 1
        for _ in range(count):
            channel, points = struct.unpack('<BH', payload[index:index + 3])
            index += 3
            values = struct.unpack('<{}f'.format(points), payload[index:index + points * 4])
            index += points * 4
            channels[channel] = list(values)
    return {'version': version, 'kind': kind, 'seq': seq, 'ts_ms': ts_ms, 'channels': channels}


class FrameForwarder(threading.Thread):
    """转发线程：offer() 非阻塞入队，本线程负责限速与发送。

    支持三种链路（协议 1.2a-8 的「422 串口/以太网」）：
        link='serial'  RS-422（USB-422 转换器，pyserial）
        link='udp'     以太网 UDP，单向发往记录系统
        link='tcp'     以太网 TCP 客户端，断线自动重连
    三种链路用**同一套帧格式**（见本文件头），接收端只按字节流解析。
    """

    def __init__(self, port: str = 'COM3', baud: int = 115200, hz: float = 50.0,
                 queue_size: int = 2000, status=None, link: str = 'serial',
                 host: str = '127.0.0.1', net_port: int = 9000,
                 name: str = 'frame-forward'):
        super().__init__(name=name, daemon=True)
        self.serial_port = port
        self.baud = int(baud)
        self.hz = float(hz)
        self.status = status
        self.link = (link or 'serial').strip().lower()
        self.host = host or '127.0.0.1'
        self.net_port = int(net_port or 9000)
        self.queue: 'queue.Queue[tuple]' = queue.Queue(maxsize=queue_size)
        self._stop_event = threading.Event()
        self._serial = None
        self._sock = None
        self.seq = 0
        self.sent = 0
        self.dropped = 0
        self.errors = 0
        self.bytes_sent = 0
        self.last_error = ''
        self._last_send = 0.0
        self._connected = False

    # ------------------------------------------------------------ 采集线程调用
    def offer(self, kind: int, channels: Dict[int, List[float]],
              ts_ms: Optional[int] = None) -> bool:
        """把一个待发帧塞进队列；队列满就丢（统计里记 dropped）。"""
        if self._stop_event.is_set():
            return False
        item = (kind, channels, int(ts_ms if ts_ms is not None else time.time() * 1000),
                time.monotonic())
        try:
            self.queue.put_nowait(item)
            return True
        except queue.Full:
            self.dropped += 1
            return False

    @property
    def target(self) -> str:
        """界面上显示的链路目标。"""
        if self.link == 'serial':
            return '{} @ {}'.format(self.serial_port, self.baud)
        return '{} {}:{}'.format(self.link.upper(), self.host, self.net_port)

    def stats(self) -> Dict[str, Any]:
        return {'link': self.link, 'target': self.target, 'port': self.serial_port,
                'baud': self.baud, 'hz': self.hz,
                'connected': self._connected, 'sent': self.sent,
                'dropped': self.dropped, 'errors': self.errors,
                'bytes': self.bytes_sent, 'queued': self.queue.qsize(),
                'last_error': self.last_error}

    # ------------------------------------------------------------ 打开链路
    def _open(self) -> bool:
        if self.link == 'serial':
            return self._open_serial()
        if self.link in ('udp', 'tcp'):
            return self._open_net()
        self.last_error = '未知链路：{}'.format(self.link)
        self._set_status('error', self.last_error)
        return False

    def _open_serial(self) -> bool:
        try:
            import serial
        except ImportError as exc:
            self.last_error = '未安装 pyserial：{}'.format(exc)
            self._set_status('error', self.last_error)
            return False
        try:
            self._serial = serial.Serial(self.serial_port, self.baud, timeout=0.05,
                                         write_timeout=0.5)
            self._connected = True
            self._set_status('connected', self.target)
            print('[转发] 已打开 {}'.format(self.target), flush=True)
            return True
        except Exception as exc:                       # noqa: BLE001 - 串口异常类型很多
            self._connected = False
            self.last_error = str(exc)
            self._set_status('error', self.last_error)
            return False

    def _open_net(self) -> bool:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            if self.link == 'tcp':
                sock.close()
                sock = socket.create_connection((self.host, self.net_port), timeout=3.0)
                sock.settimeout(1.0)
            self._sock = sock
            self._connected = True
            self._set_status('connected', self.target)
            print('[转发] 已就绪 {}'.format(self.target), flush=True)
            return True
        except OSError as exc:
            self._connected = False
            self.last_error = str(exc)
            self._set_status('error', self.last_error)
            return False

    def _set_status(self, state: str, detail: str = '') -> None:
        if self.status is None:
            return
        try:
            self.status.set('forward', state, self.target, detail)
        except Exception:                              # noqa: BLE001
            pass

    def _throttle(self) -> None:
        """按 hz 限速：不够一个帧间隔就等到该发的时候，避免把链路打满。"""
        if self.hz <= 0:
            return
        interval = 1.0 / self.hz
        wait = self._last_send + interval - time.monotonic()
        if wait > 0:
            self._stop_event.wait(wait)

    def _write(self, frame: bytes) -> None:
        if self.link == 'serial':
            self._serial.write(frame)
            self._serial.flush()
        elif self.link == 'udp':
            self._sock.sendto(frame, (self.host, self.net_port))
        else:
            self._sock.sendall(frame)

    # ------------------------------------------------------------ 线程主体
    def run(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            if not self._connected and not self._open():
                if self._stop_event.wait(backoff):
                    return
                backoff = min(backoff * 2, 15.0)
                continue
            backoff = 1.0
            try:
                kind, channels, ts_ms, offered_at = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            frame = encode_frame(kind, self.seq, ts_ms, channels)
            if not frame:
                continue
            self._throttle()
            try:
                self._write(frame)
                from core.latency import LATENCY
                LATENCY.mark('forward', (time.monotonic() - offered_at) * 1000.0)
                self.seq = (self.seq + 1) & 0xFFFF
                self.sent += 1
                self.bytes_sent += len(frame)
                self._last_send = time.monotonic()
            except Exception as exc:                   # noqa: BLE001 - 掉线后重连
                self.errors += 1
                self.last_error = str(exc)
                self._close()
                self._set_status('lost', self.last_error)
                print('[转发] 发送失败：{}'.format(exc), flush=True)

    def _close(self) -> None:
        self._connected = False
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:                          # noqa: BLE001
                pass
            self._serial = None
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:                          # noqa: BLE001
                pass
            self._sock = None

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._close()
        if self.is_alive():
            self.join(timeout)


# 兼容旧名字（测试与外部脚本按 SerialForwarder 引用）
SerialForwarder = FrameForwarder


# ---------------------------------------------------------------------------
# 把解码结果摊成「通道号 → 数值序列」
# ---------------------------------------------------------------------------
def channels_of_ecg(decoded: Dict[str, Any]) -> Dict[int, List[float]]:
    channels: Dict[int, List[float]] = {}
    ecg = (decoded.get('ECG') or {})
    if isinstance(ecg, dict):
        if ecg.get('ECG'):
            channels[CH_ECG] = list(ecg['ECG'])
        if isinstance(ecg.get('体温'), (int, float)):
            channels[CH_TEMP] = [float(ecg['体温'])]
    resp = decoded.get('呼吸')
    if isinstance(resp, list) and resp:
        channels[CH_RESP] = [float(v) for v in resp]
    accel = decoded.get('三轴') or {}
    if isinstance(accel, dict):
        for axis, channel in (('x', CH_AX), ('y', CH_AY), ('z', CH_AZ)):
            if isinstance(accel.get(axis), (int, float)):
                channels[channel] = [float(accel[axis])]
    return channels


def channels_of_bracelet(decoded: Dict[str, Any]) -> Dict[int, List[float]]:
    channels: Dict[int, List[float]] = {}
    for point in decoded.get('PPG') or []:
        if not isinstance(point, dict):
            continue
        for index, channel in enumerate(CH_PPG, start=1):
            value = point.get('PPG{}'.format(index))
            if isinstance(value, (int, float)):
                channels.setdefault(channel, []).append(float(value))
    gsr = decoded.get('GSR')
    if isinstance(gsr, list) and gsr:
        channels[CH_GSR] = [float(v) for v in gsr]
    if isinstance(decoded.get('肤温'), (int, float)):
        channels[CH_SKIN_TEMP] = [float(decoded['肤温'])]
    return channels


def channels_of_eye(row: Dict[str, Any]) -> Dict[int, List[float]]:
    channels: Dict[int, List[float]] = {}
    left = row.get('left_pupil')
    right = row.get('right_pupil')
    if isinstance(left, (int, float)):
        channels[CH_PUPIL_L] = [float(left)]
    if isinstance(right, (int, float)):
        channels[CH_PUPIL_R] = [float(right)]
    values = [v for v in (left, right) if isinstance(v, (int, float))]
    if values:
        channels[CH_PUPIL_AVG] = [sum(values) / len(values)]
    return channels
