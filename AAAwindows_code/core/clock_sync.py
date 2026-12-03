# -*- coding: utf-8 -*-
"""本机时钟状态：查 Windows 时间服务当前用的源与相位偏差，并把结果记进会话库。

协议 1.2a-6 要「基于本地时钟的授时」。平台这一版不做对外授时（不给设备下发校时），
只做**可核查**的那一半：

1. 启动时查一次本机时钟源（`w32tm /query /status`），把 源 / 相位偏差 / 上次同步时间
   写一条 `time_sync` 记录进会话库 —— 事后能证明"这批数据是在什么时钟状态下采的"；
2. 界面上把偏差显示出来，超过阈值标红；
3. 眼动如果用设备时间（`eye_use_device_time=true`），把设备时钟与本机的差值一起看。

为什么用 w32tm 而不是自己算：偏差的权威来源是系统时间服务，自己拿本机时间和自己比没有意义。
取不到时明确返回 available=False，不编一个 0。
"""
from __future__ import annotations

import re
import subprocess
from datetime import datetime
from typing import Any, Dict, Optional

TIME_FORMAT = '%Y-%m-%d %H:%M:%S.%f'

_SOURCE_RE = re.compile(r'^\s*(?:源|Source)\s*[:：]\s*(.+?)\s*$')
_OFFSET_RE = re.compile(r'(?:相位偏移|Phase Offset)\s*[:：]\s*(-?[\d.eE+]+)\s*s')
_SYNC_RE = re.compile(r'^\s*(?:上次成功同步时间|Last Successful Sync Time)\s*[:：]\s*(.+?)\s*$')


def _run_w32tm() -> tuple[str, str]:
    """跑一次 w32tm，返回 (输出文本, 错误说明)。中文系统输出是 GBK，按 OEM 解码。"""
    try:
        # 必须带 /verbose：本机实测，不带时输出里没有「相位偏移」这一行，
        # 界面就只能显示"未给偏差"。
        completed = subprocess.run(['w32tm', '/query', '/status', '/verbose'],
                                   capture_output=True, timeout=6)
    except FileNotFoundError:
        return '', 'w32tm 不可用（系统未安装时间服务组件）'
    except subprocess.TimeoutExpired:
        return '', 'w32tm 超时（6 秒）'
    except OSError as exc:
        return '', 'w32tm 执行失败：{}'.format(exc)

    raw = completed.stdout or b''
    for encoding in ('gbk', 'utf-8'):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode('utf-8', 'replace')

    if completed.returncode != 0 and not text.strip():
        return '', 'w32tm 返回码 {}'.format(completed.returncode)
    return text, ''


def probe() -> Dict[str, Any]:
    """查本机时钟：{available, source, offset_sec, last_sync, error, raw}。"""
    text, error = _run_w32tm()
    info: Dict[str, Any] = {'available': False, 'source': '', 'offset_sec': None,
                            'last_sync': '', 'error': error, 'raw': text[:600]}
    if not text:
        return info

    for line in text.splitlines():
        match = _SOURCE_RE.match(line)
        if match and not info['source']:
            info['source'] = match.group(1)
            continue
        match = _SYNC_RE.match(line)
        if match and not info['last_sync']:
            info['last_sync'] = match.group(1)

    match = _OFFSET_RE.search(text)
    if match:
        try:
            info['offset_sec'] = float(match.group(1))
        except ValueError:
            info['offset_sec'] = None

    # 有源或有偏差就算查到了；两项都没有（比如服务停了）仍按不可用处理
    info['available'] = bool(info['source'] or info['offset_sec'] is not None)
    if not info['available']:
        info['error'] = info['error'] or '未解析到时钟源（时间服务可能未启动）'
        # 服务没起是现场最常见的情况，把话说清楚，别让人去猜（0x80070426 就是它）
        if '0x80070426' in text or '服务尚未启动' in text:
            info['service_down'] = True
            info['error'] = ('Windows 时间服务未启动（0x80070426）：'
                             'services.msc 里启动 Windows Time 后重启程序即可读到偏差')
    return info


def record(storage, info: Optional[Dict[str, Any]] = None, table: str = 'time_sync') -> bool:
    """把一次时钟检查写进会话库，返回是否写入。"""
    if storage is None:
        return False
    info = dict(info or probe())
    info['checked_at'] = datetime.now().strftime(TIME_FORMAT)
    info['offset_ms'] = (round(info['offset_sec'] * 1000.0, 3)
                         if info.get('offset_sec') is not None else None)
    try:
        storage.insert(table, info)
        return True
    except Exception as exc:                     # noqa: BLE001 - 时钟记录失败不该拦住采集
        print('[时钟] 写 time_sync 失败：{}'.format(exc), flush=True)
        return False


def describe(info: Optional[Dict[str, Any]], warn_sec: float = 1.0) -> tuple[str, str]:
    """给界面用的一句话 + 颜色档位（ok / warn / bad / unknown）。

    措辞原则：**服务没开不等于"功能坏了"**。这时本机照样按 CMOS 走，只是没有一个
    外部基准可以算偏差，所以文案要说清"时间可用、偏差不可测"，而不是甩一串错误码。
    """
    if not info:
        return '本机时钟：未检测', 'unknown'
    if not info.get('available'):
        if info.get('service_down'):
            return ('本机时钟：本地 CMOS（Windows 时间服务未启动，偏差不可测）'
                    '，可点「启动时间服务」'), 'warn'
        return '本机时钟：{}'.format(info.get('error') or '未取到时钟源'), 'unknown'

    source = info.get('source') or '（未知源）'
    offset = info.get('offset_sec')
    if offset is None:
        return '本机时钟：{}（未给偏差）'.format(source), 'ok'
    millis = offset * 1000.0
    level = 'bad' if abs(offset) >= warn_sec else 'ok'
    return '本机时钟：{}，偏差 {:+.0f} ms'.format(source, millis), level
