# -*- coding: utf-8 -*-
"""从会话视频里导帧（标注 / 核对用）。

2026-12 起库里不再逐帧存 JPG（只留 mp4 + 特征），需要看某几秒的画面时用这个工具抽出来，
不必为了偶尔标注重新开一场"存图模式"的采集。

用法：
    python tools/camera/export_video_frames.py <会话.db 或 video.mp4>

    # 每秒 1 张，全部导出
    python tools/camera/export_video_frames.py data/张三/任务A_xxx/20261201_160740.db

    # 每 0.5 秒一张（相当于 2fps）
    python tools/camera/export_video_frames.py <库> --every 0.5

    # 只要几个时间点（秒，从视频开头算）
    python tools/camera/export_video_frames.py <库> --at 12.5 --at 40 --at 67.2

    # 只要 10~30 秒这段，每 2 秒一张
    python tools/camera/export_video_frames.py <库> --start 10 --end 30 --every 2

    # 指定输出目录（默认在视频旁边建 exported_frames/）
    python tools/camera/export_video_frames.py <库> --out D:/标注/张三

输出文件名带帧号和秒数：`000123_+4.10s.jpg`，方便对回原始时间轴。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))       # AAAwindows_code
sys.path.insert(0, ROOT)


def _open_db(path: str):
    return sqlite3.connect('file:{}?mode=ro'.format(path.replace('\\', '/')), uri=True)


def resolve_video(path: str):
    """输入可以是会话库或 mp4，统一返回 (视频绝对路径, 起录 epoch, 帧数, 真实 fps)。

    真实 fps 优先用库里记的首末帧时间算（mp4 按目标帧率写，实际采集会掉帧，
    直接信文件头的 30 会让"第 N 秒"对偏）——见 tools/../ui/replay.py 的同名逻辑。
    """
    path = os.path.abspath(path)
    if path.lower().endswith(('.mp4', '.avi', '.mkv')):
        return path, 0.0, 0, 0.0

    conn = _open_db(path)
    try:
        cols = {row[1] for row in conn.execute('PRAGMA table_info("camera_sessions")')}
        if not cols:
            raise SystemExit('这个库里没有 camera_sessions 表')
        # 老库没有首末帧时间这两列（2026-12 才加，要等下次采集补列），
        # 读不到就退回目标帧率——老录像的漂移补不回来，这点在输出里说明
        has_span = 'video_started_at' in cols and 'video_ended_at' in cols
        sql = ('SELECT video, video_frames, target_fps'
               + (', video_started_at, video_ended_at' if has_span else ', NULL, NULL')
               + " FROM camera_sessions WHERE video != '' ORDER BY id DESC LIMIT 1")
        row = conn.execute(sql).fetchone()
    except sqlite3.Error as exc:
        raise SystemExit('读 camera_sessions 失败：{}'.format(exc))
    finally:
        conn.close()
    if not row:
        raise SystemExit('这个会话没有录像（camera_sessions.video 为空）')

    rel, frames, target_fps, started, ended = row
    video = rel if os.path.isabs(rel) else os.path.join(
        os.path.dirname(path), *rel.replace('\\', '/').split('/'))
    if not os.path.exists(video):
        raise SystemExit('库里记的录像不存在：{}'.format(video))

    start_epoch = 0.0
    fps = float(target_fps or 30.0)
    if started:
        from datetime import datetime
        try:
            start_epoch = datetime.strptime(started, '%Y-%m-%d %H:%M:%S.%f').timestamp()
        except ValueError:
            start_epoch = 0.0
    if started and ended and frames:
        from datetime import datetime
        try:
            span = (datetime.strptime(ended, '%Y-%m-%d %H:%M:%S.%f')
                    - datetime.strptime(started, '%Y-%m-%d %H:%M:%S.%f')).total_seconds()
            if span > 0:
                fps = float(frames) / span
        except ValueError:
            pass
    return video, start_epoch, int(frames or 0), fps


def main() -> int:
    ap = argparse.ArgumentParser(description='从会话视频里导帧')
    ap.add_argument('source', help='会话 .db 或 video.mp4')
    ap.add_argument('--every', type=float, default=1.0, help='每隔几秒抽一张（默认 1.0）')
    ap.add_argument('--at', type=float, action='append', default=[],
                    help='只导这几个时间点（秒，可重复）')
    ap.add_argument('--start', type=float, default=0.0, help='起始秒')
    ap.add_argument('--end', type=float, default=0.0, help='结束秒（0=到结尾）')
    ap.add_argument('--out', default='', help='输出目录（默认视频旁 exported_frames/）')
    ap.add_argument('--limit', type=int, default=0, help='最多导几张')
    ap.add_argument('--quality', type=int, default=92, help='JPEG 质量，默认 92')
    args = ap.parse_args()

    import cv2

    video, start_epoch, _frames, fps = resolve_video(args.source)
    cap = cv2.VideoCapture(video)
    if not cap.isOpened():
        print('打不开视频：{}'.format(video))
        return 1
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    file_fps = cap.get(cv2.CAP_PROP_FPS) or 0
    if not fps or fps <= 0:
        fps = file_fps or 30.0
    span = total / fps if fps else 0.0

    out_dir = args.out or os.path.join(os.path.dirname(video), 'exported_frames')
    os.makedirs(out_dir, exist_ok=True)

    # 要导哪些时间点
    lo = max(0.0, args.start)
    hi = args.end if args.end and args.end > 0 else span
    if args.at:
        marks = sorted(max(0.0, t) for t in args.at)
    else:
        step = max(0.02, args.every)
        marks = []
        t = lo
        while t <= hi + 1e-6:
            marks.append(t)
            t += step
    if args.limit:
        marks = marks[:args.limit]

    print('视频  {}'.format(video))
    print('%d 帧 · 真实 %.2f fps · 时长 %.1fs%s' % (
        total, fps, span,
        '' if not start_epoch else ' · 起录 ' + __import__('datetime').datetime
        .fromtimestamp(start_epoch).strftime('%H:%M:%S')))
    print('导出  %d 张 → %s' % (len(marks), out_dir))

    written = 0
    for t in marks:
        frame_no = min(max(0, int(round(t * fps))), max(0, total - 1))
        cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
        ok, frame = cap.read()
        if not ok or frame is None:
            print('  [跳过] +%.2fs（第 %d 帧读不出来）' % (t, frame_no))
            continue
        name = '{:06d}_+{:.2f}s.jpg'.format(frame_no, t)
        target = os.path.join(out_dir, name)
        # 中文路径不能用 cv2.imwrite（会静默失败），走 imencode + tofile
        ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), args.quality])
        if not ok:
            continue
        buf.tofile(target)
        written += 1
        if written % 20 == 0 or written == len(marks):
            print('  已写 %d/%d' % (written, len(marks)), flush=True)
    cap.release()
    print('完成：%d 张 → %s' % (written, out_dir))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
