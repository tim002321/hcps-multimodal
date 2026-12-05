# -*- coding: utf-8 -*-
"""眼动分析工具 —— 实时界面。

左：摄像头画面（人脸框、眼框、瞳孔圈、HUD）
右：眨眼与瞳孔指标
下：瞳孔直径曲线（近 20 秒）+ 基线

快捷键：空格 开始/停止，S 截图，Q 退出
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from collections import deque

import cv2
import numpy as np
from PyQt5 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from eyetool.capture import FfmpegCapture                    # noqa: E402
from eyetool.params import Params                            # noqa: E402
from eyetool.pipeline import EyePipeline, annotate, draw_hud   # noqa: E402

PREVIEW_W, PREVIEW_H = 960, 540
PLOT_WINDOW = 20.0

# 摄像头选择记在这里（在 out/ 下，不会进版本库）
PREFS_PATH = os.path.join(HERE, 'out', 'camera_prefs.json')
# 分辨率候选：4K 相机与普通 1080p 相机都覆盖到。注意 4K 只有新相机支持，
# 内置摄像头强行要 3840×2160 会让 ffmpeg 直接打不开（"Could not set video options"）。
SIZES = ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720))


def load_prefs():
    """上次选的摄像头与分辨率。

    结构：{'device': 名字, 'sizes': {设备名: [w, h]}, 'width': .., 'height': ..}
    `sizes` 按设备分开记——换回原来那台时还记得它上次用哪一档；
    顶层 width/height 保留给旧版本读，兼容没升级的文件。
    """
    try:
        import json
        with open(PREFS_PATH, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            if not isinstance(data.get('sizes'), dict):
                data['sizes'] = {}
            return data
    except Exception:                                      # noqa: BLE001
        pass
    return {}


def size_for(prefs, device):
    """某台设备上次用的分辨率，没有就返回 None。"""
    if not prefs:
        return None
    sizes = prefs.get('sizes') or {}
    hit = sizes.get(device)
    if isinstance(hit, (list, tuple)) and len(hit) == 2:
        try:
            return int(hit[0]), int(hit[1])
        except (TypeError, ValueError):
            return None
    # 旧格式：全局 width/height，只有当设备也对得上时才算数
    if prefs.get('device') == device and prefs.get('width'):
        try:
            return int(prefs['width']), int(prefs['height'])
        except (TypeError, ValueError):
            return None
    return None


def save_prefs(device, width, height):
    try:
        import json
        data = load_prefs()
        data['device'] = device
        sizes = data.setdefault('sizes', {})
        sizes[device] = [int(width), int(height)]
        data['width'], data['height'] = int(width), int(height)
        os.makedirs(os.path.dirname(PREFS_PATH), exist_ok=True)
        with open(PREFS_PATH, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except Exception:                                      # noqa: BLE001 - 记不住不影响采集
        pass


class ScanThread(QtCore.QThread):
    """后台列 DirectShow 设备名：ffmpeg -list_devices 要 0.3~1 秒，不能卡界面。"""

    done = QtCore.pyqtSignal(list)

    def run(self):
        names = []
        try:
            from eyetool.params import find_ffmpeg, list_devices
            names = list_devices(find_ffmpeg())
        except Exception:                                  # noqa: BLE001
            names = []
        self.done.emit(names)


class SizeProbe(QtCore.QThread):
    """后台探测某台摄像头支持的分辨率（ffmpeg -list_options，约 0.5~1 秒）。"""

    done = QtCore.pyqtSignal(str, list)

    def __init__(self, ffmpeg, device, parent=None):
        super().__init__(parent)
        self.ffmpeg = ffmpeg
        self.device = device

    def run(self):
        modes = []
        try:
            from eyetool.params import probe_resolutions
            # 6 秒足够正常的 -list_options（实测 0.3~1 秒）；设备被别的程序
            # 占着时 ffmpeg 会一直等，缩短超时免得界面长时间停在"探测中"
            modes = probe_resolutions(self.ffmpeg, self.device, timeout=6.0)
        except Exception as exc:                           # noqa: BLE001
            print('[眼动] 分辨率探测异常：%r' % (exc,), flush=True)
            modes = []
        self.done.emit(self.device, modes)


class Worker(QtCore.QThread):
    updated = QtCore.pyqtSignal(dict)
    failed = QtCore.pyqtSignal(str)
    status = QtCore.pyqtSignal(str)
    note = QtCore.pyqtSignal(str)
    size_fallback = QtCore.pyqtSignal(int, int)   # 请求的分辨率打不开，实际用了多少

    def __init__(self, params, out_dir='', db_path='', parent=None):
        super().__init__(parent)
        self.params = params
        self.out_dir = out_dir or os.path.join(HERE, 'out', 'gui')
        self.db_path = db_path
        self.store = None
        self.db_error = ''
        self.running = True
        self.cap = None
        self.pipe = None
        self.rows = []
        self.pending = None

    def stop(self):
        self.running = False

    def run(self):
        # 建图要几秒：SCRFD 载入 CUDA、FaceMesh 初始化 tflite 图，
        # 加起来约 4 秒。之前是拿到第一帧才触发，界面会卡在"等待开始"，
        # 看起来像打不开摄像头，所以先把状态打出来，再拿一张合成帧预热。
        self.status.emit('正在初始化模型（约 4 秒）…')
        try:
            self.pipe = EyePipeline(self.params)
        except Exception as exc:                            # noqa: BLE001
            self.failed.emit('初始化失败：{}'.format(exc))
            return
        try:
            blank = np.zeros((480, 640, 3), np.uint8)
            self.pipe.process(blank, 0.0)          # 预热：把两个模型的图都建好
            self.pipe.detector.detect(blank)
        except Exception:                                  # noqa: BLE001
            pass
        self.status.emit('正在打开摄像头…')
        try:
            self.cap = FfmpegCapture(self.params.capture).start()
            if getattr(self.cap, 'note', ''):
                self.note.emit(self.cap.note)      # 传输方式被迫变了，告诉界面
            fallback = getattr(self.cap, 'fallback', None)
            if fallback:
                # 请求的分辨率驱动不接受，实际按设备默认跑：报给界面，
                # 否则下拉里一直显示一个用不了的档，用户以为是设置没生效
                self.params.capture.width, self.params.capture.height = (
                    int(fallback[0]), int(fallback[1]))
                self.size_fallback.emit(int(fallback[0]), int(fallback[1]))
        except Exception as exc:                            # noqa: BLE001
            # 把完整堆栈写文件：对话框一行放不下，而且"expected string or
            # bytes-like object, got 'NoneType'" 这种话脱离堆栈根本判不出是哪一步
            import traceback
            tb = traceback.format_exc()
            path = ''
            try:
                os.makedirs(self.out_dir, exist_ok=True)
                path = os.path.join(self.out_dir, 'error_%s.log'
                                    % time.strftime('%Y%m%d_%H%M%S'))
                with open(path, 'w', encoding='utf-8') as fh:
                    fh.write('摄像头：%s  %dx%d @ %d\n\n%s' % (
                        self.params.capture.device, self.params.capture.width,
                        self.params.capture.height, self.params.capture.fps, tb))
            except Exception:                              # noqa: BLE001
                pass
            tail = str(exc).strip() or exc.__class__.__name__
            msg = '打不开摄像头：\n%s' % tail
            if 'already in use' in tb or 'in use' in tail:
                msg += '\n\n提示：摄像头被别的程序占着（常见是另一个眼动工具实例、相机 App、Teams/Zoom）。关掉再试。'
            if path:
                msg += '\n\n详细堆栈：%s' % path
            self.failed.emit(msg)
            return

        # 建库放在摄像头成功之后：打不开设备时不该留下一个空会话
        if self.db_path:
            try:
                from eyetool.store import EyeStore
                self.store = EyeStore(
                    self.db_path, source='live',
                    device=self.params.capture.device,
                    width=self.params.capture.width,
                    height=self.params.capture.height,
                    fps=self.params.capture.fps,
                    provider=getattr(self.pipe.detector, 'active_provider', ''))
            except Exception as exc:                        # noqa: BLE001
                # 写库失败不能拖死采集：CSV 那条路还在
                self.store = None
                self.db_error = str(exc)
                self.note.emit('数据库写不了（{}），本次只存 CSV'.format(self.db_error))

        t0 = time.perf_counter()
        last_emit = 0.0
        n = 0
        t_first = None
        while self.running:
            frame, idx, dev_t = self.cap.read(0.5)
            if frame is None:
                if self.cap is not None and not self.cap.alive():
                    self.failed.emit('采集中断：{}'.format(self.cap.error or 'ffmpeg 已退出'))
                    break
                continue
            t_abs = dev_t if dev_t else (time.perf_counter() - t0)
            if t_first is None:
                t_first = t_abs
            t = t_abs - t_first          # 曲线和 CSV 都用相对时间
            res = self.pipe.process(frame, t)
            n += 1
            def _num(v, nd=2):
                return round(float(v), nd) if isinstance(v, float) and np.isfinite(v) else ''
            self.rows.append([
                idx, round(t, 4), int(res['face_ok']),
                max([v.get('eye_w', 0) for v in res['eyes'].values()] or [0]),
                _num(res['d_mean']), _num(res['baseline']), _num(res['delta_pct']),
                int(res['closed']), res['blinks'], _num(res['bpm']),
                _num(res.get('open_ratio')), _num(res.get('open_base')),
                _num(res.get('mouth_prob')), res.get('yawn_state', ''),
                res.get('yawns', 0)])
            if self.store is not None:
                try:
                    self.store.add_sample(idx, t, res)
                except Exception as exc:                    # noqa: BLE001
                    self.store = None                   # 只降级一次，不再刷屏
                    self.db_error = str(exc)
                    self.note.emit('数据库写入失败（{}），后续只存 CSV'.format(exc))

            now = time.perf_counter()
            if now - last_emit < 1.0 / 30.0:
                continue
            last_emit = now
            small = annotate(frame, res, [], size=(PREVIEW_W, PREVIEW_H))
            small = draw_hud(small, [
                'frame %d   %.1f fps   %s' % (idx, n / max(1e-6, now - t0),
                                              self.pipe.detector.active_provider),
                'pupil %.1f px   base %.1f   delta %+.1f%%' % (
                    res['d_mean'], res['baseline'], res['delta_pct']),
                'blinks %d   bpm %.1f   closed %s' % (
                    res['blinks'], res['bpm'], 'Y' if res['closed'] else 'n'),
                'open %.2f  base %.2f  %s' % (
                    res.get('open_ratio', float('nan')),
                    res.get('open_base', float('nan')),
                    'CLOSED' if res.get('closed') else 'open'),
                'yawn %-12s p=%.2f  n=%d' % (
                    res.get('yawn_state', '-') or '-',
                    res.get('mouth_prob', float('nan')),
                    res.get('yawns', 0)),
            ])
            self.updated.emit({'vis': small, 'res': res, 't': t,
                               'fps': n / max(1e-6, now - t0)})
        try:
            self.cap.stop()
        except Exception:                                   # noqa: BLE001
            pass
        self._close_store()

    def _close_store(self) -> None:
        """收尾并回填会话统计。统计从 pipeline 拿，不重新扫库。"""
        if self.store is None:
            return
        stats = {}
        try:
            last_t = float(self.rows[-1][1]) if self.rows else 0.0
            stats['duration_sec'] = last_t
            stats['blink_count'] = self.pipe.blink.count
            stats['long_closures'] = self.pipe.blink.long_closures
            stats['blink_bpm'] = self.pipe.blink.rate_per_min(last_t)
            stats['closed_fraction'] = self.pipe.metrics.closed_fraction()
            detector = getattr(self.pipe, '_yawn_detector', None)
            stats['yawn_count'] = int(getattr(detector, 'count', 0) or 0)
            pupils = [r[4] for r in self.rows if isinstance(r[4], float)]
            stats['mean_pupil_mm'] = (sum(pupils) / len(pupils)) if pupils else None
        except Exception:                                   # noqa: BLE001
            stats = {}
        try:
            path = self.store.close(stats)
            self.note.emit('数据库：{}'.format(path))
        except Exception as exc:                            # noqa: BLE001
            self.note.emit('数据库收尾失败：{}'.format(exc))
        finally:
            self.store = None


class Window(QtWidgets.QMainWindow):
    def __init__(self, params, out_dir, db_path=''):
        super().__init__()
        self.params = params
        self.out_dir = out_dir
        self.db_path = db_path
        os.makedirs(out_dir, exist_ok=True)
        self.setWindowTitle('眼动分析工具 · 实时')
        self.resize(1320, 800)
        self.plot_t = deque(maxlen=1200)
        self.plot_d = deque(maxlen=1200)
        self.last_vis = None
        self.worker = None

        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)

        top = QtWidgets.QHBoxLayout()
        root.addLayout(top, 3)

        self.view = QtWidgets.QLabel('等待开始…')
        self.view.setFixedSize(PREVIEW_W, PREVIEW_H)
        self.view.setStyleSheet('background:#111; color:#888;')
        self.view.setAlignment(QtCore.Qt.AlignCenter)
        top.addWidget(self.view)

        # 指标改成两列：加上哈欠之后 12 项，单列会把预览挤变形
        panel = QtWidgets.QHBoxLayout()
        panel.setSpacing(14)
        top.addLayout(panel)
        self.labels = {}
        left = QtWidgets.QVBoxLayout()
        right = QtWidgets.QVBoxLayout()
        panel.addLayout(left)
        panel.addLayout(right)

        items = [('fps', '处理帧率'), ('face', '人脸'),
                 ('eye', '眼宽'), ('pupil', '瞳孔直径'),
                 ('base', '基线'), ('delta', '相对变化'),
                 ('blinks', '眨眼次数'), ('bpm', '眨眼频率'),
                 ('dur', '平均时长'), ('closed', '闭眼占比'),
                 ('open', '眼睑开合'), ('mouth', '张嘴概率'),
                 ('yawns', '哈欠次数')]
        for index, (key, title) in enumerate(items):
            box = QtWidgets.QVBoxLayout()
            t = QtWidgets.QLabel(title)
            t.setStyleSheet('color:#666; font-size:12px;')
            v = QtWidgets.QLabel('--')
            v.setStyleSheet('color:#111; font-size:20px; font-weight:600;')
            box.addWidget(t)
            box.addWidget(v)
            (left if index % 2 == 0 else right).addLayout(box)
            self.labels[key] = v
        left.addStretch(1)
        right.addStretch(1)

        self.plot = pg.PlotWidget()
        self.plot.setBackground('w')
        self.plot.showGrid(x=True, y=True, alpha=0.25)
        self.plot.setLabel('left', '瞳孔直径 (mm)')
        self.plot.setLabel('bottom', '时间 (s)')
        self.plot.setYRange(0, 40)          # 首帧数据到了会按实测值自适应
        self._y_span = None
        self.curve = self.plot.plot([], [], pen=pg.mkPen('#185FA5', width=2))
        self.base_line = pg.InfiniteLine(angle=0, pen=pg.mkPen('#BA7517', width=1,
                                                               style=QtCore.Qt.DashLine))
        self.plot.addItem(self.base_line)
        root.addWidget(self.plot, 2)

        bar = QtWidgets.QHBoxLayout()
        self.btn_start = QtWidgets.QPushButton('开始')
        self.btn_shot = QtWidgets.QPushButton('截图')
        self.status = QtWidgets.QLabel('就绪')
        self.status.setStyleSheet('color:#666;')
        bar.addWidget(self.btn_start)
        bar.addWidget(self.btn_shot)
        bar.addWidget(self.status, 1)
        root.addLayout(bar)

        # 摄像头选择：边看画面边换设备，不用改代码/命令行参数。
        # 放在最下面一行，不影响上面预览与曲线的高度分配。
        cam = QtWidgets.QHBoxLayout()
        cam.addWidget(QtWidgets.QLabel('摄像头'))
        self.combo_device = QtWidgets.QComboBox()
        self.combo_device.setMinimumWidth(260)
        self.combo_device.setToolTip(
            '本机所有 USB/UVC 摄像头（DirectShow）。\n'
            '换设备后点「开始」生效；选择会记住，下次打开自动选回同一台。')
        self.combo_device.currentIndexChanged.connect(self.on_device_changed)
        cam.addWidget(self.combo_device, 1)

        self.btn_scan = QtWidgets.QPushButton('刷新')
        self.btn_scan.setFixedWidth(56)
        self.btn_scan.setToolTip('重新扫描摄像头（插拔后点这里）')
        self.btn_scan.clicked.connect(lambda: self.scan_devices(manual=True))
        cam.addWidget(self.btn_scan)

        cam.addWidget(QtWidgets.QLabel('  分辨率'))
        self.combo_size = QtWidgets.QComboBox()
        self.combo_size.setMinimumWidth(150)
        self.combo_size.setToolTip('这台摄像头实际支持的分辨率（自动探测）')
        self.combo_size.currentIndexChanged.connect(self.on_size_changed)
        cam.addWidget(self.combo_size)
        root.addLayout(cam)

        self._devices = []
        self._scan_thread = None
        self._size_thread = None
        self._size_modes = []            # 当前设备探测到的模式（已精简）
        self._all_modes = []             # 探测到的全部模式（tooltip 用）
        self._modes_cache = {}           # 设备名 → 模式列表，避免反复探测
        self._pending_size_device = ''   # 探测进行中又换了设备，结束后补探
        self._sizes_ready = False
        # 分辨率探测的看门狗：9 秒没有结果就强制给结论，杜绝"一直探测中"
        self._size_watchdog = QtCore.QTimer(self)
        self._size_watchdog.setSingleShot(True)
        self._size_watchdog.timeout.connect(self._on_size_timeout)
        # 这台设备的分辨率是否可用（探测成功才允许选）。采集进行中再叠加"锁定"。
        self._size_available = False
        # 先按当前参数占位，扫描结果回来再按设备实际能力重填
        self.combo_device.blockSignals(True)
        self.combo_device.addItem(self.params.capture.device, self.params.capture.device)
        self.combo_device.blockSignals(False)
        # 先禁用等探测：不确定这台设备支持什么之前，不给任何可选项
        self.combo_size.addItem('探测中…', None)
        self.combo_size.setEnabled(False)
        QtCore.QTimer.singleShot(150, self.scan_devices)

        self.btn_start.clicked.connect(self.toggle)
        self.btn_shot.clicked.connect(self.snapshot)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.tick_labels)
        self.timer.start(200)

    # ---------------------------------------------------------- 摄像头选择
    def _log(self, text):
        """启动/探测的关键步骤同时写控制台和 out/startup.log。

        "分辨率探测不出来"这类问题，光看界面看不出卡在哪：是 ffmpeg 没找到、
        设备名不对、还是 ffmpeg 打开了设备却超时。把每一步的原始结果留下来，
        下次直接看日志就能定位，不用反复问。
        """
        line = '[%s] %s' % (time.strftime('%H:%M:%S'), text)
        print('[眼动] ' + text, flush=True)
        try:
            os.makedirs(self.out_dir, exist_ok=True)
            with open(os.path.join(self.out_dir, 'startup.log'), 'a',
                      encoding='utf-8') as fh:
                fh.write(line + '\n')
        except Exception:                                  # noqa: BLE001
            pass

    def scan_devices(self, manual=False):
        """后台列一遍本机摄像头。"""
        if self._scan_thread is not None and self._scan_thread.isRunning():
            self._log('扫描已在运行，忽略本次请求')
            return
        if manual:
            self.status.setText('正在扫描摄像头…')
        self.btn_scan.setEnabled(False)
        self._log('开始扫描设备 | ffmpeg=%s' % (self.params.capture.ffmpeg or '（空）'))
        self._scan_thread = ScanThread(self)
        self._scan_thread.done.connect(self.on_devices)
        self._scan_thread.start()

    def on_devices(self, names):
        self.btn_scan.setEnabled(True)
        current = self.params.capture.device
        self._devices = list(names or [])
        self._log('扫描完成：%d 台 %s' % (len(self._devices), self._devices))
        if not self._devices:
            # 关键：这里不能只写状态栏就 return —— 分辨率下拉还停在"探测中…"，
            # 看起来像一直卡住。扫不到设备就等于问不出它支持什么，直接给结论。
            self._size_watchdog.stop()
            self.status.setText('没扫到摄像头：检查 USB / 是否被别的程序独占 / 点「刷新」重试')
            self._build_size_combo([], '没扫到摄像头，无法确定它支持哪些分辨率。\n'
                                       '检查 USB、是否被别的程序独占（相机 App、另一个眼动工具实例），'
                                       '然后点「刷新」。')
            return

        online = bool(current) and current in self._devices
        self.combo_device.blockSignals(True)
        self.combo_device.clear()
        # 只列**真正在线**的设备。原来会把配置里那台（可能早拔了）插到首位并选中，
        # 结果下拉里只有一条"xxx（未检测到）"，看着就像"搜不到摄像头"。
        for name in self._devices:
            self.combo_device.addItem(name, name)
        self.combo_device.setCurrentIndex(self._devices.index(current) if online else 0)
        self.combo_device.blockSignals(False)

        if online:
            self.status.setText('摄像头 %d 台' % len(self._devices))
        else:
            # 配置那台不在线：自动切到第一台可用的，并说清楚发生了什么
            self.params.capture.device = self._devices[0]
            save_prefs(self._devices[0], self.params.capture.width,
                       self.params.capture.height)
            self.status.setText('「%s」不在线，已切到 %s（直接点「开始」即可）'
                                % (current or '上次的设备', self._devices[0]))
        # 换过设备就得重新问一遍它支持哪些分辨率
        self._refresh_sizes(self.params.capture.device)

    def on_device_changed(self, _row):
        name = self.combo_device.currentData() or ''
        if not name:
            return
        self.params.capture.device = str(name)
        # 分辨率候选跟着设备走：换了设备就重新问这台支持哪些模式，
        # 探测回来再决定用哪一档（此刻还不知道新设备支持什么，先别存偏好）
        self._refresh_sizes(str(name))
        self._schedule_restart()

    def on_size_changed(self, _row):
        data = self.combo_size.currentData()
        if not data or not isinstance(data, (tuple, list)):
            return
        self.params.capture.width, self.params.capture.height = int(data[0]), int(data[1])
        save_prefs(self.params.capture.device, *data)
        self._schedule_restart()

    # ---------------------------------------------------------- 分辨率探测
    def _refresh_sizes(self, device):
        """问 ffmpeg 这台设备支持哪些分辨率（后台线程，结果缓存）。"""
        if not device:
            self._build_size_combo([], '还没有可用设备，无法探测分辨率。')
            return
        cached = self._modes_cache.get(device)
        if cached:
            self._build_size_combo(cached)
            return
        # 采集中不去探测：ffmpeg 已经把设备独占了，再起一个会一直等到超时。
        # 但**不能只是 return** —— 初始化时下拉是"探测中…"，直接返回就永远停在
        # 那（用户看到的就是"能采集，但分辨率一直测不出来"）。先显示当前档，
        # 记下待探测设备，停止采集后自动补一次。
        if self.worker is not None:
            self._pending_size_device = device
            if self.combo_size.currentData() is None:
                self._build_size_combo([], (
                    '采集进行中，暂时无法探测可用分辨率（设备被采集独占）。\n'
                    '停止采集后会自动更新，或点「刷新」手动重试。'))
                if self.combo_size.count():
                    # 别写"无法探测"——采集期间探测不了是设计如此，不是故障
                    self.combo_size.setItemText(
                        0, '%d×%d（采集中·停止后更新）'
                        % (int(self.params.capture.width), int(self.params.capture.height)))
            return
        if self._size_thread is not None and self._size_thread.isRunning():
            # 上一次还在跑（设备忙时会拖到超时）：记下这次要探的设备，
            # 等它结束后补一次。直接 return 会让界面一直停在"探测中…"。
            self._pending_size_device = device
            return
        self.combo_size.setEnabled(False)
        self.combo_size.clear()
        self.combo_size.addItem('探测中…', None)
        self.combo_size.setToolTip('正在问这台摄像头支持哪些分辨率…（最多 6 秒）')
        self._size_watchdog.start(9000)        # 兜底：无论哪条链路卡住都要给结论
        self._log('探测分辨率：device=%r ffmpeg=%r' % (device, self.params.capture.ffmpeg))
        self._size_thread = SizeProbe(self.params.capture.ffmpeg, device, self)
        self._size_thread.done.connect(self._on_sizes)
        self._size_thread.start()

    def _on_size_timeout(self):
        """兜底：9 秒还没拿到结果，就不能再让界面停在"探测中…"。

        最常見的原因是**摄像头被别的程序占着**（相机 App、另一个眼动工具实例、
        主程序正在采集）——此时 `-list_options` 要打开设备，ffmpeg 会一直等，
        subprocess 的超时在个别驱动上也不一定及时生效。
        """
        if self.combo_size.currentData() is not None:
            return                              # 已经有结果了，只是定时器晚到
        self._log('探测超时 9 秒（设备可能被占用），转为锁定当前档')
        self._build_size_combo([], (
            '探测超时（9 秒）：这台摄像头很可能正被别的程序占用。\n'
            '关掉相机 App / 其它眼动工具窗口 / 正在采集的主程序，再点「刷新」。'))
        self.status.setText('分辨率探测超时：摄像头可能被别的程序占用，先锁定当前设置')

    def _on_sizes(self, device, modes):
        self._size_watchdog.stop()
        self._log('探测结果：device=%r 模式数=%d %s' % (
            device, len(modes or []),
            ' '.join('%dx%d@%.0f' % (m['width'], m['height'], m.get('fps') or 0)
                     for m in (modes or []))))
        if modes:
            self._modes_cache[device] = modes
        # 空结果也交给 _build_size_combo：它会锁定当前档并禁用下拉，
        # 而不是退回一张"可能有设备不支持档位"的固定表
        self._build_size_combo(modes)
        if not modes:
            self.status.setText('「%s」读不到支持的分辨率，先锁定当前设置' % device)
        # 探测期间用户又换了设备：补探最新的那台，否则它永远停在"探测中…"
        pending = getattr(self, '_pending_size_device', '')
        self._pending_size_device = ''
        if pending and pending != device:
            self._refresh_sizes(pending)

    def _build_size_combo(self, modes, reason=''):
        """用探测结果重填下拉：只列常用档，自动选中这台能跑的最高一档。

        原则：**没验证过能用的一档都不放进来**。
        * 探测成功 → 只留「最高档 + 标准档」，内置摄像头就一条，4K 相机三条
        * 探测失败 → 不放任何候选，只显示当前配置那一档并禁用下拉，
          宁可不能选，也不给一个"选了打不开"的选项
        """
        from eyetool.params import pick_display_modes

        all_modes = list(modes or [])
        combo = self.combo_size
        combo.blockSignals(True)

        if not all_modes:
            self._size_available = False
            self._size_watchdog.stop()
            combo.clear()
            combo.addItem('%d×%d（无法探测）' % (int(self.params.capture.width),
                                                 int(self.params.capture.height)),
                          (int(self.params.capture.width), int(self.params.capture.height)))
            combo.setCurrentIndex(0)
            combo.setEnabled(False)
            combo.blockSignals(False)
            combo.setToolTip(reason or (
                '没能从这台设备读到支持的分辨率。最常见的原因是它正被别的程序占用\n'
                '（相机 App / 另一个眼动工具窗口 / 正在采集的主程序），其次是 ffmpeg 不可用。\n'
                '关掉占用方后点「刷新」重试；当前设置仍可正常采集。'))
            self._size_modes = []
            self._all_modes = []
            return

        self._size_available = True
        display = pick_display_modes(all_modes)
        self._size_modes = display
        self._all_modes = all_modes

        combo.clear()
        top = (int(display[0]['width']), int(display[0]['height'])) if display else None
        for mode in display:
            w, h = int(mode['width']), int(mode['height'])
            fps = float(mode.get('fps') or 0)
            text = '%d×%d' % (w, h) + (' @%.0f' % fps if fps else '')
            if (w, h) == top and len(display) > 1:
                text += '（最高）'
            combo.addItem(text, (w, h))

        # 选哪一档：当前参数 → 这台设备上次用的 → 最高档
        want = (int(self.params.capture.width), int(self.params.capture.height))
        remembered = size_for(load_prefs(), self.params.capture.device)
        index = -1
        for cand in (want, remembered):
            if not cand:
                continue
            index = combo.findData((int(cand[0]), int(cand[1])))
            if index >= 0:
                break
        changed = False
        if index < 0:
            index = 0
            if display:
                pick = (int(display[0]['width']), int(display[0]['height']))
                changed = pick != want
                self.params.capture.width, self.params.capture.height = pick
        combo.setCurrentIndex(max(0, index))
        combo.setEnabled(True)
        combo.blockSignals(False)
        # 采集中不允许改分辨率：重置列表时也要保持锁定
        self._set_size_locked(self.worker is not None)
        if changed:
            # 陈述，不是报错：原来写「3840×2160 不被支持」看着像出故障
            self.status.setText('分辨率按这台设备自动定为 %d×%d'
                                % (self.params.capture.width, self.params.capture.height))
        save_prefs(self.params.capture.device,
                   self.params.capture.width, self.params.capture.height)

    def _sync_size_combo(self):
        """把下拉对齐到当前参数（候选来自最近一次探测结果）。

        还没探测过就什么都不做——不能用固定表顶替，那会把设备不支持的档
        放进下拉（内置摄像头选 1080p，ffmpeg 只会报 Could not set video options）。
        """
        if not self._size_modes:
            return
        self._build_size_combo(self._size_modes)

    def _set_size(self, width, height):
        self.params.capture.width = int(width)
        self.params.capture.height = int(height)
        if self._size_modes:
            self._build_size_combo(self._size_modes)

    def _set_camera_controls(self, enabled):
        """扫描按钮状态。设备/分辨率下拉**不禁用**：采集时换一台也能用，
        只是在内部自动停流再重开（见 _schedule_restart）——之前锁死下拉，
        用户会以为"选了也改不了"。"""
        self.btn_scan.setEnabled(enabled)

    def _schedule_restart(self):
        """换设备/分辨率后自动重开流。600ms 防抖，避免上下键选时连起重启。"""
        if self.worker is None:
            return
        timer = getattr(self, '_restart_timer', None)
        if timer is None:
            timer = QtCore.QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._restart_worker)
            self._restart_timer = timer
        timer.start(600)

    def _restart_worker(self):
        if self.worker is None:
            return
        self.status.setText('切换设备，重新打开…')
        self._stop_worker()
        self._start_worker()

    def _start_worker(self):
        self.transport_note = ''
        self.status.setToolTip('')
        self.worker = Worker(self.params, self.out_dir, self.db_path)
        self.worker.updated.connect(self.on_update)
        self.worker.failed.connect(self.on_fail)
        self.worker.status.connect(self.status.setText)
        self.worker.note.connect(self.on_note)
        self.worker.size_fallback.connect(self.on_size_fallback)
        self.worker.start()
        self.btn_start.setText('停止')
        self.status.setText('运行中')
        self._set_size_locked(True)           # 采集开始就锁住分辨率

    def on_size_fallback(self, width, height):
        """请求的分辨率打不开，设备按默认尺寸出图：把那档从候选里删掉。

        探测（-list_options）报的支持度和实际能不能开并不总是一致。这种档
        留着只会让人反复踩坑，所以发现一次就永久移除（本次运行内），
        并把实际尺寸补进候选。
        """
        actual = (int(width), int(height))
        data = self.combo_size.currentData()
        bad = None
        if isinstance(data, (tuple, list)):
            bad = (int(data[0]), int(data[1]))

        def size_of(mode):
            return (int(mode['width']), int(mode['height']))

        keep = [m for m in self._size_modes if size_of(m) != bad]
        cached = self._modes_cache.get(self.params.capture.device)
        if cached:
            self._modes_cache[self.params.capture.device] = [
                m for m in cached if size_of(m) != bad]
        if not any(size_of(m) == actual for m in keep):
            keep.append({'width': actual[0], 'height': actual[1], 'fps': 0})

        self._size_modes = keep
        self.params.capture.width, self.params.capture.height = actual
        self._build_size_combo(keep)
        if bad:
            self.status.setText('%d×%d 这台设备打不开，已按默认 %d×%d 运行'
                                % (bad[0], bad[1], actual[0], actual[1]))

    def on_note(self, text):
        """摄像头实际用的传输方式。YUYV 设备带宽有限，1080p 只有 ~14fps，
        这时状态栏留一个常驻提示，鼠标悬停能看完整说明。

        数据库路径这类附注不抢状态栏（会把"运行中 · MJPG"盖掉），只挂 tooltip。
        """
        if not ('rawvideo' in text or 'MJPG' in text or 'mjpg' in text):
            tip = self.status.toolTip()
            self.status.setToolTip((tip + '\n' + text).strip())
            print('[眼动] ' + text, flush=True)
            return
        self.transport_note = text
        self.status.setText('运行中 · ' +
                            ('YUYV' if 'rawvideo' in text else 'MJPG'))
        self.status.setToolTip(text)

    def _set_size_locked(self, locked):
        """采集进行中锁住分辨率下拉。

        改分辨率必须重开视频流：中途重开会丢帧、时间轴出现断口，眨眼和瞳孔
        曲线跟着断；而且 DShow 下重开要 1~6 秒（4K 首帧更慢）。
        所以采集时不接受修改，停止后才能改。设备下拉不受影响（换设备是并列
        的需求，走的是显式的"重新打开"路径）。
        """
        available = bool(getattr(self, '_size_available', False))
        self.combo_size.setEnabled(available and not locked)
        if locked:
            self.combo_size.setToolTip(
                '采集进行中，分辨率已锁定。\n停止采集后可以修改（改分辨率要重开视频流）。')
        elif not available:
            self.combo_size.setToolTip(
                '没能从这台设备读到支持的分辨率，暂时不能用。\n'
                '确认 ffmpeg 可用后点「刷新」重试。')
        else:
            modes = self._all_modes or []
            self.combo_size.setToolTip(
                '这台摄像头支持 %d 档，下拉里只列能用的常用档：\n%s\n\n'
                '（采集进行中会锁定，停止后可改）' % (
                    len(modes),
                    ' / '.join('%d×%d' % (m['width'], m['height']) for m in modes)))

    def _stop_worker(self):
        if self.worker is not None:
            self.worker.stop()
            self.worker.wait(3000)
            self.save_csv()
            self.worker = None
        self.btn_start.setText('开始')
        self._set_size_locked(False)          # 停止后放开分辨率
        # 采集期间设备被独占，探测被推迟了：现在补上
        pending = getattr(self, '_pending_size_device', '')
        if pending and not self._modes_cache.get(pending):
            self._pending_size_device = ''
            self._log('采集结束，补探分辨率：%r' % pending)
            self._refresh_sizes(pending)

    def toggle(self):
        if self.worker is None:
            self._start_worker()
        else:
            self._stop_worker()
            self.status.setText('已停止')

    def on_fail(self, msg):
        self.status.setText(msg)
        self.worker = None
        self.btn_start.setText('开始')
        self._set_camera_controls(True)       # 打不开时放开扫描键，好换一台再试
        self._set_size_locked(False)          # 分辨率也放开（若这台设备本来就探不到，内部仍会禁用）
        # 分辨率被设备拒绝：把这一档从下拉里删掉，换下一档自动重试。
        # 探测（-list_options）报的支持度有时和实际不符，这种"列出来却打不开"
        # 的档必须当场作废，否则用户下次还会踩同一颗雷。
        if self._is_size_error(msg) and self._drop_bad_size(msg):
            return
        QtWidgets.QMessageBox.warning(self, '出错了', msg)

    @staticmethod
    def _is_size_error(msg):
        text = (msg or '').lower()
        return ('could not set video options' in text
                or 'cannot set video options' in text
                or 'set video options' in text
                or 'inappropriate ioctl' in text)

    def _drop_bad_size(self, msg):
        """删掉打不开的那一档并换下一档重开。没有可选档时返回 False。"""
        data = self.combo_size.currentData()
        if not isinstance(data, (tuple, list)):
            return False
        bad = (int(data[0]), int(data[1]))

        def size_of(mode):
            return (int(mode['width']), int(mode['height']))

        # 从候选里剔除；缓存也要剔，否则切回这台设备又冒出来
        remaining = [m for m in self._size_modes if size_of(m) != bad]
        cached = self._modes_cache.get(self.params.capture.device) or []
        if cached:
            self._modes_cache[self.params.capture.device] = [
                m for m in cached if size_of(m) != bad]

        if not remaining:
            self._size_modes = []
            self.combo_size.blockSignals(True)
            self.combo_size.clear()
            self.combo_size.blockSignals(False)
            self.combo_size.setEnabled(False)
            self.combo_size.setToolTip('这台设备没有能打开的分辨率：%s' % (msg or '')[:200])
            self.status.setText('%d×%d 打不开，这台设备没有其它可用档' % bad)
            return False

        self._size_modes = remaining
        self._build_size_combo(remaining)          # 重填并自动选第一档
        pick = (int(self.params.capture.width), int(self.params.capture.height))
        self.status.setText('%d×%d 打不开，已换到 %d×%d 重试' % (bad + pick))
        self._start_worker()
        return True

    def on_update(self, payload):
        if self.status.text() != '运行中' and not getattr(self, 'transport_note', ''):
            self.status.setText('运行中')      # 第一帧到了，把"正在打开摄像头"换掉
        vis = payload['vis']
        res = payload['res']
        self.last_vis = vis
        rgb = cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)
        img = QtGui.QImage(rgb.data, rgb.shape[1], rgb.shape[0],
                           rgb.strides[0], QtGui.QImage.Format_RGB888).copy()
        self.view.setPixmap(QtGui.QPixmap.fromImage(img))

        t = payload['t']
        if np.isfinite(res['d_mean']):
            self.plot_t.append(t)
            self.plot_d.append(res['d_mean'])
        self.curve.setData(list(self.plot_t), list(self.plot_d))
        if np.isfinite(res['baseline']):
            self.base_line.setValue(res['baseline'])
        if self.plot_t:
            self.plot.setXRange(max(0, t - PLOT_WINDOW), t, padding=0)
            # 分辨率变了瞳孔像素也跟着变（1080p 约 20 px、4K 约 85 px），
            # Y 轴写死会把曲线切掉，所以按最近 5 秒的数据自适应，留 15% 余量
            recent = [d for tt, d in zip(self.plot_t, self.plot_d)
                      if tt >= t - 5.0]
            if recent:
                lo = min(recent)
                hi = max(recent)
                span = max(hi - lo, 6.0)
                lo -= span * 0.5
                hi += span * 0.5
                if (self._y_span is None
                        or abs(lo - self._y_span[0]) > span * 0.3
                        or abs(hi - self._y_span[1]) > span * 0.3):
                    self.plot.setYRange(max(0.0, lo), hi, padding=0)
                    self._y_span = (lo, hi)

        self.pending = payload

    def tick_labels(self):
        p = getattr(self, 'pending', None)
        if not p:
            return
        res = p['res']
        w = max([v.get('eye_w', 0) for v in res['eyes'].values()] or [0])
        self.labels['fps'].setText('%.0f' % p['fps'])
        self.labels['face'].setText('有' if res['face_ok'] else '无')
        self.labels['eye'].setText('%d px' % w)
        unit = ' mm' if res.get('unit') == 'mm' else ' px'
        self.labels['pupil'].setText(('%.2f' if unit == ' mm' else '%.1f') % res['d_mean']
                                     + unit if np.isfinite(res['d_mean']) else '--')
        self.labels['base'].setText(('%.2f' if unit == ' mm' else '%.1f') % res['baseline']
                                    + unit if np.isfinite(res['baseline']) else '--')
        self.labels['delta'].setText('%+.1f%%' % res['delta_pct']
                                     if np.isfinite(res['delta_pct']) else '--')
        self.labels['blinks'].setText(str(res['blinks']))
        self.labels['bpm'].setText('%.1f' % res['bpm'] if np.isfinite(res['bpm']) else '--')

        # 眼睑开合比：睁眼 0.25~0.45（个体差异大），闭眼趋近 0。
        # 报原始比值 + 本人基线，颜色按"相对基线"分档——同一个 0.12
        # 对基线 0.25 的人已经是快闭上了，对基线 0.45 的人还没到一半。
        orat = res.get('open_ratio', float('nan'))
        obase = res.get('open_base', float('nan'))
        if np.isfinite(orat):
            self.labels['open'].setText('%.2f' % orat)
            tip = '眼睑开合比 %.3f（上下睑距 / 眼宽）' % orat
            color = '#111111'
            if np.isfinite(obase) and obase > 0:
                rel = orat / obase
                tip += '\n本人睁眼基线 %.3f，当前 %.0f%%' % (obase, rel * 100)
                color = '#B03A2E' if rel < 0.55 else ('#BA7517' if rel < 0.8 else '#111111')
            self.labels['open'].setToolTip(tip)
            self.labels['open'].setStyleSheet(
                'color:%s; font-size:20px; font-weight:600;' % color)
        else:
            self.labels['open'].setText('--')
            self.labels['open'].setToolTip(
                '阈值法回退时没有眼睑关键点，此项不可用（虹膜法可用）')
            self.labels['open'].setStyleSheet(
                'color:#7F8C8D; font-size:20px; font-weight:600;')

        # 哈欠：概率正常显示；嘴被遮住时显示 --，并用颜色区分状态
        prob = res.get('mouth_prob', float('nan'))
        state = res.get('yawn_state', '') or ''
        self.labels['mouth'].setText('%.2f' % prob if np.isfinite(prob) else '--')
        self.labels['yawns'].setText(str(res.get('yawns', 0)))
        color = {'yawning': '#B03A2E', 'open': '#BA7517',
                 'mouth_hidden': '#7F8C8D', 'no_face': '#7F8C8D'}.get(state, '#111111')
        self.labels['mouth'].setStyleSheet(
            'color:%s; font-size:20px; font-weight:600;' % color)
        self.labels['yawns'].setStyleSheet(
            'color:%s; font-size:20px; font-weight:600;' % color)
        self.labels['mouth'].setToolTip({
            'yawning': '正在打哈欠（连续张嘴已超过判定时长）',
            'open': '张嘴中，时间不够还不算哈欠',
            'mouth_hidden': '低头或侧脸，嘴不可见，本轮不判定',
            'no_face': '画面里没有人脸',
        }.get(state, ''))

        if self.worker and self.worker.pipe:
            d = self.worker.pipe.blink.mean_duration_ms()
            self.labels['dur'].setText('%.0f ms' % d if np.isfinite(d) else '--')
            self.labels['closed'].setText('%.1f%%' % (
                self.worker.pipe.metrics.closed_fraction() * 100))

    def snapshot(self):
        path = os.path.join(self.out_dir, 'shot_%s.png' % time.strftime('%H%M%S'))
        if self.last_vis is not None:
            cv2.imencode('.png', self.last_vis)[1].tofile(path)
        self.grab().save(path.replace('.png', '_ui.png'))
        self.status.setText('已保存 ' + os.path.basename(path))

    def save_csv(self):
        if not (self.worker and self.worker.rows):
            return
        path = os.path.join(self.out_dir, 'live_%s.csv' % time.strftime('%H%M%S'))
        with open(path, 'w', newline='', encoding='utf-8-sig') as fh:
            w = csv.writer(fh)
            w.writerow(['frame', 't', 'face_ok', 'eye_w', 'd_mean',
                        'baseline', 'delta', 'closed', 'blinks', 'bpm',
                        'open_ratio', 'open_base',
                        'mouth_prob', 'yawn_state', 'yawns'])
            w.writerows(self.worker.rows)
        self.status.setText('CSV: ' + os.path.basename(path))

    def keyPressEvent(self, ev):
        """空格 开始/停止，S 截图，Q 退出（文档里承诺过，之前没接上）。"""
        key = ev.key()
        if key == QtCore.Qt.Key_Space:
            self.toggle()
            return
        if key == QtCore.Qt.Key_S:
            self.snapshot()
            return
        if key in (QtCore.Qt.Key_Q, QtCore.Qt.Key_Escape):
            self.close()
            return
        super().keyPressEvent(ev)

    def closeEvent(self, ev):
        if self.worker:
            self.worker.stop()
            self.worker.wait(2000)
            self.save_csv()
        ev.accept()


def _acquire_single_instance():
    """Windows 命名互斥量做单实例保护，绕不过去也不会残留。

    摄像头的 DirectShow 是独占的：上一次的窗口如果卡在错误对话框上没退出，
    它仍然占着设备，此时再按 F5 只会得到"打不开摄像头"，而真正的用户在
    界面上看不出是谁占的。所以第二次启动直接拒绝，并说清楚怎么处理。
    """
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, True, 'Global\\EyeToolSingleInstance')
        if kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
            return None
        return handle
    except Exception:                           # noqa: BLE001
        return True                             # 拿不到就放行，别挡住正常使用


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--device', default=None)
    ap.add_argument('--width', type=int, default=0)
    ap.add_argument('--height', type=int, default=0)
    ap.add_argument('--fps', type=int, default=0)
    ap.add_argument('--out', default=os.path.join(HERE, 'out', 'gui'))
    ap.add_argument('--db', default=os.path.join(HERE, 'out', 'eye.db'),
                    help='SQLite 路径（多次运行累积在同一个库里，默认 out/eye.db）')
    ap.add_argument('--no-db', action='store_true', help='不写数据库，只出 CSV')
    ap.add_argument('--provider', default='auto', choices=('auto', 'cuda', 'cpu'))
    ap.add_argument('--autostart', action='store_true')
    ap.add_argument('--shot', type=float, default=0, help='N 秒后自动截图并退出（自检用）')
    ap.add_argument('--list-devices', action='store_true',
                    help='只列出本机摄像头然后退出（查"打不开"用）')
    args = ap.parse_args()

    if args.list_devices:
        from eyetool.params import find_ffmpeg, list_devices
        ff = find_ffmpeg()
        names = list_devices(ff)
        print('ffmpeg: %s' % ff)
        print('摄像头（DirectShow）：')
        for n in names:
            print('   - %s' % n)
        if not names:
            print('   （一个都没找到：检查 USB 是否插好、驱动是否装、是否被别的程序独占）')
        return

    params = Params()
    params.detect.provider = args.provider
    params = params.resolve_paths(HERE)

    # 优先级：命令行 > 上次在界面里选的 > 代码默认值。
    # （界面里换设备会写 out/camera_prefs.json，下次开就还是那台）
    prefs = load_prefs()
    if prefs:
        if prefs.get('device'):
            params.capture.device = str(prefs['device'])
        # 分辨率按设备取：换了设备不该沿用上一台的那一档
        size = size_for(prefs, params.capture.device)
        if size:
            params.capture.width, params.capture.height = size
    if args.device:
        params.capture.device = args.device
    if args.width:
        params.capture.width = args.width
    if args.height:
        params.capture.height = args.height
    if args.fps:
        params.capture.fps = args.fps

    # 报出解释器：在 VS Code 里最容易犯的错是用错 python（anaconda 而非项目 venv），
    # 表现是缺库、或某些库行为和预期不一样，而报错信息完全对不上
    print('[眼动] python: %s' % sys.executable)
    if 'shifeiyuantwo' not in sys.executable.replace('/', '\\').lower():
        print('[眼动] 注意：当前不是项目 venv 的解释器，建议用 '
              r'试飞院二期\shifeiyuantwo\Scripts\python.exe')
    print('[眼动] 摄像头「%s」 %dx%d @ %d fps，采集方式 %s' % (
        params.capture.device, params.capture.width, params.capture.height,
        params.capture.fps, params.capture.pipe))

    _guard = _acquire_single_instance()
    pg.setConfigOptions(antialias=True)
    app = QtWidgets.QApplication(sys.argv)
    if _guard is None:
        QtWidgets.QMessageBox.warning(
            None, '已经在运行',
            '眼动工具已经有一个实例在运行。\n\n'
            '摄像头是独占设备，同时开两个会打不开。\n'
            '请切换到已打开的那个窗口；如果看不到，'
            '在任务管理器里结束残留的 python.exe 再试。')
        return
    win = Window(params, args.out, '' if args.no_db else args.db)
    win.show()
    if args.autostart or args.shot:
        QtCore.QTimer.singleShot(400, win.toggle)
    if args.shot:
        def _shot():
            win.snapshot()
            win.close()
            app.quit()
        QtCore.QTimer.singleShot(int(args.shot * 1000), _shot)
    sys.exit(app.exec_())


if __name__ == '__main__':
    main()
