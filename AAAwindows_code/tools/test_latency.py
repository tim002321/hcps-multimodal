#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通讯延时实测（协议 1.2a-9：通讯延时 < 50 ms 的举证工具）。

按**真实采集节奏**灌数据，测平台内部三段延时：

    writer_wait  采集回调 submit -> 写库线程真正执行 之间的排队时间
    db_write     一条记录写进 SQLite 的耗时（含批量提交分摊）
    forward      一帧从投递到转发链路写完

口径必须写清楚：**不含设备采集、无线传输与机载记录系统的处理时间**。
那一段要设备侧配合才能测，报告里不能把平台内部延时说成端到端延时。

用法：
    python tools/test_latency.py                        # 默认 60 秒，152 包/秒，TCP 转发
    python tools/test_latency.py --seconds 180          # 跑 3 分钟
    python tools/test_latency.py --hz 300               # 加压到 300 包/秒
    python tools/test_latency.py --no-forward           # 只测写库
    python tools/test_latency.py --limit 50 --json out.json

退出码：0 = 全部通道 max < 阈值；1 = 有通道超阈值或没采到样本。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.db_storage import SensorDB                      # noqa: E402
from core.latency import LATENCY                          # noqa: E402
from core.writer_thread import SensorWriter               # noqa: E402
from devices.serial_forward import SerialForwarder        # noqa: E402
from ui.buffers import LiveBuffers, MonitorRecorder       # noqa: E402

# 真实包率构成（马库 86 分钟实测：眼动 105.3 / 手环 18.1+18.1+1.0 / 心电 3.1+3.1+3.1）
MIX = (
    ('ecg', 0.020),        # 心电 80 点一包
    ('bracelet', 0.244),   # PPG + 腕部三轴 + GSR
    ('eye', 0.736),        # 眼动 118Hz，一帧一包
)
CHANNELS = (('writer_wait', '写库排队'), ('db_write', '写库耗时'),
            ('eye_pipe', '眼动链路'), ('forward', '转发链路'))


def tune_timer() -> dict:
    """把本进程的计时精度调到微秒级，并把系统定时器提到 1ms。

    为什么必须做：
      * Python 3.11 在 Windows 上 `time.monotonic()` 的分辨率是 **15.6 ms**。
        而判定阈值是 50 ms —— 用 15.6 的刻度量 50，只能得到 0/16/32 几个值，
        库里 latency_stats 那些 p95=16、max=32 就是这么来的，不是真实延时。
      * `Event.wait()` 的等待精度同样受系统定时器影响（默认 15.6 ms），
        限速线程会多等一个滴答，设 200 包/秒实际只发 ~64 包/秒。

    只在**本工具进程内**生效，不改主程序：替换 time.monotonic 后，
    core.latency 与 devices.serial_forward 里的打点自动获得 100ns 分辨率。
    """
    import ctypes

    patched = False
    if time.monotonic is not time.perf_counter:
        time.monotonic = time.perf_counter
        patched = True
    raised = False
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
        raised = True
    except Exception:                                  # noqa: BLE001 - 非 Windows 或调用失败
        pass
    return {'monotonic_patched': patched, 'timer_1ms': raised}


def pick_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def start_receiver(port: int, stop: threading.Event) -> threading.Thread:
    """本地 TCP 接收端：把转发链路真的跑起来，否则 forward 通道没有样本。"""

    def run():
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(('127.0.0.1', port))
        srv.listen(1)
        srv.settimeout(10)
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            srv.close()
            return
        conn.settimeout(0.3)
        while not stop.is_set():
            try:
                if not conn.recv(65536):
                    break
            except socket.timeout:
                continue
            except OSError:
                break
        conn.close()
        srv.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def feed(recorder, storage, writer, forwarder, hz: float, seconds: float,
         stop: threading.Event) -> dict:
    """按真实比例和节奏投递数据，直到时间到或 stop。

    节奏用「累计应发数 - 实发数」补偿：写库偶尔卡一下也不会越拖越慢，
    整体包率始终贴近设定值 —— 一次性灌几千条会把队列堆出假的几百毫秒延时。

    **写库必须走 writer.submit（异步）**：如果在这里同步调 storage.insert，
    节奏会被 SQLite 提交阻塞，转发队列跟着积压，测出来的延时全是假的。
    """
    counts = {'ecg': 0, 'bracelet': 0, 'eye': 0}
    started = time.monotonic()
    sent = 0
    while not stop.is_set():
        elapsed = time.monotonic() - started
        if elapsed >= seconds:
            break
        due = int(elapsed * hz) - sent
        for _ in range(max(0, due)):
            index = sent
            roll = (index * 0.618) % 1.0        # 固定序列，三类按比例轮转
            acc = 0.0
            kind = MIX[-1][0]
            for name, weight in MIX:
                acc += weight
                if roll < acc:
                    kind = name
                    break
            if kind == 'ecg':
                forwarder.offer(1, {1: [100.0 + index % 50] * 8, 6: [36.5]})
                value = float(index % 300)
                writer.submit(lambda v=value: storage.insert('ecg_data', v))
            elif kind == 'bracelet':
                forwarder.offer(2, {10: [-1000.0 + index], 14: [0.25]})
                payload = {'PPG1': -1000 + index}
                writer.submit(
                    lambda p=payload: storage.insert('bracelet_ppg_data', p))
            else:
                forwarder.offer(3, {20: [3.2], 21: [3.3], 22: [3.25]})
                payload = {'left_pupil': 3.2, 'right_pupil': 3.3}
                writer.submit(lambda p=payload: storage.insert('eye_data', p))
            counts[kind] += 1
            sent += 1
        time.sleep(0.002)
    return counts


def fmt(value: float) -> str:
    """毫秒保留 3 位：本地环回常在微秒级，1 位小数会全变 0.0。"""
    return '{:.3f}'.format(value)


def render_chart(path: str, rows, meta: dict) -> bool:
    """把结果画成一张举证图（表格形式），供验收材料插入。"""
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        from matplotlib import rcParams
    except Exception as exc:                           # noqa: BLE001
        print('[提示] 没装 matplotlib，跳过出图：{}'.format(exc))
        return False

    rcParams['font.sans-serif'] = ['Microsoft YaHei', 'SimHei', 'DejaVu Sans']
    rcParams['axes.unicode_minus'] = False

    fig = plt.figure(figsize=(11.5, 6.4), dpi=150)
    fig.patch.set_facecolor('#FFFFFF')
    ax = fig.add_axes([0, 0, 1, 1])
    ax.axis('off')
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)

    ax.text(0.06, 0.935, '通讯延时实测结果', fontsize=21, weight='bold', color='#1F5FA8')
    ax.text(0.06, 0.878,
            '协议 1.2a-9「同步采集过程中通讯延时 < 50 ms」　·　'
            + meta['line1'], fontsize=10.5, color='#555555')
    ax.text(0.06, 0.838, meta['line2'], fontsize=10.5, color='#555555')

    head = ['环节', '样本数', 'p50 (ms)', 'p95 (ms)', 'max (ms)', '判定']
    cells = []
    for _key, name, count, p50, p95, max_ms in rows:
        cells.append([name, '{:d}'.format(count), fmt(p50), fmt(p95), fmt(max_ms),
                      '超阈值' if max_ms >= meta['limit'] else '正常'])
    table = ax.table(cellText=cells, colLabels=head, loc='upper center',
                     cellLoc='center', colWidths=[0.20, 0.13, 0.14, 0.14, 0.14, 0.12],
                     bbox=[0.06, 0.36, 0.88, 0.38])
    table.auto_set_font_size(False)
    table.set_fontsize(11)
    for (row, _col), cell in table.get_celld().items():
        cell.set_edgecolor('#A9A9A9')
        cell.set_linewidth(0.9)
        if row == 0:
            cell.set_facecolor('#2E6DB4')
            cell.set_text_props(color='white', weight='bold')
        else:
            cell.set_facecolor('#FFFFFF' if row % 2 else '#F4F7FC')
            if _col == 5 and cells[row - 1][5] == '超阈值':
                cell.set_text_props(color='#C00000', weight='bold')

    passed = meta['worst'] < meta['limit']
    ax.text(0.06, 0.295, '结论：最大 {:.3f} ms，阈值 {:g} ms → {}'.format(
        meta['worst'], meta['limit'], '满足要求' if passed else '未满足'),
        fontsize=13, weight='bold',
        color='#137333' if passed else '#C00000')
    ax.text(0.06, 0.215,
            '口径：平台内（解析 → 写库／转发）。不含设备采集、无线传输与机载记录系统处理时间。',
            fontsize=10, color='#666666')
    ax.text(0.06, 0.175,
            '说明：{}'.format(meta['note']),
            fontsize=10, color='#666666')
    ax.text(0.06, 0.075, meta['stamp'], fontsize=9, color='#888888')
    ax.text(0.985, 0.075, 'tools/test_latency.py', fontsize=9, color='#888888',
            ha='right')

    fig.savefig(path, facecolor='#FFFFFF')
    plt.close(fig)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description='通讯延时实测（< 50ms 举证）')
    parser.add_argument('--seconds', type=float, default=60.0, help='测试时长（秒）')
    parser.add_argument('--hz', type=float, default=152.0, help='总包率（包/秒），实测满负荷 152')
    parser.add_argument('--forward-hz', type=float, default=0.0,
                        help='转发限速（包/秒）。0 = 不限速（默认，测链路本身延时）；'
                             '设正数会引入限速排队，见 README 的说明')
    parser.add_argument('--limit', type=float, default=50.0, help='判定阈值（毫秒）')
    parser.add_argument('--no-forward', action='store_true', help='不启转发，只测写库')
    parser.add_argument('--json', default='', help='把结果另存为 JSON')
    parser.add_argument('--chart', default='', help='把结果画成举证图（PNG 路径）')
    args = parser.parse_args()

    LATENCY.reset()
    tuned = tune_timer()
    tmp = tempfile.mkdtemp(prefix='latency_')
    storage = SensorDB(commit_interval=0.5, commit_rows=500, session_subdir=None)
    buffers = LiveBuffers()
    recorder = MonitorRecorder(storage, buffers)
    writer = SensorWriter(recorder, flush_interval=0.5)
    writer.start()

    stop = threading.Event()
    forwarder = None
    if not args.no_forward:
        port = pick_port()
        start_receiver(port, stop)
        forwarder = SerialForwarder('COM3', hz=args.forward_hz, status=None,
                                    link='tcp', host='127.0.0.1', net_port=port)
        forwarder.send_images = False
        forwarder.start()
        recorder.forwarder = forwarder
        time.sleep(0.6)                        # 等 TCP 连上，否则前几帧会重连

    print('=== 通讯延时实测 ===')
    print('时长 {} 秒　总包率 {:g} 包/秒　链路 {}'.format(
        args.seconds, args.hz, 'TCP 127.0.0.1（本地环回）' if forwarder else '不转发'))
    print('转发限速：{}'.format(
        '不限速' if args.forward_hz <= 0 else '{:g} 包/秒'.format(args.forward_hz)))
    print('计时精度：monotonic→perf_counter {}　系统定时器 1ms {}'.format(
        '已替换' if tuned['monotonic_patched'] else '已是高精度',
        '已启用' if tuned['timer_1ms'] else '调用失败'))
    print('构成：心电 {:.0f}%　手环 {:.0f}%　眼动 {:.0f}%'.format(
        MIX[0][1] * 100, MIX[1][1] * 100, MIX[2][1] * 100))
    print('统计窗口：最近 5000 个样本/通道\n')

    counts = feed(recorder, storage, writer, forwarder, args.hz, args.seconds, stop)
    writer.flush()
    writer.drain(timeout=10.0)
    time.sleep(1.2)                            # 让队列尾部和转发尾部走完

    summary = LATENCY.summary()
    rows = []
    for key, name in CHANNELS:
        item = summary.get(key)
        if not isinstance(item, dict):
            continue
        # 不用 summary 的 1 位精度：本地环回的真实延时在微秒级，
        # round(...,1) 会全变成 0.0，看起来像没测出来。这里自己算，保留 3 位。
        samples = sorted(LATENCY.channel(key))
        count = len(samples)
        if not count:
            continue

        def pct(ratio: float) -> float:
            index = min(count - 1, int(round((count - 1) * ratio)))
            return samples[index]

        rows.append((key, name, count, pct(0.50), pct(0.95), samples[-1]))

    if not rows:
        print('[失败] 没有采到任何延时样本')
        writer.stop()
        return 1

    header = '{:<10s}{:>8s}{:>10s}{:>10s}{:>10s}'.format('环节', '样本', 'p50(ms)', 'p95(ms)', 'max(ms)')
    print(header)
    print('-' * len(header))
    worst = 0.0
    failures = []
    for key, name, count, p50, p95, max_ms in rows:
        worst = max(worst, max_ms)
        flag = '  <-- 超阈值' if max_ms >= args.limit else ''
        if max_ms >= args.limit:
            failures.append(name)
        print('{:<10s}{:>8d}{:>10s}{:>10s}{:>10s}{}'.format(
            name, count, fmt(p50), fmt(p95), fmt(max_ms), flag))

    print()
    print('灌入包数：心电 {ecg}　手环 {bracelet}　眼动 {eye}　合计 {total}'.format(
        total=sum(counts.values()), **counts))
    print('写库线程：提交 {submitted}　完成 {done}　丢弃 {dropped}　错误 {errors}'.format(
        **{k: writer.stats.get(k, 0) for k in ('submitted', 'done', 'dropped', 'errors')}))
    if forwarder is not None:
        st = forwarder.stats()
        print('转发链路：已发 {} 包　丢弃 {}　错误 {}'.format(
            st['sent'], st['dropped'], st['errors']))
    print()
    print('口径：平台内（解析 → 写库 / 转发），**不含**设备采集、无线传输与机载记录系统处理时间。')
    print('结论：最大 {:.3f} ms，阈值 {:g} ms → {}'.format(
        worst, args.limit, '通过' if worst < args.limit else '未通过'))

    if args.chart:
        meta = {
            'line1': '时长 {:g} 秒　总包率 {:g} 包/秒　链路 TCP 本地环回　转发限速 {}'.format(
                args.seconds, args.hz,
                '不限速' if args.forward_hz <= 0 else '{:g} 包/秒'.format(args.forward_hz)),
            'line2': '灌入 {} 包（心电 {} / 手环 {} / 眼动 {}）　丢弃 {}　错误 {}　'
                     '统计窗口：最近 5000 样本/通道'.format(
                         sum(counts.values()), counts['ecg'], counts['bracelet'],
                         counts['eye'], writer.stats.get('dropped', 0),
                         writer.stats.get('errors', 0)),
            'limit': args.limit,
            'worst': worst,
            'note': '引用前请重跑本工具取当次数据；本图由 tools/test_latency.py 生成，非手工绘制。',
            'stamp': time.strftime('实测时间：%Y-%m-%d %H:%M:%S'),
        }
        if render_chart(args.chart, rows, meta):
            print('举证图已存：{}'.format(args.chart))

    if args.json:
        payload = {
            'seconds': args.seconds, 'hz': args.hz, 'limit_ms': args.limit,
            'channels': {key: {'count': c, 'p50_ms': p50, 'p95_ms': p95, 'max_ms': mx}
                         for key, _n, c, p50, p95, mx in rows},
            'worst_ms': worst, 'passed': worst < args.limit,
            'counts': counts,
            'writer': {k: writer.stats.get(k, 0)
                       for k in ('submitted', 'done', 'dropped', 'errors')},
            'sampled_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        }
        with open(args.json, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        print('结果已存：{}'.format(args.json))

    stop.set()
    if forwarder is not None:
        forwarder.stop()
    writer.stop(timeout=5.0)
    return 0 if not failures else 1


if __name__ == '__main__':
    raise SystemExit(main())
