# -*- coding: utf-8 -*-
"""主窗口：心电贴 / 绿光手环 / 状态 三个页面（浅色工业风）。

版式参照现场数据监控界面：
    左侧蓝色导航 | 中间 2 列曲线网格（黑底、黄色游标）| 右侧「待选/已选参数」+ 添加/删除
"""
from __future__ import annotations

import json
import os
import time
from collections import deque
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QFont, QImage, QPixmap
from PyQt5.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFrame,
                             QGridLayout, QHBoxLayout, QHeaderView, QLabel, QMainWindow,
                             QListWidget, QListWidgetItem, QMessageBox, QPushButton,
                             QProgressBar, QScrollArea, QStackedWidget, QTabWidget,
                             QTableWidget,
                             QTableWidgetItem, QVBoxLayout, QWidget)

from core.config import DATA_DIR, Config
from core.device_status import STATE_TEXT, DeviceStatus
from devices.camera_receiver import CameraService
from devices.eye_worker import EyeSnapshot, EyeWorker
from ui import theme
from ui.base import BasePage, CHART_COLORS, ChannelGridPage, ac_couple
from ui.buffers import (ECG_ACCEL_RATE, ECG_RATE, RESP_RATE, LiveBuffers, clean_ecg_display,
                        ecg_signal_quality,
                        estimate_heart_rate, estimate_resp_rate, resp_has_signal)
from ui.pages_extra import AnalysisPage, EmgPage, EyePage, RecognizePage
from ui.profile import DATA_DEVICES
from analysis.features import bandpass_emph, find_peaks
from ui.replay import (ReplayPlayer, format_size, instrument_spans, list_db_sources,
                       list_session_folders, list_sessions, load_packets,
                       overlap_window)
from ui.widgets import (Card, ChartPanel, NavItem, PageBackdrop, ParamListPanel,
                        StatTile, dot, label, mono, pill)
# 只导入线程与状态对象；torch/onnxruntime 在 YawnMonitor.run() 里才延迟加载，
# 所以没装推理依赖时界面照样能开，勾选后给可读报错即可。
from vision.yawn_monitor import YawnMonitor, YawnState

# 页面注册表：顺序 == 侧栏顺序 == self.pages 的顺序（switch_page 用扁平索引）。
# 每项 (key, 侧栏标题, 所属分区, 页面类名, 依赖的设备)。
#   依赖设备为 None → 任何情况都显示；
#   依赖设备有值   → 只有启动时勾了这台设备才注册这一页。
# 类名用字符串而不是直接写类对象：这些页面类定义在文件后面，写死会 NameError。
PAGE_SPECS = [
    ('prep',      '设备准备',   '采集',     'PrepPage',      None),
    ('ecg',       '心电',       '采集',     'EcgPage',       'ecg'),
    ('bracelet',  '手环',       '采集',     'BraceletPage',  'bracelet'),
    ('camera',    '摄像头',     '采集',     'CameraPage',    'camera'),
    ('emg',       '表面肌电',   '采集',     'EmgPage',       'emg'),
    ('eye',       '眼动仪',     '采集',     'EyePage',       'eye'),
    ('status',    '回放与选段', '回放',     'StatusPage',    None),
    ('playback',  '回放观看',   '回放',     'PlaybackPage',  None),
    ('recognize', '实时结果',   '状态识别', 'RecognizePage', None),
    ('analysis',  '数据分析',   '数据分析', 'AnalysisPage',  None),
]

ALL_DEVICES = ('ecg', 'bracelet', 'camera', 'emg', 'eye')

# 手环肤温暂时不在界面露出（采集页的数值块、回放页的曲线和勾选项）。
# 数据照常入库，只是不显示；要恢复改成 True。
SHOW_SKIN_TEMP = False

# 心电贴的呼吸通道暂时不在界面露出：呼吸率数值块、呼吸波形通道、
# 回放里的呼吸曲线和勾选项。数据本来就不入库（见 core/db_storage.SAVE_RESP）。
SHOW_RESP = False

# 三段式流程：页面归属哪一段。没列出的都算采集段（prep/ecg/bracelet/camera/emg/eye/recognize）。
STAGE_SPECS = [
    ('采集', '连接设备并录制数据'),
    ('回放与选段', '挑出要分析的片段'),
    ('回放观看', '播放选定的片段'),
    ('数据分析', '选择模型出结果'),
]
STAGE_OF_KEY = {'status': 1, 'playback': 2, 'analysis': 3}


def stage_of_key(key: str) -> int:
    return STAGE_OF_KEY.get(key, 0)


class PrepPage(BasePage):
    """设备准备：一键连接心电贴 / 手环 / 摄像头，显示连接状态。"""

    title = '设备准备'
    subtitle = '连接心电贴、绿光手环与 USB 摄像头，全部就绪后开始采集'
    DEVICES = [('ecg', '心电贴', 'BLE 低功耗蓝牙'),
               ('bracelet', '绿光手环', 'BLE 低功耗蓝牙'),
               ('camera', 'USB 摄像头', '本地 UVC 设备')]

    def build(self) -> None:
        # 页面名由顶部标题栏负责，页内不再重复一遍
        banner_row = QHBoxLayout()
        banner_row.setSpacing(8)
        self.banner = QLabel('尚未连接设备，点击「开始连接」扫描蓝牙并打开摄像头')
        self.banner.setStyleSheet('background-color: #F7F7F7; border: 1px solid #B0B0B0;'
                                  ' padding: 8px 12px; color: #555555; font-weight: bold;')
        banner_row.addWidget(self.banner, 1)
        self.overall_pill = pill('未连接', theme.PALETTE['text_dim'], '#F0F0F0', '#B0B0B0')
        banner_row.addWidget(self.overall_pill, 0)
        self.content.addLayout(banner_row)

        cards = QHBoxLayout()
        cards.setSpacing(8)
        self.device_widgets: Dict[str, Dict[str, Any]] = {}
        for key, title, hint in self.DEVICES:
            card = Card(title, hint)
            row = QHBoxLayout()
            marker = dot(theme.PALETTE['text_faint'])
            row.addWidget(marker)
            state = label('未开始', 'PageDesc')
            state.setStyleSheet(f'font-size: {theme.pt(theme.FS_SUB)}; font-weight: bold; color: #555555;')
            row.addWidget(state, 1)
            card.add_layout(row)
            detail = mono('—')
            detail.setWordWrap(True)
            card.add(detail)
            cards.addWidget(card, 1)
            self.device_widgets[key] = {'dot': marker, 'state': state, 'detail': detail}
        self.content.addLayout(cards)

        buttons = QHBoxLayout()
        self.connect_button = QPushButton('开始连接')
        self.connect_button.setObjectName('Primary')
        self.connect_button.setMinimumHeight(32)
        self.connect_button.clicked.connect(self._connect)
        buttons.addWidget(self.connect_button)
        self.rescan_button = QPushButton('重新扫描')
        self.rescan_button.clicked.connect(self._rescan)
        buttons.addWidget(self.rescan_button)
        self.disconnect_button = QPushButton('全部断开')
        self.disconnect_button.clicked.connect(self._disconnect)
        buttons.addWidget(self.disconnect_button)
        buttons.addStretch(1)
        self.content.addLayout(buttons)

        steps_card = Card('连接流程')
        self.step_labels: List[QLabel] = []
        for text in ('① 扫描蓝牙广播', '② 连接心电贴', '③ 连接绿光手环',
                     '④ 打开 USB 摄像头', '⑤ 设备就绪，可以开始采集'):
            line = QLabel('○  ' + text)
            line.setStyleSheet('padding: 3px 4px; color: #777777;')
            steps_card.add(line)
            self.step_labels.append(line)
        self.content.addWidget(steps_card)
        self.content.addStretch(1)

    # ------------------------------------------------------------- 操作
    def _connect(self) -> None:
        try:
            self.window_ref.connect_devices()
        except Exception as exc:                      # noqa: BLE001
            self.banner.setText('连接失败：{}'.format(exc))
            self.banner.setStyleSheet('background-color: #FDECEC; border: 1px solid #C00000;'
                                      ' padding: 8px 12px; color: #C00000; font-weight: bold;')

    def _rescan(self) -> None:
        self.window_ref.disconnect_devices()
        self.window_ref.connect_devices()

    def _disconnect(self) -> None:
        self.window_ref.disconnect_devices()

    # ------------------------------------------------------------- 刷新
    @staticmethod
    def _color(state: str) -> str:
        return {'connected': theme.PALETTE['green'],
                'connecting': theme.PALETTE['amber'],
                'scanning': theme.PALETTE['amber'],
                'error': theme.PALETTE['red'],
                'lost': theme.PALETTE['red'],
                'not_found': theme.PALETTE['red']}.get(state, '#B0B0B0')

    def on_tick(self, snapshot: Dict[str, Any]) -> None:
        states = self.window_ref.status.snapshot()
        for key, widgets in self.device_widgets.items():
            item = states.get(key, {})
            state = item.get('state', 'idle')
            color = self._color(state)
            widgets['dot'].setStyleSheet(
                'background-color: {}; border: 1px solid #808080;'.format(color))
            widgets['state'].setText(STATE_TEXT.get(state, state))
            widgets['state'].setStyleSheet(
                f'font-size: {theme.pt(theme.FS_SUB)}; font-weight: bold; color: {color};')
            detail = item.get('detail') or '—'
            widgets['detail'].setText(detail)

        ecg = states.get('ecg', {}).get('state', 'idle')
        bracelet = states.get('bracelet', {}).get('state', 'idle')
        camera = states.get('camera', {}).get('state', 'idle')
        ready = all(state == 'connected' for state in (ecg, bracelet, camera))
        if ready:
            self.overall_pill.setText('设备已就绪')
            self.overall_pill.setStyleSheet(
                f'border-radius: 2px; padding: 3px 12px; font-size: {theme.pt(theme.FS_BASE)};'
                f' background-color: #E8F5E9; border: 1px solid {theme.PALETTE["green"]};'
                f' color: {theme.PALETTE["green"]};')
            self.banner.setText('设备已全部连接，可以开始采集了')
            self.banner.setStyleSheet('background-color: #E8F5E9; border: 1px solid {};'
                                      ' padding: 8px 12px; color: {}; font-weight: bold;'
                                      .format(theme.PALETTE['green'], theme.PALETTE['green']))
            self.connect_button.setText('已连接')
        else:
            connected = [name for name, state in (('心电贴', ecg), ('手环', bracelet),
                                                  ('摄像头', camera)) if state == 'connected']
            self.overall_pill.setText('已连接 {}/3'.format(len(connected)))
            self.overall_pill.setStyleSheet(
                f'border-radius: 2px; padding: 3px 12px; font-size: {theme.pt(theme.FS_BASE)};'
                ' background-color: #F7F7F7; border: 1px solid #B0B0B0; color: #555555;')
            if not connected:
                self.banner.setText('尚未连接设备，点击「开始连接」扫描蓝牙并打开摄像头')
            else:
                self.banner.setText('已连接：{}　等待其余设备…'.format('、'.join(connected)))
            self.banner.setStyleSheet('background-color: #F7F7F7; border: 1px solid #B0B0B0;'
                                      ' padding: 8px 12px; color: #555555; font-weight: bold;')
            self.connect_button.setText('重新连接')

        step_states = [
            'done' if ecg in ('connecting', 'connected') or bracelet in ('connecting', 'connected')
            else ('run' if 'scanning' in (ecg, bracelet) else 'wait'),
            'done' if ecg == 'connected' else ('run' if ecg in ('scanning', 'connecting') else 'wait'),
            'done' if bracelet == 'connected' else
            ('run' if bracelet in ('scanning', 'connecting') else 'wait'),
            'done' if camera == 'connected' else ('run' if camera == 'connecting' else 'wait'),
            'done' if ready else 'wait',
        ]
        marks = {'done': ('√', theme.PALETTE['green']), 'run': ('→', theme.PALETTE['amber']),
                 'wait': ('○', '#777777')}
        base = ('① 扫描蓝牙广播', '② 连接心电贴', '③ 连接绿光手环',
                '④ 打开 USB 摄像头', '⑤ 设备就绪，可以开始采集')
        for label_widget, text, state in zip(self.step_labels, base, step_states):
            mark, color = marks[state]
            label_widget.setText('{}  {}'.format(mark, text))
            label_widget.setStyleSheet('padding: 3px 4px; color: {}; font-weight: {};'
                                       .format(color, 'bold' if state == 'done' else 'normal'))


class EcgPage(ChannelGridPage):
    title = '心电'
    subtitle = ''
    CHANNELS = [
        {'key': 'ecg', 'title': '心电波形', 'unit': 'ADC'},
        {'key': 'accx', 'title': '三轴 X', 'unit': 'g'},
        {'key': 'accy', 'title': '三轴 Y', 'unit': 'g'},
        {'key': 'accz', 'title': '三轴 Z', 'unit': 'g'},
        {'key': 'temp', 'title': '体温趋势', 'unit': '℃'},
    ]
    if SHOW_RESP:
        CHANNELS.insert(1, {'key': 'resp', 'title': '呼吸波形', 'unit': ''})
    DEFAULT_SELECTED = ['ecg'] + (['resp'] if SHOW_RESP else []) + ['accx', 'accy']

    def build_tiles(self) -> None:
        # 数值块只留指标名 + 单位；"峰值法估计"这类方法说明属于实现细节，不上界面
        self.tile_hr = StatTile('心率', 'bpm', '--', theme.PALETTE['red'])
        self.tile_temp = StatTile('体温', '℃', '--', theme.PALETTE['red'])
        # 控件照建（on_tick 仍会更新），不放进布局就等于不显示
        self.tile_resp = StatTile('呼吸率', '次/分', '--', theme.PALETTE['red'])
        for tile in (self.tile_hr, self.tile_temp, self.tile_resp):
            if tile is self.tile_resp and not SHOW_RESP:
                continue
            self.tiles_row.addWidget(tile, 1)

    @staticmethod
    def _rates(snapshot: Dict[str, Any]) -> Tuple[float, float, float]:
        rates = snapshot.get('rates') or {}
        fs_ecg = rates.get('ecg_samples') or ECG_RATE
        if fs_ecg < 50:
            fs_ecg = ECG_RATE
        return fs_ecg, fs_ecg * RESP_RATE / ECG_RATE, fs_ecg * ECG_ACCEL_RATE / ECG_RATE

    def channel_data(self, snapshot: Dict[str, Any]):
        fs_ecg, fs_resp, fs_accel = self._rates(snapshot)
        raw_ecg = snapshot['ecg']
        # 曲线画清理后的（去饱和竖线、去 50Hz、去基线漂移），数字仍读原始值，
        # 免得"ADC"这一栏显示的是一串处理过的数
        ecg = clean_ecg_display(raw_ecg, fs_ecg)
        accel = snapshot['ecg_accel']
        temp = snapshot['temp']

        def last(values, digits=0):
            if values is None or len(values) == 0:
                return '--'
            return f'{values[-1]:.{digits}f}'

        return {
            'ecg': (ecg, fs_ecg, last(raw_ecg)),
            'resp': (snapshot['resp'], fs_resp, last(snapshot['resp'], 1)),
            'accx': (accel['x'], fs_accel, last(accel['x'], 2)),
            'accy': (accel['y'], fs_accel, last(accel['y'], 2)),
            'accz': (accel['z'], fs_accel, last(accel['z'], 2)),
            'temp': (temp, max(1.0, (snapshot.get('rates') or {}).get('ecg_packets', 3.0)),
                     last(temp, 2)),
        }

    def channel_end_time(self, snapshot: Dict[str, Any], key: str) -> Optional[float]:
        """横轴用会话绝对秒数：心电/呼吸按采样点算，三轴与体温按包数算。"""
        counters = snapshot.get('counters') or {}
        fs_ecg, _fs_resp, fs_accel = self._rates(snapshot)
        packets = counters.get('ecg_packets', 0)
        if key in ('ecg', 'resp'):
            return counters.get('ecg_samples', 0) / fs_ecg
        if key in ('accx', 'accy', 'accz'):
            return packets * 16 / fs_accel          # 每包 16 个三轴点
        if key == 'temp':
            return packets * 80 / ECG_RATE          # 每包一个体温值（3.125 包/秒）
        return None

    def on_tick(self, snapshot: Dict[str, Any]) -> None:
        rates = snapshot.get('rates') or {}
        counters = snapshot['counters']
        fs_ecg, fs_resp, _fs_accel = self._rates(snapshot)
        ecg = np.asarray(snapshot['ecg'])
        quality, quality_text = ecg_signal_quality(ecg, fs_ecg)
        colors = {'ok': theme.PALETTE['green'], 'weak': theme.PALETTE['amber'],
                  'bad': theme.PALETTE['red'], 'wait': theme.PALETTE['text_faint']}
        color = colors.get(quality, theme.PALETTE['text_faint'])
        self.status_pill.setText(quality_text)
        self.status_pill.setStyleSheet(
            f'border-radius: 2px; padding: 3px 10px; font-size: {theme.pt(theme.FS_SMALL)};'
            f'background-color: #F7F7F7; border: 1px solid {color}; color: {color};')

        bpm = self._heart_rate(snapshot, fs_ecg, quality_text)
        # 有数就不挂方法论说明，没数才显示信号状态
        self.tile_hr.set_value(f'{bpm:.0f}' if bpm else '--',
                               note='' if bpm else quality_text)
        if snapshot['temp_last'] is not None:
            self.tile_temp.set_value(f'{snapshot["temp_last"]:.2f}')
        resp = np.asarray(snapshot['resp'])
        if resp_has_signal(resp):
            resp_rate = estimate_resp_rate(resp, fs_resp)
            if resp_rate:
                self.tile_resp.set_value(f'{resp_rate:.1f}')
        else:
            self.tile_resp.set_value('--', note='无呼吸数据')
        age = snapshot['ages'].get('ecg')
        state = '未连接' if age is None else ('接收中' if age < 3 else f'{age:.0f} 秒无数据')
        cfg = getattr(self.window_ref, 'cfg', None)
        hr_win = int(getattr(cfg, 'hr_window_sec', 30) or 30)
        hr_upd = int(getattr(cfg, 'hr_update_sec', 5) or 5)
        self.info_label.setText(
            f'状态 {state} · 心电包 {counters["ecg_packets"]} · 采样点 '
            f'{counters["ecg_samples"]} · 心率 {hr_win}s 窗 / {hr_upd}s 出值')

    def _heart_rate(self, snapshot: Dict[str, Any], fs_ecg: float,
                    quality_text: str) -> Optional[float]:
        """按 [hr] 配置出心率：长窗统计、低频出值。

        窗口取 `LiveBuffers.ecg_hr`（默认 30s），与曲线用的 12s 缓冲分开：
        窗口越长 R 峰越多、中位 RR 越稳，代价是负荷突变后要等十几秒才反映出来 ——
        这是为了准确刻意换的。
        两次计算之间沿用上一次的值，避免数字每秒乱跳；连续算不出来超过两个
        刷新周期才清空显示 `--`。
        """
        cfg = getattr(self.window_ref, 'cfg', None)
        update_sec = float(getattr(cfg, 'hr_update_sec', 5.0) or 5.0)
        min_beats = int(getattr(cfg, 'hr_min_beats', 10) or 10)

        now = time.monotonic()
        cached = getattr(self, '_hr_cache', None)
        if getattr(self, '_hr_at', 0.0) and (now - self._hr_at) < update_sec:
            return cached

        series = snapshot.get('ecg_hr')
        if series is None or len(series) == 0:          # 兼容旧缓冲（没有 ecg_hr 的调用方）
            series = snapshot['ecg']
        bpm = estimate_heart_rate(np.asarray(series), fs_ecg, min_beats=min_beats)

        if bpm is not None:
            self._hr_cache = bpm
            self._hr_missing_since = None
        else:
            if getattr(self, '_hr_missing_since', None) is None:
                self._hr_missing_since = now
            if now - self._hr_missing_since > update_sec * 2:
                self._hr_cache = None
        self._hr_at = now
        return getattr(self, '_hr_cache', None)


class BraceletPage(ChannelGridPage):
    title = '手环'
    subtitle = ''
    CHANNELS = [
        {'key': 'ppg1', 'title': 'PPG 通道 1', 'unit': 'ADC'},
        {'key': 'ppg2', 'title': 'PPG 通道 2', 'unit': 'ADC'},
        {'key': 'ppg3', 'title': 'PPG 通道 3', 'unit': 'ADC'},
        {'key': 'ppg4', 'title': 'PPG 通道 4', 'unit': 'ADC'},
        {'key': 'gsr', 'title': '皮肤电导 GSR', 'unit': ''},
        {'key': 'wx', 'title': '腕部三轴 X', 'unit': 'g'},
        {'key': 'wy', 'title': '腕部三轴 Y', 'unit': 'g'},
        {'key': 'wz', 'title': '腕部三轴 Z', 'unit': 'g'},
    ]
    DEFAULT_SELECTED = ['ppg1', 'ppg2', 'ppg3', 'ppg4']

    def build_tiles(self) -> None:
        self.tile_gsr = StatTile('GSR 均值', '', '--', theme.PALETTE['red'])
        # 控件照建（on_tick 里还会更新它），只是不放进布局 ———
        # 这样开关一开就能显示，不用改其它代码
        self.tile_skin = StatTile('肤温', '℃', '--', theme.PALETTE['red'])
        self.tile_battery = StatTile('电量', '%', '--', theme.PALETTE['red'])
        for tile in (self.tile_gsr, self.tile_skin, self.tile_battery):
            if tile is self.tile_skin and not SHOW_SKIN_TEMP:
                continue
            self.tiles_row.addWidget(tile, 1)

    def channel_data(self, snapshot: Dict[str, Any]):
        rates = snapshot.get('rates') or {}
        ppg_rate = rates.get('ppg_points') or 130.0
        gsr_rate = rates.get('gsr') or 10.0            # 协议 1 秒 10 个样本
        bracelet_accel = snapshot['bracelet_accel']
        ppg = snapshot['ppg']
        window = max(8, int(ppg_rate * 0.8))            # 约 0.8 秒的滑动均值当基线

        def last(values, digits=0):
            if values is None or len(values) == 0:
                return '--'
            return f'{values[-1]:.{digits}f}'

        ppg_ac = {key: ac_couple(values, window) for key, values in ppg.items()}

        return {
            'ppg1': (ppg_ac['PPG1'], ppg_rate, last(ppg_ac['PPG1'], 1)),
            'ppg2': (ppg_ac['PPG2'], ppg_rate, last(ppg_ac['PPG2'], 1)),
            'ppg3': (ppg_ac['PPG3'], ppg_rate, last(ppg_ac['PPG3'], 1)),
            'ppg4': (ppg_ac['PPG4'], ppg_rate, last(ppg_ac['PPG4'], 1)),
            'gsr': (snapshot['gsr'], gsr_rate, last(snapshot['gsr'], 3)),
            'wx': (bracelet_accel['x'], max(1.0, ppg_rate / 10.0), last(bracelet_accel['x'], 2)),
            'wy': (bracelet_accel['y'], max(1.0, ppg_rate / 10.0), last(bracelet_accel['y'], 2)),
            'wz': (bracelet_accel['z'], max(1.0, ppg_rate / 10.0), last(bracelet_accel['z'], 2)),
        }

    def channel_end_time(self, snapshot: Dict[str, Any], key: str) -> Optional[float]:
        """横轴用会话绝对秒数（PPG 按采样点、GSR 按样本、腕部三轴按包）。"""
        counters = snapshot.get('counters') or {}
        rates = snapshot.get('rates') or {}
        ppg_rate = rates.get('ppg_points') or 250.0
        gsr_rate = rates.get('gsr') or 10.0
        if key.startswith('ppg'):
            return counters.get('ppg_samples', 0) / ppg_rate
        if key == 'gsr':
            return counters.get('gsr_samples', 0) / gsr_rate
        if key in ('wx', 'wy', 'wz'):
            return counters.get('bracelet_packets', 0) / 25.0    # 手环 25 包/秒
        return None

    def on_tick(self, snapshot: Dict[str, Any]) -> None:
        rates = snapshot.get('rates') or {}
        counters = snapshot['counters']
        if snapshot['gsr']:
            gsr = np.asarray(snapshot['gsr'], dtype=float)
            mean = float(gsr.mean())
            span = float(gsr.max() - gsr.min())
            # 皮电的实际量级是 0.001~2（原始刻度），原来用 .1f 显示，
            # 0.0014 会直接变成 "0.0"，看着像没数据。按量级给精度。
            if span < 1e-6 and abs(mean) < 1e-6:
                self.tile_gsr.set_value('--', note='GSR 无信号（未接触）')
            elif span < 1e-6:
                self.tile_gsr.set_value(f'{mean:.3f}', note='GSR 恒定（电极可能未贴合）')
            elif mean < 0.1:
                self.tile_gsr.set_value(f'{mean:.3f}', note='原始刻度（未标定）')
            else:
                self.tile_gsr.set_value(f'{mean:.2f}', note='原始刻度（未标定）')
        if snapshot['skin_temp'] is not None:
            self.tile_skin.set_value(f'{snapshot["skin_temp"]:.2f}')
        battery = snapshot.get('battery') or {}
        if battery.get('percent') is not None:
            self.tile_battery.set_value(f'{battery["percent"]:.0f}')
        age = snapshot['ages'].get('bracelet')
        state = '未连接' if age is None else ('接收中' if age < 3 else f'{age:.0f} 秒无数据')
        color = theme.PALETTE['green'] if age is not None and age < 3 else theme.PALETTE['amber']
        self.status_pill.setText(f'手环{state}')
        self.status_pill.setStyleSheet(
            f'border-radius: 2px; padding: 3px 10px; font-size: {theme.pt(theme.FS_SMALL)};'
            f'background-color: #F7F7F7; border: 1px solid {color}; color: {color};')
        self.info_label.setText(
            f'状态 {state} · 手环包 {counters["bracelet_packets"]} · PPG 包 '
            f'{counters["ppg_packets"]} · GSR 包 {counters["gsr_packets"]}')


class StatusPage(BasePage):
    title = '会话与回放'
    subtitle = '选择历史会话回放，或删除不需要的会话库'

    # 回放内容 key -> (标题, 单位, [(曲线名, 颜色), ...])
    # 每一项对应右边一块折线图；勾选哪几项就生成哪几块。
    # key 与 ui/replay.py 的 REPLAY_SOURCES 一致，摄像头单独占左边大版面，不在这里。
    REPLAY_CHARTS: Dict[str, Tuple[str, str, List[Tuple[str, str]]]] = {
        'ecg':     ('心电',      'ADC', [('ECG', '#00D0FF')]),
        'resp':    ('呼吸',      'ADC', [('RESP', '#FFD700')]),
        'accel':   ('三轴',      'g',   [('X', '#FF5252'), ('Y', '#00E676'), ('Z', '#00D0FF')]),
        'temp':    ('体温',      '℃',   [('体温', '#FF80AB')]),
        'ppg':     ('PPG',       '',    [('PPG1', '#00E676')]),   # 数值显示脉率，自带单位
        'b_accel': ('腕部三轴',   'g',   [('X', '#FF5252'), ('Y', '#00E676'), ('Z', '#00D0FF')]),
        'gsr':     ('皮电 GSR',  'ADC', [('GSR', '#B388FF')]),
        'b_temp':  ('肤温',      '℃',   [('肤温', '#FFD700')]),
        'battery': ('电量',      '%',   [('电量', '#00D0FF')]),
    }

    # 右上角那个数字各是什么意思，悬停说明
    VALUE_TIPS = {
        'ecg': '右上角是最近一个心电采样点的幅值（ADC）',
        'resp': '右上角是最近一个呼吸采样点的幅值（ADC）',
        'accel': '右上角是三轴合成模长 |a|（静止约 1g，动作越大越高）',
        'temp': '右上角是最近一次测到的体温',
        'ppg': '右上角是从最近 10 秒脉搏波估的脉率；'
               '信号接触不良时会偏高或偏低，仅供参考。曲线是去基线后的波形',
        'b_accel': '右上角是腕部三轴合成模长 |a|（静止约 1g）',
        'gsr': '右上角是最近一个皮电采样值（原始刻度，不是 μS）',
        'b_temp': '右上角是手环测到的肤温',
        'battery': '右上角是手环电量百分比',
    }

    def build(self) -> None:
        body = QHBoxLayout()
        body.setSpacing(8)
        left = QVBoxLayout()
        left.setSpacing(8)

        # 数据源卡片只留会话信息：心电贴/手环的连接状态在「采集」段已经显示过一遍，
        # 回放时再放一份只会占地方（而且回放根本没有"连接"这件事）。
        source_card = Card('数据源')
        self.session_label = mono('—')
        self.session_label.setWordWrap(True)
        source_card.add(self.session_label)
        left.addWidget(source_card)

        stats_card = Card('数据统计')
        self.stats_table = QTableWidget(0, 2)
        self.stats_table.setHorizontalHeaderLabels(['项目', '值'])
        self.stats_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.stats_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.stats_table.verticalHeader().setVisible(False)
        self.stats_table.setMinimumHeight(180)
        self.stats_table.setMaximumHeight(theme.scaled(300))
        stats_card.add(self.stats_table)
        left.addWidget(stats_card, 1)
        body.addLayout(left, 1)

        right = QVBoxLayout()
        right.setSpacing(8)
        replay_card = Card('回放控制')
        self.replay_combo = QComboBox()
        refresh = QPushButton('刷新')
        refresh.clicked.connect(self._reload_sessions)
        self.delete_button = QPushButton('删除')
        self.delete_button.setObjectName('Danger')
        self.delete_button.clicked.connect(self._delete_session)
        folder_row = QHBoxLayout()
        folder_row.addWidget(label('人员', 'Dim'))
        self.folder_combo = QComboBox()
        self.folder_combo.currentIndexChanged.connect(self._refresh_sessions)
        folder_row.addWidget(self.folder_combo, 1)
        replay_card.add_layout(folder_row)

        row = QHBoxLayout()
        row.addWidget(self.replay_combo, 1)
        row.addWidget(refresh)
        row.addWidget(self.delete_button)
        replay_card.add_layout(row)
        # 回放内容：把选中的会话库里实际有数据的表列出来，逐项勾选。
        # 空表不列（勾了也没内容，反而让人以为坏了）。
        pick_row = QHBoxLayout()
        pick_row.addWidget(label('回放内容', 'Dim'), 0)
        self.source_all = QPushButton('全选')
        self.source_all.setFixedWidth(theme.scaled(56))
        self.source_all.clicked.connect(lambda: self._check_all_sources(True))
        self.source_none = QPushButton('全不选')
        self.source_none.setFixedWidth(theme.scaled(64))
        self.source_none.clicked.connect(lambda: self._check_all_sources(False))
        pick_row.addStretch(1)
        pick_row.addWidget(self.source_all)
        pick_row.addWidget(self.source_none)
        replay_card.add_layout(pick_row)

        self.source_list = QListWidget()
        self.source_list.setMaximumHeight(theme.scaled(132))
        self.source_list.setAlternatingRowColors(True)
        replay_card.add(self.source_list)
        self.source_hint = mono('先选会话')
        self.source_hint.setWordWrap(True)
        replay_card.add(self.source_hint)
        self.replay_combo.currentIndexChanged.connect(self._refresh_sources)
        self.source_list.itemChanged.connect(self._on_source_check_changed)

        # 时间轴：每条设备一条"在线时段"横条，上面压一个可拖拽的区间选择。
        # 原来的只读进度条只能看不能选，所以没法回答"我要分析哪一段"。
        self.timeline = pg.PlotWidget(background=theme.PALETTE['plot_bg'])
        self.timeline.setFixedHeight(theme.scaled(92))   # 固定住，否则被布局拉成 400+
        self.timeline.setMouseEnabled(x=False, y=False)
        self.timeline.hideButtons()
        self.timeline.getAxis('left').setTicks([[]])
        self.timeline.getAxis('bottom').setLabel('会话内秒数')
        tick_font = QFont(theme.FONT_MONO)
        tick_font.setPointSizeF(theme.scaled_pt(theme.PLOT_TICK_PT))
        for axis in ('left', 'bottom'):
            ax = self.timeline.getAxis(axis)
            ax.setStyle(tickFont=tick_font)
            ax.setPen(pg.mkPen('#808080'))
            ax.setTextPen(pg.mkPen(theme.PALETTE['plot_text']))
        replay_card.add(self.timeline)
        self._tl_items: List[Any] = []
        self._region_touched = False      # 用户是否真的动过选区/点过自动选区
        self._tl_origin = 0.0
        self._tl_duration = 0.0
        self.selection = pg.LinearRegionItem(values=(0, 1), movable=True,
                                             brush=pg.mkBrush(46, 109, 180, 40),
                                             pen=pg.mkPen('#2E6DB4', width=2))
        self.selection.setZValue(20)
        self.timeline.addItem(self.selection)
        self.selection.sigRegionChangeFinished.connect(self._on_region_dragged)
        self.play_cursor = pg.InfiniteLine(pos=0, angle=90,
                                           pen=pg.mkPen('#FFD700', width=2))
        self.play_cursor.setZValue(30)
        self.timeline.addItem(self.play_cursor)

        tl_row = QHBoxLayout()
        self.auto_pick = QPushButton('自动选区')
        self.auto_pick.setToolTip('自动选中所有设备同时在线的那一段')
        self.auto_pick.clicked.connect(self._auto_pick_overlap)
        self.to_analysis = QPushButton('查看回放')
        self.to_analysis.setObjectName('Primary')
        self.to_analysis.clicked.connect(self._goto_analysis)
        tl_row.addWidget(self.auto_pick)
        tl_row.addWidget(self.to_analysis)
        tl_row.addStretch(1)
        replay_card.add_layout(tl_row)

        self.selection_text = mono('先在左上方选一个会话')
        self.selection_text.setWordWrap(True)
        replay_card.add(self.selection_text)
        self.replay_info = mono('选择会话文件（.db / .jsonl）')
        self.replay_info.setWordWrap(True)
        replay_card.add(self.replay_info)
        replay_card.body.addStretch(1)   # 控件靠上排，别被卡片高度均匀拉开
        right.addWidget(replay_card)

        body.addLayout(right, 1)
        self.content.addLayout(body)

        self._reload_sessions()

    @staticmethod
    def _path_key(path) -> str:
        try:
            return os.path.normcase(os.path.abspath(str(path)))
        except Exception:                             # noqa: BLE001
            return str(path)

    def _find_session_index(self, path) -> int:
        key = self._path_key(path)
        for index in range(self.replay_combo.count()):
            if self._path_key(self.replay_combo.itemData(index)) == key:
                return index
        return -1

    def _reload_sessions(self) -> None:
        """文件夹和会话列表一起重建（新建了任务目录之后要用这个）。"""
        self._refresh_folders()
        self._refresh_sessions()

    def _refresh_folders(self) -> None:
        """填「人员」下拉：全部 / 各人员姓名目录 / 未分类（data/ 根下的旧会话）。"""
        if not hasattr(self, 'folder_combo'):
            return
        current = self.folder_combo.currentData()
        self.folder_combo.blockSignals(True)
        self.folder_combo.clear()
        self.folder_combo.addItem('全部人员', None)
        for name, _count in list_session_folders(DATA_DIR):
            # 不显示数量：文件夹计数要跳过空库才准，而扫描每个库太慢，
            # 标一个和实际列表不一致的数字，比不标更糟。
            if not name:
                self.folder_combo.addItem('未分类', '__root__')
            else:
                self.folder_combo.addItem(name, name)
        index = self.folder_combo.findData(current)
        self.folder_combo.setCurrentIndex(index if index >= 0 else 0)
        self.folder_combo.blockSignals(False)

    def sync_session(self, path: str) -> None:
        """把下拉框切到"正在回放的库"。

        时间轴、回放内容、预览曲线都以下拉框选中的会话为准。如果不跟着走，
        命令行 `--replay` 或外部调用 start_replay 时，界面显示的会是另一个库的
        时间轴，看起来像"图例对不上"。
        """
        if not path:
            return
        index = self._find_session_index(path)
        if index < 0:
            self.replay_combo.addItem(
                '{}（正在回放）'.format(os.path.basename(path)), path)
            index = self.replay_combo.count() - 1
        if index != self.replay_combo.currentIndex():
            self.replay_combo.setCurrentIndex(index)      # 会自动刷新时间轴与内容列表
        else:
            self._refresh_sources()

    def _refresh_sessions(self) -> None:
        """重建会话下拉框，**保留当前选择**。

        以前这里直接 clear() 再填，等于每次刷新都把选择重置成"最新那个库"。
        进入第②段就会刷新一次，于是时间轴会莫名其妙变成另一个会话 ——
        正在回放 A，界面显示的却是 B。
        """
        current = self.replay_combo.currentData()
        folder = self.folder_combo.currentData() if hasattr(self, 'folder_combo') else None
        if folder == '__root__':
            sources = list_sessions(DATA_DIR, recursive=False)      # 只列 data/ 根下的旧会话
        elif folder:
            sources = list_sessions(DATA_DIR, folder=folder)        # 某一个人员文件夹
        else:
            sources = list_sessions(DATA_DIR)                       # 全部
        self.replay_combo.blockSignals(True)
        self.replay_combo.clear()
        # 用 DATA_DIR 而不是相对路径 'data'：从别的目录启动时列表不会变空
        for path, mtime, size in sources:
            stamp = datetime.fromtimestamp(mtime).strftime('%m-%d %H:%M')
            self.replay_combo.addItem(
                f'{os.path.basename(path)}   {stamp}   {format_size(size)}', path)
        index = self._find_session_index(current) if current else -1
        if index < 0 and current:
            # 选中的库不在 data/ 下（比如命令行指定的外部路径），补一项保住它
            self.replay_combo.addItem(
                '{}（当前选中）'.format(os.path.basename(str(current))), current)
            index = self.replay_combo.count() - 1
        self.replay_combo.setCurrentIndex(index if index >= 0 else 0)
        self.replay_combo.blockSignals(False)
        self._refresh_sources()

    # ------------------------------------------------- 回放内容（表选择）
    def _refresh_sources(self) -> None:
        """按当前选中的会话库，把里面**有数据**的表列成可勾选项。"""
        self.source_list.blockSignals(True)
        self.source_list.clear()
        self._refresh_timeline()
        path = self.replay_combo.currentData()
        if not path:
            self.source_list.blockSignals(False)
            self.source_hint.setText('先选会话')
            return
        if str(path).lower().endswith('.jsonl'):
            item = QListWidgetItem('心电 · JSONL 每行一包')
            item.setData(Qt.UserRole, 'ecg')
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.source_list.addItem(item)
            self.source_list.blockSignals(False)
            self.source_hint.setText('JSONL 只含心电包')
            return
        try:
            sources = list_db_sources(path)
        except Exception as exc:                          # noqa: BLE001 - 坏库不该拖垮页面
            self.source_list.blockSignals(False)
            self.source_hint.setText('读取失败：{}'.format(exc))
            return
        if not sources:
            self.source_list.blockSignals(False)
            self.source_hint.setText('这个会话没有任何数据表')
            return
        for key, group, name, count in sources:
            if key == 'b_temp' and not SHOW_SKIN_TEMP:
                continue                      # 肤温暂不露出
            if key == 'resp' and not SHOW_RESP:
                continue                      # 呼吸暂不露出
            item = QListWidgetItem('{:<4} {:<8} {:>9,} 行'.format(group, name, count))
            item.setData(Qt.UserRole, key)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.source_list.addItem(item)
        self.source_list.blockSignals(False)
        self._update_source_hint()

    def _on_source_check_changed(self, _item) -> None:
        self._update_source_hint()

    def _update_source_hint(self) -> None:
        total = self.source_list.count()
        picked = len(self._selected_sources())
        self.source_hint.setText('已选 {} / {} 项'.format(picked, total))

    def _check_all_sources(self, checked: bool) -> None:
        self.source_list.blockSignals(True)          # 批量勾选，别触发 N 次重建
        state = Qt.Checked if checked else Qt.Unchecked
        for index in range(self.source_list.count()):
            self.source_list.item(index).setCheckState(state)
        self.source_list.blockSignals(False)
        self._update_source_hint()

    def _selected_sources(self) -> List[str]:
        keys: List[str] = []
        for index in range(self.source_list.count()):
            item = self.source_list.item(index)
            if item.checkState() == Qt.Checked:
                keys.append(item.data(Qt.UserRole))
        return keys

    # ------------------------------------------------- 图表与勾选联动
    def _refresh_timeline(self) -> None:
        """画出每台设备的在线时段，并把选区重置为整段。"""
        if not hasattr(self, 'timeline'):
            return
        for item in self._tl_items:
            self.timeline.removeItem(item)
        self._tl_items.clear()
        self._tl_origin, self._tl_duration = 0.0, 0.0
        self._region_touched = False
        path = self.replay_combo.currentData()
        self.play_cursor.setPos(0)
        if not path or str(path).lower().endswith('.jsonl'):
            self.timeline.setXRange(0, 1, padding=0)
            self.timeline.getAxis('left').setTicks([[]])
            self.selection.hide()
            return
        spans = instrument_spans(path)
        if not spans:
            self.timeline.setXRange(0, 1, padding=0)
            self.timeline.getAxis('left').setTicks([[]])
            self.selection.hide()
            self.selection_text.setText('这个会话没有可用的数据表')
            return
        origin = min(item['start'] for item in spans)
        end = max(item['end'] for item in spans)
        self._tl_origin = origin
        self._tl_duration = max(1.0, end - origin)
        colors = {'ecg': '#2E6DB4', 'bracelet': '#2E8B57', 'camera': '#B8860B'}
        ticks = []
        for row, span in enumerate(spans):
            color = colors.get(span['key'], '#7F7F7F')
            bar = pg.PlotDataItem([span['start'] - origin, span['end'] - origin],
                                  [row, row], pen=pg.mkPen(color, width=8))
            self.timeline.addItem(bar)
            self._tl_items.append(bar)
            ticks.append((row, '{} {:.0f}s'.format(span['name'],
                                                   span['end'] - span['start'])))
        # 设备名放在左侧刻度上，而不是画进图里 —— 画进图里会被左边界裁掉一截，
        # 而且设备多的时候文字会和横条叠在一起。
        left = self.timeline.getAxis('left')
        left.setTicks([ticks])
        left.setWidth(theme.scaled(86))
        self.timeline.setYRange(-0.8, len(spans) - 0.2, padding=0)
        self.timeline.setXRange(0, self._tl_duration, padding=0.02)
        self.selection.show()
        self.selection.setRegion((0.0, self._tl_duration))
        self._on_selection_changed()

    def _on_region_dragged(self) -> None:
        self._region_touched = True
        self._on_selection_changed()

    def _on_selection_changed(self) -> None:
        if self._tl_duration <= 0:
            return
        start, end = self.selection.getRegion()
        span = max(0.0, end - start)
        self.selection_text.setText('已选 {:.1f} ~ {:.1f} s，共 {:.1f} s（占 {:.0f}%）'.format(
            start, end, span, span * 100.0 / self._tl_duration))

    def _auto_pick_overlap(self) -> None:
        """一键选中所有设备同时在线的那一段（按设备算，不按表算）。"""
        path = self.replay_combo.currentData()
        if not path:
            self.selection_text.setText('先选一个会话')
            return
        result = overlap_window(path)
        if not result['ok']:
            missing = '、'.join(result['missing']) or '任意设备'
            self.selection_text.setText(
                '没有全部设备同时在线的时段（缺：{}）。可手动拖选区，或只分析已连上的设备'
                .format(missing))
            return
        start = result['start'] - self._tl_origin
        end = result['end'] - self._tl_origin
        self._region_touched = True
        self.selection.setRegion((start, end))
        self.selection_text.setText(
            '自动选区：{:.1f} ~ {:.1f} s，共 {:.1f} s（{} 台设备同时在线的交集）'.format(
                start, end, end - start, len(result['devices'])))

    def confirm_selection(self) -> bool:
        """校验选区并进入分析段。「进入分析」按钮与底部「下一步」共用这一个入口。"""
        path = self.replay_combo.currentData()
        if not path:
            self.selection_text.setText('先选一个会话')
            return False
        start, end = self.selection.getRegion()
        if not self._region_touched:
            # 默认就是整段 + 已选会话，如果这里放行，"下一步"等于没做任何选择也能过
            self.selection_text.setText('请先拖出要分析的区间，或点「自动选区」')
            return False
        if end - start < 0.5:
            self.selection_text.setText('选区太短（不足 0.5 秒），把两个把手拖宽一点')
            return False
        window = self.window_ref
        # 带上勾选的数据源，回放观看页据此决定画哪几条曲线
        window.review_selection = {'path': path,
                                   'start': self._tl_origin + start,
                                   'end': self._tl_origin + end,
                                   'include': self._selected_sources()}
        window.mark_stage_done(1)          # 先解锁，否则 goto_stage(2) 会被门拦下
        window.goto_stage(2)               # → 回放观看（自动播放）
        return True

    def _goto_analysis(self) -> None:
        """回放页里的「进入分析」按钮。"""
        self.confirm_selection()

    def _delete_session(self) -> None:
        """删除当前选中的会话库（连同 -wal / -shm）：双确认，删前把文件名和大小写清楚。"""
        path = self.replay_combo.currentData()
        if not path or not os.path.exists(path):
            self.replay_info.setText('没有可删除的文件')
            return
        if self.window_ref.replay is not None:
            self.window_ref.stop_replay()          # 正在回放的库不能删

        size = format_size(os.path.getsize(path))
        answer = QMessageBox.question(
            self, '确认删除',
            '将永久删除这个会话库，无法恢复：\n\n{}\n{}\n\n'
            '（同目录的 -wal / -shm 一并删除）'.format(os.path.basename(path), size),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            self.replay_info.setText('已取消删除')
            return
        removed = 0
        for suffix in ('', '-wal', '-shm', '-journal'):
            target = path + suffix
            if os.path.exists(target):
                try:
                    os.remove(target)
                    removed += 1
                except OSError as exc:
                    QMessageBox.warning(self, '删除失败', f'{target}\n{exc}')
                    break
        self._refresh_sessions()
        self.replay_info.setText('已删除 {} 个文件：{}'.format(removed, os.path.basename(path)))


    def on_tick(self, snapshot: Dict[str, Any]) -> None:
        counters = snapshot['counters']
        ages = snapshot['ages']
        rows = [
            ('心电包', counters['ecg_packets']),
            ('心电采样点', counters['ecg_samples']),
            ('手环包', counters['bracelet_packets']),
            ('PPG 采样点', counters['ppg_samples']),
            ('GSR 包', counters['gsr_packets']),
        ]
        self.stats_table.setRowCount(len(rows))
        for index, (key, value) in enumerate(rows):
            self.stats_table.setItem(index, 0, QTableWidgetItem(key))
            self.stats_table.setItem(index, 1, QTableWidgetItem(str(value)))
        self.session_label.setText(f'库文件：{self.window_ref.session_info.get("db_path", "—")}\n'
                                   f'数据源：{self.window_ref.session_info.get("source", "—")}')

        # 选段页只负责"选"：游标跟着播放进度走，具体画面在下一屏看
        player = self.window_ref.replay
        if player is not None and player.is_alive():
            position, total, fraction = player.progress()
            self.play_cursor.setPos(fraction * max(self._tl_duration, 0.001))
            self.replay_info.setText('正在回放 · 第 {}/{} 包'.format(position + 1, total))
        elif player is not None and getattr(player, 'packets', None):
            # 有包、线程也结束了 -> 真的播完
            self.window_ref.stop_replay()
            self.play_cursor.setPos(max(self._tl_duration, 0.001))
            self.replay_info.setText('回放结束')
        elif player is not None:
            # 线程不在跑但这条会话**没有传感器包**（只接了摄像头）。
            # 这时播放线程是空转立即退出的，画面全靠视频轨自己的时钟。
            # 原来这里不区分，一律 stop_replay()，结果只接摄像头的会话
            # 每次 tick 都把视频轨关掉，回放页永远黑屏。
            track = getattr(self.window_ref, 'video_track', None)
            if track is not None and getattr(track, 'ok', False):
                if '视频' not in self.replay_info.text():
                    self.replay_info.setText('播放视频（这条会话没有传感器数据）')
            else:
                self.window_ref.stop_replay()
                self.play_cursor.setPos(max(self._tl_duration, 0.001))
                self.replay_info.setText('回放结束')


class PlaybackPage(BasePage):
    """回放观看：整屏放画面（摄像头 + 折线图）。

    和「回放与选段」拆开的原因：选段那页控件多（人员/会话/时间轴/勾选），
    图挤在下面只有巴掌大；这一屏整屏给图像，选段页专心做选择。
    """

    title = '回放观看'
    subtitle = '播放选定的片段'

    REPLAY_CHARTS = StatusPage.REPLAY_CHARTS
    VALUE_TIPS = StatusPage.VALUE_TIPS

    def build(self) -> None:
        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(label('倍速', 'Dim'))
        self.speed_spin = QDoubleSpinBox()
        self.speed_spin.setRange(0.25, 50.0)
        self.speed_spin.setValue(2.0)
        self.speed_spin.setFixedWidth(theme.scaled(84))
        bar.addWidget(self.speed_spin)
        self.play_button = QPushButton('重新播放')
        self.play_button.setObjectName('Primary')
        self.play_button.clicked.connect(self.replay)
        bar.addWidget(self.play_button)
        self.stop_button = QPushButton('停止')
        self.stop_button.clicked.connect(lambda: self.window_ref.stop_replay())
        bar.addWidget(self.stop_button)
        self.play_info = mono('等待选择片段')
        self.play_info.setWordWrap(True)
        bar.addWidget(self.play_info, 1)
        self.content.addLayout(bar)

        preview_row = QHBoxLayout()
        preview_row.setSpacing(8)
        self.camera_card = Card('回放画面')
        self.preview_camera = QLabel('无摄像头帧')
        self.preview_camera.setAlignment(Qt.AlignCenter)
        self.preview_camera.setMinimumSize(theme.scaled(420), theme.scaled(240))
        self.preview_camera.setStyleSheet(
            'background-color: #101010; color: #C8C8C8; border: 1px solid #808080;')
        self.camera_card.add(self.preview_camera, 1)
        preview_row.addWidget(self.camera_card, 5)

        self.chart_host = QWidget()
        self.chart_grid = QGridLayout(self.chart_host)
        self.chart_grid.setContentsMargins(0, 0, 0, 0)
        self.chart_grid.setSpacing(8)
        self.chart_scroll = QScrollArea()
        self.chart_scroll.setWidgetResizable(True)
        self.chart_scroll.setWidget(self.chart_host)
        preview_row.addWidget(self.chart_scroll, 6)
        self.content.addLayout(preview_row, 1)

        self._charts: Dict[str, ChartPanel] = {}
        self._active_source = ''
        self._scalar_hist = {'b_temp': deque(maxlen=900), 'battery': deque(maxlen=900)}

        # 视频回放：mp4 不能像逐帧 JPEG 那样"按帧号直接读文件"，
        # 得跟着播放进度定时取帧。40ms（25fps）够看出动作，开销也不大。
        self._video_timer = QTimer(self)
        self._video_timer.timeout.connect(self._show_video_frame)
        self._video_timer.start(40)

    # ------------------------------------------------------------------
    def on_show(self) -> None:
        sel = getattr(self.window_ref, 'review_selection', None)
        if not sel:
            self._build_charts([])
            self.play_info.setText('还没有选定片段：请先回到第 2 步选文件和时间区间')
            return
        self.replay()

    def replay(self) -> None:
        """按当前选区重新播放一遍。"""
        sel = getattr(self.window_ref, 'review_selection', None)
        if not sel or not sel.get('path'):
            self.play_info.setText('还没有选定片段：请先在第 2 步选文件和时间区间')
            return
        self._build_charts(sel.get('include'))
        self._video_wall = None            # 重新播放：视频时钟也归零
        try:
            count = self.window_ref.start_replay(
                sel['path'], self.speed_spin.value(),
                include=sel.get('include'), time_range=(sel['start'], sel['end']))
        except Exception as exc:                      # noqa: BLE001
            self.play_info.setText('回放失败：{}'.format(exc))
            return
        self.play_info.setText('{} · 选段 {:.1f} 秒 · {} 包 · {:g}x'.format(
            os.path.basename(sel['path']), sel['end'] - sel['start'],
            count, self.speed_spin.value()))

    def _build_charts(self, include: Optional[List[str]]) -> None:
        """按选段时勾选的数据源建图；没传就全部画。"""
        want = [key for key in (include or list(self.REPLAY_CHARTS))
                if key in self.REPLAY_CHARTS]
        if not SHOW_SKIN_TEMP:
            want = [key for key in want if key != 'b_temp']
        if not SHOW_RESP:
            want = [key for key in want if key != 'resp']
        if want == list(self._charts):
            return
        while self.chart_grid.count():
            item = self.chart_grid.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._charts.clear()
        for row in range(self.chart_grid.rowCount()):
            self.chart_grid.setRowStretch(row, 0)
        for column in range(2):
            self.chart_grid.setColumnStretch(column, 1)
        for index, key in enumerate(want):
            title, unit, curves = self.REPLAY_CHARTS[key]
            panel = ChartPanel(title, unit)
            for name, color in curves:
                panel.add_curve(name, color, 1.3)
            panel.plot.setMinimumHeight(theme.scaled(112))
            # 右上角那几个值的含义不一，用悬停说明讲清楚，免得被当成精确读数
            tip = self.VALUE_TIPS.get(key)
            if tip:
                panel.setToolTip(tip)
            self._charts[key] = panel
            self.chart_grid.addWidget(panel, index // 2, index % 2)
        if want:
            tail = (len(want) - 1) // 2 + 1
            self.chart_grid.setRowStretch(tail, 1)
        else:
            tip = label('还没有选段：回到「回放与选段」选好文件和时间区间', 'CardHint')
            tip.setAlignment(Qt.AlignCenter)
            self.chart_grid.addWidget(tip, 0, 0, 1, 2)

    def on_data(self, snapshot: Dict[str, Any]) -> None:
        """把回放流里的每一路数据画进各自的图。"""
        rates = snapshot.get('rates') or {}
        counters = snapshot.get('counters') or {}
        # rates 是「按墙钟算的每秒样本数」：回放 N 倍速时会变成 N 倍，
        # 除以倍速才是信号的采样率。不折算的话，2 倍速下 PPG 会被当成 500Hz，
        # 峰检测的最小间隔和数据量要求全部翻倍，脉率永远算不出来。
        speed = 1.0
        player = getattr(self.window_ref, 'replay', None)
        if player is not None and player.is_alive():
            speed = max(0.05, float(getattr(player, 'speed', 1.0)))
        fs_ecg = self._rate((rates.get('ecg_samples') or 0) / speed, 50, 1000, ECG_RATE)
        ppg_rate = self._rate((rates.get('ppg_points') or 0) / speed, 50, 1000, 250.0)
        gsr_rate = self._rate((rates.get('gsr') or 0) / speed, 1, 30, 10.0)
        b_accel_rate = self._rate((rates.get('bracelet_accel') or 0) / speed, 5, 100, 20.0)
        end_ecg = counters.get('ecg_samples', 0) / fs_ecg
        end_ppg = counters.get('ppg_samples', 0) / ppg_rate
        end_gsr = counters.get('gsr_samples', 0) / gsr_rate

        for key, panel in self._charts.items():
            try:
                if key == 'ecg':
                    ecg = clean_ecg_display(snapshot['ecg'], fs_ecg)
                    panel.set_series('ECG', ecg, fs_ecg, end_time=end_ecg)
                    panel.set_value(self._fmt_latest(snapshot['ecg'], 0))
                elif key == 'resp':
                    resp = snapshot['resp']
                    panel.set_series('RESP', resp, RESP_RATE, end_time=end_ecg)
                    panel.set_value(self._fmt_latest(resp, 0))
                elif key == 'accel':
                    accel = snapshot.get('ecg_accel') or {}
                    for axis in ('X', 'Y', 'Z'):
                        panel.set_series(axis, accel.get(axis.lower(), ()), ECG_ACCEL_RATE,
                                         end_time=end_ecg)
                    panel.set_value(self._fmt_norm(accel))
                elif key == 'temp':
                    temp = snapshot['temp']
                    # 每个心电贴包带 1 个温度值，包率 3.125/s → 约 3.1Hz。
                    # 写 1.0 会把 79 个点拉成 79 秒，横轴直接变成负数。
                    end_temp = len(temp) / 3.125
                    panel.set_series('体温', temp, 3.125, end_time=end_temp)
                    panel.set_value(self._fmt_latest(temp, 1))
                elif key == 'ppg':
                    ppg = snapshot['ppg']['PPG1']
                    filtered = ac_couple(ppg, max(8, int(ppg_rate * 0.8)))
                    panel.set_series('PPG1', filtered, ppg_rate, end_time=end_ppg)
                    # 脉率每 0.5 秒算一次：峰检测是 Python 循环，逐帧跑会拖慢界面
                    now = time.monotonic()
                    if now - getattr(self, '_ppg_bpm_at', 0.0) >= 0.5:
                        self._ppg_bpm_at = now
                        value = self._pulse_bpm(filtered, ppg_rate)
                        if value is not None:
                            # 简单平滑：逐次算出来的脉率会因为个别错峰跳几十下，
                            # 直接显示像在乱蹦。0.7 旧 + 0.3 新 既跟得上又不跳。
                            old = getattr(self, '_ppg_bpm', None)
                            self._ppg_bpm = value if old is None else old * 0.7 + value * 0.3
                    bpm = getattr(self, '_ppg_bpm', None)
                    panel.set_value('--' if bpm is None else '{:.0f} bpm'.format(bpm))
                elif key == 'b_accel':
                    accel = snapshot.get('bracelet_accel') or {}
                    for axis in ('X', 'Y', 'Z'):
                        panel.set_series(axis, accel.get(axis.lower(), ()), b_accel_rate,
                                         end_time=end_ppg)
                    panel.set_value(self._fmt_norm(accel))
                elif key == 'gsr':
                    gsr = snapshot['gsr']
                    panel.set_series('GSR', gsr, gsr_rate, end_time=end_gsr)
                    panel.set_value(self._fmt_latest(gsr, 3))
                elif key in ('b_temp', 'battery'):
                    self._push_scalar(key, snapshot, panel)
            except Exception:                         # noqa: BLE001
                continue
        self._update_camera_preview(snapshot)

    @staticmethod
    def _fmt_latest(values: Any, digits: int = 1) -> str:
        """图标题右上角的「当前值」：取序列最后一点。

        以前只有心电那张设了值，而且设的是「共 N 点」——缓冲到上限后点数
        不再增长，看起来就像坏了。其余 6 张图压根没设，永远显示 --。
        """
        try:
            if values is None or len(values) == 0:
                return '--'
            return '{:.{d}f}'.format(float(values[-1]), d=digits)
        except (TypeError, ValueError, IndexError):
            return '--'

    @staticmethod
    def _rate(value: Any, low: float, high: float, fallback: float) -> float:
        """速率合理性保护：超出 [low, high] 就用标称采样率。"""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return fallback
        return number if low <= number <= high else fallback

    @staticmethod
    def _pulse_bpm(values: Any, fs: float) -> Optional[float]:
        """从最近的脉搏波估脉率（次/分）。

        PPG 的绝对值是光强 ADC（实测百万量级），直接显示没有物理意义，
        所以右上角给脉率。处理方式与分析层的 extract_pulse 保持一致：
        先去基线（0.05s/0.35s 差分带通），再按 0.33 秒不应期找峰。
        """
        try:
            arr = np.asarray(values, dtype=float)
        except (TypeError, ValueError):
            return None
        if arr.size < fs * 3:
            return None
        tail = arr[-int(fs * 10):]                    # 10 秒：窗口太短时噪声主导，脉率会乱跳
        band = bandpass_emph(tail, fs, fast_sec=0.05, slow_sec=0.35)
        peaks = find_peaks(band, fs, min_interval_sec=0.33, rel_threshold=0.35)
        if peaks.size < 3:
            return None
        interval = np.diff(peaks) / fs * 1000.0
        interval = interval[(interval >= 300) & (interval <= 2000)]
        if interval.size < 2:
            return None
        return 60000.0 / float(np.median(interval))

    @staticmethod
    def _fmt_norm(axes: Dict[str, Any], digits: int = 2) -> str:
        """三轴图的当前值：三轴合成模长（静止约 1g，动作越大越高）。

        三条曲线没法在一个数字里表达，取模长最能反映「现在动没动」。
        """
        try:
            parts = [float(axes[key][-1]) for key in ('x', 'y', 'z')
                     if axes.get(key) is not None and len(axes[key])]
            if len(parts) < 3:
                return '--'
            return '{:.{d}f}'.format(sum(value * value for value in parts) ** 0.5, d=digits)
        except (TypeError, ValueError, IndexError, KeyError):
            return '--'

    def _push_scalar(self, key: str, snapshot: Dict[str, Any], panel) -> None:
        if key == 'b_temp':
            value = snapshot.get('skin_temp')
            # 肤温没有效值时上报的是 0.0，不是 None；人体肤温不可能 ≤0，据此判无效
            if value is not None and float(value) <= 0:
                value = None
            curve = '肤温'
        else:
            battery = snapshot.get('battery') or {}
            value = battery.get('percent')
            if value is None:
                value = battery.get('电量')
            curve = '电量'
        if value is None:
            panel.set_value('--')
            return
        hist = self._scalar_hist[key]
        hist.append(float(value))
        series = list(hist)
        panel.set_series(curve, series, 1.0, end_time=float(len(series)))
        # 单位由标题右侧的 unit_label 显示，这里只放数字，否则会变成 "98.0% %"
        panel.set_value('{:.1f}'.format(series[-1]))

    def _paint_camera(self, image) -> None:
        """把一张 BGR 图贴到预览控件上（实时预览和回放共用）。"""
        rgb = np.ascontiguousarray(image[:, :, ::-1])
        height, width, _ = rgb.shape
        qimage = QImage(rgb.data, width, height, 3 * width, QImage.Format_RGB888).copy()
        self.preview_camera.setPixmap(QPixmap.fromImage(qimage).scaled(
            max(64, self.preview_camera.width() - 4),
            max(64, self.preview_camera.height() - 4),
            Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def _show_video_frame(self) -> None:
        """回放页的定时器：按当前播放时间从 mp4 取一帧。

        新库不存逐帧 JPEG，画面只能从视频出。时间基准用回放线程当前的包时间戳
        （packets[position][0]），这样心电曲线和视频是同一条时间轴。
        """
        window = self.window_ref
        player = getattr(window, 'replay', None)
        track = getattr(window, 'video_track', None)
        if track is None or not getattr(track, 'ok', False):
            return
        packets = getattr(player, 'packets', None) if player is not None else None
        if packets:
            # 有心电/手环包：用包的时间戳，视频和曲线同一条时间轴
            pos = min(max(0, int(player.position)), len(packets) - 1)
            stamp = float(packets[pos][0])
        else:
            # 库里只有视频（没接传感器）：用视频自己的时钟放一遍
            if getattr(self, '_video_wall', None) is None:
                self._video_wall = time.monotonic()
            speed = float(getattr(player, 'speed', 1.0) or 1.0) if player is not None else 1.0
            elapsed = (time.monotonic() - self._video_wall) * speed
            if elapsed > track.duration():
                return
            stamp = track.start + elapsed
        frame = track.frame_at(stamp)
        if frame is not None:
            self._paint_camera(frame)

    def _update_camera_preview(self, snapshot: Dict[str, Any]) -> None:
        import cv2
        frame = snapshot.get('camera_frame')
        if frame is None and self.window_ref.camera_service is not None:
            frame = self.window_ref.camera_service.latest_frame()
        if not frame:
            return
        jpeg, index, _stamp = frame
        if not jpeg:
            # 老库的 camera_frames 里有 jpeg 为空、file 也为空的行（2026-12 之前
            # 采的那批，图已不落盘只剩索引）。喂空 buffer 给 imdecode 会抛
            # cv2.error，在 Qt 槽里每帧刷一次 traceback，画面还是一片黑。
            return
        now = time.time()
        if index == getattr(self, '_camera_index', None) and \
                now - getattr(self, '_camera_at', 0.0) < 0.15:
            return
        buffer = np.frombuffer(jpeg, np.uint8)
        image = cv2.imdecode(buffer, cv2.IMREAD_COLOR) if buffer.size else None
        if image is None:
            return
        self._camera_index = index
        self._camera_at = now
        self._paint_camera(image)

    def on_tick(self, snapshot: Dict[str, Any]) -> None:
        player = self.window_ref.replay
        if player is not None and player.is_alive():
            position, total, fraction = player.progress()
            self.play_info.setText('第 {}/{} 包 · {:.0f}% · {:g}x'.format(
                position + 1, total, fraction * 100.0, player.speed))


class _CameraScanThread(QThread):
    """后台枚举摄像头。

    为什么不在界面线程里直接扫：ffmpeg -list_devices 要 0.3~1 秒，兜底探测
    要逐个打开设备（更慢）。放在界面线程会让点「刷新」时整个窗口卡住。
    """

    found = pyqtSignal(list)

    def run(self) -> None:                            # noqa: D401 - Qt 线程入口
        items = []
        try:
            from devices.camera_devices import list_cameras
            items = list_cameras(use_cache=False)
        except Exception:                             # noqa: BLE001 - 枚举失败就返回空
            items = []
        self.found.emit(items)


class _SizeProbeThread(QThread):
    """后台探测某台摄像头支持的分辨率（ffmpeg -list_options，约 0.5~1 秒）。

    写死三档的问题是：设备不支持的那档选了一点反应都没有，ffmpeg 只报
    "Could not set video options"。按设备真实能力列就不会选错。
    """

    done = pyqtSignal(list)

    def __init__(self, device: str, parent=None):
        super().__init__(parent)
        self.device = device

    def run(self) -> None:                            # noqa: D401 - Qt 线程入口
        modes = []
        try:
            from devices.camera_devices import probe_resolutions
            modes = probe_resolutions(self.device)
        except Exception:                             # noqa: BLE001
            modes = []
        self.done.emit(modes)


class CameraPage(BasePage):
    """USB 摄像头：实时预览 + 按配置帧率（默认 15fps）截帧入库。"""

    title = '摄像头'
    subtitle = ''

    def build(self) -> None:
        # 顶部一行：识别读数（哈欠 + 眼动六项）+ 状态胶囊。
        # 这些原来排在页面底部，把上面整排空着；挪上来后一进页面就能看到数。
        self._eye_cache: Dict[str, tuple] = {}      # 最近一次有效值（防读数闪）
        tiles = QHBoxLayout()
        tiles.setSpacing(8)
        self.tile_yawn = StatTile('哈欠次数', '次', '0', theme.PALETTE['red'])
        self.tile_yawn_prob = StatTile('张口概率', '', '—', theme.PALETTE['text_dim'])
        self.tile_yawn_prob.setToolTip(
            '只识别画面中间那一个人：脸中心落在中间 50% 宽度内才计入，\n'
            '旁边的人（同事、路过的人）不会被当成被试。\n'
            '宽度可在 config.ini 的 [vision] center_band 调整。')
        self.tile_pupil = StatTile('瞳孔直径', 'mm', '—', theme.PALETTE['blue'])
        self.tile_bpm = StatTile('眨眼频率', '次/分', '—', theme.PALETTE['blue'])
        self.tile_blinks = StatTile('眨眼次数', '次', '0', theme.PALETTE['red'])
        self.tile_open = StatTile('眼睑开合', '', '—', theme.PALETTE['blue'])
        for tile in (self.tile_yawn, self.tile_yawn_prob, self.tile_pupil,
                     self.tile_bpm, self.tile_blinks, self.tile_open):
            tiles.addWidget(tile, 1)
        self.status_pill = pill('未开始', theme.PALETTE['text_dim'], '#F0F0F0', '#B0B0B0')
        tiles.addWidget(self.status_pill, 0)
        self.content.addLayout(tiles)

        body = QHBoxLayout()
        body.setSpacing(8)

        preview_card = Card('实时预览')
        self.preview = QLabel('摄像头未启动')
        self.preview.setAlignment(Qt.AlignCenter)
        # 原来 420：加上下面的指标条和状态行，在 1080p 屏（150% 缩放）下
        # 总高度超过内容区，指标条被底部工具栏压住看不见。改小让布局能收。
        self.preview.setMinimumHeight(240)
        self.preview.setStyleSheet('background-color: #101010; color: #C8C8C8;'
                                   f' border: 1px solid #808080; font-size: {theme.pt(theme.FS_NAV)};')
        preview_card.add(self.preview, 1)
        self.frame_label = mono('—')
        preview_card.add(self.frame_label)
        body.addWidget(preview_card, 3)

        settings = Card('采集设置')
        # 340 而不是 300：标签定为 84 之后，摄像头下拉只剩不到 150px，
        # 设备名会被截成「0 · Integratec」
        settings.setFixedWidth(theme.scaled(370))

        def field_row(text: str) -> QHBoxLayout:
            """一行「标签 + 控件」。标签定宽，保证四个输入框左边缘对齐。

            84 而不是 74：「JPEG 质量」中英混排在 74 里会被截成「JPEG 质」。
            """
            layout = QHBoxLayout()
            name = label(text, 'Dim')
            name.setFixedWidth(theme.scaled(84))
            layout.addWidget(name)
            return layout

        row = field_row('摄像头')
        cam_cfg = getattr(self.window_ref, 'cfg', None)
        self.device_combo = QComboBox()
        self.device_combo.setToolTip(
            '列出本机所有 USB/UVC 摄像头（DirectShow）。\n'
            '换设备后点「开始采集」生效；选择会记在 data/camera_prefs.json，\n'
            '下次打开自动选回同一台（插拔后序号变了也能按名字认出来）。')
        self.device_combo.currentIndexChanged.connect(self._on_device_changed)
        row.addWidget(self.device_combo, 1)
        self.scan_button = QPushButton('刷新')
        self.scan_button.setFixedWidth(theme.scaled(52))
        self.scan_button.setToolTip('重新扫描本机摄像头（插拔后点这里）')
        self.scan_button.clicked.connect(lambda: self._start_scan(manual=True))
        row.addWidget(self.scan_button)
        settings.add_layout(row)

        # 设备名单独一行显示：combo 只有 180px，长名字会被截断
        self.device_hint = mono('正在扫描…')
        self.device_hint.setWordWrap(True)
        settings.add(self.device_hint)

        # 先用「上次选的 / config 的」序号占位，扫描结果回来再按名字对齐
        self._camera_items: List[Dict[str, Any]] = []
        self._scan_thread: Optional[_CameraScanThread] = None
        self._open_at = 0.0
        self._open_deadline = 0.0
        _want = self.window_ref.camera_index_choice
        if _want is None:
            _want = getattr(cam_cfg, 'camera_index', 0)
        self.device_combo.blockSignals(True)
        self.device_combo.addItem('{} · 正在扫描…'.format(int(_want or 0)),
                                  int(_want or 0))
        self.device_combo.blockSignals(False)
        QTimer.singleShot(120, self._start_scan)      # 页面建好后再扫，不拖慢启动

        row2 = field_row('分辨率')
        self.size_combo = QComboBox()
        self.size_combo.setToolTip('这台摄像头实际支持的分辨率（自动探测）')
        self._size_thread: Optional[_SizeProbeThread] = None
        self._size_modes: List[Dict[str, Any]] = []
        # 先用常用档位占位，设备扫描完再按它的真实能力重填
        _fallback = ((640, 480), (1280, 720), (1920, 1080))
        for w, h in _fallback:
            self.size_combo.addItem('{}×{}'.format(w, h), (w, h))
        want = (int(getattr(cam_cfg, 'camera_width', 1280) or 1280),
                int(getattr(cam_cfg, 'camera_height', 720) or 720))
        index = next((i for i, size in enumerate(_fallback) if size == want), 0)
        self.size_combo.setCurrentIndex(index)
        self.size_combo.currentIndexChanged.connect(lambda _i: self._schedule_restart())
        row2.addWidget(self.size_combo, 1)
        settings.add_layout(row2)

        row3 = field_row('目标帧率')
        self.fps_spin = QDoubleSpinBox()
        self.fps_spin.setRange(1.0, 60.0)
        # 默认 15fps：哈欠检测只有 6~7Hz，帧率主要影响库里 JPEG 的体积
        self.fps_spin.setValue(float(getattr(cam_cfg, 'camera_fps', 30.0) or 30.0))
        self.fps_spin.setFixedWidth(80)
        row3.addWidget(self.fps_spin)
        row3.addWidget(label('fps', 'Dim'))
        row3.addStretch(1)
        settings.add_layout(row3)

        row4 = field_row('JPEG 质量')
        self.quality_spin = QDoubleSpinBox()
        self.quality_spin.setRange(30, 100)
        self.quality_spin.setValue(float(getattr(cam_cfg, 'camera_quality', 80) or 80))
        self.quality_spin.setFixedWidth(80)
        row4.addWidget(self.quality_spin)
        row4.addStretch(1)
        settings.add_layout(row4)

        buttons = QHBoxLayout()
        self.start_button = QPushButton('开始采集')
        self.start_button.setObjectName('Primary')
        self.start_button.clicked.connect(self._toggle)
        buttons.addWidget(self.start_button)
        open_dir = QPushButton('打开数据库目录')
        open_dir.clicked.connect(self._open_dir)
        buttons.addWidget(open_dir)
        settings.add_layout(buttons)

        # 识别读数统一放到预览下方的指标条里（见 build 末尾），
        # 采集设置卡只留参数与按钮，避免右侧 300px 里堆十几行文字。
        settings.body.addStretch(1)
        self.db_label = mono('未开始')
        self.db_label.setWordWrap(False)      # 一行，超出用省略号（完整路径在 tooltip）
        settings.add(self.db_label)
        body.addWidget(settings, 1)
        self.content.addLayout(body, 1)

        # 读数已在页面顶部那排（见 build 开头），这里只留一行运行状态
        self.eye_hint = mono('开始采集后自动运行')
        self.eye_hint.setWordWrap(False)
        self.content.addWidget(self.eye_hint)

        self.preview_timer = QTimer(self)
        self.preview_timer.timeout.connect(self._refresh_preview)
        self.preview_timer.start(33)                  # 约 30fps 刷新预览

    # ------------------------------------------------------------- 设备枚举
    def _start_scan(self, manual: bool = False) -> None:
        """后台扫一遍本机摄像头，结果回主线程填下拉框。"""
        if self._scan_thread is not None and self._scan_thread.isRunning():
            return
        if manual:
            self.device_hint.setText('正在重新扫描…')
        self.scan_button.setEnabled(False)
        self._scan_thread = _CameraScanThread(self)
        self._scan_thread.found.connect(self._on_scan_done)
        self._scan_thread.start()

    def _on_scan_done(self, items: List[Dict[str, Any]]) -> None:
        from devices.camera_devices import display_name, resolve_index

        self.scan_button.setEnabled(True)
        self._camera_items = list(items or [])
        if not self._camera_items:
            self.device_hint.setText(
                '没扫到摄像头：检查 USB 是否插好、是否被别的程序（相机 App / 会议软件）占着，'
                '或点「刷新」再试。')
            return

        window = self.window_ref
        want_name = getattr(window, 'camera_name_choice', '')
        want_index = getattr(window, 'camera_index_choice', None)
        if want_index is None:
            want_index = getattr(getattr(window, 'cfg', None), 'camera_index', 0)
        pick = resolve_index(self._camera_items, want_index, want_name)
        # 提示怎么认出这一台的：插拔后序号会漂，但名字不会
        by_name = None
        if want_name:
            by_name = next((int(item['index']) for item in self._camera_items
                            if str(item.get('name') or '') == want_name), None)
        if by_name is not None and want_index is not None and by_name != int(want_index):
            hint = '已按名字找回「{}」，序号 {} → {}'.format(want_name, want_index, by_name)
        elif by_name is None and want_name and pick != int(want_index or 0):
            hint = '上次那台「{}」不在线，改为 index {}'.format(want_name, pick)
        else:
            hint = '共 {} 台可选'.format(len(self._camera_items))

        self.device_combo.blockSignals(True)
        self.device_combo.clear()
        for item in self._camera_items:
            # 下拉里只放设备名，不带「0 · 」前缀：设置卡固定宽，带序号时
            # "0 · Integrated Camera" 会被省略号截成 "0 · Integrated Camer"。
            # 序号放到 data 和 tooltip 里，排查时照样能看到。
            full = display_name(item)
            name = str(item.get('name') or '').strip() or full
            self.device_combo.addItem(name, int(item['index']))
            self.device_combo.setItemData(self.device_combo.count() - 1, full,
                                          Qt.ToolTipRole)
        row = next((i for i, item in enumerate(self._camera_items)
                    if int(item['index']) == pick), 0)
        self.device_combo.setCurrentIndex(row)
        self.device_combo.blockSignals(False)
        self.device_hint.setText(hint)
        # 让「设备准备页 / 重启采集」也用这一台（quiet：别把上面这条提示冲掉）
        self._on_device_changed(row, quiet=True)
        self._probe_sizes()

    # ------------------------------------------------------------- 分辨率探测
    def _probe_sizes(self) -> None:
        """问所选这台摄像头支持哪些分辨率（后台线程，失败就保留固定档位）。"""
        index = self._selected_index()
        name = ''
        for item in self._camera_items:
            if int(item['index']) == index:
                name = str(item.get('name') or '')
                break
        if not name:
            return                       # 只探到序号、拿不到名字，无从探测
        if self._size_thread is not None and self._size_thread.isRunning():
            return
        self._size_thread = _SizeProbeThread(name, self)
        self._size_thread.done.connect(self._on_sizes)
        self._size_thread.start()

    def _on_sizes(self, modes: List[Dict[str, Any]]) -> None:
        if not modes:
            return                       # 探测失败保持原样，不打扰用户
        from devices.camera_devices import pick_display_modes
        want = tuple(self.size_combo.currentData() or (640, 480))
        # 只列"最高档 + 标准档 + 当前档"：内置摄像头原来会填 8 条
        # （1280×720/960×540/848×480/640×480/640×360/352×288/320×240/320×180），
        # 采集页不需要设备能力清单。当前档一律保留，不能因为探测到 720p
        # 就把默认的 640×480 顶掉（那是为了控制图片体积刻意选的）。
        display = pick_display_modes(modes, keep=want)
        self._size_modes = list(display)
        self.size_combo.blockSignals(True)
        self.size_combo.clear()
        for mode in display:
            w, h = int(mode['width']), int(mode['height'])
            fps = float(mode.get('fps') or 0)
            # 只显示分辨率，不带 @fps：那个 fps 是驱动 -list_options 声明的，
            # 实测不准（某 USB 摄像头声明 720p@15，ffmpeg 实际跑 29.6）。
            # 采集通道换成 ffmpeg 后，真实帧率在日志和状态行里看。
            text = '{}×{}'.format(w, h)
            if (w, h) == (int(display[0]['width']), int(display[0]['height'])) and len(display) > 1:
                text += '（最高）'
            self.size_combo.addItem(text, (w, h))
        index = self.size_combo.findData(want)
        if index < 0:
            # 当前档这台设备确实不支持：选面积最接近的，而不是跳到最高或最低
            target = int(want[0]) * int(want[1])
            index = min(range(len(display)),
                        key=lambda i: abs(int(display[i]['width'])
                                          * int(display[i]['height']) - target))
        self.size_combo.setCurrentIndex(index)
        self.size_combo.blockSignals(False)
        self.size_combo.setToolTip(
            '这台摄像头支持 %d 档，下拉只列常用的：\n%s\n\n'
            '注：档位来自驱动的能力声明，实际帧率以采集日志为准\n'
            '（驱动常把帧率报低，采集走 ffmpeg 时能跑满）。' % (
                len(modes), ' / '.join('{}×{}'.format(m['width'], m['height']) for m in modes)))

    def _on_device_changed(self, row: int, quiet: bool = False) -> None:
        index = self._selected_index()
        name = ''
        if 0 <= row < len(getattr(self, '_camera_items', [])):
            name = str(self._camera_items[row].get('name') or '')
        window = self.window_ref
        window.camera_index_choice = index
        window.camera_name_choice = name
        try:
            from devices.camera_devices import save_choice
            save_choice(index, name)
        except Exception:                             # noqa: BLE001 - 记不住也不影响采集
            pass
        hint = getattr(self, 'device_hint', None)
        if hint is not None and not quiet and name:
            hint.setText('当前：{}（index {}）'.format(name, index))
        if not quiet:
            self._probe_sizes()           # 换了设备：分辨率候选跟着换
            self._schedule_restart()      # 正在采集就自动用新设备重开

    def _selected_index(self) -> int:
        """下拉框当前选中的 index；还没扫到时用占位项的值。"""
        data = self.device_combo.currentData() if hasattr(self, 'device_combo') else None
        if data is None:
            window = self.window_ref
            fallback = getattr(window, 'camera_index_choice', None)
            if fallback is None:
                fallback = getattr(getattr(window, 'cfg', None), 'camera_index', 0)
            return int(fallback or 0)
        return int(data)

    # ------------------------------------------------------------- 控制
    def _toggle(self) -> None:
        window = self.window_ref
        if window.camera_service is not None and window.camera_service.running:
            window.stop_camera()
            self.start_button.setText('开始采集')
            self.start_button.setObjectName('Primary')
            self.start_button.setStyle(self.start_button.style())
            self.status_pill.setText('已停止')
            return
        self._start_camera()

    def _start_camera(self) -> None:
        """按界面上的参数启动采集（首帧没到之前显示「正在打开」）。"""
        window = self.window_ref
        width, height = self.size_combo.currentData()
        index = self._selected_index()
        # 后端跟着枚举结果走：只注册了 Media Foundation 的设备用 DSHOW 会打不开
        try:
            from devices.camera_devices import backend_of
            backend = backend_of(self._camera_items, index)
        except Exception:                             # noqa: BLE001
            backend = 'dshow'
        # 以 default_camera_config 为底（它带 save_frames / save_video /
        # camera 标识），再用界面上选的覆盖。之前这里只手拼了 5 个键，
        # 结果 config.ini 里 save_frames=false 被丢掉，图片照存。
        config = dict(window.default_camera_config())
        config.update({
            'index': index,
            'width': width,
            'height': height,
            'fps': float(self.fps_spin.value()),
            'quality': int(self.quality_spin.value()),
            'backend': backend,
        })
        # 4K 那台首帧要 6 秒左右（实测），期间 latest_frame 一直是 None。
        # 先给一个"正在打开"，等第一帧到了再换「采集中」，否则用户以为没反应。
        self._open_at = time.monotonic()
        self._open_deadline = self._open_at + 20.0
        self.status_pill.setText('正在打开…')
        self.frame_label.setText('正在打开摄像头（4K 设备首帧约 5~8 秒）…')
        try:
            db_path = window.start_camera(config)
        except Exception as exc:                      # noqa: BLE001
            self.status_pill.setText('启动失败')
            self.db_label.setText(str(exc))
            self.frame_label.setText('启动失败：{}'.format(exc))
            return
        # 只显示录像目录这一行；索引库路径对现场没用（库在 data/ 下，
        # 「打开数据库目录」按钮能直达），原来三行路径把设置卡撑满了。
        video = ''
        try:
            video = window.camera_service.stats().get('video_path') or ''
        except Exception:                             # noqa: BLE001
            pass
        if video:
            self.db_label.setText('录像  ' + os.path.basename(os.path.dirname(video)))
            self.db_label.setToolTip(video)
        else:
            self.db_label.setText('录像  （未开启）')
            self.db_label.setToolTip('')
        self.start_button.setText('停止采集')
        self.start_button.setObjectName('Danger')
        self.start_button.setStyle(self.start_button.style())

    def _restart_camera(self) -> None:
        """运行中换了设备/分辨率：停掉再按新参数起来。

        DShow 是独占的，没法在跑着的时候把设备换掉；但让用户「先点停止、
        再点开始」太容易以为下拉没用（现场就是这么误会的）。这里自动重启。
        """
        window = self.window_ref
        if window.camera_service is None or not window.camera_service.running:
            return
        self.status_pill.setText('切换设备…')
        window.stop_camera()
        self._start_camera()

    def _schedule_restart(self) -> None:
        """下拉换一项就重启一次太频繁，等 600ms 没再动再执行。"""
        window = self.window_ref
        if window.camera_service is None or not window.camera_service.running:
            return
        timer = getattr(self, '_restart_timer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._restart_camera)
            self._restart_timer = timer
        timer.start(600)

    def _on_yawn_toggled(self, checked: bool) -> None:
        """保留给内部/脚本调用；界面上已经没有这个开关了。

        摄像头一起来就自动跑哈欠和眼动（用户要求去掉两处勾选框），
        统一由 MonitorWindow.start_camera() 拉起。
        """
        window = self.window_ref
        window.yawn_wanted = bool(checked)      # 记住用户意图，重启采集时沿用
        if not checked:
            window.set_yawn_enabled(False)
            return
        if window.camera_service is None or not window.camera_service.running:
            return
        window.set_yawn_enabled(True)

    def _open_dir(self) -> None:
        try:
            os.startfile('data')
        except Exception:                             # noqa: BLE001
            pass

    def _on_eye_toggled(self, checked: bool) -> None:
        """保留给内部调用；界面上不再有开关（采集一开始就自动跑）。"""
        window = self.window_ref
        if not checked:
            window.set_eye_enabled(False)
            for tile in (self.tile_pupil, self.tile_bpm, self.tile_blinks,
                         self.tile_open):
                tile.set_value('—', accent=theme.PALETTE['text_dim'])
            self.eye_hint.setText('眼动 · 已停用')
            return
        if window.camera_service is None or not window.camera_service.running:
            self.eye_hint.setText('眼动 · 开始采集后自动运行')
            return
        window.set_eye_enabled(True)

    def _refresh_eye(self) -> None:
        """把眼动线程的快照刷到指标块上。由预览定时器节流调用。"""
        window = self.window_ref
        worker = getattr(window, 'eye_worker', None)
        # 快照由线程自己写、这里只读。不要读 window.eye_state —— 那是"是否启用"
        # 的占位对象，永远停在初始值（之前踩过，界面一直显示 "--"）。
        state = worker.snapshot() if worker is not None else None
        if state is None or not (state.running or state.loading):
            return
        import math

        def keep(cur, key, pattern, hold=1.0):
            """当前帧没测到时，沿用最近 1 秒内的有效值，避免读数一直闪。

            瞳孔在闭眼/微动时会短暂测不到（正常现象），直接显示 "--" 会让
            数字一秒跳好几次，看不出趋势。
            """
            if isinstance(cur, float) and math.isfinite(cur):
                self._eye_cache[key] = (cur, time.time())
                return pattern % cur
            hit = self._eye_cache.get(key)
            if hit and time.time() - hit[1] <= hold:
                return pattern % hit[0]
            return '—'

        dim = theme.PALETTE['text_dim']
        blue = theme.PALETTE['blue']
        self.tile_pupil.set_value(keep(state.pupil_mm, 'pupil', '%.2f'),
                                  accent=blue if math.isfinite(state.pupil_mm) else dim)
        self.tile_bpm.set_value(keep(state.bpm, 'bpm', '%.1f'),
                                accent=blue if math.isfinite(state.bpm) else dim)
        self.tile_blinks.set_value(str(state.blinks), accent=theme.PALETTE['red'])
        self.tile_open.set_value(keep(state.open_ratio, 'open', '%.2f'),
                                 accent=blue if math.isfinite(state.open_ratio) else dim)

        if state.error:
            self.eye_hint.setText('眼动 · ' + state.error[:70])
            return
        if state.loading:
            self.eye_hint.setText('眼动 · 模型加载中…')
            return
        if not state.face_ok:
            self.eye_hint.setText('眼动 · 画面里没检测到人脸（或已离开）')
            return
        if not math.isfinite(state.pupil_mm):
            # 有脸但测不到瞳孔：绝大多数是分辨率不够，虹膜太小
            width = int(getattr(window, 'camera_config', {}).get('width', 0) or 0)
            if width and width < 1280:
                self.eye_hint.setText(
                    '眼动 · 当前 %d×%d 分辨率不够，改成 1280×720 才能测瞳孔'
                    % (width, int(window.camera_config.get('height', 0) or 0)))
            else:
                self.eye_hint.setText('眼动 · 测不到瞳孔：正对镜头、别低头，或光线太暗')
            return
        provider = (state.provider or '推理中').replace('ExecutionProvider', '')
        self.eye_hint.setText('眼动 · {} · {:.1f} fps · {:.0f} ms'.format(
            provider, state.fps, state.last_ms))
        self.eye_hint.setToolTip('眼动分析：瞳孔直径、眨眼频率、眼睑开合\n'
                                 '后端 {} · 数据写入会话库 eye_data 表'.format(state.provider))

    # ------------------------------------------------------------- 刷新
    def _refresh_preview(self) -> None:
        import cv2
        import numpy as np

        service = self.window_ref.camera_service
        if service is None:
            return
        latest = service.latest_frame()
        if latest is None:
            self._show_opening(service)
            return
        jpeg, index, stamp = latest
        frame = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            return
        # 打哈欠检测的人脸框直接画在原帧上（坐标不用换算，比画在缩放后的 pixmap 上简单）
        self._draw_faces(frame)
        rgb = np.ascontiguousarray(frame[:, :, ::-1])
        height, width, _ = rgb.shape
        image = QImage(rgb.data, width, height, 3 * width, QImage.Format_RGB888).copy()
        self.preview.setPixmap(QPixmap.fromImage(image).scaled(
            max(64, self.preview.width() - 4), max(64, self.preview.height() - 4),
            Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self.frame_label.setText('帧 #{:<7d}  {}  {}×{}'.format(index, stamp, width, height))

        # 眼动指标：预览是 33ms 一次，指标 5Hz 足够（瞳孔是慢变量）
        now = time.time()
        if now - getattr(self, '_eye_last_ui', 0.0) >= 0.2:
            self._eye_last_ui = now
            self._refresh_eye()

    def _show_opening(self, service) -> None:
        """还没拿到第一帧：说清楚是在打开、超时了、还是直接失败。

        4K 那台在 DSHOW 下首帧要 6 秒左右，之前界面一直停在「采集中」+ 黑屏，
        看起来就是"选了设备没反应"。这里按耗时和采集线程给的错误分开报。
        """
        stats = {}
        try:
            stats = service.capture.stats()
        except Exception:                             # noqa: BLE001
            pass
        error = str(stats.get('error') or '')
        waited = time.monotonic() - float(getattr(self, '_open_at', time.monotonic()))
        if error:
            self.status_pill.setText('打开失败')
            self.frame_label.setText('打开失败：{}（可换一台设备再试）'.format(error))
            return
        deadline = float(getattr(self, '_open_deadline', 0.0) or 0.0)
        if deadline and time.monotonic() > deadline:
            self.status_pill.setText('无画面')
            self.frame_label.setText(
                '等了 {:.0f} 秒仍没有画面：确认这台摄像头没被别的程序占着，'
                '或换一台设备试试'.format(waited))
            return
        self.status_pill.setText('正在打开…')
        self.frame_label.setText(
            '正在打开摄像头（index {}，已等 {:.0f} 秒；4K 设备首帧约 5~8 秒）…'.format(
                self._selected_index(), waited))

    def _draw_faces(self, frame) -> None:
        """把推理线程给的人脸框叠到画面上：张嘴标红、闭合标绿。"""
        import cv2

        state = self.window_ref.yawn_state
        if state is None:
            return
        snapshot = state.snapshot()
        if not snapshot.faces:
            return
        threshold = snapshot.threshold or 0.5
        for face in snapshot.faces:
            x1, y1, x2, y2, prob = face
            if prob < 0:
                # -1 = 有脸但嘴拍不到（低头/侧脸/太远）。不打印负概率，
                # 用橙色框 + HIDDEN 标明"这一帧没有判据"。英文避免 cv2 中文乱码。
                color = (0, 165, 255)                                    # BGR 橙
                cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
                cv2.putText(frame, 'HIDDEN', (x1 + 4, max(14, y1 - 6)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2, cv2.LINE_AA)
                continue
            color = (0, 0, 235) if prob >= threshold else (0, 200, 80)   # BGR
            cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
            # 概率是纯数字，用 cv2 画不会遇到中文乱码；状态文案由指标块显示
            cv2.putText(frame, '{:.2f}'.format(prob), (x1 + 4, max(14, y1 - 6)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2, cv2.LINE_AA)

    def on_tick(self, snapshot: Dict[str, Any]) -> None:
        self._refresh_yawn_tiles()
        service = self.window_ref.camera_service
        if service is None:
            return
        stats = service.stats()
        # 设置卡里只留一行录像（索引库路径对现场没用，「打开数据库目录」能直达）。
        # 完整路径放 tooltip，避免 300px 宽里折成三行。
        video = stats.get('video_path') or ''
        if video:
            self.db_label.setText('录像  ' + os.path.basename(os.path.dirname(video)))
            self.db_label.setToolTip(video)
        else:
            self.db_label.setText('录像  （未开启）')
            self.db_label.setToolTip('')
        if stats.get('error'):
            self.status_pill.setText(stats['error'])
        elif service.running and stats['frames'] > 0:
            # frames == 0 时别抢 pill：首帧还没到，_refresh_preview 会显示
            # 「正在打开…（已等 N 秒）」/「无画面」，这里覆盖会来回闪
            # 不显示帧数：现场只看"在不在采"，具体帧数在预览下方那行
            self.status_pill.setText('采集中')
        # 按钮状态跟实际采集状态同步（由「设备准备」启动时也能看到"停止采集"）
        running = service.running
        want_text = '停止采集' if running else '开始采集'
        want_name = 'Danger' if running else 'Primary'
        if self.start_button.text() != want_text:
            self.start_button.setText(want_text)
            self.start_button.setObjectName(want_name)
            self.start_button.setStyle(self.start_button.style())

    def _refresh_yawn_tiles(self) -> None:
        """把推理线程的快照刷到两个指标块与提示行上。"""
        state = self.window_ref.yawn_state
        if state is None:
            return
        snapshot = state.snapshot()

        colors = {
            'no_face': theme.PALETTE['text_dim'],
            'normal': theme.PALETTE['green'],
            'open': theme.PALETTE['amber'],
            'yawning': theme.PALETTE['red'],
            # 低头：人还在、但嘴拍不到，用橙色区别于"未检测到人脸"的灰
            'mouth_hidden': theme.PALETTE['amber'],
        }
        fatigue_colors = {
            'normal': theme.PALETTE['green'],
            'mild': theme.PALETTE['amber'],
            'severe': theme.PALETTE['red'],
        }

        if snapshot.error:
            self.tile_yawn_prob.set_value('—', note=snapshot.error[:48],
                                          accent=theme.PALETTE['red'])
            return

        if snapshot.loading:
            self.tile_yawn_prob.set_value('—', note='模型加载中…',
                                          accent=theme.PALETTE['text_dim'])
            return

        if not snapshot.running:
            self.tile_yawn_prob.set_value('—', note='未运行',
                                          accent=theme.PALETTE['text_dim'])
            return

        self.tile_yawn.set_value(str(snapshot.yawn_count),
                                 accent=fatigue_colors.get(snapshot.fatigue,
                                                           theme.PALETTE['red']))
        # 注释里不写 fps/ms（用户要求）：这两项是检测开销，现场看数值就够，
        # 有需要悬停看。注释只留"为什么这一格没有数"这类信息。
        parts = []
        if snapshot.state == 'mouth_hidden':
            # 这一帧没有张口概率，别显示 -1.00 / 0.00 误导人
            prob_text = '—'
            parts.append('嘴不可见')
            if snapshot.gate_reason and snapshot.gate_reason != 'low_conf':
                parts.append(str(snapshot.gate_reason))
        else:
            prob_text = '{:.2f}'.format(snapshot.prob)
        if snapshot.hidden_ratio >= 0.01:
            parts.append('低头 {:.0f}%'.format(snapshot.hidden_ratio * 100))
        if snapshot.state == 'no_face':
            parts.append('无人脸')
        detail = ' · '.join(parts)
        # 指标块只有 ~140px 宽，注释要短；模型名/后端/帧率/耗时放 tooltip
        self.tile_yawn_prob.setToolTip(
            '打哈欠检测 · 后端 {} · {:.1f} fps · {:.0f} ms\n'
            '只识别画面中间那一个人；阈值与时长在 config.ini 的 [vision] 段'.format(
                snapshot.backend or '推理中', snapshot.fps, snapshot.latency_ms))
        self.tile_yawn_prob.set_value(
            prob_text, note=detail,
            accent=colors.get(snapshot.state, theme.PALETTE['text_dim']))


class MonitorWindow(QMainWindow):
    """主窗口。"""

    def __init__(self, buffers: LiveBuffers, session_info: Optional[Dict[str, Any]] = None,
                 writer=None, status: Optional[DeviceStatus] = None,
                 ble_start=None, ble_stop=None, config=None):
        super().__init__()
        self.buffers = buffers
        self.session_info = session_info or {}
        self.writer = writer
        self.replay: Optional[ReplayPlayer] = None
        # 回放时的视频轨（mp4）；老库没有视频则为 None，走 camera_frames
        self.video_track = None
        self.camera_service: Optional[CameraService] = None
        self.camera_factory = None                    # 测试/自检可注入假摄像头
        self.camera_config: Dict[str, Any] = {}
        # 用户在摄像头页选过的设备（index 或名字）。None = 还没选过，按 config.ini。
        # 放在窗口上是为了让「设备准备页 / 重启采集 / 命令行」都走同一个选择。
        self.camera_index_choice: Optional[int] = None
        self.camera_name_choice: str = ''
        try:
            from devices.camera_devices import load_choice
            _choice = load_choice()
            if _choice:
                self.camera_index_choice = int(_choice.get('index', 0) or 0)
                self.camera_name_choice = str(_choice.get('name') or '')
        except Exception:                             # noqa: BLE001 - 读不到就用配置值
            pass
        self.status = status or DeviceStatus()
        self.ble_start = ble_start
        self.ble_stop = ble_stop
        # 打哈欠检测：配置 + 后台线程 + 状态快照（线程写、界面读）
        self.cfg = config
        self.yawn_state: Optional[YawnState] = None
        self.yawn_monitor: Optional[YawnMonitor] = None
        # 用户的意图（勾选框状态）。None = 还没表过态，按 config 的默认值走。
        # 放在窗口上而不是页面上，是为了让「不论从哪个入口启动摄像头」都能据此
        # 决定要不要自动拉起推理线程（设备准备页、命令行、脚本都会调 start_camera）。
        self.yawn_wanted: Optional[bool] = None
        # 眼动分析（瞳孔直径 / 眨眼频率 / 眼睑开合）：与哈欠同一套线程模式，
        # 但算法来自 eye_tool（SCRFD + MediaPipe FaceMesh 虹膜锚定）
        self.eye_state = EyeSnapshot()
        self.eye_worker: Optional[EyeWorker] = None
        # 跨启停复用的眼动管线（见 stop_eye_worker 的说明）
        self._eye_pipe = None
        self.eye_wanted: Optional[bool] = None
        # 回放页「进入分析」时把「哪个库、哪一段」放这里，分析页自己去取
        self.review_selection: Optional[Dict[str, Any]] = None
        self.setWindowTitle('蓝牙生理数据采集 · 实时监测')
        self.resize(*fit_window_size(1520, 940))
        self.setStyleSheet(theme.QSS)

        root = QWidget()
        root.setObjectName('AppRoot')
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 页面注册：按启动时勾选的设备决定建哪些页（没勾的设备页根本不存在）
        selected = set(self.session_info.get('devices') or ALL_DEVICES)
        # 只有这几台会真正产出数据；只勾了预留设备时，采集段允许直接跳过
        self.data_devices = [key for key in selected if key in DATA_DEVICES]
        self.page_specs: List[tuple] = []
        self.pages: List[BasePage] = []
        self.page_stage: Dict[int, int] = {}
        for key, title, section, cls_name, need in PAGE_SPECS:
            if need and need not in selected:
                continue
            page = globals()[cls_name](self)
            self.pages.append(page)
            self.page_specs.append((key, title, section, cls_name, need))
            self.page_stage[id(page)] = stage_of_key(key)

        layout.addWidget(self._build_header())
        layout.addWidget(self._build_stage_bar())

        # 三段整屏：采集段是标签页容器，②③ 各是一个页面
        self.stage_stack = QStackedWidget()
        self.stage_stack.addWidget(self._build_acquisition_stage())
        self.status_page = self._page_by_class('StatusPage')
        self.playback_page = self._page_by_class('PlaybackPage')
        self.analysis_page = self._page_by_class('AnalysisPage')
        # 顺序必须与 STAGE_SPECS 一致：采集 / 选段 / 观看 / 分析
        for page in (self.status_page, self.playback_page, self.analysis_page):
            self.stage_stack.addWidget(page or QWidget())
        layout.addWidget(self.stage_stack, 1)

        layout.addWidget(self._build_wizard_bar())
        layout.addWidget(self._build_status())

        # 门控状态：stage=当前段，max_stage=已解锁到的最远段
        self.stage = 0
        self.max_stage = 0
        self.stage_done: Dict[int, bool] = {0: False, 1: False, 2: False}
        self.review_only = bool(self.session_info.get('review_only'))
        self._acq_base: Dict[str, int] = {}
        self._acq_attempted = False
        if self.review_only:                       # 回看模式：跳过采集段
            self.stage_done[0] = True
            self.max_stage = 1
        self.goto_stage(1 if self.review_only else 0, force=True)

        self._prev_counters: Dict[str, int] = {}
        self.last_rates: Dict[str, float] = {}
        self._last_tick = time.monotonic()
        self.data_timer = QTimer(self)
        self.data_timer.timeout.connect(self._on_data)
        self.data_timer.start(40)
        self.tick_timer = QTimer(self)
        self.tick_timer.timeout.connect(self._on_tick)
        self.tick_timer.start(1000)
        self.clock_timer = QTimer(self)
        self.clock_timer.timeout.connect(self._update_clock)
        self.clock_timer.start(1000)
        self._update_clock()

    # ------------------------------------------------------------- 布局
    def _page_by_class(self, name: str):
        for page in self.pages:
            if type(page).__name__ == name:
                return page
        return None

    def _build_stage_bar(self) -> QWidget:
        """顶部阶段条：① 采集 ─ ② 回放与选段 ─ ③ 数据分析。

        未解锁的阶段显示成灰色锁态，点了进不去；已完成的打勾。
        """
        bar = QFrame()
        bar.setObjectName('StageBar')
        bar.setFixedHeight(theme.scaled(46))
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 0, 16, 0)
        layout.setSpacing(6)
        self.stage_chips: List[QPushButton] = []
        for index, (name, _hint) in enumerate(STAGE_SPECS):
            chip = QPushButton('{}  {}'.format(index + 1, name))
            chip.setObjectName('StageChip')
            chip.setCheckable(True)
            chip.setCursor(Qt.PointingHandCursor)
            chip.clicked.connect(lambda _checked=False, i=index: self.goto_stage(i))
            layout.addWidget(chip)
            self.stage_chips.append(chip)
            if index < len(STAGE_SPECS) - 1:
                arrow = label('→', 'StageArrow')
                layout.addWidget(arrow)
        layout.addStretch(1)
        self.stage_pill = pill('第 1 / 3 步')
        layout.addWidget(self.stage_pill)
        return bar

    def _build_acquisition_stage(self) -> QWidget:
        """采集段：一个标签页容器，设备准备 + 各设备页 + 实时结果。"""
        self.acq_tabs = QTabWidget()
        self.acq_tabs.setObjectName('AcqTabs')
        self.acq_tabs.setDocumentMode(True)
        for page in self.pages:
            if self.page_stage.get(id(page)) != 0:
                continue
            self.acq_tabs.addTab(page, page.title)
        if self.acq_tabs.count() == 0:
            # 一个设备都没勾：给个明确的空态，而不是白屏
            empty = QWidget()
            box = QVBoxLayout(empty)
            box.addStretch(1)
            tip = label('启动时没有选择任何测量工具', 'PageDesc')
            tip.setAlignment(Qt.AlignCenter)
            box.addWidget(tip)
            box.addStretch(1)
            self.acq_tabs.addTab(empty, '采集')
        return self.acq_tabs

    def _build_wizard_bar(self) -> QWidget:
        """底部向导条：上一步 / 当前阶段提示 / 下一步。"""
        bar = QFrame()
        bar.setObjectName('WizardBar')
        bar.setFixedHeight(theme.scaled(54))
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 0, 16, 0)
        layout.setSpacing(10)
        self.prev_button = QPushButton('上一步')
        self.prev_button.setMinimumWidth(96)
        self.prev_button.clicked.connect(self.goto_prev)
        layout.addWidget(self.prev_button)
        self.stage_hint = label('', 'CardHint')
        layout.addWidget(self.stage_hint, 1)
        self.next_button = QPushButton('下一步')
        self.next_button.setObjectName('Primary')
        self.next_button.setMinimumWidth(150)
        self.next_button.clicked.connect(self.goto_next)
        layout.addWidget(self.next_button)
        return bar

    def _build_header(self) -> QWidget:
        header = QFrame()
        header.setObjectName('HeaderBar')
        header.setFixedHeight(theme.scaled(56))
        layout = QHBoxLayout(header)
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(10)
        box = QVBoxLayout()
        box.setSpacing(0)
        self.header_title = label('心电', 'HeaderTitle')
        self.header_sub = label('', 'HeaderSub')
        box.addWidget(self.header_title)
        box.addWidget(self.header_sub)
        layout.addLayout(box)
        layout.addStretch(1)
        self.header_start_button = QPushButton('开始采集')
        self.header_start_button.setObjectName('Primary')
        self.header_start_button.setMinimumWidth(96)
        self.header_start_button.clicked.connect(self.connect_devices)
        layout.addWidget(self.header_start_button)
        # 换人不重启：只换会话目录与库，设备连接和摄像头流都不动
        self.switch_button = QPushButton('切换会话')
        self.switch_button.setMinimumWidth(96)
        self.switch_button.setToolTip(
            '换人 / 换任务：不重启程序、不断开设备与摄像头，\n'
            '只把数据写到新的会话目录和新库。\n'
            '当前会话会正常收尾（提交、回填汇总、关库）。')
        self.switch_button.clicked.connect(self.prompt_switch_session)
        layout.addWidget(self.switch_button)
        self.stop_button = QPushButton('结束采集')
        self.stop_button.setObjectName('Danger')
        self.stop_button.setMinimumWidth(96)
        self.stop_button.clicked.connect(self.stop_acquisition)
        layout.addWidget(self.stop_button)
        self.source_pill = pill(self.session_info.get('source', '实时采集'))
        layout.addWidget(self.source_pill)
        self.clock_pill = pill('--:--:--')
        layout.addWidget(self.clock_pill)
        return header

    def _build_status(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName('StatusBar')
        bar.setFixedHeight(theme.scaled(26))
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(8)
        self.status_dot = dot(theme.PALETTE['text_faint'])
        layout.addWidget(self.status_dot)
        self.status_text = label('就绪', 'BrandSub')
        layout.addWidget(self.status_text)
        layout.addStretch(1)
        self.status_right = label('', 'BrandSub')
        layout.addWidget(self.status_right)
        self._refresh_session_info()
        return bar

    def _refresh_session_info(self) -> None:
        """底部右侧那串「库路径 | 被试 | 总线」。切换会话后要重刷。"""
        info = self.session_info
        parts = [info.get('db_path', '')]
        if info.get('subject'):
            parts.append('被试 ' + info['subject'])
        if info.get('server'):
            parts.append('总线 ' + info['server'])
        text = '  |  '.join(p for p in parts if p)
        self.status_right.setText(text)
        self.status_right.setToolTip(text)

    # ------------------------------------------------------------- 阶段门控
    def page_index(self, name: str) -> int:
        """按类名找页面下标；找不到返回 -1。"""
        for index, page in enumerate(self.pages):
            if type(page).__name__ == name:
                return index
        return -1

    def can_enter(self, stage: int) -> bool:
        """能不能进这一段：已解锁的都能进；回看模式下采集段永远进不去。"""
        if stage < 0 or stage >= len(STAGE_SPECS):
            return False
        if self.review_only and stage == 0:
            return False
        return stage <= self.max_stage or stage == self.stage

    def goto_stage(self, stage: int, force: bool = False) -> bool:
        """切换阶段的唯一入口。未解锁时返回 False，不改任何界面。"""
        if not force and not self.can_enter(stage):
            self._flash_stage_denied(stage)
            return False
        self.stage = stage
        self.stage_stack.setCurrentIndex(stage)
        if stage == 1 and self.status_page is not None:
            # 新录的会话库要刷新一次下拉，否则刚采完的数据看不见。
            # 包一层 try：某个库损坏/被占用时，不能把"切阶段"这件事一起带崩。
            refresh = (getattr(self.status_page, '_reload_sessions', None)
                       or getattr(self.status_page, '_refresh_sessions', None))
            if callable(refresh):
                try:
                    refresh()
                except Exception as exc:              # noqa: BLE001
                    print('[阶段] 刷新会话列表失败：{}'.format(exc), flush=True)
        page = self.stage_stack.widget(stage)
        hook = getattr(page, 'on_show', None)
        if callable(hook):
            hook()
        self._sync_stage_ui()
        return True

    def goto_next(self) -> None:
        """「下一步」：当前段的事没做完就原地不动并提示原因。"""
        stage = self.stage
        if stage == 0:
            self.stop_acquisition()          # 内部会判数据、解锁并前进
            return
        if stage == 1:
            if self.status_page is not None and hasattr(self.status_page, 'confirm_selection'):
                self.status_page.confirm_selection()
            return
        if stage == 2:
            self.goto_analysis()
            return
        if stage == 3:
            self._finish_flow()
            return

    def goto_analysis(self) -> None:
        """从「回放观看」进入「数据分析」：把选区交给分析页并解锁。"""
        page = getattr(self, 'analysis_page', None)
        if page is not None and hasattr(page, 'adopt_selection'):
            page.adopt_selection()
        self.mark_stage_done(2)
        self.goto_stage(3)

    def goto_prev(self) -> None:
        if self.stage > 0 and self.can_enter(self.stage - 1):
            self.goto_stage(self.stage - 1)

    def mark_stage_done(self, stage: int) -> None:
        """标记某段完成，并解锁下一段。"""
        self.stage_done[stage] = True
        self.max_stage = max(self.max_stage, min(stage + 1, len(STAGE_SPECS) - 1))
        self._sync_stage_ui()

    def invalidate_from(self, stage: int) -> None:
        """重新开始采集时把后面几段的完成状态收回。"""
        for index in range(stage, len(STAGE_SPECS)):
            self.stage_done[index] = False
        self.max_stage = min(self.max_stage, stage)
        self._sync_stage_ui()

    def _flash_stage_denied(self, stage: int) -> None:
        hints = {
            0: '回看模式下不进入采集',
            1: '先完成采集（结束采集并有数据）才能进入回放',
            2: '先在回放页选定一段区间并点「下一步」',
        }
        self.stage_hint.setText(hints.get(stage, '这一步还没解锁'))
        self.stage_hint.setStyleSheet('color: #C00000;')

    def _sync_stage_ui(self) -> None:
        """按当前阶段刷新：阶段条勾选/锁态、向导条按钮、header 按钮显隐。"""
        for index, chip in enumerate(getattr(self, 'stage_chips', [])):
            done = self.stage_done.get(index, False)
            locked = not self.can_enter(index)
            label_text = '{}  {}'.format(index + 1, STAGE_SPECS[index][0])
            if done:
                label_text = '✓ ' + label_text
            chip.setText(label_text)
            chip.setEnabled(not locked)
            chip.setChecked(index == self.stage)

        name, hint = STAGE_SPECS[self.stage]
        self.header_title.setText(name)
        self.header_sub.setText(hint)
        self.header_sub.setVisible(bool(hint))
        if hasattr(self, 'stage_pill'):
            self.stage_pill.setText('第 {} / {} 步'.format(self.stage + 1, len(STAGE_SPECS)))

        in_acq = self.stage == 0
        if hasattr(self, 'header_start_button'):
            self.header_start_button.setVisible(in_acq)
            self.stop_button.setVisible(in_acq)
            # 切换会话只在采集段露出：回放/分析段点它没有意义
            if hasattr(self, 'switch_button'):
                self.switch_button.setVisible(in_acq and not self.review_only)

        self.prev_button.setEnabled(self.stage > 0 and self.can_enter(self.stage - 1))
        self.stage_hint.setStyleSheet('')
        if self.stage == 0:
            if self.data_devices:
                self.stage_hint.setText('连好设备后点「开始采集」；采完点「结束采集并继续」')
                self.next_button.setText('结束采集并继续')
            else:
                self.stage_hint.setText('所选设备都是预留设备（无数据源），可直接跳过采集')
                self.next_button.setText('跳过采集并继续')
            self.next_button.setEnabled(True)
        elif self.stage == 1:
            self.stage_hint.setText('选人员 → 选任务 → 拖出区间（或点「自动选区」）→ 进入回放')
            self.next_button.setText('进入回放观看')
            self.next_button.setEnabled(True)
        elif self.stage == 2:
            self.stage_hint.setText('画面会自动播放选中的片段；看完点下一步')
            self.next_button.setText('下一步：数据分析')
            self.next_button.setEnabled(True)
        else:
            self.stage_hint.setText('选好模型后点「特征提取」；跑完即可完成')
            self.next_button.setText('完成')
            self.next_button.setEnabled(self.stage_done.get(3, False))

    def switch_page(self, index: int) -> None:
        """兼容层：旧的「按扁平下标切页」调用仍可用（截图工具、回看分支在用）。

        采集段的页面会顺带切到对应标签，避免"切了阶段但标签没变"。
        """
        if index < 0 or index >= len(self.pages):
            return
        page = self.pages[index]
        stage = self.page_stage.get(id(page), 0)
        self.goto_stage(stage, force=True)
        if stage == 0 and hasattr(self, 'acq_tabs'):
            self.acq_tabs.setCurrentWidget(page)

    def start_replay(self, path: str, speed: float = 1.0,
                     include: Optional[List[str]] = None,
                     time_range: Optional[Tuple[float, float]] = None) -> int:
        """载入并回放。

        `include` 指定只回放哪几路数据（见 ui/replay.py 的 REPLAY_SOURCES）；
        `time_range` 给定时只放这一段（回放观看页用它播选定片段）。
        """
        self.stop_replay()
        packets = load_packets(path, include=include, time_range=time_range)
        self.replay = ReplayPlayer(packets, self.buffers, speed=speed)
        self.replay.start()
        # 回放画面：新库不存逐帧 JPEG，只能放 mp4；老库仍有 camera_frames 走原路。
        # 这里挂着轨，由回放页的定时器按当前播放时间取帧。
        self.video_track = None
        try:
            from ui.replay import VideoTrack, find_session_video
            info = find_session_video(path)
            if info:
                self.video_track = VideoTrack(info['path'], info['start'], info['fps'])
                print('[回放] 视频 {} · {:.1f} fps{}'.format(
                    os.path.basename(info['path']), info['fps'],
                    '' if not info.get('span') else
                    '（真实帧率，漂移已校正 {:.1f}s）'.format(-info.get('drift', 0.0))),
                    flush=True)
        except Exception as exc:                          # noqa: BLE001
            print('[回放] 视频不可用：{}'.format(exc), flush=True)
        page = getattr(self, 'status_page', None)
        if page is not None and hasattr(page, 'sync_session'):
            page.sync_session(path)
        self.session_info['source'] = f'回放 {os.path.basename(path)}'
        self.source_pill.setText(self.session_info['source'])
        self.status_right.setText(path)
        return len(packets)

    def stop_replay(self) -> None:
        if self.replay is not None:
            self.replay.stop()
            self.replay = None
        track = getattr(self, 'video_track', None)
        if track is not None:
            track.close()
            self.video_track = None

    # ------------------------------------------------------------- 摄像头
    def default_camera_config(self) -> Dict[str, Any]:
        """摄像头默认参数，全部来自 config.ini 的 [camera] 节。

        默认 15fps 而不是 30fps：哈欠检测本身只有 6~7Hz，帧率翻倍只会让
        会话库里的 JPEG 翻倍（一场 100 分钟从 4 GB 涨到 8 GB）。

        index 优先用「摄像头页选过的那台」（存在 data/camera_prefs.json），
        没选过才退回 config.ini 的 [camera] index —— 插拔 USB 后序号会漂，
        用户选一次就该一直用那台。
        """
        index = self.camera_index_choice
        if index is None:
            index = int(getattr(self.cfg, 'camera_index', 0))
        width = int(getattr(self.cfg, 'camera_width', 1280))
        height = int(getattr(self.cfg, 'camera_height', 720))
        # 分辨率跟着设备走：config 里写的是"首选档"，这台设备支持不了就换成
        # 最接近的可用档（换摄像头后不会因为写死的 720p/4K 直接打不开）。
        try:
            from devices.camera_devices import best_size_for, load_choice
            name = self.camera_name_choice or (load_choice() or {}).get('name') or ''
            width, height = best_size_for(str(name), (width, height))
        except Exception:                             # noqa: BLE001
            pass
        # 采集走 ffmpeg 优先（auto）：它能绕开"驱动声明的低帧率"，
        # OpenCV 只做兜底。见 devices/camera_receiver.FfmpegJpegSource 的注释。
        if not name:
            try:
                from devices.camera_devices import list_cameras
                items = list_cameras()
                name = next((str(i.get('name') or '') for i in items
                             if int(i.get('index', -1)) == int(index)), '')
            except Exception:                         # noqa: BLE001
                name = ''
        return {'index': int(index),
                'name': str(name),
                'pipe': 'auto',
                'width': int(width),
                'height': int(height),
                'fps': float(getattr(self.cfg, 'camera_fps', 30.0)),
                'quality': int(getattr(self.cfg, 'camera_quality', 80)),
                'save_frames': bool(getattr(self.cfg, 'camera_save_frames', True)),
                'save_video': bool(getattr(self.cfg, 'camera_save_video', True)),
                'backend': 'dshow', 'camera': 'usb0'}

    def start_camera(self, config: Optional[Dict[str, Any]] = None) -> str:
        """启动 USB 摄像头采集（帧按目标帧率入库）。"""
        if self.camera_service is not None and self.camera_service.running:
            return self.camera_service.db_path
        self.camera_config = dict(config or self.default_camera_config())
        # 帧和 BLE 传感器数据写进同一个会话库（camera_frames 表），不再另建 camera_*.db
        session_db = self.session_info.get('db_path') or None
        self.camera_service = CameraService(self.camera_config, db_path=session_db,
                                            capture_factory=self.camera_factory)
        db_path = self.camera_service.start()
        # 摄像头一起来就按需拉起打哈欠检测（默认开启）。
        # 这样不管是从摄像头页点「开始采集」、还是设备准备页/命令行启动，行为一致；
        # 用户主动取消过勾选（yawn_wanted=False）就不会被重新拉起来。
        wanted = self.yawn_wanted
        if wanted is None:
            wanted = bool(getattr(self.cfg, 'vision_enabled', True))
        if wanted:
            self.start_yawn_monitor()
        # 眼动分析不设开关：摄像头一起来就跑（用户明确要求去掉勾选框）
        self.start_eye_worker()
        return db_path

    def stop_camera(self) -> None:
        if self.camera_service is not None:
            # 先停推理（它们都在读 camera_service.latest_frame），再停采集
            self.stop_yawn_monitor()
            self.stop_eye_worker()
            self.camera_service.stop()
            self.camera_service = None

    # ------------------------------------------------------------- 打哈欠检测
    def _storage(self):
        """当前会话的 SensorDB（没连会话库时返回 None）。"""
        return getattr(getattr(self.writer, 'recorder', None), 'storage', None)

    def _write_yawn_event(self, event: Dict[str, Any]) -> None:
        """把一次哈欠写进当前会话库，供事后分析用。

        走 SensorWriter 队列：推理线程只管判定，数据库写入由单线程串行执行，
        不会因为 SQLite 提交把推理卡住，也不会和其它采集写入抢锁。
        """
        storage = self._storage()
        if storage is None:
            return
        payload = json.dumps(event, ensure_ascii=False)
        stamp = datetime.fromtimestamp(float(event['time'])).strftime(
            '%Y-%m-%d %H:%M:%S.%f')
        try:
            self.writer.submit(lambda: storage.insert('yawn_events', payload, stamp))
        except Exception:                             # noqa: BLE001 - 写不进去也不能影响检测
            pass

    def _write_vision_frame(self, record: Dict[str, Any]) -> None:
        """把每秒一条的视觉汇总写进 vision_frames 表。

        存的是每秒聚合值而不是逐帧：一小时 3600 行、约 1 MB，
        但足以还原"什么时候有脸、嘴张多大、判到哪一档疲劳"。
        逐帧的原始判定在库里没有意义（帧本身就在 camera_frames）。
        """
        storage = self._storage()
        if storage is None:
            return
        payload = json.dumps(record, ensure_ascii=False)
        stamp = datetime.fromtimestamp(float(record['time'])).strftime(
            '%Y-%m-%d %H:%M:%S.%f')
        try:
            self.writer.submit(lambda: storage.insert('vision_frames', payload, stamp))
        except Exception:                             # noqa: BLE001
            pass

    def start_yawn_monitor(self) -> bool:
        """启动打哈欠推理线程。摄像头没开、或配置没启用时返回 False。"""
        if self.yawn_monitor is not None and self.yawn_monitor.is_alive():
            return True
        if self.camera_service is None:
            return False

        cfg = self.cfg
        if cfg is None:
            try:
                from core.config import Config
                cfg = Config.load()
            except Exception:                             # noqa: BLE001
                cfg = None

        self.yawn_state = self.yawn_state or YawnState()
        self.yawn_state.reset()
        # providers 由 [vision] device 决定：device=cpu 就只给 CPU，
        # 换成 cuda 时装了 CUDA 运行时的机器会自动走 GPU，代码不用改。
        providers = None
        if cfg is not None and hasattr(cfg, 'vision_providers'):
            try:
                providers = cfg.vision_providers()
            except Exception:                             # noqa: BLE001
                providers = None
        monitor = YawnMonitor(
            self.camera_service,
            self.yawn_state,
            interval=getattr(cfg, 'vision_interval', 0.15),
            threshold=getattr(cfg, 'vision_threshold', 0.5),
            yawn_min_sec=getattr(cfg, 'vision_yawn_min_sec', 1.5),
            cooldown_sec=getattr(cfg, 'vision_cooldown_sec', 5.0),
            dip_grace_sec=getattr(cfg, 'vision_dip_grace', 0.3),
            face_backend=getattr(cfg, 'vision_backend', 'auto'),
            face_detector=getattr(cfg, 'vision_face_detector', 'scrfd'),
            face_conf=getattr(cfg, 'vision_face_conf', 0.35),
            center_band=getattr(cfg, 'vision_center_band', 0.25),
            gate_enabled=getattr(cfg, 'vision_gate', True),
            kp_conf=getattr(cfg, 'vision_kp_conf', 0.5),
            mouth_low_ratio=getattr(cfg, 'vision_mouth_low', 0.95),
            mouth_crop=bool(getattr(cfg, 'vision_mouth_crop', False)),
            providers=providers,
            gpu_fallback=bool(getattr(cfg, 'vision_gpu_fallback', True)),
            on_event=self._write_yawn_event,
            on_frame=self._write_vision_frame,
        )
        self.yawn_monitor = monitor
        monitor.start()
        return True

    def stop_yawn_monitor(self) -> None:
        monitor, self.yawn_monitor = self.yawn_monitor, None
        if monitor is not None:
            monitor.stop()
        if self.yawn_state is not None:
            self.yawn_state.update(running=False, loading=False, faces=[], fps=0.0,
                                   state='no_face', state_text='未启动')

    def set_yawn_enabled(self, enabled: bool) -> bool:
        """界面勾选框的入口。返回是否真的处于启用状态。"""
        if enabled:
            return self.start_yawn_monitor()
        self.stop_yawn_monitor()
        return False

    # ------------------------------------------------------------- 眼动分析
    def _write_eye_sample(self, payload: Dict[str, Any], ts: str) -> None:
        """眼动样本入库。

        走 SensorWriter 队列的原因和哈欠事件一样：数据库写入由单线程串行执行。
        直接在推理线程里 insert 会跟摄像头写索引线程抢同一个 SQLite，
        实测报 "database is locked"。
        """
        storage = self._storage()
        if storage is None:
            return
        self.writer.submit(lambda: storage.insert('eye_data', payload, ts))

    def start_eye_worker(self) -> bool:
        """启动眼动推理线程。摄像头没开时返回 False。"""
        if self.eye_worker is not None and self.eye_worker.is_alive():
            return True
        if self.camera_service is None:
            return False

        cfg = self.cfg
        self.eye_state = EyeSnapshot(loading=True)
        # 固定 auto：eye_tool 的 pick_providers 会优先 CUDA。不能跟着
        # [vision] device 走——那个是哈欠检测的 torch 设置（现场配成 cpu），
        # 拿它来决定眼动会让 4060 白闲着，720p 下单帧要慢好几倍。
        # interval=0.01：只做"有没有新帧"的轻量检查，不限制处理速率。
        # 实测算法 13.2 ms/帧（720p，76 fps 上限），帧源 30 fps 时占用约 40%，
        # 之前设 0.05（20Hz）反而成了瓶颈——眨眼只有 100~400 ms，
        # 20Hz 时 100 ms 的眨眼只落 2 帧，容易漏。
        # pipe=上一场留下的管线：只 reset 状态，不重建模型。重建一次会让
        # onnxruntime/CUDA 留下 16 个线程和 17 MB，gc 回收不掉（见 stop_eye_worker）。
        worker = EyeWorker(self.camera_service, sink=self._write_eye_sample,
                           interval=0.01, provider='auto',
                           pipe=getattr(self, '_eye_pipe', None))
        self.eye_worker = worker
        worker.start()
        print('[眼动] 推理线程已启动', flush=True)
        return True

    def stop_eye_worker(self) -> None:
        worker, self.eye_worker = self.eye_worker, None
        if worker is not None:
            worker.stop()
            # 把管线留下来给下一次复用。销毁重建会让 onnxruntime + CUDA
            # 留下线程池（实测每次 +16 线程 / +17 MB，gc 只回收 7 个），
            # 现场一天换几十次人就会累积到几百线程、一两 G 内存。
            if getattr(worker, 'pipe', None) is not None:
                self._eye_pipe = worker.pipe
        self.eye_state = EyeSnapshot()

    def set_eye_enabled(self, enabled: bool) -> bool:
        """界面勾选框的入口。返回是否真的处于启用状态。"""
        if enabled:
            return self.start_eye_worker()
        self.stop_eye_worker()
        return False

    # ------------------------------------------------------------- 设备准备
    def connect_devices(self) -> None:
        """一键连接：启动 BLE 扫描/连接 + 打开摄像头。"""
        self.begin_acquisition()
        self.status.set('camera', 'connecting', '', '正在打开摄像头…')
        if self.ble_start is not None:
            self.status.set('ecg', 'scanning', '', '正在扫描蓝牙…')
            self.status.set('bracelet', 'scanning', '', '正在扫描蓝牙…')
            try:
                self.ble_start()
            except Exception as exc:                  # noqa: BLE001
                self.status.set('ecg', 'error', '', str(exc))
                self.status.set('bracelet', 'error', '', str(exc))
        if self.camera_service is None or not self.camera_service.running:
            try:
                self.start_camera(self.camera_config or self.default_camera_config())
            except Exception as exc:                  # noqa: BLE001
                self.status.set('camera', 'error', '', str(exc))

    # ------------------------------------------------------------- 采集阶段
    def prompt_switch_session(self) -> None:
        """顶栏「切换会话」：弹登录框填新的人员/任务，然后热切换。"""
        from ui.profile import ProfileDialog

        try:
            profile = ProfileDialog.collect(self.cfg, self)
        except Exception as exc:                          # noqa: BLE001
            QtWidgets.QMessageBox.warning(self, '打开不了会话信息', str(exc))
            return
        if profile is None:
            return                                        # 用户取消
        if getattr(profile, 'reviewing', False):
            QtWidgets.QMessageBox.information(
                self, '仅回看模式',
                '「直接查看历史」不采集数据，不需要切换会话。')
            return
        try:
            path = self.switch_session(profile)
        except Exception as exc:                          # noqa: BLE001
            QtWidgets.QMessageBox.warning(self, '切换会话失败', str(exc))
            return
        self.status_text.setText('已切换到新会话')
        QtWidgets.QMessageBox.information(
            self, '已切换会话',
            '新会话：{}\n\n数据库：\n{}\n\n设备与摄像头没有断开，可以继续采集。'.format(
                profile.session_subdir(), path))

    def switch_session(self, profile) -> str:
        """运行中切换到新会话：停写 → flush → 关库 → 新建目录与库 → 恢复写入。

        换人不用重启进程，靠的是**会话与进程解耦**：
          * BLE 接收线程一直接在跑，数据只是往写库队列里塞；真正的换库动作
            提交进同一个队列，排在已入队任务之后，天然串行，不会写串库；
          * 摄像头只换「写到哪个库 / 哪个目录」，CaptureThread 照常出帧，
            换的瞬间不重开设备（DShow 重开要 1~6 秒，换人会掉一段数据）。

        profile 需要有 name / task / started_at / session_subdir()（ui.profile.Profile）。
        """
        if self.writer is None:
            raise RuntimeError('没有写库线程，无法切换会话')
        from core.db_storage import SensorDB

        cfg = self.cfg
        old_storage = self._storage()
        new_storage = SensorDB(
            data_dir=getattr(cfg, 'data_dir', None) or None,
            commit_interval=getattr(cfg, 'commit_interval', 0.5),
            commit_rows=getattr(cfg, 'commit_rows', 2000),
            session_subdir=profile.session_subdir())

        def _swap():
            # 这段在写库线程里执行：它前面所有入库任务都已落地，之后的任务
            # 才会看到新的 storage，因此不会出现"旧库关了还有任务写它"
            try:
                if old_storage is not None:
                    old_storage.commit()
                    old_storage.close()
                self.writer.recorder.storage = new_storage
            except Exception as exc:                      # noqa: BLE001
                print('[会话] 换库失败：{}'.format(exc), flush=True)

        self.writer.submit(_swap)
        if not self.writer.drain():
            print('[会话] 等待写库队列清空超时，继续切换（可能丢少量数据）', flush=True)

        # 摄像头：只换目标，不重开设备
        if self.camera_service is not None and self.camera_service.running:
            try:
                self.camera_service.switch_session(new_storage.db_path)
            except Exception as exc:                      # noqa: BLE001
                print('[会话] 摄像头换库失败：{}'.format(exc), flush=True)

        self.session_info.update({
            'db_path': new_storage.db_path,
            'subject': '{} / {}'.format(profile.name, profile.task),
            'server': '{}:{}'.format(profile.server_host,
                                     getattr(cfg, 'server_port', 0)),
        })
        self.session_info['profile'] = profile
        # 新会话：曲线清空、采集基线重记（否则「这次采到没有」会用上一场的存量）
        self.buffers.reset()
        self.begin_acquisition()
        self.invalidate_from(1)
        self._refresh_session_info()
        print('[会话] 已切换：{} / {}'.format(profile.name, profile.task), flush=True)
        print('[存储] ' + new_storage.db_path, flush=True)
        return new_storage.db_path

    def begin_acquisition(self) -> None:
        """开始一次采集：记录计数器基线，用于结束时判断"这次到底采到没有"。"""
        counters = self.buffers.snapshot()['counters']
        self._acq_base = dict(counters)
        self._acq_attempted = True
        self.invalidate_from(1)          # 新一轮采集，后面几段的完成状态作废
        self.session_info['acq_started_at'] = time.time()

    def acquisition_has_data(self) -> bool:
        """本次采集是否真的产生了数据。

        必须用"差值"：LiveBuffers.reset() 不清计数器，它们是进程级累计值，
        直接看绝对值会把上一次采集的存量当成这次采到的。
        """
        counters = self.buffers.snapshot()['counters']
        base = self._acq_base or {}
        for key in ('ecg_packets', 'bracelet_packets', 'ecg_samples', 'ppg_packets'):
            if counters.get(key, 0) - base.get(key, 0) > 0:
                return True
        if self.camera_service is not None:
            try:
                if self.camera_service.stats().get('written', 0) > 0:
                    return True
            except Exception:                         # noqa: BLE001
                pass
        return False

    def acquisition_summary(self) -> str:
        """这一轮到底采到了什么，用于卡住时给用户看具体数字。"""
        counters = self.buffers.snapshot()['counters']
        base = self._acq_base or {}
        parts = ['心电 {} 包'.format(counters.get('ecg_packets', 0) - base.get('ecg_packets', 0)),
                 '手环 {} 包'.format(counters.get('bracelet_packets', 0)
                                    - base.get('bracelet_packets', 0))]
        if self.camera_service is not None:
            try:
                parts.append('摄像头 {} 帧'.format(
                    self.camera_service.stats().get('written', 0)))
            except Exception:                         # noqa: BLE001
                parts.append('摄像头 统计不可用')
        else:
            parts.append('摄像头 未启动')
        return '，'.join(parts)

    def stop_acquisition(self) -> None:
        """「结束采集并继续」：停设备 → 判有没有数据 → 有才解锁回放段。"""
        if not self.data_devices:
            # 只勾了预留设备（肌电/眼动）：本来就没有数据源，不能把人卡死在这一步
            self.disconnect_devices()
            self.mark_stage_done(0)
            self.goto_stage(1)
            return
        # 必须在断开之前取：stop_camera() 会把 camera_service 置空，
        # 之后就读不到本次写入了多少帧，"有没有数据"会永远判成 False。
        has_data = self.acquisition_has_data()
        detail = self.acquisition_summary()
        device_states = {key: item.get('state')
                         for key, item in self.status.snapshot().items()}
        was_running = bool(
            (self.camera_service is not None and self.camera_service.running)
            or any(state in ('scanning', 'connecting', 'connected', 'lost')
                   for state in device_states.values()))
        self.disconnect_devices()

        if has_data:
            self.mark_stage_done(0)
            self.goto_stage(1)
            return

        # 卡住时用弹窗说清楚"卡在哪、看到了什么"，别再靠底部那行小灰字
        if not was_running and not getattr(self, '_acq_attempted', False):
            reason = ('你还没点过「开始采集」，设备一次都没启动。\n\n'
                      '先点右上角的「开始采集」，等设备连上、录一段，再点这里。')
        else:
            reason = ('设备启动过，但这次一包数据都没解出来：\n'
                      '{}。\n\n'
                      '常见原因：手环/心电贴没连上、摄像头没真正打开、'
                      '或设备连上了但没推数据。\n'
                      '可以先到「设备准备」标签页看一眼各设备的连接状态。'
                      .format(detail))
        self.stage_hint.setText('采集未完成，看弹窗说明')
        self.stage_hint.setStyleSheet('color: #C00000;')
        QMessageBox.warning(self, '还不能进入下一步', reason)

    def _finish_flow(self) -> None:
        QMessageBox.information(self, '流程完成',
                                '采集 → 回放选段 → 数据分析 已全部完成。\n'
                                '结果可用「导出 CSV」保存。')

    def enter_review_mode(self) -> None:
        """启动时选了「直接查看历史」：跳过采集段，直接进回放。"""
        self.review_only = True
        self.stage_done[0] = True
        self.max_stage = max(self.max_stage, 1)
        self.goto_stage(1, force=True)

    def disconnect_devices(self) -> None:
        """断开所有设备并复位状态。"""
        self.stop_camera()
        if self.ble_stop is not None:
            try:
                self.ble_stop()
            except Exception:                         # noqa: BLE001
                pass
        self.status.reset()

    def _on_data(self) -> None:
        snapshot = self.buffers.snapshot()
        snapshot['rates'] = self.last_rates
        for page in self.pages:
            page.on_data(snapshot)

    def _on_tick(self) -> None:
        now = time.monotonic()
        snapshot = self.buffers.snapshot()
        counters = snapshot['counters']
        dt = max(1e-3, now - self._last_tick)
        rates = {}
        if self._prev_counters and dt > 0.05:
            rates = {
                'ecg_samples': (counters['ecg_samples']
                                - self._prev_counters.get('ecg_samples', 0)) / dt,
                'ecg_packets': (counters['ecg_packets']
                                - self._prev_counters.get('ecg_packets', 0)) / dt,
                'ppg_points': (counters['ppg_samples']
                               - self._prev_counters.get('ppg_samples', 0)) / dt,
                'gsr': (counters.get('gsr_samples', 0)
                        - self._prev_counters.get('gsr_samples', 0)) / dt,
            }
        self._prev_counters = dict(counters)
        self._last_tick = now
        snapshot['rates'] = rates
        self.last_rates = rates
        for page in self.pages:
            page.on_tick(snapshot)

        # 摄像头状态同步到设备表（供「设备准备」页显示）
        service = self.camera_service
        if service is None:
            if self.status.get('camera').get('state') in ('connecting', 'connected', 'lost'):
                self.status.set('camera', 'idle', '', '未开始')
        else:
            stats = service.stats()
            if stats.get('connected'):
                self.status.set(
                    'camera', 'connected',
                    'USB index {}'.format(self.camera_config.get('index', 0)),
                    '{}  {:.0f} fps'.format(stats.get('resolution', ''),
                                            stats.get('actual_fps', 0)))
            elif stats.get('error'):
                self.status.set('camera', 'error', '', stats['error'])
            else:
                self.status.set('camera', 'connecting', '', '正在等待第一帧…')

        ages = snapshot['ages']
        active = any(age is not None and age < 3 for age in ages.values())
        self.status_dot.setStyleSheet(
            f'background-color: {theme.PALETTE["green"] if active else "#B0B0B0"};'
            f' border: 1px solid #808080;')
        if self.writer is not None:
            stats = self.writer.stats
            self.status_text.setText(
                f'写库 入队 {stats["submitted"]} / 完成 {stats["done"]} / 丢弃 {stats["dropped"]} '
                f'/ 出错 {stats["errors"]}')
        else:
            self.status_text.setText('回放模式' if self.replay else '等待数据')

        # 「结束采集」只在有设备在扫描/连接/采集时可用
        device_states = [item.get('state') for item in self.status.snapshot().values()]
        busy = any(state in ('scanning', 'connecting', 'connected', 'lost')
                   for state in device_states)
        busy = busy or (self.camera_service is not None and self.camera_service.running)
        in_acq = self.stage == 0
        self.header_start_button.setEnabled(not busy and in_acq)
        self.stop_button.setEnabled(busy and in_acq)

    def _update_clock(self) -> None:
        self.clock_pill.setText(datetime.now().strftime('%Y-%m-%d %H:%M:%S'))

    def closeEvent(self, event):                      # noqa: N802
        self.stop_replay()
        self.stop_camera()                            # 内部会先停打哈欠推理线程
        self.stop_yawn_monitor()                      # 摄像头没开也要确保线程退出
        if self.ble_stop is not None:
            try:
                self.ble_stop()
            except Exception:                         # noqa: BLE001
                pass
        super().closeEvent(event)


def fit_window_size(width: int, height: int, width_ratio: float = 0.96,
                    height_ratio: float = 0.92) -> Tuple[int, int]:
    """按可用屏幕收一下初始窗口尺寸。

    开了 High-DPI 缩放后，"逻辑分辨率"会变小（2560×1600 @150% → 1707×1067），
    写死的 1520×940 在更小的屏上会超出边界、右边一截够不着。
    """
    screen = QApplication.primaryScreen()
    if screen is None:
        return width, height
    avail = screen.availableGeometry()
    return (min(width, int(avail.width() * width_ratio)),
            min(height, int(avail.height() * height_ratio)))


def create_app(argv=None) -> QApplication:
    """建 QApplication。

    注意：High-DPI 属性必须在 QApplication 实例化**之前**设置，否则不生效。
    本机是 2560×1600 + 系统缩放 150%，但 Qt 默认 devicePixelRatio=1.0，
    于是 QSS 里的 12px 就按 12 个物理像素画 —— 这是"界面字太小"的真正原因，
    不是字号数值本身。打开后 Qt 会按屏幕缩放比换算所有逻辑像素，
    字和控件一起变大，而且不再发虚。
    """
    if QApplication.instance() is None:
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
        # Qt5 默认把系统给的 1.5 倍**四舍五入成 2.0**，逻辑分辨率只剩 1280×800，
        # 主窗口 1520×940 会直接超出屏幕。PassThrough 保留精确倍率。
        try:
            QApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
        except AttributeError:                        # Qt < 5.14
            pass
    app = QApplication.instance() or QApplication(argv or [])
    app.setStyle('Fusion')
    theme.load_fonts()
    app_font = QFont(theme.FONT_UI)
    app_font.setPointSizeF(theme.scaled_pt(10))
    app.setFont(app_font)
    return app
