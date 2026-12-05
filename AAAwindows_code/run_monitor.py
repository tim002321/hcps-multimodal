#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实时监测界面入口（`main.py` 的可视化版）。

用法：
    python run_monitor.py                              # 真实蓝牙，读 config.ini
    python run_monitor.py --device E1220511000413      # 覆盖心电设备名（多个用逗号）
    python run_monitor.py --bracelet MPPB20000008      # 覆盖手环设备名
    python run_monitor.py --replay data/20261016_172216.db --speed 2
    python run_monitor.py --no-ble                     # 只开界面，稍后在「状态」页选文件回放
    python run_monitor.py --auto-connect               # 启动即执行「设备准备」

与 main.py 的区别：
    main.py       纯采集，只写库
    run_monitor.py 同一套接收模块 + 界面。入库逻辑完全复用，界面数据靠
                   `MonitorRecorder` 在入库之后顺手推给 `LiveBuffers`，
                   接收模块不需要知道界面的存在。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import threading
from dataclasses import replace
from typing import Any, Dict, List, Optional


def _setup_frozen_stdio() -> None:
    """打包成无控制台 exe 后，把 stdout/stderr 接到 <exe目录>/logs/app.log。

    为什么必须做：PyInstaller 的 windowed 模式下 `sys.stdout` 是 `None`，
    而这个项目里有几十处 `print(..., flush=True)`（启动信息、连接状态、设备掉线），
    一旦打印就抛 `AttributeError: 'NoneType' object has no attribute 'write'`，
    表现为"双击闪一下就没了"，还什么都看不到。

    接到日志文件之后：① print 照常工作；② 交付到现场后出问题能让人把
    `logs/app.log` 发回来，不用重新跑一遍复现。

    必须在 `_preload_vision_runtime()` 之前调用 —— 那段如果抛异常也会有打印。
    """
    if not getattr(sys, 'frozen', False):
        return

    try:
        log_dir = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'logs')
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, 'app.log')
        # 单文件 5MB 上限：日志只用来排障，不留给它无限长
        try:
            if os.path.getsize(log_path) > 5 * 1024 * 1024:
                os.replace(log_path, log_path + '.1')
        except OSError:
            pass
        stream = open(log_path, 'a', buffering=1, encoding='utf-8', errors='replace')
    except OSError:
        return          # 连日志都写不了时只能放弃，别让启动挂在第一步

    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    print('===== 启动 {} ====='.format(
        os.path.basename(sys.executable)), flush=True)


_setup_frozen_stdio()


def _preload_vision_runtime() -> None:
    """在任何其他第三方包之前，把视觉推理的原生依赖加载好。

    这不是提速，是躲一个必崩的坑：torch / ultralytics / onnxruntime 各自带了
    一份 OpenMP、protobuf、abseil 原生库，如果 OpenCV 或 Qt 先把进程的 DLL
    状态立起来、之后才导入它们，Windows 下会直接段错误（实测退出码 139，
    Python 层抓不到异常，界面直接消失，连 traceback 都没有）。

    实测规律：只要这三者在 cv2 / PyQt5 之前导入就稳定；放在后面，
    崩溃点固定在 `onnxruntime/capi/_pybind_state.py` 加载 DLL 的那一行。
    所以这段必须放在文件最前面，`core.preflight`（会 import cv2/PyQt5）之前。


    未安装这些包时静默跳过 —— 打哈欠检测是可选功能，缺了不影响采集。
    """
    try:
        from vision.yawn_monitor import _preload_heavy_modules
        _preload_heavy_modules()
    except Exception:                                     # noqa: BLE001 - 可选功能，不阻断启动
        pass


_preload_vision_runtime()

from core.preflight import check_dependencies

check_dependencies(need_ui=True)          # 缺 PyQt5 等依赖时给出明确指引，不再甩 traceback

from PyQt5.QtCore import QTimer

from core.config import Config
from core.db_storage import DataRecorder, SensorDB
from core import clock_sync
from core.device_status import DeviceStatus
from core.writer_thread import SensorWriter
from devices.bracelet_receiver import start_bracelet
from devices.ecg_receiver import PacketOutput, start_receiver
from devices.eye_receiver import EyeReceiver
from devices.eye_tcp_receiver import EyeTcpReceiver
from devices.serial_forward import SerialForwarder
from ui.buffers import LiveBuffers, MonitorRecorder
from ui import theme
from ui.profile import ProfileDialog
from ui.window import MonitorWindow, create_app


class BleService(threading.Thread):
    """在后台线程里跑 bleak 的 asyncio 事件循环，界面线程保持干净。"""

    def __init__(self, cfg: Config, recorder: DataRecorder, writer: SensorWriter,
                 output: PacketOutput, status: Optional[DeviceStatus] = None,
                 overrides: Optional[Dict[str, Any]] = None):
        super().__init__(name='ble-service', daemon=True)
        self.cfg = cfg
        self.recorder = recorder
        self.writer = writer
        self.output = output
        self.status = status
        self.overrides = overrides or {}
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.tasks: List[asyncio.Task] = []

    def _tasks_to_start(self):
        """按「命令行覆盖 > config.ini」决定要启动哪些接收协程。"""
        cfg = self.cfg
        ecg_names = self.overrides.get('ecg_names', cfg.ecg_names)
        bracelet_names = self.overrides.get('bracelet_names', cfg.bracelet_names)

        tasks = []
        if ecg_names:
            tasks.append(start_receiver(
                self.recorder, ecg_names, cfg.ecg_scan_timeout, self.output, cfg.debug,
                writer=self.writer, status=self.status,
                scan_attempts=cfg.ecg_scan_attempts))
        if bracelet_names:
            tasks.append(start_bracelet(
                self.recorder, bracelet_names, cfg.bracelet_scan_timeout, cfg.debug,
                notify_uuid=cfg.bracelet_notify_uuid,
                start_delay=cfg.bracelet_start_delay,
                reconnect_interval=cfg.bracelet_reconnect_interval,
                rescan_interval=cfg.bracelet_rescan_interval,
                writer=self.writer, status=self.status,
                scan_attempts=cfg.bracelet_scan_attempts))
        return tasks

    def run(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            coros = self._tasks_to_start()
            if not coros:
                print('[界面] 没有配置任何设备（config.ini 的 device_names / '
                      'bracelet_names 都为空）', flush=True)
                return
            self.tasks = [self.loop.create_task(coro) for coro in coros]
            self.loop.run_until_complete(asyncio.gather(*self.tasks))
        except asyncio.CancelledError:
            pass
        except Exception as exc:                      # noqa: BLE001 - 界面不能因为蓝牙异常退出
            print('[界面] 蓝牙服务异常：{}'.format(exc), flush=True)
        finally:
            try:
                self.loop.close()
            except Exception:                         # noqa: BLE001
                pass

    def stop(self, timeout: float = 3.0) -> None:
        if self.loop is not None and self.tasks:
            def _cancel():
                for task in self.tasks:
                    task.cancel()
            try:
                self.loop.call_soon_threadsafe(_cancel)
            except RuntimeError:
                pass
        if self.is_alive():
            self.join(timeout)


def parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='蓝牙生理数据实时监测界面')
    parser.add_argument('--device', '-d', help='心电设备名（逗号分隔，覆盖 config.ini）')
    parser.add_argument('--bracelet', '-b', help='手环设备名（逗号分隔，覆盖 config.ini）')
    parser.add_argument('--scan', '-s', type=float, help='扫描时长（秒）')
    parser.add_argument('--replay', help='启动后直接回放这个 .db / .jsonl')
    parser.add_argument('--speed', type=float, default=1.0, help='回放倍速')
    parser.add_argument('--no-ble', action='store_true', help='不启动蓝牙，只开界面')
    parser.add_argument('--no-eye', action='store_true',
                        help='不接眼动（即使 config.ini 里 eye_enabled=true）')
    parser.add_argument('--eye', action='store_true',
                        help='临时接眼动（不用改 config.ini，等价于 eye_enabled=true）')
    parser.add_argument('--auto-connect', action='store_true',
                        help='启动后自动执行「设备准备」流程（连蓝牙 + 开摄像头）')
    parser.add_argument('--out', help='JSONL 输出路径（默认不写；传 none 表示不写）')
    parser.add_argument('--debug', action='store_true', help='打印 BLE 服务/特征表')
    parser.add_argument('--no-profile', action='store_true',
                        help='跳过登录/被试信息录入（自动跑、截图自检时用）')
    parser.add_argument('--ui-scale', type=float, default=None,
                        help='界面字号倍率（1.0 = 默认；觉得字还小就试 1.15 / 1.3）。'
                             '也可用环境变量 HCP_UI_SCALE')
    return parser.parse_args(argv)


def ensure_admin() -> None:
    """启动即提权：已打包 exe 由 manifest（uac_admin=True）负责，脚本运行在这里兜一层。

    用户点了"否"不退出：采集本身不需要管理员，只有改本机 IP、启动时间服务会失败，
    那些操作会在界面上明确提示权限不足。
    """
    if os.name != 'nt' or '--no-elevate' in sys.argv or os.environ.get('HCP_NO_ELEVATE'):
        return
    try:
        import ctypes
        if ctypes.windll.shell32.IsUserAnAdmin():
            return
        exe = sys.executable
        if getattr(sys, 'frozen', False):
            params = subprocess.list2cmdline(sys.argv[1:])
        else:
            params = subprocess.list2cmdline([os.path.abspath(sys.argv[0])] + sys.argv[1:])
        code = ctypes.windll.shell32.ShellExecuteW(None, 'runas', exe, params, None, 1)
        if code > 32:
            sys.exit(0)                      # 已拉起提权进程，当前进程退出
        print('[权限] 未获得管理员权限，以普通权限运行（改本机 IP 需管理员）', flush=True)
    except Exception as exc:                 # noqa: BLE001 - 提权失败不该拦住启动
        print('[权限] 提权尝试失败：{}'.format(exc), flush=True)


def main(argv: Optional[list] = None) -> int:
    ensure_admin()
    args = parse_args(argv)
    cfg = Config.load()

    # 命令行覆盖（只影响本次运行，不回写 config.ini）
    changes = {}
    if args.scan is not None:
        changes['ecg_scan_timeout'] = args.scan
        changes['bracelet_scan_timeout'] = args.scan
    if args.debug:
        changes['debug'] = True
    if args.out is not None:
        changes['out_file'] = None if args.out.strip().lower() in ('', 'none') else args.out
    if changes:
        cfg = replace(cfg, **changes)

    overrides = {}
    if args.device is not None:
        overrides['ecg_names'] = [n.strip() for n in args.device.split(',') if n.strip()]
    if args.bracelet is not None:
        overrides['bracelet_names'] = [n.strip() for n in args.bracelet.split(',') if n.strip()]

    buffers = LiveBuffers()
    status = DeviceStatus()

    # 字号倍率：必须在建 QApplication / 任何对话框之前定下来（theme.QSS 会被重建）。
    # 优先级：命令行 --ui-scale > 环境变量 HCP_UI_SCALE > config.ini [ui] scale
    scale = args.ui_scale
    if scale is None and os.environ.get('HCP_UI_SCALE'):
        try:
            scale = float(os.environ['HCP_UI_SCALE'])
        except ValueError:
            print('[界面] 环境变量 HCP_UI_SCALE 不是数字，已忽略', flush=True)
    if scale is None:
        scale = cfg.ui_scale
    if scale and abs(scale - 1.0) > 1e-6:
        print('[界面] 字号倍率 {}'.format(theme.set_scale(scale)), flush=True)

    # 必须先建 QApplication，再碰任何 QWidget。
    # Qt 里"没有 QApplication 就创建 QWidget"是 qFatal → abort()，
    # Windows 上表现为进程直接崩掉、退出码 0xC0000409（STATUS_STACK_BUFFER_OVERRUN），
    # 而不是一个能看懂的 Python 异常。登录对话框也是 QWidget，所以它必须排在后面。
    app = create_app(sys.argv)

    # 再录被试信息：人物名/组别/实验时间决定会话目录 data/<组别>/<人物名>_<时间>/
    profile = None if args.no_profile else ProfileDialog.collect(cfg)
    # 启动时选了「直接查看历史」：不连蓝牙、不建会话目录，直接跳回放页。
    review_only = bool(profile and profile.reviewing and not args.replay)
    session_subdir = profile.session_subdir() if (profile and not review_only) else None

    storage = SensorDB(commit_interval=cfg.commit_interval, commit_rows=cfg.commit_rows,
                       session_subdir=session_subdir)
    # 数据转发（协议 1.2a-8）：串口/以太网，配置里 enabled=true 时开机即起；
    # 界面上也可以随时启停（验收时要现场演示"速率可配、链路可切"，不能逼人改 ini）
    forward_holder: Dict[str, Optional[SerialForwarder]] = {'service': None}

    def start_forward(host: Optional[str] = None, net_port: Optional[int] = None,
                      hz: Optional[float] = None,
                      link: Optional[str] = None,
                      images: Optional[bool] = None) -> Optional[SerialForwarder]:
        """起转发线程。参数缺省时用启动时读到的配置，界面改过的值由调用方传进来。"""
        current = forward_holder['service']
        if current is not None and current.is_alive():
            return current
        service = SerialForwarder(cfg.forward_port, baud=cfg.forward_baud,
                                  hz=hz if hz is not None else cfg.forward_hz,
                                  status=status,
                                  link=link or cfg.forward_link,
                                  host=host or cfg.forward_host,
                                  net_port=(net_port if net_port is not None
                                            else cfg.forward_net_port))
        service.send_images = (cfg.forward_images if images is None else bool(images))
        service.start()
        forward_holder['service'] = service
        recorder.forwarder = service
        print('[转发] 已启动 {}，限速 {}，图片 {}'.format(
            service.target,
            '{:g} 包/秒'.format(service.hz) if service.hz > 0 else '不限速',
            '开' if service.send_images else '关'), flush=True)
        return service

    def stop_forward() -> None:
        service = forward_holder['service']
        if service is not None:
            service.stop()
            forward_holder['service'] = None
        recorder.forwarder = None
        print('[转发] 已停止', flush=True)

    def apply_forward(**options) -> Optional[SerialForwarder]:
        """界面「应用并启用」：按新参数重起（先停旧的，速率/链路/地址都能现场切）。"""
        stop_forward()
        return start_forward(**options)

    recorder = MonitorRecorder(storage, buffers)
    forwarder = start_forward() if cfg.forward_enabled else None
    writer = SensorWriter(recorder, flush_interval=cfg.flush_interval)
    writer.start()

    # 时钟状态：查一次写进会话库（time_sync 表），界面也显示这一行。
    # 取不到就记 available=False，不编 0 —— 事后要能看出"当时到底是什么时钟状态"。
    # 只查不写：启动就写 time_sync 会让"没采数据"的会话也留下一个库文件，
    # 会话列表里出现一堆 0 MB 的幽灵会话。写入推迟到真正开始采集时（见 _log_clock_once）。
    clock_info = clock_sync.probe()
    print('[时钟] {}'.format(clock_sync.describe(clock_info, cfg.clock_warn_sec)[0]), flush=True)

    if profile is not None:
        print('[会话] {} / {} · {}'.format(profile.name, profile.task,
                                          profile.started_at.strftime('%Y-%m-%d %H:%M:%S')),
              flush=True)
    print('[存储] ' + storage.db_path, flush=True)

    service_holder: Dict[str, Optional[BleService]] = {'service': None}

    def start_ble() -> None:
        if args.no_ble:
            return
        current = service_holder['service']
        if current is not None and current.is_alive():
            return
        service = BleService(cfg, recorder, writer, PacketOutput(out_file=cfg.out_file),
                             status=status, overrides=overrides)
        service_holder['service'] = service
        service.start()

    def stop_ble() -> None:
        current = service_holder['service']
        if current is not None:
            current.stop()
            service_holder['service'] = None

    # 眼动（aSeeStudio）与蓝牙无关：按 config 的 eye_transport 选 TCP 客户端或 UDP 监听
    eye_holder: Dict[str, Optional[Any]] = {'service': None}

    def start_eye() -> None:
        if args.no_eye:
            return
        if not (cfg.eye_enabled or args.eye):
            return
        current = eye_holder['service']
        if current is not None and current.is_alive():
            return
        if getattr(cfg, 'eye_transport', 'udp') == 'tcp':
            service = EyeTcpReceiver(recorder=recorder, host=cfg.eye_tcp_host,
                                     port=cfg.eye_tcp_port, status=status, writer=writer,
                                     forwarder=forwarder, debug=cfg.eye_debug,
                                     idle_warn_sec=cfg.eye_idle_warn,
                                     store_hz=getattr(cfg, 'eye_store_hz', 0.0))
        else:
            service = EyeReceiver(recorder=recorder, port=cfg.eye_udp_port,
                                  bind_host=cfg.eye_bind, status=status, writer=writer,
                                  debug=cfg.eye_debug, idle_warn_sec=cfg.eye_idle_warn)
        eye_holder['service'] = service
        service.start()

    def stop_eye() -> None:
        current = eye_holder['service']
        if current is not None:
            current.stop()
            eye_holder['service'] = None

    def restart_eye(host: str, port: int):
        """网络设置里改了眼动仪地址：停旧线程、按新地址重来，返回新的服务对象。

        Config 是 frozen dataclass，不能原地改字段，这里换一个新对象并 rebind，
        保证后续任何再调用 start_eye() 的地方拿到的都是新地址。
        """
        nonlocal cfg
        cfg = replace(cfg, eye_tcp_host=str(host), eye_tcp_port=int(port))
        stop_eye()
        start_eye()
        return eye_holder['service']

    if args.no_eye:
        print('[眼动] 命令行指定 --no-eye，不启动接收', flush=True)
    elif not (cfg.eye_enabled or args.eye):
        print('[眼动] config.ini 的 eye_enabled=false，未启动接收（要临时打开用 --eye）',
              flush=True)
    start_eye()

    window = MonitorWindow(
        buffers,
        session_info={
            'db_path': storage.db_path,
            'source': ('回看历史' if review_only else
                       ('回放' if args.replay else ('仅界面' if args.no_ble else '实时蓝牙'))),
            'subject': '{} / {}'.format(profile.name, profile.task) if profile else '临时会话',
            'server': '{}:{}'.format(cfg.server_host, cfg.server_port),
            'local_ip': (getattr(profile, 'local_ip', '') if profile else '') or cfg.local_ip,
            # 启动时勾的测量工具决定注册哪些页面；没勾就不出现在导航里
            'devices': tuple(profile.devices) if profile else ('ecg', 'bracelet', 'camera'),
            'review_only': review_only,
            # 'ground' 地面（本机）| 'host' 上机（上位机），登录界面选的
            'host_mode': profile.host_mode if profile else 'ground',
        },
        writer=writer,
        status=status,
        ble_start=None if args.no_ble else start_ble,
        ble_stop=None if args.no_ble else stop_ble,
        eye_service=eye_holder['service'],
        eye_restart=restart_eye,
        clock_info=clock_info,
        forwarder=forwarder,
        forward_control={'start': start_forward, 'stop': stop_forward,
                         'apply': apply_forward},
        config=cfg,
    )
    window.show()

    if review_only:
        window.enter_review_mode()
        print('[界面] 直接查看历史：已跳到「回放与选段」，不会新建会话库', flush=True)
    elif args.replay:
        # 命令行直接回放：先把流程推进到第②段，否则文件在播、界面却停在采集段
        window.mark_stage_done(0)
        window.goto_stage(1, force=True)
        count = window.start_replay(args.replay, args.speed)
        print('[界面] 回放 {} 个包：{}'.format(count, args.replay), flush=True)
    elif args.auto_connect and not args.no_ble:
        QTimer.singleShot(300, window.connect_devices)

    try:
        return app.exec_()
    finally:
        stop_ble()
        stop_eye()
        writer.stop()
        storage.close()


if __name__ == '__main__':
    raise SystemExit(main())
