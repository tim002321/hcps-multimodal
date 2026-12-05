# -*- coding: utf-8 -*-
"""眼动仪 TCP 接收（aSeeStudio 当服务端，主程序主动连 7901）。

和 `devices/eye_receiver.py`（UDP 被动收 15 项字符串数组）是**两条互斥的路线**，
用 `config.ini` 的 `[devices] eye_transport = tcp|udp` 选一条。

## 报文形态（2026-11-17 实测，写成代码是因为当时对着文档猜错过）

* 连上就推，不需要先发指令；
* **JSON 对象连写，对象之间没有换行/分隔符**：
      {"timestamp":1794907160312,"gaze2dX":-1,...}{"timestamp":...}{...}
* 实测 118 Hz、约 73 KB/s、26 个字段、UTF-8；
* `timestamp` 是**毫秒**（13 位），和 UDP 那条的微秒（16 位）不是一个量纲；
* 数值 `-1` 表示该项无效（不是零）——实测这台设备只给瞳孔和 IMU，
  gaze / direction / origin 常年全是 -1。

字段清单见 `JSON_KEYS`，落库时映射到 `eye_data` 表（键名与 UDP 路线保持一致：
`left_pupil` / `right_pupil` / `gaze_x` / `gaze_y`），IMU 三个向量额外挂在
`acc` / `gyro` / `mag` 上，不占新表。

线程职责只有：连接 → 拆帧 → 映射 → 入库 → 维护统计。解析逻辑不依赖 Qt/界面。
"""
from __future__ import annotations

import codecs
import json
import socket
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from devices.serial_forward import TYPE_EYE, channels_of_eye

TIME_FORMAT = '%Y-%m-%d %H:%M:%S.%f'

# 新版 JSON 报文的数值字段（顺序与 CSV 列一致，便于和 receive_tcp_5001 对照）
JSON_KEYS = (
    'gaze2dX', 'gaze2dY', 'leftPupil', 'rightPupil',
    'leftGazeDirectionX', 'leftGazeDirectionY', 'leftGazeDirectionZ',
    'leftGazeOriginX', 'leftGazeOriginY', 'leftGazeOriginZ',
    'rightGazeDirectionX', 'rightGazeDirectionY', 'rightGazeDirectionZ',
    'rightGazeOriginX', 'rightGazeOriginY', 'rightGazeOriginZ',
    'accelerometerX', 'accelerometerY', 'accelerometerZ',
    'gyroX', 'gyroY', 'gyroZ',
    'magnetometerX', 'magnetometerY', 'magnetometerZ',
)

# 拆帧缓冲上限：正常 73 KB/s，超过 4 MB 说明对端发了不认识的东西，丢掉重来
MAX_BUFFER = 4 * 1024 * 1024


def now_str() -> str:
    return datetime.now().strftime(TIME_FORMAT)


def _num(obj: Dict[str, Any], key: str) -> Optional[float]:
    """取一个数值字段；缺失、非数字、-1（设备约定为无效）一律返回 None。"""
    value = obj.get(key)
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number == -1:
        return None
    return number


def frame_of(obj: Dict[str, Any]) -> Dict[str, Any]:
    """把一帧 26 字段的 JSON 对象映射成入库行（键与 UDP 路线对齐）。

    `left_pupil` / `right_pupil` 是这一版真正有值的两个字段，其余很多是 None，
    这是设备输出能力决定的，不是解析漏了。
    """
    gaze_x = _num(obj, 'gaze2dX')
    gaze_y = _num(obj, 'gaze2dY')
    left = _num(obj, 'leftPupil')
    right = _num(obj, 'rightPupil')

    row: Dict[str, Any] = {
        'gaze_valid': gaze_x is not None and gaze_y is not None,
        'gaze_x': gaze_x,
        'gaze_y': gaze_y,
        'left_valid': left is not None,
        'left_x': None,
        'left_y': None,
        'right_valid': right is not None,
        'right_x': None,
        'right_y': None,
        'left_pupil': left,
        'right_pupil': right,
        'left_event': None,
        'right_event': None,
        'aoi': [],
        'source': 'tcp',
    }

    acc = [_num(obj, 'accelerometer' + axis) for axis in ('X', 'Y', 'Z')]
    gyro = [_num(obj, 'gyro' + axis) for axis in ('X', 'Y', 'Z')]
    mag = [_num(obj, 'magnetometer' + axis) for axis in ('X', 'Y', 'Z')]
    if any(v is not None for v in acc):
        row['acc'] = acc
    if any(v is not None for v in gyro):
        row['gyro'] = gyro
    if any(v is not None for v in mag):
        row['mag'] = mag

    raw_ts = obj.get('timestamp')
    if raw_ts is not None:
        row['ts_raw'] = str(raw_ts)
        try:
            row['ts_unix'] = round(float(raw_ts) / 1000.0, 6)   # 毫秒 → 秒
        except (TypeError, ValueError):
            pass

    # 视线向量/原点这 12 个字段当前设备恒为 -1，先按原值留档（有值就带上），
    # 免得以后设备开了 3D 输出还要改表。
    for key, target in (('leftGazeDirectionX', 'left_dir_x'), ('leftGazeDirectionY', 'left_dir_y'),
                        ('leftGazeDirectionZ', 'left_dir_z'), ('leftGazeOriginX', 'left_org_x'),
                        ('leftGazeOriginY', 'left_org_y'), ('leftGazeOriginZ', 'left_org_z'),
                        ('rightGazeDirectionX', 'right_dir_x'), ('rightGazeDirectionY', 'right_dir_y'),
                        ('rightGazeDirectionZ', 'right_dir_z'), ('rightGazeOriginX', 'right_org_x'),
                        ('rightGazeOriginY', 'right_org_y'), ('rightGazeOriginZ', 'right_org_z')):
        value = _num(obj, key)
        if value is not None:
            row[target] = value
    return row


def pupil_of(row: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """左右瞳孔 + 平均值（只算有效的那几只眼）。"""
    left = row.get('left_pupil')
    right = row.get('right_pupil')
    values = [v for v in (left, right) if v is not None]
    return {'left': left, 'right': right,
            'avg': (sum(values) / len(values)) if values else None}


class EyeTcpReceiver(threading.Thread):
    """眼动仪 TCP 客户端。`start()` 即开始连接，`stop()` 会优雅退出。"""

    def __init__(self, recorder=None, host: str = '192.168.2.98', port: int = 7901,
                 status=None, debug: bool = False, idle_warn_sec: float = 10.0,
                 connect_timeout: float = 5.0, writer=None, forwarder=None,
                 store_hz: float = 0.0, source_hz: float = 118.0):
        super().__init__(name='eye-tcp-receiver', daemon=True)
        self.recorder = recorder
        # 写库线程（core.writer_thread.SensorWriter）。给了就 submit 进队列，
        # 不再由本线程直接碰 SQLite —— 118 Hz 直写会和心电/手环抢同一个连接，
        # 换会话时还可能撞上 close()。没给则退回直写（离线工具/测试用）。
        self.writer = writer
        # 422 转发（可选）：每帧把瞳孔旁路一帧过去，不影响入库
        self.forwarder = forwarder
        # 入库抽稀：store_hz<=0 或 >= source_hz 表示逐帧入库；否则每 N 帧存一次。
        # 只影响写库，不影响界面刷新与转发（那两条仍按原始帧率走）。
        self.store_hz = float(store_hz or 0.0)
        self.source_hz = float(source_hz or 118.0)
        self._store_step = (max(1, int(round(self.source_hz / self.store_hz)))
                            if 0 < self.store_hz < self.source_hz else 1)
        self._store_counter = 0
        self.skipped = 0
        self.host = host
        self.port = int(port)
        self.status = status
        self.debug = debug
        self.idle_warn_sec = float(idle_warn_sec)
        self.connect_timeout = float(connect_timeout)

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._connected = False
        self._ever_connected = False

        self.received = 0          # 收到并拆出的帧数
        self.failed = 0            # 拆帧失败的次数
        self.written = 0           # 实际写库行数
        self.write_errors = 0
        self.last_at = 0.0
        self.last_error = ''
        self.peer = ''
        self._last_row: Optional[Dict[str, Any]] = None
        self._last_pupil: Dict[str, Optional[float]] = {'left': None, 'right': None, 'avg': None}
        self._rate_window: List[float] = []
        self._status_at = 0.0
        # 设备时间与本机的差值（秒，指数平滑）。协议 1.2a-6 要的"授时可核查"：
        # 用设备时间入库时，这个差值就是当时的时钟偏差证据。
        self.clock_offset: Optional[float] = None
        self._started_at = time.time()

    # ------------------------------------------------------------------
    # 对外接口（与 UDP 那条的 EyeReceiver 保持同名，界面不用写两套）
    # ------------------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        with self._lock:
            return {
                'transport': 'tcp',
                'connected': self._connected,
                'ever_connected': self._ever_connected,
                'host': self.host,
                'port': self.port,
                'peer': self.peer,
                'received': self.received,
                'parsed': self.received,
                'failed': self.failed,
                'written': self.written,
                'write_errors': self.write_errors,
                'skipped': self.skipped,
                'store_step': self._store_step,
                'rate': self._rate(),
                'clock_offset': self.clock_offset,
                'last_error': self.last_error,
                'last_at': self.last_at,
            }

    def latest(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return dict(self._last_row) if self._last_row is not None else None

    def latest_pupil(self) -> Dict[str, Optional[float]]:
        with self._lock:
            return dict(self._last_pupil)

    def _rate(self) -> float:
        now = time.time()
        window = [t for t in self._rate_window if now - t <= 2.0]
        if len(window) < 2:
            return 0.0
        span = window[-1] - window[0]
        return (len(window) - 1) / span if span > 0 else 0.0

    def _set_status(self, state: str, detail: str = '') -> None:
        if self.status is not None:
            try:
                self.status.set('eye', state, self.peer or '{}:{}'.format(self.host, self.port), detail)
            except Exception:                    # noqa: BLE001 - 状态表异常不影响收数
                pass

    # ------------------------------------------------------------------
    # 线程主体
    # ------------------------------------------------------------------
    def run(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                self._connect_once()
                backoff = 1.0            # 连上过就复位退避，下次断了从 1 秒起
                self._read_loop()
            except Exception as exc:     # noqa: BLE001 - 断线/对端关闭都走重连
                self.last_error = str(exc)
                if not self._stop_event.is_set():
                    self._set_status('lost', '连接断开：{}'.format(exc))
                    print('[眼动-TCP] {}'.format(exc), flush=True)
            finally:
                self._close()

            if self._stop_event.is_set():
                break
            self._set_status('connecting', '{:.0f} 秒后重连'.format(backoff))
            if self._stop_event.wait(backoff):
                break
            backoff = min(backoff * 2, 10.0)

    def _connect_once(self) -> None:
        self._set_status('connecting', '正在连接 {}:{}'.format(self.host, self.port))
        sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        sock.settimeout(0.5)
        with self._lock:
            self._sock = sock
            self._connected = True
            self._ever_connected = True
            self.peer = '{}:{}'.format(self.host, self.port)
        self._set_status('connected', '已连接，等待数据')
        print('[眼动-TCP] 已连接 {}:{}'.format(self.host, self.port), flush=True)

    def _read_loop(self) -> None:
        decoder = codecs.getincrementaldecoder('utf-8')('replace')
        json_decoder = json.JSONDecoder()
        buf = ''
        last_report = 0.0
        while not self._stop_event.is_set():
            try:
                chunk = self._sock.recv(65536)          # type: ignore[union-attr]
            except socket.timeout:
                self._check_idle()
                continue
            if not chunk:
                raise ConnectionError('对端关闭了连接')
            buf += decoder.decode(chunk)

            index = 0
            while True:
                while index < len(buf) and buf[index] in ' \r\n\t':
                    index += 1
                if index >= len(buf):
                    break
                try:
                    obj, end = json_decoder.raw_decode(buf, index)
                except ValueError:
                    # 半帧：留着等下一个 chunk 拼上；真坏了会在超长时被下面的上限兜住
                    break
                index = end
                if isinstance(obj, dict):
                    self._handle(obj)
            buf = buf[index:]

            if len(buf) > MAX_BUFFER:
                buf = ''
                with self._lock:
                    self.failed += 1
                print('[眼动-TCP] 缓冲区超过 {} MB，已丢弃重来'.format(MAX_BUFFER // 1024 // 1024),
                      flush=True)

            now = time.time()
            if now - last_report >= 5.0:
                last_report = now
                self._check_idle()

    def _handle(self, obj: Dict[str, Any]) -> None:
        received_at = time.perf_counter()   # 解析+排队+写库的计时起点（monotonic 只有 15.6ms 分辨率）
        row = frame_of(obj)
        with self._lock:
            self.received += 1
            self.last_at = time.time()
            self._last_row = row
            self._last_pupil = pupil_of(row)
            self._rate_window.append(self.last_at)
            if len(self._rate_window) > 400:
                del self._rate_window[:200]

        ts_unix = row.get('ts_unix')
        if isinstance(ts_unix, (int, float)):
            delta = float(ts_unix) - time.time()
            with self._lock:
                self.clock_offset = (delta if self.clock_offset is None
                                     else self.clock_offset * 0.9 + delta * 0.1)

        if self.forwarder is not None:
            try:
                channels = channels_of_eye(row)
                if channels:
                    self.forwarder.offer(TYPE_EYE, channels)
            except Exception:                        # noqa: BLE001 - 转发失败不影响收流
                pass

        store_it = True
        if self._store_step > 1:
            self._store_counter += 1
            store_it = (self._store_counter % self._store_step) == 0
            if not store_it:
                self.skipped += 1

        if self.recorder is not None and store_it:
            ts = now_str()
            if self.writer is not None:
                # 与心电/手环同一条写库队列：串行执行，天然与「切换会话」的换库互斥
                self.writer.submit(
                    lambda row=row, ts=ts, t0=received_at:
                    self.recorder.record_eye_tcp(row, ts, enqueued_at=t0))
                with self._lock:
                    self.written += 1
            else:
                try:
                    self.recorder.record_eye_tcp(row, ts=ts, enqueued_at=received_at)
                    with self._lock:
                        self.written += 1
                except Exception as exc:                 # noqa: BLE001 - 写库失败不拖垮收流
                    with self._lock:
                        self.write_errors += 1
                    print('[眼动-TCP] 写库失败：{}'.format(exc), flush=True)

        if self.debug:
            pupil = self._last_pupil
            print('[眼动-TCP] 瞳孔 左 {} 右 {} 平均 {}'.format(
                pupil['left'], pupil['right'], pupil['avg']), flush=True)

        # 状态每秒刷一次就够（118 Hz 每帧都写会把状态表刷爆）
        if time.time() - self._status_at >= 1.0:
            self._status_at = time.time()
            self._set_status('connected', '收包中')

    def _check_idle(self) -> None:
        if not self.last_at:
            return
        if time.time() - self.last_at >= self.idle_warn_sec:
            self._set_status('waiting', '{} 秒没收到数据'.format(int(self.idle_warn_sec)))

    def _close(self) -> None:
        with self._lock:
            self._connected = False
            sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        self._close()
        if self.is_alive():
            self.join(timeout)
