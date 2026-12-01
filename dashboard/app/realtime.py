# -*- coding: utf-8 -*-
"""SSE 广播中心。

为什么用 SSE 而不是 WebSocket：看板是**单向**的（服务端推、浏览器只收），
SSE 天生支持自动重连、走普通 HTTP、不需要额外协议握手，也不占一个双向连接。
主程序那边上报用普通 POST，两边都很简单。

两个并发细节：
1. 订阅者保存 (event_loop, queue)。上报来自 FastAPI 的线程池（同步端点），
   直接往 asyncio.Queue 里 put 是**不安全**的，必须 call_soon_threadsafe。
2. 队列满了丢最旧的一条：看板追不上时宁可丢几帧，也不能把服务端内存拖爆。
"""
from __future__ import annotations

import asyncio
import json
import threading
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from app.config import SETTINGS


class Hub:
    def __init__(self, queue_size: int) -> None:
        self._queue_size = queue_size
        self._subs: Dict[str, List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = \
            defaultdict(list)
        self._lock = threading.Lock()

    def subscribe(self, topic: str) -> asyncio.Queue:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._queue_size)
        with self._lock:
            self._subs[topic].append((loop, queue))
        return queue

    def unsubscribe(self, topic: str, queue: asyncio.Queue) -> None:
        with self._lock:
            pairs = self._subs.get(topic, [])
            self._subs[topic] = [(lp, q) for lp, q in pairs if q is not queue]
            if not self._subs[topic]:
                self._subs.pop(topic, None)

    @staticmethod
    def _push(queue: asyncio.Queue, event: Dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()              # 丢最旧的一条
            except Exception:                   # noqa: BLE001
                pass
        try:
            queue.put_nowait(event)
        except Exception:                       # noqa: BLE001
            pass

    def publish(self, topic: str, event: Dict[str, Any]) -> int:
        """线程安全：可以在同步端点 / 工作线程里调用。返回投递的订阅者数量。"""
        with self._lock:
            targets = list(self._subs.get(topic, []))
        for loop, queue in targets:
            try:
                loop.call_soon_threadsafe(self._push, queue, event)
            except RuntimeError:                # 事件循环已关闭（页面刚关掉）
                continue
        return len(targets)

    def subscriber_count(self, topic: str) -> int:
        with self._lock:
            return len(self._subs.get(topic, []))


HUB = Hub(SETTINGS.stream_queue_size)


def format_sse(event: str, data: Dict[str, Any], event_id: Optional[str] = None) -> str:
    lines = []
    if event_id:
        lines.append('id: %s' % event_id)
    lines.append('event: %s' % event)
    lines.append('data: %s' % json.dumps(data, ensure_ascii=False, separators=(',', ':')))
    return '\n'.join(lines) + '\n\n'
