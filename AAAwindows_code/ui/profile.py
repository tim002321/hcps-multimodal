# -*- coding: utf-8 -*-
"""登录 / 任务信息录入。

进入程序先弹这个对话框，把「谁、做什么任务、什么时候」定下来：

    人员姓名  +  任务名  +  时间   →   会话目录  data/<人员姓名>/<任务名>_<时间>/

**第一级目录是人员姓名**，同一个人做多次任务的数据会落在同一个文件夹下，
回放时先选人、再选那一次任务。

另外留了一个**总线上传地址**（IP），写入 `config.ini` 的 `[server] host`。

`Profile` 是纯数据，`ProfileDialog` 只负责收，两者都不碰采集逻辑，
所以命令行入口（main.py）也可以不带界面直接用 `Profile`。
"""
from __future__ import annotations

import socket
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Tuple

from PyQt5.QtCore import QDateTime, Qt
from PyQt5.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QDateTimeEdit,
                             QDialog, QFormLayout, QFrame, QHBoxLayout, QLabel,
                             QLineEdit, QPushButton, QRadioButton, QVBoxLayout)

from core.config import Config
from ui import theme
from ui.widgets import label

# 可选的测量工具：键与 ui/replay.py 的 INSTRUMENTS 一致。
# 第三列 = 是否「预留设备」：预留的也能勾（进去看得到页面），但采不到数据，
# 所以采集段的完成判定会把它排除在外 —— 全选预留设备时直接允许跳过采集。
DEVICE_CHOICES = [
    ('ecg', '心电贴', False),
    ('bracelet', '手环', False),
    ('camera', '摄像头', False),
    ('emg', '表面肌电', True),
    ('eye', '眼动仪', True),
]

# 悬停提示：为什么默认没勾、勾了要怎么才有数据。
# 眼动仪已经能出数据了，但接收端要显式打开（config.ini 的 eye_enabled 或 --eye），
# 所以在登录界面仍然默认不勾 —— 免得用户以为勾上就该有数字。
DEVICE_TIPS = {
    'emg': '预留设备：页面可用，但当前版本不产生数据',
    'eye': '勾选后在「设备准备」页填眼动仪地址并连接（默认 TCP 192.168.2.98:7901）',
}

# 真正能产出数据的设备；其余都是预留
DATA_DEVICES = ('ecg', 'bracelet', 'camera', 'eye')

# 登录界面专用样式：面向客户演示，字号比主界面再大一档
LOGIN_QSS = """
QDialog { background-color: #F2F5FA; }
QFrame#LoginCard {
    background-color: #FFFFFF; border: 1px solid #C9D6E8; border-radius: 10px;
}
QLabel#LoginTitle { font-size: 26pt; font-weight: bold; color: #1F5FA8; }
QLabel#LoginSub { font-size: 12pt; color: #6B6B6B; }
QLabel#LoginLabel { font-size: 14pt; color: #2B2B2B; }
QLineEdit {
    font-size: 15pt; padding: 10px 14px; min-height: 30px;
    border: 1px solid #B9C8DD; border-radius: 6px; background: #FFFFFF;
}
QDateTimeEdit {
    font-size: 15pt; padding: 10px 14px; padding-right: 34px; min-height: 30px;
    border: 1px solid #B9C8DD; border-radius: 6px; background: #FFFFFF;
}
QDateTimeEdit::drop-down { width: 30px; border: none; }
QLineEdit:focus, QDateTimeEdit:focus { border: 2px solid #2E6DB4; }
QRadioButton, QCheckBox { font-size: 13pt; spacing: 10px; }
QPushButton {
    font-size: 14pt; padding: 12px 34px; border-radius: 6px;
    border: 1px solid #B9C8DD; background: #FFFFFF;
}
QPushButton#Primary {
    background-color: #2E6DB4; color: #FFFFFF; border: 1px solid #1F5FA8;
    font-weight: bold;
}
QPushButton#Primary:hover { background-color: #3A7BD5; }
"""


@dataclass(frozen=True)
class Profile:
    """一次任务的身份信息。"""

    name: str                       # 人员姓名（第一级目录）
    task: str                       # 任务名
    started_at: datetime            # 时间（目录名后缀）
    server_host: str = '127.0.0.1'  # 总线上传地址（在设备准备页配置）
    local_ip: str = ''              # 本机地址（登录页确认后可能已被修改）
    # 这次要用哪些测量工具。键与 ui/replay.py 的 INSTRUMENTS 对齐。
    devices: Tuple[str, ...] = ('ecg', 'bracelet', 'camera')
    # 'record' 采集新数据 | 'review' 不进采集，直接看历史（回放 + 分析）
    mode: str = 'record'
    # 部署形态：'ground' 地面（本机） | 'host' 上机（上位机）
    host_mode: str = 'ground'

    @property
    def reviewing(self) -> bool:
        return self.mode == 'review'

    def session_subdir(self) -> str:
        """会话子目录：`<人员姓名>/<任务名>_<YYYYmmdd_HHMMSS>`。

        人员姓名做第一级文件夹，同一个人的多次任务都归在它下面。
        """
        return '{}/{}'.format(_safe(self.name), self.folder_name())

    def folder_name(self) -> str:
        return '{}_{}'.format(_safe(self.task), self.started_at.strftime('%Y%m%d_%H%M%S'))


def local_ip() -> str:
    """本机在局域网里的地址（登录界面默认值，可在确认后修改）。

    用 UDP 连一下外部地址取默认出口 IP —— 不会真的发包，只是查路由表，
    所以没网也能拿到本机网卡地址；实在拿不到就退回主机名解析。
    """
    try:
        from core import netcfg
        value = netcfg.current_ip()
        if value:
            return value
    except Exception:                        # noqa: BLE001 - 取不到就退回下面的探测
        pass
    for probe in (('8.8.8.8', 80), ('223.5.5.5', 53)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(0.2)
                sock.connect(probe)
                address = sock.getsockname()[0]
            if address and not address.startswith('127.'):
                return address
        except OSError:
            continue
    try:
        address = socket.gethostbyname(socket.gethostname())
        if address:
            return address
    except OSError:
        pass
    return '127.0.0.1'


def _safe(text: str, fallback: str = '未命名') -> str:
    cleaned = ''.join(ch for ch in (text or '').strip() if ch not in '\\/:*?"<>|')
    return cleaned or fallback


class ProfileDialog(QDialog):
    """任务信息录入窗（登录界面）。全屏显示，字号按客户演示的尺寸放大。"""

    def __init__(self, cfg: Optional[Config] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle('新建任务')
        self.setModal(True)
        # 全屏的前提是别被 sizeHint 压成一个小窗：给一个够大的最小尺寸，
        # 即使窗口管理器不认 showMaximized，界面也不会缩成巴掌大。
        self.setMinimumSize(theme.scaled(900), theme.scaled(640))
        self.setStyleSheet(theme.QSS + LOGIN_QSS)
        # cfg 保留：服务器地址等默认值从它取（本机 IP 走系统读取/确认修改）
        self.cfg = cfg

        root = QVBoxLayout(self)
        root.setContentsMargins(40, 32, 40, 32)
        root.addStretch(1)

        card = QFrame()
        card.setObjectName('LoginCard')
        card.setMaximumWidth(theme.scaled(1180))
        body = QVBoxLayout(card)
        body.setContentsMargins(64, 48, 64, 48)
        body.setSpacing(22)

        body.addWidget(label('新建任务', 'LoginTitle'))
        body.addWidget(label('填写本次采集的人员与任务信息', 'LoginSub'))

        mode_row = QHBoxLayout()
        mode_row.setSpacing(28)
        self.record_radio = QRadioButton('开始采集')
        self.record_radio.setChecked(True)
        self.review_radio = QRadioButton('查看历史数据')
        self.record_radio.toggled.connect(self._sync_mode)
        mode_row.addWidget(self.record_radio)
        mode_row.addWidget(self.review_radio)
        mode_row.addStretch(1)
        body.addLayout(mode_row)
        # 同一个窗口里有多组单选时，Qt 默认按 parent 互斥 —— 不分组的话
        # 点下面「上机」会把上面「开始采集」取消掉。
        self.mode_group = QButtonGroup(self)
        for button in (self.record_radio, self.review_radio):
            self.mode_group.addButton(button)

        form = QFormLayout()
        form.setSpacing(14)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText('姓名')
        form.addRow(self._form_label('人员姓名'), self.name_edit)

        self.task_edit = QLineEdit()
        self.task_edit.setPlaceholderText('任务名')
        form.addRow(self._form_label('任务名'), self.task_edit)

        self.time_edit = QDateTimeEdit(QDateTime.currentDateTime())
        self.time_edit.setDisplayFormat('yyyy-MM-dd HH:mm:ss')
        self.time_edit.setCalendarPopup(True)
        form.addRow(self._form_label('时间'), self.time_edit)

        host_row = QHBoxLayout()
        host_row.setSpacing(28)
        self.ground_radio = QRadioButton('地面')
        self.ground_radio.setChecked(True)
        self.host_radio = QRadioButton('上机')
        self.host_radio.toggled.connect(self._sync_host_mode)
        host_row.addWidget(self.ground_radio)
        host_row.addWidget(self.host_radio)
        host_row.addStretch(1)
        form.addRow(self._form_label('部署'), host_row)
        self.host_group = QButtonGroup(self)
        for button in (self.ground_radio, self.host_radio):
            self.host_group.addButton(button)

        self.ip_edit = QLineEdit(local_ip())
        self.ip_edit.setToolTip('默认为当前本机地址。改动会真的修改本机网卡 IPv4（需管理员权限），'
                                '点「开始」时二次确认后才生效；不改就保持现状。')
        form.addRow(self._form_label('本机 IP'), self.ip_edit)
        body.addLayout(form)

        self.ip_hint = label('默认取当前网卡地址；修改会改动本机网络设置（需管理员），点「开始」时确认后生效',
                             'LoginSub')
        self.ip_hint.setStyleSheet('color: #7A7A7A; font-size: 12pt;')
        body.addWidget(self.ip_hint)

        self.host_hint = label('请确认 IP 地址和上位机的地址一致，可连接', 'LoginSub')
        self.host_hint.setStyleSheet('color: #C00000; font-size: 13pt;')
        self.host_hint.setVisible(False)
        body.addWidget(self.host_hint)

        device_row = QHBoxLayout()
        device_row.setSpacing(22)
        device_row.addWidget(self._form_label('测量工具'))
        self.device_boxes = {}
        for key, name, reserved in DEVICE_CHOICES:
            box = QCheckBox(name)
            box.setChecked(not reserved)
            if key in DEVICE_TIPS:
                box.setToolTip(DEVICE_TIPS[key])
            self.device_boxes[key] = box
            device_row.addWidget(box)
        device_row.addStretch(1)
        body.addLayout(device_row)

        body.addSpacing(8)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton('取消')
        self.cancel_button.clicked.connect(self.reject)
        self.ok_button = QPushButton('开始')
        self.ok_button.setObjectName('Primary')
        self.ok_button.setMinimumWidth(theme.scaled(220))
        self.ok_button.clicked.connect(self._accept_if_valid)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.ok_button)
        body.addLayout(buttons)

        root.addWidget(card, 0, Qt.AlignHCenter)
        root.addStretch(1)

        self._sync_mode()

    @staticmethod
    def _form_label(text: str) -> QLabel:
        item = label(text, 'LoginLabel')
        item.setMinimumWidth(theme.scaled(120))
        return item

    # ------------------------------------------------------------------
    def _sync_mode(self) -> None:
        """查看历史时不需要填人员和任务，直接灰掉。"""
        reviewing = self.review_radio.isChecked()
        for widget in (self.name_edit, self.task_edit, self.time_edit):
            widget.setEnabled(not reviewing)
            widget.setStyleSheet(
                'color: #9A9A9A; background-color: #F0F0F0;' if reviewing else '')
        self.ok_button.setText('进入' if reviewing else '开始')

    def _sync_host_mode(self) -> None:
        """选「上机」时提醒确认 IP 与上位机一致。"""
        self.host_hint.setVisible(self.host_radio.isChecked())

    def _build(self) -> Profile:
        """收集窗口上的值。注意：**不回写 config.ini**——configparser 写文件会把
        里面的中文注释全丢掉，地址只在本次会话生效。"""
        qdt = self.time_edit.dateTime()
        started = datetime(qdt.date().year(), qdt.date().month(), qdt.date().day(),
                           qdt.time().hour(), qdt.time().minute(), qdt.time().second())
        devices = tuple(key for key, box in self.device_boxes.items() if box.isChecked())
        return Profile(
            name=self.name_edit.text().strip() or '临时',
            task=self.task_edit.text().strip() or '未命名任务',
            started_at=started,
            server_host=getattr(self.cfg, 'server_host', '127.0.0.1') or '127.0.0.1',
            local_ip=self.ip_edit.text().strip(),
            devices=devices or ('ecg',),
            mode='review' if self.review_radio.isChecked() else 'record',
            host_mode='host' if self.host_radio.isChecked() else 'ground',
        )

    def _accept_if_valid(self) -> None:
        if self.review_radio.isChecked():
            self.accept()
            return
        if not self.name_edit.text().strip():
            self.name_edit.setFocus()
            return
        if not self._confirm_local_ip():
            return
        self.accept()

    def _confirm_local_ip(self) -> bool:
        """本机 IP 有改动时：校验 → 确认框 → 真正改网卡。返回是否继续启动。

        规则（按需求）：默认显示当前地址；不改就不动；要改必须确认；
        改失败就拦在这里，不带着错误地址进采集。
        """
        from PyQt5.QtWidgets import QMessageBox

        from core import netcfg

        wanted = self.ip_edit.text().strip()
        ok, reason = netcfg.validate_ip(wanted)
        if not ok:
            QMessageBox.warning(self, 'IP 地址无效', reason)
            return False

        plan = netcfg.plan_change(wanted)
        if not plan.get('ok'):
            QMessageBox.warning(self, '读不到网卡配置', plan.get('error') or '未知原因')
            return False
        if not plan.get('changed'):
            return True                                   # 没改，直接开始

        mask_note = plan['mask']
        if plan.get('mask_from') != '当前网卡':
            mask_note += '（{}）'.format(plan['mask_from'])
        answer = QMessageBox.question(
            self, '确认修改本机 IP',
            '将修改网卡「{}」的 IPv4 地址：\n\n'
            '    当前：{}\n    改为：{}\n    掩码：{}\n    网关：{}\n\n'
            '这会短暂断开网络，正在连接的上位机/共享目录可能中断。继续？'
            .format(plan['adapter'], plan['old_ip'] or '（无）', plan['new_ip'],
                    mask_note, plan['gateway'] or '（无，保持不设）'),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            self.ip_edit.setText(plan['old_ip'])
            return False

        ok, detail = netcfg.apply_ip(plan)
        if not ok:
            QMessageBox.warning(
                self, '修改失败',
                '{}'.format(detail) + '\n\n可以先用「取消」退出，改用系统网络设置手动修改。')
            return False
        QMessageBox.information(self, '已修改', '本机地址已改为 {}。'.format(plan['new_ip']))
        return True

    # ------------------------------------------------------------------
    def profile(self) -> Profile:
        """对话框 accept 之后取结果。"""
        return self._build()

    @staticmethod
    def collect(cfg: Optional[Config] = None, parent=None) -> Optional[Profile]:
        """全屏弹出对话框；用户点「开始」返回 Profile，点取消返回 None。"""
        dialog = ProfileDialog(cfg, parent)
        screen = QApplication.desktop().availableGeometry()
        dialog.resize(screen.width(), screen.height())
        dialog.showMaximized()
        if dialog.exec_() == QDialog.Accepted:
            return dialog._build()
        return None
