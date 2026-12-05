# -*- coding: utf-8 -*-
"""主窗口：心电贴 / 绿光手环 / 状态 三个页面（浅色工业风）。

版式参照现场数据监控界面：
    左侧蓝色导航 | 中间 2 列曲线网格（黑底、黄色游标）| 右侧「待选/已选参数」+ 添加/删除
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import time
from collections import deque
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pyqtgraph as pg
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QFont, QImage, QPixmap
from PyQt5.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox, QFrame,
                             QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                             QMainWindow, QListWidget, QListWidgetItem, QMessageBox,
                             QPushButton, QProgressBar, QScrollArea, QSizePolicy, QSpinBox,
                             QStackedWidget, QTabWidget, QTableWidget,
                             QTableWidgetItem, QVBoxLayout, QWidget)

from core.config import DATA_DIR, Config
from core import media_paths as media
from core.device_status import STATE_TEXT, DeviceStatus
from devices.camera_receiver import CameraService
from ui import theme
from ui.fatigue_pages import FatiguePage
from ui.base import BasePage, CHART_COLORS, ChannelGridPage, ac_couple
from ui.buffers import (ECG_ACCEL_RATE, ECG_RATE, PUPIL_RATE, RESP_RATE, LiveBuffers,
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
    # 眼动仪页跟随登录勾选：没勾就不出现在导航里（勾了才连接、才有页面）
    ('eye',       '眼动仪',     '采集',     'EyePage',       'eye'),
    ('status',    '回放与选段', '回放',     'StatusPage',    None),
    ('playback',  '回放观看',   '回放',     'PlaybackPage',  None),
    ('recognize', '实时结果',   '状态识别', 'RecognizePage', None),
    ('analysis',  '数据分析',   '数据分析', 'AnalysisPage',  None),
    # 疲劳分析：五路生理信号 → 清醒/中度/重度三级判定（实时或文件）
    ('fatigue',   '疲劳分析',   '数据分析', 'FatiguePage',   None),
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
STAGE_OF_KEY = {'status': 1, 'playback': 2, 'analysis': 3, 'fatigue': 3}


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

        self.device_items = list(self.DEVICES)
        if self._eye_selected():
            self.device_items.append(('eye', '眼动仪', 'TCP 网络设备'))

        cards = QHBoxLayout()
        cards.setSpacing(8)
        self.device_widgets: Dict[str, Dict[str, Any]] = {}
        for key, title, hint in self.device_items:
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

        # ---- 网络与眼动地址：开局就在这里配，不用等到采集页 ----
        self.net_card = self._build_network_card() if self._eye_selected() else None
        # ---- 数据转发（协议 1.2a-8）：以太网把封装后的生理数据发给上位机记录系统 ----
        self.forward_card = self._build_forward_card()

        steps_card = Card('连接流程')
        self.step_labels: List[QLabel] = []
        self.step_texts = self._step_texts()
        # 两列排布：6 步排 3 行，页面高度省下一半，不用滚动就能看到全流程
        steps_grid = QGridLayout()
        steps_grid.setHorizontalSpacing(18)
        steps_grid.setVerticalSpacing(2)
        for index, text in enumerate(self.step_texts):
            line = QLabel('○  ' + text)
            line.setStyleSheet('padding: 3px 4px; color: #777777;')
            steps_grid.addWidget(line, index // 2, index % 2)
            self.step_labels.append(line)
        steps_card.body.addLayout(steps_grid)

        # 下半区：上排「眼动地址 + 连接流程」并排，数据转发整行横铺（省高度、不用滚）
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(8)
        if self.net_card is not None:
            bottom_row.addWidget(self.net_card, 5)
        bottom_row.addWidget(steps_card, 4)
        self.content.addLayout(bottom_row)
        self.content.addWidget(self.forward_card)
        self.content.addStretch(1)

    # ------------------------------------------------------------- 构建辅助
    def _eye_selected(self) -> bool:
        """登录时勾了「眼动仪」才把它算进准备流程。"""
        return bool(getattr(self.window_ref, '_eye_wanted', lambda: True)())

    def _step_texts(self) -> List[str]:
        texts = ['① 扫描蓝牙广播', '② 连接心电贴', '③ 连接绿光手环', '④ 打开 USB 摄像头']
        if self._eye_selected():
            texts += ['⑤ 连接眼动仪（TCP）', '⑥ 设备就绪，可以开始采集']
        else:
            texts.append('⑤ 设备就绪，可以开始采集')
        return texts

    @staticmethod
    def _local_ips() -> List[str]:
        """列出本机 IPv4 供选择：0.0.0.0（不限网卡）+ 各网卡地址。"""
        ips = ['0.0.0.0']
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if ip not in ips:
                    ips.append(ip)
        except OSError:
            pass
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.settimeout(0.3)
            probe.connect(('223.5.5.5', 53))      # 只为拿到出口网卡地址，不发包
            ip = probe.getsockname()[0]
            if ip and ip not in ips and not ip.startswith('127.'):
                ips.append(ip)
            probe.close()
        except OSError:
            pass
        return ips

    def _build_network_card(self) -> Card:
        """网络与眼动地址：开局就能配，不必等到采集页或改 config.ini。"""
        cfg = self.window_ref.cfg
        card = Card('眼动地址')
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)

        from core import netcfg

        try:
            current = netcfg.current_ip()
        except Exception:                             # noqa: BLE001
            current = ''
        self.local_ip_value = QLineEdit(current or '未取到')
        self.local_ip_value.setReadOnly(True)         # 只让看，不让改（改在登录页）
        self.local_ip_value.setFixedWidth(theme.scaled(170))
        self.local_ip_value.setStyleSheet('background-color: #F0F0F0; color: #555555;')

        self.eye_host_edit = QLineEdit(getattr(cfg, 'eye_tcp_host', '192.168.2.98'))
        self.eye_host_edit.setFixedWidth(theme.scaled(170))
        self.eye_port_spin = QSpinBox()
        self.eye_port_spin.setRange(1, 65535)
        self.eye_port_spin.setValue(int(getattr(cfg, 'eye_tcp_port', 7901)))
        self.eye_port_spin.setFixedWidth(theme.scaled(84))

        grid.addWidget(label('本机 IP', 'CardHint'), 0, 0)
        grid.addWidget(self.local_ip_value, 0, 1)
        grid.addWidget(label('眼动仪', 'CardHint'), 1, 0)
        grid.addWidget(self.eye_host_edit, 1, 1)
        grid.addWidget(label('端口', 'CardHint'), 1, 2)
        grid.addWidget(self.eye_port_spin, 1, 3)
        grid.setColumnStretch(4, 1)
        card.body.addLayout(grid)
        # 这张卡按内容高度即可，别把下面的「连接流程」挤到需要滚动
        card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)

        row = QHBoxLayout()
        self.net_apply_button = QPushButton('应用')
        self.net_apply_button.setObjectName('Primary')
        self.net_apply_button.setMinimumWidth(theme.scaled(88))
        self.net_apply_button.clicked.connect(self._apply_network)
        row.addWidget(self.net_apply_button)
        self.net_hint = label('', 'CardHint')
        self.net_hint.setWordWrap(True)
        row.addWidget(self.net_hint, 1)
        card.body.addLayout(row)
        return card

    def _apply_network(self) -> None:
        """把本机 IP / 眼动仪 / 服务器地址写回 config.ini，并让眼动按新地址重连。"""
        values = {
            'eye_host': self.eye_host_edit.text().strip(),
            'eye_port': int(self.eye_port_spin.value()),
        }
        if not values['eye_host']:
            self.net_hint.setText('地址不能为空')
            return
        try:
            errors = self.window_ref.apply_network(values)
        except Exception as exc:                      # noqa: BLE001
            self.net_hint.setText('保存失败：{}'.format(exc))
            return
        if errors:
            self.net_hint.setText('；'.join(errors))
            return
        if self._eye_selected() and getattr(self.window_ref, 'eye_restart', None):
            self.window_ref.eye_service = self.window_ref.eye_restart(
                values['eye_host'], values['eye_port'])
        self.net_hint.setText('已保存：眼动 {}:{}'.format(
            values['eye_host'], values['eye_port']))

    # ------------------------------------------------- 数据转发（协议 1.2a-8）
    def _build_forward_card(self) -> Card:
        """数据转发卡片：以太网把封装后的生理数据发给上位机记录系统。

        链路只露 UDP / TCP 两种以太网方式（422 串口能力仍在设备层，界面不显示）。
        速率 hz 是「每秒最多发多少包」，超出直接丢、统计里能看到丢弃数。
        """
        cfg = self.window_ref.cfg
        card = Card('数据转发')
        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)

        self.forward_enable = QCheckBox('启用转发')
        self.forward_enable.setChecked(bool(getattr(cfg, 'forward_enabled', False)))

        self.forward_link_combo = QComboBox()
        self.forward_link_combo.addItem('以太网 UDP', 'udp')
        self.forward_link_combo.addItem('以太网 TCP', 'tcp')
        # 配置里可能是 serial（旧默认值）：界面只露以太网，按 UDP 显示
        index = self.forward_link_combo.findData(
            (getattr(cfg, 'forward_link', 'udp') or 'udp').strip().lower())
        self.forward_link_combo.setCurrentIndex(max(0, index))
        self.forward_link_combo.setFixedWidth(theme.scaled(120))

        self.forward_host_edit = QLineEdit(getattr(cfg, 'forward_host', '127.0.0.1'))
        self.forward_host_edit.setFixedWidth(theme.scaled(150))
        self.forward_host_edit.setPlaceholderText('上位机 IP')

        self.forward_port_spin = QSpinBox()
        self.forward_port_spin.setRange(1, 65535)
        self.forward_port_spin.setValue(int(getattr(cfg, 'forward_net_port', 9100)))
        self.forward_port_spin.setFixedWidth(theme.scaled(84))

        self.forward_hz_spin = QSpinBox()
        self.forward_hz_spin.setRange(1, 1000)
        configured_hz = float(getattr(cfg, 'forward_hz', 0.0) or 0.0)
        self.forward_hz_spin.setValue(max(1, int(round(configured_hz)) if configured_hz > 0 else 200))
        self.forward_hz_spin.setSuffix(' 包/秒')
        self.forward_hz_spin.setFixedWidth(theme.scaled(124))

        # 实测满负荷约 152 包/秒（眼动 105 + 手环 37 + 心电 9）。
        # 默认勾「不限速」：Windows 上 Event.wait 精度约 15.6ms，限速会把实际发送率
        # 压到 ~70 包/秒，真实负载下队列越积越多（实测延时飙到 16 秒）。
        self.forward_unlimited = QCheckBox('不限速')
        self.forward_unlimited.setToolTip(
            '不按包数限速，能发多快发多快（默认）。\n'
            '注意：Windows 的等待精度约 15.6ms，填 50/200 这类贴着实测值的速率，\n'
            '实际只能发出 ~70 包/秒，图收包会积压。要限速请填明显大于 152 的值。')
        self.forward_unlimited.setChecked(configured_hz <= 0)
        self.forward_hz_spin.setEnabled(configured_hz > 0)
        self.forward_unlimited.toggled.connect(self._on_forward_unlimited)

        # 图片只能走 TCP：640×480 JPEG 单帧 28~53KB，UDP 会被 IP 分片，丢一片整帧就废
        self.forward_images = QCheckBox('转发图片')
        self.forward_images.setChecked(bool(getattr(cfg, 'forward_images', True)))
        self.forward_images.setToolTip(
            '把摄像头画面逐帧发给上位机（约 3.4Mbps）。\n'
            '图片帧不占「包/秒」额度，只有 TCP 链路能发。')
        self.forward_images.toggled.connect(self._on_forward_images_toggled)

        self.forward_link_combo.currentIndexChanged.connect(self._on_forward_link_changed)

        # 一行排布：整行横铺，只占一条，页面不用滚动
        grid.addWidget(self.forward_enable, 0, 0)
        grid.addWidget(label('链路', 'CardHint'), 0, 1)
        grid.addWidget(self.forward_link_combo, 0, 2)
        grid.addWidget(label('目标 IP', 'CardHint'), 0, 3)
        grid.addWidget(self.forward_host_edit, 0, 4)
        grid.addWidget(label('端口', 'CardHint'), 0, 5)
        grid.addWidget(self.forward_port_spin, 0, 6)
        grid.addWidget(label('转发速率', 'CardHint'), 0, 7)
        grid.addWidget(self.forward_hz_spin, 0, 8)
        grid.addWidget(self.forward_unlimited, 0, 9)
        grid.addWidget(self.forward_images, 0, 10)
        grid.setColumnStretch(11, 1)
        card.body.addLayout(grid)
        card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)

        # 初始化时按当前链路决定「转发图片」是否可用
        self._on_forward_link_changed()

        row = QHBoxLayout()
        self.forward_apply_button = QPushButton('应用并启用')
        self.forward_apply_button.setObjectName('Primary')
        self.forward_apply_button.setMinimumWidth(theme.scaled(96))
        self.forward_apply_button.clicked.connect(self._apply_forward)
        row.addWidget(self.forward_apply_button)
        self.forward_stop_button = QPushButton('停止')
        self.forward_stop_button.clicked.connect(self._stop_forward)
        row.addWidget(self.forward_stop_button)
        self.forward_status = label('未启用', 'CardHint')
        self.forward_status.setWordWrap(True)
        row.addWidget(self.forward_status, 1)
        card.body.addLayout(row)
        return card

    def _on_forward_unlimited(self, on: bool) -> None:
        """勾「不限速」就把包/秒置灰（hz 传 0 表示不限）。"""
        self.forward_hz_spin.setEnabled(not on)

    def _on_forward_link_changed(self) -> None:
        """图片只能走 TCP；选 UDP 时把「转发图片」置灰并提示原因。"""
        is_tcp = (self.forward_link_combo.currentData() == 'tcp')
        self.forward_images.setEnabled(is_tcp)
        if not is_tcp:
            self.forward_images.setToolTip(
                '图片只能走 TCP：单帧 JPEG 28~53KB，UDP 一个包会被 IP 切成二十来片，'
                '丢一片整帧就废。要用图片请把链路切到「以太网 TCP」。')
        else:
            self.forward_images.setToolTip(
                '把摄像头画面逐帧发给上位机（约 3.4Mbps）。\n'
                '图片帧不占「包/秒」额度，只有 TCP 链路能发。')

    def _on_forward_images_toggled(self, on: bool) -> None:
        """运行中改图片开关：立即作用到已启动的转发线程，不用重启。"""
        service = getattr(self.window_ref, 'forwarder', None)
        if service is not None:
            service.send_images = bool(on)

    def _forward_values(self) -> Dict[str, Any]:
        unlimited = self.forward_unlimited.isChecked()
        return {
            'enabled': bool(self.forward_enable.isChecked()),
            'link': self.forward_link_combo.currentData() or 'udp',
            'host': self.forward_host_edit.text().strip(),
            'net_port': int(self.forward_port_spin.value()),
            'hz': 0.0 if unlimited else float(self.forward_hz_spin.value()),
            'images': bool(self.forward_images.isChecked()),
        }

    def _apply_forward(self) -> None:
        """保存到 config.ini 并按新参数重起转发（改速率/链路/地址立即生效）。"""
        values = self._forward_values()
        if not values['host']:
            self.forward_status.setText('目标 IP 不能为空')
            return
        try:
            socket.inet_aton(values['host'])
        except OSError:
            self.forward_status.setText('IP 格式不对：{}'.format(values['host']))
            return

        from ui import network as net
        errors = net.save_forward(values)
        if errors:
            self.forward_status.setText('；'.join(errors))
            return

        # 配置是 frozen dataclass：换一个新对象给窗口，后续别处读到的都是新值
        import dataclasses
        self.window_ref.cfg = dataclasses.replace(
            self.window_ref.cfg,
            forward_enabled=True, forward_link=values['link'],
            forward_host=values['host'], forward_net_port=values['net_port'],
            forward_hz=values['hz'], forward_images=values['images'])

        control = getattr(self.window_ref, 'forward_control', None) or {}
        apply_cb = control.get('apply') or control.get('start')
        if apply_cb is None:
            self.forward_status.setText('当前环境不能启动转发（离线/测试）')
            return
        try:
            service = apply_cb(host=values['host'], net_port=values['net_port'],
                               hz=values['hz'], link=values['link'],
                               images=values['images'])
        except Exception as exc:                      # noqa: BLE001
            self.forward_status.setText('启动失败：{}'.format(exc))
            return
        self.window_ref.forwarder = service
        self.forward_enable.setChecked(True)
        if service is None:
            self.forward_status.setText('启动失败：没有拿到转发服务')
            return
        self._refresh_forward_status()

    def _stop_forward(self) -> None:
        control = getattr(self.window_ref, 'forward_control', None) or {}
        stop_cb = control.get('stop')
        if stop_cb is not None:
            try:
                stop_cb()
            except Exception:                         # noqa: BLE001
                pass
        self.window_ref.forwarder = None

        values = self._forward_values()
        values['enabled'] = False
        self.forward_enable.setChecked(False)
        from ui import network as net
        net.save_forward(values)
        self.forward_status.setText('已停止')

    def _refresh_forward_status(self) -> None:
        """每秒刷一次：连接状态 + 已发/丢弃/错误帧数，验收时能直接讲。"""
        service = getattr(self.window_ref, 'forwarder', None)
        if service is None:
            if not self.forward_status.text().startswith('已停止'):
                self.forward_status.setText('未启用')
            return
        try:
            stats = service.stats()
        except Exception:                             # noqa: BLE001
            return
        state = '已连接' if stats.get('connected') else '连接中…'
        hz = stats.get('hz') or 0
        rate = '不限速' if hz <= 0 else '{:g} 包/秒'.format(hz)
        text = '{} · {} · {} · 已发 {} 包 · 图片 {} 帧(丢 {}) · 丢弃 {} · 错误 {}'.format(
            state, stats.get('target', ''), rate,
            stats.get('sent', 0), stats.get('images_sent', 0),
            stats.get('images_dropped', 0),
            stats.get('dropped', 0), stats.get('errors', 0))
        error = stats.get('last_error')
        if error:
            text += ' · {}'.format(error)
        self.forward_status.setText(text)

    # ------------------------------------------------------------- 操作
    def on_tick(self, snapshot: Dict[str, Any]) -> None:
        return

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

        def st(key: str) -> str:
            return states.get(key, {}).get('state', 'idle')

        keys = [item[0] for item in self.device_items]
        status = {key: st(key) for key in keys}
        ready = all(value == 'connected' for value in status.values())
        connected = [title for key, title, _hint in self.device_items
                     if status.get(key) == 'connected']
        total = len(keys)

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
            self.overall_pill.setText('已连接 {}/{}'.format(len(connected), total))
            self.overall_pill.setStyleSheet(
                f'border-radius: 2px; padding: 3px 12px; font-size: {theme.pt(theme.FS_BASE)};'
                ' background-color: #F7F7F7; border: 1px solid #B0B0B0; color: #555555;')
            waiting = [title for key, title, _hint in self.device_items
                       if status.get(key) != 'connected']
            if not connected:
                self.banner.setText('尚未连接设备，点击「开始连接」扫描蓝牙并打开摄像头')
            else:
                self.banner.setText('已连接：{}　等待：{}'.format(
                    '、'.join(connected), '、'.join(waiting)))
            self.banner.setStyleSheet('background-color: #F7F7F7; border: 1px solid #B0B0B0;'
                                      ' padding: 8px 12px; color: #555555; font-weight: bold;')
            self.connect_button.setText('重新连接')

        # 连接流程逐条打勾：顺序固定为 扫描 → 心电 → 手环 → 摄像头 → 就绪
        ecg, bracelet = status.get('ecg', 'idle'), status.get('bracelet', 'idle')
        camera = status.get('camera', 'idle')
        eye_state = status.get('eye', 'idle')
        step_states = [
            'done' if ecg in ('connecting', 'connected') or bracelet in ('connecting', 'connected')
            else ('run' if 'scanning' in (ecg, bracelet) else 'wait'),
            'done' if ecg == 'connected' else ('run' if ecg in ('scanning', 'connecting') else 'wait'),
            'done' if bracelet == 'connected' else
            ('run' if bracelet in ('scanning', 'connecting') else 'wait'),
            'done' if camera == 'connected' else ('run' if camera == 'connecting' else 'wait'),
        ]
        if self._eye_selected():
            step_states.append('done' if eye_state == 'connected'
                               else ('run' if eye_state in ('connecting', 'listening') else 'wait'))
        step_states.append('done' if ready else 'wait')

        marks = {'done': ('√', theme.PALETTE['green']), 'run': ('→', theme.PALETTE['amber']),
                 'wait': ('○', '#777777')}
        for label_widget, text, state in zip(self.step_labels, self.step_texts, step_states):
            mark, color = marks[state]
            label_widget.setText('{}  {}'.format(mark, text))
            label_widget.setStyleSheet('padding: 3px 4px; color: {}; font-weight: {};'
                                       .format(color, 'bold' if state == 'done' else 'normal'))

        # 数据转发：连接状态 / 已发 / 丢弃 / 错误，每秒刷一次
        self._refresh_forward_status()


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
        ecg = snapshot['ecg']
        accel = snapshot['ecg_accel']
        temp = snapshot['temp']

        def last(values, digits=0):
            if values is None or len(values) == 0:
                return '--'
            return f'{values[-1]:.{digits}f}'

        return {
            'ecg': (ecg, fs_ecg, last(ecg)),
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

        bpm = estimate_heart_rate(ecg, fs_ecg)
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
        self.info_label.setText(
            f'状态 {state} · 心电包 {counters["ecg_packets"]} · 采样点 '
            f'{counters["ecg_samples"]}')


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
        'eye':     ('瞳孔直径',   'mm',  [('PUPIL', '#FFB300')]),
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
        'eye': '右上角是最近一帧的瞳孔直径（左右眼有效值的平均）；'
               '设备只给瞳孔时注视点曲线为空属正常',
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
        self.export_button = QPushButton('导出…')
        self.export_button.setToolTip('把这次会话按模态导出成 CSV 与 Excel，并附一份 meta.json')
        self.export_button.clicked.connect(self._export_session)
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
        row.addWidget(self.export_button)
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

    def _ask_export_tables(self, db_path: str):
        """勾选要导出的表；返回表名列表，取消返回 None，全不选返回 []。"""
        from PyQt5.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QVBoxLayout)

        from core.export_session import list_export_tables

        tables = list_export_tables(db_path)
        if not tables:
            QMessageBox.information(self, '没有可导出的数据', '这个会话库里没有数据表。')
            return None

        dialog = QDialog(self)
        dialog.setWindowTitle('选择要导出的数据')
        dialog.setMinimumWidth(theme.scaled(360))
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(14, 12, 14, 10)
        layout.setSpacing(4)
        layout.addWidget(label('勾选本次要导出的模态（默认全选）：', 'CardHint'))

        boxes = []
        for name, title, count in tables:
            box = QCheckBox('{}　{} 行'.format(title, count))
            box.setChecked(True)
            box.setProperty('table', name)
            layout.addWidget(box)
            boxes.append(box)

        only_buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        only_buttons.button(QDialogButtonBox.Ok).setText('下一步：选目录')
        only_buttons.button(QDialogButtonBox.Cancel).setText('取消')
        only_buttons.accepted.connect(dialog.accept)
        only_buttons.rejected.connect(dialog.reject)
        layout.addWidget(only_buttons)

        if dialog.exec_() != QDialog.Accepted:
            return None
        return [box.property('table') for box in boxes if box.isChecked()]

    def _export_session(self) -> None:
        """把选中的会话导出：每模态 CSV + 一个 Excel + meta.json。"""
        from PyQt5.QtWidgets import QFileDialog

        from core.export_session import export_session, summary_line

        path = self.replay_combo.currentData()
        if not path or not os.path.exists(path):
            self.replay_info.setText('没有可导出的会话')
            return
        # 先选要导哪几张表（协议 1.2a-7 的「按模态分别导出/组合导出」）
        chosen = self._ask_export_tables(path)
        if chosen is None:                       # 用户取消
            return
        out_dir = QFileDialog.getExistingDirectory(self, '选择导出目录', DATA_DIR)
        if not out_dir:
            return
        try:
            report = export_session(path, out_dir, include=chosen)
        except Exception as exc:                          # noqa: BLE001
            QMessageBox.warning(self, '导出失败', str(exc))
            return
        text = summary_line(report)
        self.replay_info.setText(text)
        QMessageBox.information(self, '导出完成', text)

    def _delete_session(self) -> None:
        """删除选中的会话：库文件 + 同目录的 frames/ 照片 + video/ 视频。

        照片和视频不落库，只删 .db 会留下一堆孤儿文件（几万个 jpg 很可能上百 MB），
        所以这里把它们算进确认框，并一起删除。
        """
        path = self.replay_combo.currentData()
        if not path or not os.path.exists(path):
            self.replay_info.setText('没有可删除的文件')
            return
        if self.window_ref.replay is not None:
            self.window_ref.stop_replay()          # 正在回放的库不能删

        # 库 + WAL + 照片 + 视频的总大小
        db_bytes = 0
        for suffix in ('', '-wal', '-shm', '-journal'):
            target = path + suffix
            if os.path.exists(target):
                try:
                    db_bytes += os.path.getsize(target)
                except OSError:
                    pass
        media_total = media.media_bytes(path)
        media_dirs = media.session_media_dirs(path)

        answer = QMessageBox.question(
            self, '确认删除',
            '将永久删除这个会话，无法恢复：\n\n{}\n'
            '会话库：{}\n照片/视频：{}\n\n'
            '（同目录的 -wal / -shm 一并删除；frames/ 与 video/ 整目录删除）'.format(
                os.path.basename(path), format_size(db_bytes), format_size(media_total)),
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
        for folder in media_dirs:
            shutil.rmtree(folder, ignore_errors=True)
        # 会话目录空了就一起删掉（data/<姓名>/<任务名_时间>/）
        try:
            if not os.listdir(os.path.dirname(path)):
                os.rmdir(os.path.dirname(path))
        except OSError:
            pass
        self._refresh_sessions()
        self.replay_info.setText('已删除 {} 个文件（含照片/视频）：{}'.format(
            removed, os.path.basename(path)))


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
        elif player is not None:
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
        pupil_rate = self._rate((rates.get('pupil') or 0) / speed, 20, 200, PUPIL_RATE)
        b_accel_rate = self._rate((rates.get('bracelet_accel') or 0) / speed, 5, 100, 20.0)
        end_ecg = counters.get('ecg_samples', 0) / fs_ecg
        end_ppg = counters.get('ppg_samples', 0) / ppg_rate
        end_gsr = counters.get('gsr_samples', 0) / gsr_rate
        end_pupil = (counters.get('pupil_samples', 0) / pupil_rate) if pupil_rate else 0.0

        for key, panel in self._charts.items():
            try:
                if key == 'ecg':
                    ecg = snapshot['ecg']
                    panel.set_series('ECG', ecg, fs_ecg, end_time=end_ecg)
                    panel.set_value(self._fmt_latest(ecg, 0))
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
                elif key == 'eye':
                    pupil = snapshot.get('pupil') or []
                    panel.set_series('PUPIL', pupil, pupil_rate, end_time=end_pupil)
                    panel.set_value(self._fmt_latest(pupil, 2))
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

    def _update_camera_preview(self, snapshot: Dict[str, Any]) -> None:
        import cv2
        frame = snapshot.get('camera_frame')
        if frame is None and self.window_ref.camera_service is not None:
            frame = self.window_ref.camera_service.latest_frame()
        if not frame:
            return
        jpeg, index, _stamp = frame
        if not jpeg:
            # 老库 camera_frames 里有 jpeg 为空的行（图不落盘只剩索引），
            # 空 buffer 喂给 imdecode 会抛 cv2.error，槽里每帧刷一次 traceback
            return
        now = time.time()
        if index == getattr(self, '_camera_index', None) and \
                now - getattr(self, '_camera_at', 0.0) < 0.15:
            return
        image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return
        self._camera_index = index
        self._camera_at = now
        rgb = np.ascontiguousarray(image[:, :, ::-1])
        height, width, _ = rgb.shape
        qimage = QImage(rgb.data, width, height, 3 * width, QImage.Format_RGB888).copy()
        self.preview_camera.setPixmap(QPixmap.fromImage(qimage).scaled(
            max(64, self.preview_camera.width() - 4),
            max(64, self.preview_camera.height() - 4),
            Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def on_tick(self, snapshot: Dict[str, Any]) -> None:
        player = self.window_ref.replay
        if player is not None and player.is_alive():
            position, total, fraction = player.progress()
            self.play_info.setText('第 {}/{} 包 · {:.0f}% · {:g}x'.format(
                position + 1, total, fraction * 100.0, player.speed))


class CameraPage(BasePage):
    """USB 摄像头：实时预览 + 30fps 截帧入库。"""

    title = '摄像头'
    subtitle = ''

    # 采集设置存这里（JSON）。不写回 config.ini —— configparser 回写会把文件里的
    # 中文注释全丢掉，这是项目里已经定过的规矩（见 ui/profile.py 的同类说明）。
    PREFS_FILE = os.path.join(DATA_DIR, 'camera_prefs.json')

    # 采集分辨率固定 640×480，界面上不再提供选择。
    # 原因（都是实测出来的）：
    #   * 改分辨率必须重开视频流，DSHOW 下要 3~4 秒，这段画面是断的；
    #   * 1080p 驱动对 640×480 的 set 请求会忽略，得靠 resize 兜底，容易误判"设置没生效"；
    #   * 打哈欠检测（若开启）、单帧体积、回放解码都是按 640×480 标定的，换分辨率没有收益。
    CAPTURE_SIZE = (640, 480)

    # 采集帧率固定 15fps，界面上不再提供选择。
    # 为什么是 15 而不是 30：照片按「帧数 × 单帧体积」线性占盘，
    #   30fps / JPEG80 / 640×480 约 3.7 GB/小时，15fps 约 1.85 GB/小时，同时录像再 +0.2 GB/h。
    # 为什么不是 10：录像按 15fps 写，采集若只有 10fps，每帧都要被复制 1~2 次，画面会顿；
    # 同频后 1:1 落帧最干净。人脸检测每 0.15 秒取一帧（见 vision/yawn_monitor.py），
    # 15fps 完全够用。
    CAPTURE_FPS = 15.0

    def current_config(self) -> Dict[str, Any]:
        """把界面上的采集设置读成一份配置。

        单独抽出来是给 window 用的：「连接设备」按钮启动摄像头时要拿到用户在
        这一页选的值，不能再用写死的兜底值 —— 否则两边不一致，看起来就像设置没生效。
        """
        width, height = self.CAPTURE_SIZE
        return {
            'index': int(self.device_spin.value()),
            'width': int(width),
            'height': int(height),
            'fps': float(self.CAPTURE_FPS),
            'quality': int(self.quality_spin.value()),
            'backend': 'dshow',
        }

    def _load_prefs(self) -> Dict[str, Any]:
        try:
            with open(self.PREFS_FILE, encoding='utf-8') as fp:
                data = json.load(fp)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _apply_prefs(self) -> None:
        """启动时把上次的设置回填到控件；没有记录就保持界面默认值。"""
        prefs = self._load_prefs()
        if not prefs:
            return
        if isinstance(prefs.get('index'), (int, float)):
            self.device_spin.setValue(float(prefs['index']))
        # 分辨率与帧率都固定，不再回填（老 prefs 里的 width/height/fps 直接忽略）
        if isinstance(prefs.get('quality'), (int, float)):
            self.quality_spin.setValue(float(prefs['quality']))

    def _save_prefs(self, config: Dict[str, Any]) -> None:
        try:
            os.makedirs(os.path.dirname(self.PREFS_FILE), exist_ok=True)
            with open(self.PREFS_FILE, 'w', encoding='utf-8') as fp:
                # 只存可变项；分辨率/帧率都是固定值，不写进文件免得以后被误读
                json.dump({key: config[key] for key in ('index', 'quality')},
                          fp, ensure_ascii=False, indent=2)
        except OSError as exc:
            print('[摄像头] 保存采集设置失败：{}'.format(exc), flush=True)

    # ------------------------------------------------------------- 设置即时生效
    def _on_settings_changed(self, *_args) -> None:
        """控件值变了：防抖 500ms 再应用。"""
        self._settings_timer.start(500)

    def _apply_settings_live(self) -> None:
        """把界面上的设置应用到正在跑的那路采集。

        分两档，因为代价差一个数量级：
          * **JPEG 质量** —— 只改内存里的参数，下一帧就生效，画面不中断；
          * **设备号** —— 必须重开视频流（DSHOW 下约 3 秒），期间预览冻结，
            状态灯显示「正在应用新设置…」。
        （分辨率固定 640×480、帧率固定 10fps，界面上都已经不能选了。）

        没在采集时只把设置记下来，等点「开始采集」再用。
        """
        config = self.current_config()
        self._save_prefs(config)

        window = self.window_ref
        service = window.camera_service
        capture = getattr(service, 'capture', None) if service is not None else None
        if service is None or not service.running or capture is None:
            self.db_label.setText('设置已保存，下次开始采集时生效')
            return

        if capture.quality != config['quality']:
            capture.set_quality(config['quality'])

        if int(capture.index) == config['index']:
            return                     # 热改，下一帧就体现，不打断画面

        # 设备号变了：重开视频流。库路径不变，仍写同一个会话库。
        try:
            window.stop_camera()
            db_path = window.start_camera(config)
        except Exception as exc:                          # noqa: BLE001
            self.status_pill.setText('重新打开失败')
            self.db_label.setText(str(exc))
            return
        self._set_db_path(db_path)
        self._starting_at = time.monotonic()
        self.status_pill.setText('正在应用新设置…')

    def build(self) -> None:
        tiles = QHBoxLayout()
        tiles.setSpacing(8)
        self.tile_frames = StatTile('已入库帧', '帧', '0', theme.PALETTE['red'])
        self.tile_size = StatTile('本次体积', 'MB', '0.0', theme.PALETTE['red'])
        # 只留采集本身的指标。疲劳/哈欠两张卡已去掉：判定当前是关闭的（见
        # config.ini 的 [vision] face_only），摆一个恒为 N/A 的数字块只会让人追问。
        for tile in (self.tile_frames, self.tile_size):
            tiles.addWidget(tile, 1)
        self.status_pill = pill('未开始', theme.PALETTE['text_dim'], '#F0F0F0', '#B0B0B0')
        tiles.addWidget(self.status_pill, 0)
        self.content.addLayout(tiles)

        body = QHBoxLayout()
        body.setSpacing(8)

        preview_card = Card('实时预览')
        self.preview = QLabel('摄像头未启动')
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumHeight(420)
        self.preview.setStyleSheet('background-color: #101010; color: #C8C8C8;'
                                   f' border: 1px solid #808080; font-size: {theme.pt(theme.FS_NAV)};')
        preview_card.add(self.preview, 1)
        self.frame_label = mono('—')
        preview_card.add(self.frame_label)
        body.addWidget(preview_card, 3)

        settings = Card('采集设置')
        settings.setFixedWidth(theme.scaled(300))

        def field_row(text: str) -> QHBoxLayout:
            """一行「标签 + 控件」。标签定宽，保证四个输入框左边缘对齐。"""
            layout = QHBoxLayout()
            name = label(text, 'Dim')
            name.setFixedWidth(theme.scaled(74))
            layout.addWidget(name)
            return layout

        row = field_row('设备号')
        self.device_spin = QDoubleSpinBox()
        self.device_spin.setDecimals(0)
        self.device_spin.setRange(0, 9)
        self.device_spin.setValue(0)
        self.device_spin.setFixedWidth(70)
        row.addWidget(self.device_spin)
        row.addStretch(1)
        settings.add_layout(row)

        # 分辨率不可调：换分辨率要重开视频流（3~4 秒画面中断），
        # 而且下游（人脸检测、单帧体积、回放）都是按这个尺寸定的。这里只做展示。
        size_row = field_row('分辨率')
        size_row.addWidget(label('{}×{}'.format(*self.CAPTURE_SIZE), 'Dim'))
        size_row.addStretch(1)
        settings.add_layout(size_row)

        # 帧率不可调：15fps 是存储体积与录像流畅度的折中（约 1.4 GB/小时）。
        fps_row = field_row('目标帧率')
        fps_row.addWidget(label('{:.0f} fps'.format(self.CAPTURE_FPS), 'Dim'))
        fps_row.addStretch(1)
        settings.add_layout(fps_row)

        row4 = field_row('JPEG 质量')
        self.quality_spin = QDoubleSpinBox()
        self.quality_spin.setRange(30, 100)
        self.quality_spin.setDecimals(0)      # 质量是整数档，别显示 80.00
        self.quality_spin.setValue(80)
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

        # 人脸检测不给开关：只要开始采集就自动检测并画框（是否启用由
        # config.ini 的 [vision] enabled 决定，模型在采集启动后才加载）。
        settings.body.addStretch(1)      # 设置项靠上，库路径留在底部，不被均匀拉开
        self.db_label = mono('未开始')
        self.db_label.setWordWrap(True)
        settings.add(self.db_label)
        body.addWidget(settings, 1)
        self.content.addLayout(body, 1)

        self.preview_timer = QTimer(self)
        self.preview_timer.timeout.connect(self._refresh_preview)
        self.preview_timer.start(33)                  # 约 30fps 刷新预览
        self._apply_prefs()                           # 回填上次的采集设置
        self._starting_at = 0.0                       # 正在等首帧的起始时刻

        # 设置改完立即生效：四个控件变更后防抖 500ms 再应用，拖动数字框时不会
        # 连续重启视频流。注意必须排在上面 _apply_prefs() 之后 —— 否则回填设置
        # 本身就会触发一次"应用"。
        self._settings_timer = QTimer(self)
        self._settings_timer.setSingleShot(True)
        self._settings_timer.timeout.connect(self._apply_settings_live)
        self.device_spin.valueChanged.connect(self._on_settings_changed)
        self.quality_spin.valueChanged.connect(self._on_settings_changed)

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
        config = self.current_config()
        self._save_prefs(config)
        try:
            db_path = window.start_camera(config)
        except Exception as exc:                      # noqa: BLE001
            self.status_pill.setText('启动失败')
            self.db_label.setText(str(exc))
            return
        self._set_db_path(db_path)
        self.start_button.setText('停止采集')
        self.start_button.setObjectName('Danger')
        self.start_button.setStyle(self.start_button.style())
        # 打开摄像头不是瞬间完成的：DSHOW 下 set(HEIGHT) 要重建视频流（约 1.5 秒），
        # 加上 VideoCapture 初始化，首帧通常在 1.5~3.5 秒后才到。这段时间界面必须
        # 明确说"在打开"，否则用户会以为点了没反应、设置没生效。
        self._starting_at = time.monotonic()
        self.status_pill.setText('正在打开摄像头…')

    def _open_dir(self) -> None:
        try:
            os.startfile('data')
        except Exception:                             # noqa: BLE001
            pass

    # ------------------------------------------------------------- 刷新
    def _refresh_preview(self) -> None:
        import cv2
        import numpy as np

        service = self.window_ref.camera_service
        if service is None:
            return
        latest = service.latest_frame()
        if latest is None:
            # 首帧还没到：正常情况下 1.5~3.5 秒（set(HEIGHT) 要重建视频流），
            # 超过 15 秒基本就是被别的程序占着摄像头，给个明确的说法。
            if self._starting_at and time.monotonic() - self._starting_at > 15.0:
                self.status_pill.setText('打开超时')
                self.frame_label.setText('15 秒内没画面：确认摄像头没被相机/会议软件占用后重试')
                self._starting_at = 0.0
            return
        if self._starting_at:
            self.status_pill.setText('采集中')
            self._starting_at = 0.0
        jpeg, index, stamp = latest
        if not jpeg:
            return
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
        self.frame_label.setText(self._frame_text(service, index, stamp, width, height))

    @staticmethod
    def _frame_text(service, index: int, stamp: str, width: int, height: int) -> str:
        """预览下方那行状态：帧号 / 时间 / 编码尺寸，并标出摄像头真实输出尺寸。

        当 cap.set() 被驱动忽略时，画面是低分辨率放大出来的，而编码尺寸仍然是
        目标值 —— 两个数字都摆出来，才看得出「设置到底生效没有」。
        """
        text = '帧 #{:<7d}  {}  {}×{}'.format(index, stamp, width, height)
        capture = getattr(service, 'capture', None)
        quality = getattr(capture, 'quality', None)
        if quality:
            # 质量可以在运行时热改（不重开流），把当前生效值显示出来，
            # 否则用户改完质量条看不到任何反馈。
            text += '  Q{}'.format(int(quality))
        native = getattr(capture, 'native_resolution', None)
        if native:
            nw, nh = int(native[0]), int(native[1])
            if (nw, nh) != (width, height):
                action = '放大' if nw * nh < width * height else '缩小'
                text += ' ｜ 摄像头实采 {}×{}（已{}）'.format(nw, nh, action)
        return text

    def _draw_faces(self, frame) -> None:
        """把推理线程给的人脸框叠到画面上。

        一律画绿色框、不标张嘴概率。哈欠判定（face_only=false 时）只写
        `yawn_events` 表供事后分析，实时画面不暴露判定结果——按现场要求
        （2026-12-03）：框脸留着，哈欠"默默入库"，界面上不显示。
        """
        import cv2

        state = self.window_ref.yawn_state
        if state is None:
            return
        snapshot = state.snapshot()
        for face in (snapshot.faces or []):
            x1, y1, x2, y2 = face[0], face[1], face[2], face[3]
            cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 200, 80), 2)

    def _set_db_path(self, path: str) -> None:
        """库路径只显示末尾两段，完整路径挂到 tooltip。

        右侧设置栏只有 300px 宽，1.25 倍字号下全路径必然被截断成
        `F:\\hcpsproject\\PyCharmMiscProject\\AAAwindows_` 这种没用的半截。
        """
        parts = [part for part in str(path).split(os.sep) if part]
        tail = os.sep.join(parts[-2:]) if len(parts) >= 2 else str(path)
        self.db_label.setText('库：…' + os.sep + tail if len(parts) > 2 else '库：' + tail)
        self.db_label.setToolTip(str(path))

    def on_tick(self, snapshot: Dict[str, Any]) -> None:
        service = self.window_ref.camera_service
        if service is None:
            return
        stats = service.stats()
        self._set_db_path(stats['db_path'])
        self.tile_frames.set_value(str(stats['written']))
        # 体积 = 会话库 + 照片 + 视频；照片不再进库，只看 db_size 会显示成 0.0
        self.tile_size.set_value(f'{stats.get("total_bytes", stats["db_size"]) / 1024 / 1024:.1f}')
        if stats.get('error'):
            self.status_pill.setText(stats['error'])
        elif stats.get('video_error'):
            self.status_pill.setText('录像失败：' + str(stats['video_error']))
        elif service.running:
            self.status_pill.setText(f'采集中 {stats["frames"]} 帧')
        # 按钮状态跟实际采集状态同步（由「设备准备」启动时也能看到"停止采集"）
        running = service.running
        want_text = '停止采集' if running else '开始采集'
        want_name = 'Danger' if running else 'Primary'
        if self.start_button.text() != want_text:
            self.start_button.setText(want_text)
            self.start_button.setObjectName(want_name)
            self.start_button.setStyle(self.start_button.style())


class MonitorWindow(QMainWindow):
    """主窗口。"""

    def __init__(self, buffers: LiveBuffers, session_info: Optional[Dict[str, Any]] = None,
                 writer=None, status: Optional[DeviceStatus] = None,
                 ble_start=None, ble_stop=None, eye_service=None, config=None,
                 eye_restart=None, clock_info=None, forwarder=None,
                 forward_control=None):
        super().__init__()
        self.buffers = buffers
        self.session_info = session_info or {}
        self.writer = writer
        self.replay: Optional[ReplayPlayer] = None
        self.camera_service: Optional[CameraService] = None
        self.camera_factory = None                    # 测试/自检可注入假摄像头
        self.camera_config: Dict[str, Any] = {}
        self.status = status or DeviceStatus()
        self.ble_start = ble_start
        self.ble_stop = ble_stop
        # 眼动接收线程（TCP 或 UDP，两种实现同名接口），没启用时为 None。
        # 由 run_monitor 创建，这里只持有引用，供「眼动仪」页读统计。
        self.eye_service = eye_service
        # 改眼动仪地址后要重连：这个回调由 run_monitor 提供（停旧线程 + 按新地址起新线程）
        self.eye_restart = eye_restart
        # 启动时查到的一次时钟状态（core.clock_sync.probe 的返回值），没查就是 None
        self.clock_info = clock_info
        # 422 串口转发线程（devices.serial_forward.SerialForwarder），没启用时为 None
        self.forwarder = forwarder
        # 启停转载的闭包（run_monitor 提供）；没有它说明是测试/离线环境
        self.forward_control = forward_control or {}
        self._clock_logged = False
        # 打哈欠检测：配置 + 后台线程 + 状态快照（线程写、界面读）
        self.cfg = config
        self.yawn_state: Optional[YawnState] = None
        self.yawn_monitor: Optional[YawnMonitor] = None
        # 面部指标采集线程（复用 eye_tool 的算法）：EAR/MAR/瞳孔只写库，不上界面
        self.eye_worker = None
        # 疲劳模型实时分析（analysis.physio_live.LiveAnalysis），采集时才有
        self.fatigue_live = None
        # 用户的意图（勾选框状态）。None = 还没表过态，按 config 的默认值走。
        # 放在窗口上而不是页面上，是为了让「不论从哪个入口启动摄像头」都能据此
        # 决定要不要自动拉起推理线程（设备准备页、命令行、脚本都会调 start_camera）。
        self.yawn_wanted: Optional[bool] = None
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
        # 没传设备列表（自检/离线）时按三台基础设备处理：
        # 眼动仪、肌电这类"要显式勾选"的设备，没勾就不注册页面，导航里也不出现
        selected = set(self.session_info.get('devices') or ('ecg', 'bracelet', 'camera'))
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
        self.fatigue_page = self._page_by_class('FatiguePage')
        # 顺序必须与 STAGE_SPECS 一致：采集 / 选段 / 观看 / 分析
        for page in (self.status_page, self.playback_page):
            self.stage_stack.addWidget(page or QWidget())
        # 第 4 段放两个标签：常规特征分析 + 疲劳模型分析
        self.stage4_tabs = QTabWidget()
        self.stage4_tabs.setObjectName('StageTabs')
        if self.analysis_page is not None:
            self.stage4_tabs.addTab(self.analysis_page, '数据分析')
        if self.fatigue_page is not None:
            self.stage4_tabs.addTab(self.fatigue_page, '疲劳分析')
        self.stage_stack.addWidget(self.stage4_tabs)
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
        text = '  |  '.join(p for p in parts if p)
        self.status_right.setText(text)
        self.status_right.setToolTip(text)

    def _log_clock_once(self) -> None:
        """把启动时查到的那条时钟状态写进当前会话库（每个会话只写一次）。

        为什么不在启动时写：那会让「打开程序但没采数据」也生成一个库文件，
        会话列表里全是只有 time_sync 的幽灵会话（is_empty_db 按尺寸判，写了表就不算空）。
        """
        if self._clock_logged:
            return
        storage = self._storage()
        if storage is None:
            return
        from core import clock_sync

        clock_sync.record(storage, getattr(self, 'clock_info', None))
        self._clock_logged = True

    def apply_network(self, values: Dict[str, Any]) -> List[str]:
        """保存眼动仪与服务器地址：写回 config.ini → 刷状态栏 → 眼动仪重连。

        `values` = {eye_host, eye_port}（server_host/port 可选，旧调用方兼容）。
        返回写盘失败信息（空列表表示全部成功）。入口在「眼动仪」页的地址表单里。
        """
        from ui.network import save_network, with_network

        errors = save_network(values)
        # Config 是 frozen dataclass：换新对象，页面读 window.cfg 的地方跟着变
        self.cfg = with_network(self.cfg, values)
        if values.get('server_host'):
            self.session_info['server'] = '{}:{}'.format(values['server_host'],
                                                        values['server_port'])
            self._refresh_session_info()
        if self.eye_restart is not None:
            self.eye_service = self.eye_restart(values['eye_host'], values['eye_port'])
        return errors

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
        # 第 4 段是标签容器，真正的页面在里面
        if isinstance(page, QTabWidget):
            page = page.currentWidget()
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

    # ------------------------------------------------------------- 摄像头
    def default_camera_config(self) -> Dict[str, Any]:
        """兜底配置。分辨率与帧率跟随摄像头页的固定值（640×480 / 10fps）。

        改分辨率必须重开视频流（DSHOW 下 3~4 秒画面中断），而且下游都按 640×480
        标定；帧率定 10fps 是为了压存储（30fps 约 3.7GB/小时，10fps 约 1.2GB/小时）。
        这里跟随固定值，避免「连接设备」和摄像头页两条路径不一致。
        """
        return {'index': 0, 'width': self.CAPTURE_SIZE[0], 'height': self.CAPTURE_SIZE[1],
                'fps': self.CAPTURE_FPS, 'quality': 80,
                'backend': 'dshow', 'camera': 'usb0'}

    def _camera_start_config(self) -> Dict[str, Any]:
        """启动摄像头该用哪份配置。

        优先级：摄像头页当前控件值 > 上次启动用的 > 兜底默认。
        之前「连接设备」按钮直接取 `self.camera_config or default_camera_config()`，
        而 camera_config 初始为空，于是永远落到 640×480 —— 跟用户在摄像头页
        选的 1280×720 对不上，表现就是「采集设置没生效」。
        """
        page = self._page_by_class('CameraPage')
        if page is not None and hasattr(page, 'current_config'):
            try:
                return page.current_config()
            except Exception:                          # noqa: BLE001 - 控件还没建好时不硬失败
                pass
        return dict(self.camera_config or self.default_camera_config())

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
        # 摄像头画面旁路给数据转发（图片走 TCP 发给上位机）；没开转发时它是空操作
        self.camera_service.set_frame_hook(self._forward_camera_frame)
        # 摄像头一起来就拉起人脸检测（画框）。界面上已经没有开关了，
        # 三个入口（摄像头页、设备准备页、命令行）行为一致，都看 config 的 [vision] enabled。
        wanted = self.yawn_wanted
        if wanted is None:
            wanted = bool(getattr(self.cfg, 'vision_enabled', True))
        if wanted:
            self.start_yawn_monitor()
        # 面部指标（EAR/MAR/瞳孔）后台采集，只写库不上界面
        self.start_face_metrics()
        # 疲劳模型实时分析（五路生理信号 → 三级判定），结果逐秒写库
        self.start_fatigue_live()
        return db_path

    def stop_camera(self) -> None:
        if self.camera_service is not None:
            # 先停推理（它们在读 camera_service.latest_frame），再停采集
            self.stop_fatigue_live()
            self.stop_face_metrics()
            self.stop_yawn_monitor()
            self.camera_service.stop()
            self.camera_service = None

    # --------------------------------------------------- 疲劳模型（实时判定）
    def _write_fatigue_row(self, frame: Dict[str, Any]) -> None:
        """逐秒的模型输入 + 判定结果写进 fatigue_rows 表。"""
        storage = getattr(getattr(self.writer, 'recorder', None), 'storage', None)
        if storage is None:
            return
        sec = frame.get('second')
        try:
            stamp = datetime.fromtimestamp(float(sec)).strftime('%Y-%m-%d %H:%M:%S.%f')
        except Exception:                             # noqa: BLE001
            stamp = None
        payload = dict(frame)
        try:
            self.writer.submit(
                lambda: storage.insert('fatigue_rows', json.dumps(payload, ensure_ascii=False),
                                       stamp))
        except Exception:                             # noqa: BLE001
            pass

    def start_fatigue_live(self) -> bool:
        """启动疲劳模型实时分析。模型不可用时静默跳过，不影响采集。"""
        if self.fatigue_live is not None:
            return True
        try:
            from analysis import physio_live, physio_model
            model = physio_model.load_model()
        except Exception as exc:                      # noqa: BLE001
            print('[疲劳] 模型不可用，跳过实时分析：{}'.format(str(exc)[:120]), flush=True)
            return False
        session = str(self.session_info.get('subject') or 'session')
        live = physio_live.LiveAnalysis(model, session, int(time.time()),
                                        save_frame=self._write_fatigue_row)
        self.fatigue_live = live
        recorder = getattr(self.writer, 'recorder', None)
        if recorder is not None:
            recorder.live = live
        live.start()
        print('[疲劳] 实时分析已启动（前 300 秒建个人基线）', flush=True)
        return True

    def stop_fatigue_live(self) -> None:
        live, self.fatigue_live = self.fatigue_live, None
        if live is None:
            return
        recorder = getattr(self.writer, 'recorder', None)
        if recorder is not None:
            recorder.live = None
        try:
            live.stop()
        except Exception:                             # noqa: BLE001
            pass
        row, error = live.snapshot()
        if row:
            print('[疲劳] 结束，最后一秒：{}'.format(
                row.get('label') or row.get('status') or '--'), flush=True)
        elif error:
            print('[疲劳] 结束，未产生判定：{}'.format(error), flush=True)

    def _forward_camera_frame(self, jpeg, width, height, index, stamp=None) -> None:
        """摄像头每帧的回调：转给转发线程。只入队，不做任何阻塞操作。"""
        service = getattr(self, 'forwarder', None)
        if service is None or not getattr(service, 'send_images', False):
            return
        try:
            service.offer_camera(jpeg, width, height, index)
        except Exception:                             # noqa: BLE001
            pass

    # --------------------------------------------------- 面部指标（只入库，不上界面）
    def _write_face_metrics(self, payload: Dict[str, Any], stamp: str) -> None:
        """把一帧面部指标写进会话库。走写库线程，不和其它采集抢 SQLite 锁。"""
        storage = getattr(getattr(self.writer, 'recorder', None), 'storage', None)
        if storage is None:
            return
        # 同时喂给疲劳模型：EAR / MAR 是模型五路输入里的两路
        live = getattr(self, 'fatigue_live', None)
        if live is not None:
            try:
                live.feed('face', {'ear_mean': payload.get('open_ratio'),
                                   'mar_inner': payload.get('mouth_mar'),
                                   'face_ok': payload.get('face_ok')}, stamp)
            except Exception:                         # noqa: BLE001
                pass
        text = json.dumps(payload, ensure_ascii=False)
        try:
            self.writer.submit(lambda: storage.insert('face_metrics', text, stamp))
        except Exception:                             # noqa: BLE001 - 写不进去也不能停采集
            pass

    def start_face_metrics(self) -> bool:
        """启动面部指标线程（EAR / MAR / 瞳孔 / 眨眼），结果只写 face_metrics 表。

        界面上不显示任何数值——采集页的瞳孔仍来自眼动仪，这里算的是摄像头
        画面推出的面部几何，两路互不干扰。
        """
        if self.eye_worker is not None and self.eye_worker.is_alive():
            return True
        if self.camera_service is None:
            return False
        cfg = self.cfg
        if not bool(getattr(cfg, 'face_metrics_enabled', True)):
            return False
        try:
            from devices.eye_worker import EyeWorker
        except Exception as exc:                      # noqa: BLE001 - 缺依赖不影响采集
            print('[面部指标] 加载失败：{}'.format(exc), flush=True)
            return False
        interval = float(getattr(cfg, 'face_metrics_interval', 0) or 0)
        worker = EyeWorker(self.camera_service, sink=self._write_face_metrics,
                           table='face_metrics', interval=interval)
        self.eye_worker = worker
        # 队列驱动：摄像头每帧直接推给 worker，比定时取 latest_frame 准得多
        if self.camera_service is not None:
            self.camera_service.add_frame_hook(worker.push)
        worker.start()
        print('[面部指标] 已启动（帧驱动），结果写入 face_metrics', flush=True)
        return True

    def stop_face_metrics(self) -> None:
        worker, self.eye_worker = self.eye_worker, None
        if worker is None:
            return
        # 先从帧回调里摘掉，避免重复启动时同一个 worker 被挂两次
        if self.camera_service is not None:
            try:
                self.camera_service.capture.frame_hooks.remove(worker.push)
            except (AttributeError, ValueError):
                pass
        try:
            worker.stop()
        except Exception:                             # noqa: BLE001
            pass

    # ------------------------------------------------------------- 打哈欠检测
    def _write_yawn_event(self, event: Dict[str, Any]) -> None:
        """把一次哈欠写进当前会话库，供事后分析用。

        走 SensorWriter 队列：推理线程只管判定，数据库写入由单线程串行执行，
        不会因为 SQLite 提交把推理卡住，也不会和其它采集写入抢锁。
        """
        storage = getattr(getattr(self.writer, 'recorder', None), 'storage', None)
        if storage is None:
            return
        payload = json.dumps(event, ensure_ascii=False)
        stamp = datetime.fromtimestamp(float(event['time'])).strftime(
            '%Y-%m-%d %H:%M:%S.%f')
        try:
            self.writer.submit(lambda: storage.insert('yawn_events', payload, stamp))
        except Exception:                             # noqa: BLE001 - 写不进去也不能影响检测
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
        monitor = YawnMonitor(
            self.camera_service,
            self.yawn_state,
            interval=getattr(cfg, 'vision_interval', 0.15),
            threshold=getattr(cfg, 'vision_threshold', 0.5),
            yawn_min_sec=getattr(cfg, 'vision_yawn_min_sec', 1.5),
            cooldown_sec=getattr(cfg, 'vision_cooldown_sec', 5.0),
            dip_grace_sec=getattr(cfg, 'vision_dip_grace', 0.3),
            face_backend=getattr(cfg, 'vision_backend', 'auto'),
            face_conf=getattr(cfg, 'vision_face_conf', 0.35),
            center_band=getattr(cfg, 'vision_center_band', 0.25),
            face_only=getattr(cfg, 'vision_face_only', True),
            on_event=self._write_yawn_event,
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

    # ------------------------------------------------------------- 设备准备
    def _eye_wanted(self) -> bool:
        """登录时是否勾选了眼动仪。

        没有设备列表（自检/离线）时按"没选"处理：眼动相关内容一律不出现，
        避免"没勾却看到眼动卡片"这种误会。
        """
        devices = (self.session_info or {}).get('devices')
        return bool(devices) and 'eye' in tuple(devices)

    def connect_devices(self) -> None:
        """一键连接：启动 BLE 扫描/连接 + 打开摄像头 + 眼动仪（勾了才连）。"""
        self.begin_acquisition()
        self._log_clock_once()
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
                self.start_camera(self._camera_start_config())
            except Exception as exc:                  # noqa: BLE001
                self.status.set('camera', 'error', '', str(exc))

        # 眼动仪：勾了才连；地址取准备页/配置里的值
        if self._eye_wanted() and self.eye_restart is not None:
            cfg = self.cfg
            self.status.set('eye', 'connecting', '', '正在连接眼动仪…')
            try:
                self.eye_service = self.eye_restart(cfg.eye_tcp_host, cfg.eye_tcp_port)
            except Exception as exc:                  # noqa: BLE001
                self.status.set('eye', 'error', '', str(exc))

    # ------------------------------------------------------------- 采集阶段
    def prompt_switch_session(self) -> None:
        """顶栏「切换会话」：弹登录框填新的人员/任务，然后热切换。"""
        from ui.profile import ProfileDialog

        try:
            profile = ProfileDialog.collect(self.cfg, self)
        except Exception as exc:                          # noqa: BLE001
            QMessageBox.warning(self, '打开不了会话信息', str(exc))
            return
        if profile is None:
            return                                        # 用户取消
        if getattr(profile, 'reviewing', False):
            QMessageBox.information(
                self, '仅回看模式',
                '「直接查看历史」不采集数据，不需要切换会话。')
            return
        try:
            path = self.switch_session(profile)
        except Exception as exc:                          # noqa: BLE001
            QMessageBox.warning(self, '切换会话失败', str(exc))
            return
        self.status_text.setText('已切换到新会话')
        QMessageBox.information(
            self, '已切换会话',
            '新会话：{}\n\n数据库：\n{}\n\n设备与摄像头没有断开，可以继续采集。'.format(
                profile.session_subdir(), path))

    def _storage(self):
        """当前写库线程用的 SensorDB（切换会话要拿它关旧库）。"""
        writer = getattr(self, 'writer', None)
        recorder = getattr(writer, 'recorder', None) if writer is not None else None
        return getattr(recorder, 'storage', None)

    def switch_session(self, profile) -> str:
        """运行中切换到新会话：停写 → flush → 关库 → 新建目录与库 → 恢复写入。

        换人不用重启进程，靠的是**会话与进程解耦**：
          * BLE 接收线程一直接在跑，数据只是往写库队列里塞；真正的换库动作
            提交进同一个队列，排在已入队任务之后，天然串行，不会写串库；
          * 摄像头只换「写到哪个库 / 哪个目录」，采集线程照常出帧，
            换的瞬间不重开设备（DShow 重开要 1~6 秒，换人会掉一段数据）。

        profile 需要有 name / task / session_subdir()（ui.profile.Profile）。
        """
        if self.writer is None:
            raise RuntimeError('没有写库线程，无法切换会话')
        from core.db_storage import SensorDB

        old_storage = self._storage()
        if old_storage is None:
            raise RuntimeError('没有存储对象，无法切换会话')

        new_storage = SensorDB(
            data_dir=getattr(old_storage, 'data_dir', None) or DATA_DIR,
            commit_interval=getattr(old_storage, 'commit_interval', 0.5),
            commit_rows=getattr(old_storage, 'commit_rows', 2000),
            session_subdir=profile.session_subdir())

        def _swap():
            # 这段在写库线程里执行：它前面所有入库任务都已落地，之后的任务
            # 才会看到新的 storage，因此不会出现「旧库关了还有任务写它」
            try:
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
                                     getattr(self.cfg, 'server_port', 0)),
        })
        self.session_info['profile'] = profile
        # 新会话：曲线清空、采集基线重记，避免「这次采到没有」用上一场的存量
        self.buffers.reset()
        self.begin_acquisition()
        self._clock_logged = False        # 新会话要重新记一条时钟状态
        self._log_clock_once()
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
        if self.eye_service is not None:
            try:
                self.eye_service.stop()
            except Exception:                          # noqa: BLE001
                pass
            self.eye_service = None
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
                'pupil': (counters.get('pupil_samples', 0)
                          - self._prev_counters.get('pupil_samples', 0)) / dt,
            }
        self._prev_counters = dict(counters)
        self._last_tick = now
        snapshot['rates'] = rates
        self.last_rates = rates

        # 每 30 秒把延时统计写一行进会话库，事后可对着测试记录复算
        self._latency_ticks = getattr(self, '_latency_ticks', 0) + 1
        if self._latency_ticks % 30 == 0:
            from core import latency
            storage = self._storage()
            if storage is not None:
                latency.record_to(storage)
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
