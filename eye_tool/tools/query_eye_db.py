# -*- coding: utf-8 -*-
"""看眼动库：列会话 / 单会话概况 / 每 N 秒聚合 / 自定义 SQL。

用法：
    python tools/query_eye_db.py                       # 列出所有会话
    python tools/query_eye_db.py --session <id>        # 单会话概况 + 聚合 + 事件
    python tools/query_eye_db.py --bucket 10           # 聚合窗口改成 10 秒
    python tools/query_eye_db.py --sql "SELECT ..."    # 直接查（只读）

库路径默认 out/eye.db，用 --db 指定别的。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)


def connect(path):
    if not os.path.isfile(path):
        raise SystemExit('没有这个库：%s' % path)
    conn = sqlite3.connect('file:%s?mode=ro' % path.replace('\\', '/'), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _disp(value):
    """单元格显示文本。整数值的 float 不显示小数点（85.00 → 85）。"""
    if value is None:
        return ''
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else '%.2f' % value
    return str(value)


def _width(text):
    """终端显示宽度：CJK 字符占两格，用 len() 算会把表头挤歪。"""
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)


def _pad(text, width):
    return text + ' ' * max(0, width - _width(text))


def print_table(rows, headers=None):
    rows = [dict(r) for r in rows]
    if not rows:
        print('  （无数据）')
        return
    headers = headers or list(rows[0].keys())
    cells = [[_disp(r[h]) for h in headers] for r in rows]
    widths = []
    for j, h in enumerate(headers):
        widths.append(max(_width(str(h)), *( _width(row[j]) for row in cells)))
    print('  ' + '  '.join(_pad(str(h), w) for h, w in zip(headers, widths)).rstrip())
    print('  ' + '  '.join('-' * w for w in widths))
    for row in cells:
        print('  ' + '  '.join(_pad(c, w) for c, w in zip(row, widths)).rstrip())


def list_sessions(conn):
    print('会话列表：')
    print_table(conn.execute("""
        SELECT s.id, s.source AS 来源, s.frame_count AS 帧数,
               ROUND(s.duration_sec, 1) AS 秒,
               (SELECT COUNT(*) FROM eye_events e
                 WHERE e.session_id = s.id AND e.kind = 'blink') AS 眨眼,
               (SELECT COUNT(*) FROM eye_events e
                 WHERE e.session_id = s.id AND e.kind = 'yawn') AS 哈欠,
               ROUND(s.mean_pupil_mm, 2) AS 瞳孔mm,
               ROUND(s.closed_fraction * 100, 1) AS 闭眼pct,
               ROUND(100.0 * (SELECT COUNT(*) FROM eye_samples x
                               WHERE x.session_id = s.id AND x.pupil_mm IS NOT NULL)
                     / MAX(1, s.frame_count), 0) AS 有效率
        FROM eye_sessions s ORDER BY s.started_at"""))


def session_detail(conn, sid, bucket):
    row = conn.execute('SELECT * FROM eye_sessions WHERE id=?', (sid,)).fetchone()
    if row is None:
        raise SystemExit('没有这个会话：%s（先不带 --session 看看有哪些）' % sid)
    print('会话 %s' % sid)
    print('  来源      %s' % row['source'])
    print('  起止      %s → %s' % (row['started_at'], row['ended_at'] or '（未收尾）'))
    print('  设备      %s %dx%d @%.0f fps' % (row['device'], row['width'],
                                              row['height'], row['fps'] or 0))
    print('  帧数      %d  时长 %.1f s' % (row['frame_count'], row['duration_sec'] or 0))
    print('  眨眼      %s 次（%.1f 次/分）' % (row['blink_count'],
                                              row['blink_bpm'] or 0))
    print('  哈欠      %s 次' % (row['yawn_count'] or 0))
    print('  瞳孔      %s mm（均值）' % (round(row['mean_pupil_mm'], 2)
                                         if row['mean_pupil_mm'] else '--'))
    print('  闭眼占比  %.1f%%' % ((row['closed_fraction'] or 0) * 100))
    if row['note']:
        print('  备注      %s' % row['note'])

    print('\n每 %d 秒聚合（只有真实采样才算，NULL 不进平均）：' % bucket)
    print_table(conn.execute("""
        SELECT CAST(t_rel / ? AS INT) * ? AS 起秒,
               COUNT(*) AS 帧,
               SUM(face_ok) AS 有脸,
               SUM(pupil_mm IS NOT NULL) AS 有瞳孔,
               ROUND(AVG(pupil_mm), 2) AS 瞳孔mm,
               ROUND(AVG(open_ratio), 3) AS 开合比,
               SUM(closed) AS 闭眼帧,
               ROUND(100.0 * SUM(closed) / COUNT(*), 1) AS 闭眼pct,
               MAX(blinks) AS 眨眼数,
               MAX(yawns) AS 哈欠数
        FROM eye_samples WHERE session_id = ?
        GROUP BY 起秒 ORDER BY 起秒""", (bucket, bucket, sid)))

    events = conn.execute("""
        SELECT kind AS 类型, ROUND(t_rel, 2) AS 秒,
               ROUND(duration_ms, 0) AS 时长ms, ROUND(value, 2) AS 值
        FROM eye_events WHERE session_id = ? ORDER BY t_rel""", (sid,)).fetchall()
    print('\n事件：')
    print_table(events)


def main():
    ap = argparse.ArgumentParser(description='眼动库查询')
    ap.add_argument('--db', default=os.path.join(HERE, 'out', 'eye.db'))
    ap.add_argument('--session', default='', help='会话 id，不填就只列会话')
    ap.add_argument('--bucket', type=int, default=5, help='聚合秒数，默认 5')
    ap.add_argument('--sql', default='', help='直接执行一条 SQL（只读）')
    args = ap.parse_args()

    conn = connect(args.db)
    try:
        if args.sql:
            print_table(conn.execute(args.sql))
        elif args.session:
            session_detail(conn, args.session, max(1, args.bucket))
        else:
            list_sessions(conn)
    finally:
        conn.close()


if __name__ == '__main__':
    main()
