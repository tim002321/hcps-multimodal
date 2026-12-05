# -*- coding: utf-8 -*-
"""网络地址的持久化：眼动仪地址与总线上传（服务器）地址，写回 config.ini。

改地址的入口在「眼动仪」页的地址表单（`ui/pages_extra.EyePage`），本模块只做两件事：
把值写进配置文件、把值同步到内存里的 `Config`。没有窗口代码，便于单独测试。

写回方式说明：**不用 configparser 回写整份文件**。config.ini 里每一条都有中文注释，
configparser 写一遍会把注释全丢掉，以后再没人看得懂那些阈值为什么这么设。
这里按行改：只替换目标 `key=value` 那一行，其余原样保留；键不存在才在该段末尾补一行。
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Optional, Tuple

from core.config import CONFIG_PATH, Config


def update_ini_values(path: str, updates: Dict[Tuple[str, str], str]) -> List[str]:
    """按行更新 ini，保留注释与顺序，返回没能写入的错误信息（空列表表示全成功）。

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
    for section_name, key in list(pending.keys()):
        value = pending.pop((section_name, key))
        new_line = '{}={}\n'.format(key, value)
        if section_name in insert_at:
            position = insert_at[section_name] + 1
            out.insert(position, new_line)
            for name, index in list(insert_at.items()):
                if index >= position:            # 后面各段整体下移一行
                    insert_at[name] = index + 1
            insert_at[section_name] = position
        else:
            if out and not out[-1].endswith('\n'):
                out[-1] += '\n'
            out.append('\n[{}]\n'.format(section_name))
            out.append(new_line)
            insert_at[section_name] = len(out) - 1

    with open(path, 'w', encoding='utf-8', newline='\n') as handle:
        handle.writelines(out)
    return []


def save_network(values: Dict[str, object], path: Optional[str] = None) -> List[str]:
    """把四个地址写回 config.ini，返回错误信息（空列表 = 成功）。"""
    updates = {
        ('devices', 'eye_tcp_host'): str(values['eye_host']),
        ('devices', 'eye_tcp_port'): str(values['eye_port']),
    }
    # 服务器地址已从界面移除（数据转发改用 [forward]），旧调用方仍可传
    if values.get('server_host'):
        updates[('server', 'host')] = str(values['server_host'])
        updates[('server', 'port')] = str(values.get('server_port', 0))
    if values.get('local_ip'):
        updates[('net', 'local_ip')] = str(values['local_ip'])
    return update_ini_values(path or CONFIG_PATH, updates)


def with_network(cfg: Config, values: Dict[str, object]) -> Config:
    """Config 是 frozen dataclass，不能原地改；换一个新对象给界面用。"""
    import dataclasses

    extra = {}
    if values.get('local_ip'):
        extra['local_ip'] = str(values['local_ip'])
    if values.get('server_host'):
        extra['server_host'] = str(values['server_host'])
        extra['server_port'] = int(values.get('server_port', 0))
    return dataclasses.replace(
        cfg,
        eye_tcp_host=str(values['eye_host']),
        eye_tcp_port=int(values['eye_port']),
        **extra)


def save_forward(values: Dict[str, object], path: Optional[str] = None) -> List[str]:
    """把数据转发参数写回 config.ini 的 [forward] 段（注释与顺序原样保留）。

    `values` 形如 {'enabled': True, 'link': 'tcp', 'host': '192.0.2.10',
                   'net_port': 9100, 'hz': 0}
    """
    updates = {
        ('forward', 'enabled'): 'true' if values.get('enabled') else 'false',
        ('forward', 'link'): str(values.get('link', 'udp')),
        ('forward', 'host'): str(values.get('host', '127.0.0.1')),
        ('forward', 'net_port'): str(int(values.get('net_port', 9100))),
        ('forward', 'hz'): '{:g}'.format(float(values.get('hz', 200))),
        ('forward', 'images'): 'true' if values.get('images') else 'false',
    }
    return update_ini_values(path or CONFIG_PATH, updates)
