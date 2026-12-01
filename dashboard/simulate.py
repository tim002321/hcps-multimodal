# -*- coding: utf-8 -*-
"""演示 / 压测用：往看板持续上报三路假数据。

用法（先起服务）：
    python simulate.py                       # 默认 http://127.0.0.1:8000，跑 60 秒
    python simulate.py --duration 0          # 一直跑，Ctrl+C 停
    python simulate.py --rate 20             # 每秒 20 批（默认 5 批 ≈ 5 Hz）

它做的事和主程序将要做的完全一样：创建会话 → 批量 POST 样本 → 结束会话。
所以这个脚本能跑通，主程序接进来就没问题。
"""
from __future__ import annotations

import argparse
import json
import math
import random
import time
import urllib.error
import urllib.request

CHANNELS = ('pupil_mm', 'blink_bpm', 'hr_bpm')


def post(url: str, payload: dict) -> dict:
    body = json.dumps(payload).encode('utf-8')
    request = urllib.request.Request(
        url, data=body, method='POST',
        headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode('utf-8', errors='replace')
        raise SystemExit('请求失败 %s：%s' % (url, detail)) from exc
    except urllib.error.URLError as exc:
        raise SystemExit('连不上服务 %s：%s（先启动 uvicorn）' % (url, exc.reason)) from exc


def main() -> None:
    parser = argparse.ArgumentParser(description='向看板持续上报模拟数据')
    parser.add_argument('--url', default='http://127.0.0.1:8000')
    parser.add_argument('--duration', type=float, default=60.0, help='秒；0 表示一直跑')
    parser.add_argument('--rate', type=float, default=5.0, help='每秒上报批次数')
    parser.add_argument('--subject', default='模拟被试')
    parser.add_argument('--session', default='', help='复用已有会话 id，不传则新建')
    args = parser.parse_args()

    base = args.url.rstrip('/')
    session_id = args.session
    if not session_id:
        created = post(base + '/api/v1/sessions', {
            'subject': args.subject, 'task': '模拟·实时看板',
            'source': 'simulate.py'})
        session_id = created['id']
        print('已创建会话 %s（浏览器里选中它）' % session_id)

    started = time.time()
    batch = 0
    try:
        while True:
            elapsed = time.time() - started
            if args.duration and elapsed > args.duration:
                break
            samples = [
                # 瞳孔直径：慢漂移 + 小噪声，0.2 秒一个点
                {'ts': round(elapsed, 3), 'channel': 'pupil_mm',
                 'value': round(4.6 + 0.35 * math.sin(elapsed / 9.0)
                                + random.gauss(0, 0.03), 4)},
                # 眨眼频率：每 10 秒一个点，模拟正常 15~20 次/分
                {'ts': round(elapsed, 3), 'channel': 'blink_bpm',
                 'value': round(17 + 3 * math.sin(elapsed / 25.0)
                                + random.gauss(0, 0.6), 2)},
                # 心率：1 秒一个点
                {'ts': round(elapsed, 3), 'channel': 'hr_bpm',
                 'value': round(72 + 5 * math.sin(elapsed / 30.0)
                                + random.gauss(0, 1.2), 2)},
            ]
            post('%s/api/v1/sessions/%s/samples' % (base, session_id),
                 {'samples': samples})
            batch += 1
            if batch % int(max(1, args.rate * 10)) == 0:
                print('已上报 %d 批（%.0f 秒）' % (batch, elapsed))
            time.sleep(max(0.01, 1.0 / max(0.1, args.rate)))
    except KeyboardInterrupt:
        print('\n手动停止')
    finally:
        try:
            post('%s/api/v1/sessions/%s/finish' % (base, session_id), {})
        except SystemExit:
            pass
        print('会话 %s 共上报 %d 批' % (session_id, batch))


if __name__ == '__main__':
    main()
