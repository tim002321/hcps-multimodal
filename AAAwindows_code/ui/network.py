# -*- coding: utf-8 -*-
"""网络设置：眼动仪地址与总线上传（服务器）地址，改完写回 config.ini。

为什么单独一个对话框、而不是塞进登录页：
    * 登录页填的地址只在本次会话生效（`ui/profile.py` 明确不回写），
      现场换网段后每次启动都要重填；
    * 眼动仪的地址以前只能改 config.ini，采集时发现连错机器要退程序。

写回方式说明：**不用 configparser 回写整份文件**。config.ini 里每一条都有中文注释，
configparser 写一遍会把注释全丢掉，以后再没人看得懂那些阈值为什么这么设。
这里按行改：只替换目标 `key=value` 那一行，其余原样保留；键不存在才在该段末尾补一行。
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Optional, Tuple

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
                             QSpinBox, QVBoxLayout)

from core.config import CONFIG_PATH, Config
from ui import theme


def update_ini_values(path: str, updates: Dict[Tuple[str, str], str]) -> List[str]:
    """按行更新 ini，保留注释与顺序，返回没能写入的键（空列表表示全成功）。

    `updates` 形如 {('devices', 'eye_tcp_host'): '192.168.2.99'}。
    """
    if not os.path.exists(path):
        return ['{} 不存在'.format(path)]

    with open(path, 'r', encoding='utf-8', errors='replace') as handle:
        lines = handle.readlines()

    pending = dict(updates)
    section = ''
    out: List[str] = []
    insert_at: Dict[str, int] = {}          # 每个段最后一个有效行的下标，用于补键

    for line in lines:
        stripped = line.strip()
        if stripped.startswith('[') and stripped.endswith(']'):
            section = stripped[1:-1].strip()
            out.append(line)
            insert_at[section] = len(out) - 1
            continue

        matched = re.match(r'^(\s*)([A-Za-z0-9_]+)(\s*)=', line)
        if matched and section:
            key = matched.group(2)
            if (section, key) in pending:
                out.append('{}{}={}\n'.format(matched.group(1), key,
                                              pending.pop((section, key))))
                insert_at[section] = len(out) - 1
                continue
            if not stripped.startswith('#'):
                insert_at[section] = len(out) - 1
        out.append(line)

    # 还有没写进去的键：在该段最后一行后面补，段不存在就新建到文末
    missing = list(pending.keys())
    for section_name, key in missing:
        value = pending.pop((section_name, key))
        new_line = '{}={}\n'.format(key, value)
        if section_name in insert_at:
            out.insert(insert_at[section_name] + 1, new_line)
            for name in insert_at:
                if insert_at[name] > insert_at[section_name]:
                    insert_at[name] += 1
            insert_at[section_name] += 1
        else:
            if out and not out[-1].endswith('\n'):
                out[-1] += '\n'
            out.append('\n[{}]\n'.format(section_name))
            out.append(new_line)

    with open(path, 'w', encoding='utf-8', newline='\n') as handle:
        handle.writelines(out)
    return []


class NetworkDialog(QDialog):
    """眼动仪 + 服务器两处地址。默认填当前配置，点「保存并应用」即生效。"""

    def __init__(self, cfg: Config, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle('网络设置')
        self.setMinimumWidth(460)
        self.setStyleSheet(theme.QSS)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        tip = QLabel('改完立即生效：眼动仪会断开重连，服务器地址用于总线上传。')
        tip.setWordWrap(True)
        tip.setStyleSheet('color: {};'.format(theme.PALETTE['text_dim']))
        layout.addWidget(tip)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)

        self.eye_host = QLineEdit(getattr(cfg, 'eye_tcp_host', '192.168.2.98'))
        self.eye_host.setPlaceholderText('例：192.168.2.98')
        self.eye_port = QSpinBox()
        self.eye_port.setRange(1, 65535)
        self.eye_port.setValue(int(getattr(cfg, 'eye_tcp_port', 7901)))

        self.server_host = QLineEdit(getattr(cfg, 'server_host', '127.0.0.1'))
        self.server_host.setPlaceholderText('例：192.168.2.10')
        self.server_port = QSpinBox()
        self.server_port.setRange(1, 65535)
        self.server_port.setValue(int(getattr(cfg, 'server_port', 9000)))

        form.addRow('眼动仪地址', self.eye_host)
        form.addRow('眼动仪端口', self.eye_port)
        form.addRow('服务器地址', self.server_host)
        form.addRow('服务器端口', self.server_port)
        layout.addLayout(form)

        self.error = QLabel('')
        self.error.setStyleSheet('color: {};'.format(theme.PALETTE['red']))
        layout.addWidget(self.error)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText('保存并应用')
        buttons.button(QDialogButtonBox.Cancel).setText('取消')
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _accept_if_valid(self) -> None:
        host = self.eye_host.text().strip()
        server = self.server_host.text().strip()
        if not host or not server:
            self.error.setText('地址不能为空。')
            return
        if any(ch.isspace() for ch in host + server):
            self.error.setText('地址里不能有空格。')
            return
        self.accept()

    def values(self) -> Dict[str, object]:
        return {
            'eye_host': self.eye_host.text().strip(),
            'eye_port': int(self.eye_port.value()),
            'server_host': self.server_host.text().strip(),
            'server_port': int(self.server_port.value()),
        }


def save_network(values: Dict[str, object], path: Optional[str] = None) -> List[str]:
    """把四个地址写回 config.ini，返回失败信息（空列表 = 成功）。"""
    return update_ini_values(path or CONFIG_PATH, {
        ('devices', 'eye_tcp_host'): str(values['eye_host']),
        ('devices', 'eye_tcp_port'): str(values['eye_port']),
        ('server', 'host'): str(values['server_host']),
        ('server', 'port'): str(values['server_port']),
    })


def with_network(cfg: Config, values: Dict[str, object]) -> Config:
    """Config 是 frozen dataclass，不能原地改；换一个新对象给界面用。"""
    import dataclasses

    return dataclasses.replace(
        cfg,
        eye_tcp_host=str(values['eye_host']),
        eye_tcp_port=int(values['eye_port']),
        server_host=str(values['server_host']),
        server_port=int(values['server_port']))
