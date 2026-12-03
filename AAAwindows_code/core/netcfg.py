# -*- coding: utf-8 -*-
"""本机网卡地址：读当前配置、改 IPv4 地址（netsh），以及管理员权限判断。

为什么单独一层：登录页要「默认显示当前地址、改之前确认、改完真的生效」，
这三件事都依赖系统命令。把命令调用集中在这里，界面只负责展示与确认，
出问题时也只需要看这一个文件。

**改地址是高风险操作**：会断网、可能断开正在采集的链路。所以：
  * 只改 IPv4 地址，掩码与网关**沿用当前值**，不凭空造；
  * 调用前必须拿到「旧配置」，供确认框展示与失败回滚；
  * 只在用户明确确认后调用，代码里不存在自动改地址的路径。
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
from typing import Any, Dict, List, Optional, Tuple

_IPV4_RE = re.compile(r'\b(\d{1,3}(?:\.\d{1,3}){3})\b')


def is_admin() -> bool:
    """当前进程是否具备管理员权限。"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                                  # noqa: BLE001 - 非 Windows/受限环境
        return False


def _decode(raw: bytes) -> str:
    for encoding in ('gbk', 'utf-8'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', 'replace')


def _run(args: List[str], timeout: float = 8.0) -> Tuple[int, str]:
    try:
        completed = subprocess.run(args, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return 127, '命令不存在：{}'.format(args[0])
    except subprocess.TimeoutExpired:
        return 124, '命令超时'
    return completed.returncode, _decode((completed.stdout or b'') + (completed.stderr or b''))


def list_adapters() -> List[Dict[str, Any]]:
    """列出 IPv4 地址配置： [{name, ip, mask, gateway}]。

    解析 `netsh interface ipv4 show addresses`。不同系统语言下标签不同，
    所以不按标签匹配，而按结构判断：
      * 含引号的行 → 接口名（第一个引号里的内容）；
      * 含 `IP 地址 / IP Address` 或直接出现 IPv4 且该行不是掩码行 → 地址；
      * 含 `掩码 / Mask` → 掩码；
      * 含 `网关 / Gateway` → 网关。
    """
    code, text = _run(['netsh', 'interface', 'ipv4', 'show', 'addresses'])
    if code != 0:
        return []

    adapters: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in text.splitlines():
        quoted = re.search(r'"([^"]+)"', line)
        if quoted:
            if current and current.get('ip'):
                adapters.append(current)
            current = {'name': quoted.group(1), 'ip': '', 'mask': '', 'gateway': ''}
            continue
        if current is None:
            continue
        lowered = line.lower()
        matches = _IPV4_RE.findall(line)
        if not matches:
            continue
        if '掩码' in line or 'mask' in lowered:
            # netsh 这行形如「子网前缀: 192.168.31.0/24 (掩码 255.255.255.0)」，
            # 第一个 IPv4 是网段地址，掩码在最后——取最后一个才是对的
            current['mask'] = matches[-1]
            continue
        value = matches[0]
        if '网关' in line or 'gateway' in lowered:
            current['gateway'] = value
        elif not current['ip']:
            current['ip'] = value
    if current and current.get('ip'):
        adapters.append(current)
    return adapters


def primary_adapter() -> Optional[Dict[str, Any]]:
    """挑一个「当前正在用」的地址：优先有网关的，其次任意非 127 的。"""
    adapters = [item for item in list_adapters() if item.get('ip')]
    for item in adapters:
        if item.get('gateway'):
            return item
    for item in adapters:
        if not item['ip'].startswith('127.'):
            return item
    return adapters[0] if adapters else None


def current_ip() -> str:
    """当前本机 IPv4；取不到时回退到 socket 探测，再不行返回空串。"""
    adapter = primary_adapter()
    if adapter and adapter.get('ip'):
        return adapter['ip']
    try:
        import socket
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.settimeout(0.3)
        probe.connect(('223.5.5.5', 53))
        ip = probe.getsockname()[0]
        probe.close()
        return ip if ip and not ip.startswith('127.') else ''
    except OSError:
        return ''


def plan_change(new_ip: str, adapter_name: str = '') -> Dict[str, Any]:
    """构造一次改址计划（不执行）：旧配置、新配置、以及是否真的需要改。

    掩码与网关沿用当前值；当前没有掩码时给 255.255.255.0，并在计划里标注来源，
    让确认框能说清楚"这些值是从哪来的"。
    """
    adapters = list_adapters()
    target = None
    if adapter_name:
        target = next((item for item in adapters if item['name'] == adapter_name), None)
    if target is None:
        target = primary_adapter()
    if target is None:
        return {'ok': False, 'error': '读不到本机网卡配置（netsh 无输出）'}

    old_ip = target.get('ip') or ''
    mask = target.get('mask') or '255.255.255.0'
    gateway = target.get('gateway') or ''
    mask_from = '当前网卡' if target.get('mask') else '默认 255.255.255.0'
    return {
        'ok': True,
        'adapter': target['name'],
        'old_ip': old_ip,
        'new_ip': new_ip,
        'mask': mask,
        'gateway': gateway,
        'mask_from': mask_from,
        'changed': bool(new_ip) and new_ip != old_ip,
    }


def apply_ip(plan: Dict[str, Any]) -> Tuple[bool, str]:
    """按计划改网卡 IPv4 地址。调用方必须先让用户确认。

    `netsh interface ipv4 set address name="<接口>" static <ip> <mask> [gateway]`
    """
    if not plan.get('ok'):
        return False, plan.get('error') or '计划无效'
    if not plan.get('changed'):
        return True, '地址未变，无需修改'
    if not is_admin():
        return False, '需要管理员权限：请以管理员身份运行本程序'

    args = ['netsh', 'interface', 'ipv4', 'set', 'address',
            'name={}'.format(plan['adapter']), 'source=static',
            'address={}'.format(plan['new_ip']), 'mask={}'.format(plan['mask'])]
    if plan.get('gateway'):
        args.append('gateway={}'.format(plan['gateway']))
    code, text = _run(args, timeout=15.0)
    if code == 0:
        return True, text.strip() or '已修改为 {}'.format(plan['new_ip'])
    return False, text.strip() or 'netsh 返回码 {}'.format(code)


def rollback(plan: Dict[str, Any]) -> Tuple[bool, str]:
    """把地址改回旧值（改址后连不上时用）。"""
    if not plan.get('old_ip'):
        return False, '没有记录旧地址，无法回滚'
    back = dict(plan, new_ip=plan['old_ip'], changed=True)
    return apply_ip(back)


def validate_ip(text: str) -> Tuple[bool, str]:
    """校验 IPv4 字面量（不做网段/掩码推断，避免替用户瞎猜）。"""
    text = (text or '').strip()
    parts = text.split('.')
    if len(parts) != 4:
        return False, '格式应为 a.b.c.d'
    for part in parts:
        if not part.isdigit() or not 0 <= int(part) <= 255:
            return False, '每段必须是 0~255 的数字'
    if text.startswith('0.') or text.startswith('127.'):
        return False, '不能使用 0.x / 127.x 地址'
    return True, ''
