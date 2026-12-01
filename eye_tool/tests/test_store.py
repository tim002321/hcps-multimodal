# -*- coding: utf-8 -*-
"""EyeStore 自检：NaN 落 NULL、事件去重、批量落盘、统计回填。

不需要摄像头、不需要模型——喂的是手造的 pipeline 结果字典。
运行：python tests/test_store.py
"""
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eyetool.blink import BlinkEvent            # noqa: E402
from eyetool.store import EyeStore, summary     # noqa: E402

NAN = float('nan')


def fake_res(**kw):
    res = {'face_ok': True, 'eyes': {'left': {'eye_w': 120}}, 'd_mean': 6.2,
           'baseline': 6.0, 'delta_pct': 3.3, 'closed': False, 'blinks': 0,
           'bpm': NAN, 'open_ratio': 0.33, 'open_base': 0.35,
           'mouth_prob': 0.02, 'yawn_state': 'normal', 'yawns': 0,
           'blink_event': None, 'yawn': {'prob': 0.02, 'state': 'normal',
                                         'count': 0, 'event': None},
           'long_closures': 0}
    res.update(kw)
    return res


def main():
    ok = 0
    bad = []

    def check(name, cond):
        nonlocal ok
        if cond:
            ok += 1
            print('  ok   %s' % name)
        else:
            bad.append(name)
            print('  FAIL %s' % name)

    tmp = tempfile.mkdtemp(prefix='eyestore_')
    path = os.path.join(tmp, 'test.db')
    store = EyeStore(path, source='test', device='fake', width=1280,
                     height=720, fps=30, provider='cpu', batch_rows=5)
    print('库:', path, '| 会话:', store.session)

    # 1) 正常帧 + NaN + 缺字段
    store.add_sample(1, 0.0, fake_res())
    store.add_sample(2, 1 / 30, fake_res(face_ok=False, eyes={}, closed=True,
                                         mouth_prob=NAN, yawn_state='',
                                         open_ratio=NAN))
    store.add_sample(3, 2 / 30, fake_res(d_mean=NAN, delta_pct=NAN))
    store.close({'blink_count': 0, 'yawn_count': 0, 'duration_sec': 0.1})

    conn = sqlite3.connect(path)
    rows = conn.execute(
        'SELECT seq, face_ok, pupil_mm, mouth_prob, open_ratio, bpm, ts'
        ' FROM eye_samples ORDER BY seq').fetchall()
    check('写入了 3 帧', len(rows) == 3)
    check('NaN 写成 NULL（mouth_prob）', rows[1][3] is None)
    check('NaN 写成 NULL（open_ratio）', rows[1][4] is None)
    check('NaN 写成 NULL（bpm）', rows[0][5] is None)
    check('正常值保留', abs(rows[0][2] - 6.2) < 1e-9)
    check('ts 格式与主程序一致（26 字符）', len(rows[0][6]) == 26
          and rows[0][6][4] == '-' and rows[0][6][10] == ' ')
    sess = conn.execute('SELECT frame_count, source, device, fps FROM eye_sessions').fetchone()
    check('会话统计回填 frame_count=3', sess[0] == 3)
    check('会话元信息落库', sess[1] == 'test' and sess[2] == 'fake' and sess[3] == 30)
    conn.close()

    # 2) 事件去重：pipeline 每帧都带同一个 blink_event
    path2 = os.path.join(tmp, 'events.db')
    store = EyeStore(path2, source='test')
    ev = BlinkEvent(start=0.10, end=0.20, closed_frames=3)
    for i in range(60):
        store.add_sample(i, i / 30.0, fake_res(blink_event=ev, blinks=1))
    store.close()
    conn = sqlite3.connect(path2)
    blinks = conn.execute("SELECT COUNT(*) FROM eye_events WHERE kind='blink'").fetchone()[0]
    check('同一次眨眼只记 1 行（喂了 60 帧）', blinks == 1)
    dur = conn.execute("SELECT duration_ms FROM eye_events WHERE kind='blink'").fetchone()[0]
    check('眨眼时长 100 ms', abs(dur - 100.0) < 1e-6)
    conn.close()

    # 3) 哈欠事件 + 长闭眼
    path3 = os.path.join(tmp, 'yawn.db')
    store = EyeStore(path3, source='test')
    ev2 = {'time': 2.0, 'duration': 1.6, 'prob': 0.91}
    for i in range(90):
        snap_event = ev2 if i >= 60 else None
        store.add_sample(i, i / 30.0, fake_res(
            yawn={'prob': 0.91 if i >= 60 else 0.05, 'state': 'normal',
                  'count': 1 if i >= 60 else 0, 'event': snap_event},
            yawns=1 if i >= 60 else 0, long_closures=1 if i >= 30 else 0))
    store.close()
    conn = sqlite3.connect(path3)
    yawns = conn.execute("SELECT COUNT(*), MAX(duration_ms), MAX(value)"
                         " FROM eye_events WHERE kind='yawn'").fetchone()
    check('哈欠只记 1 行', yawns[0] == 1)
    check('哈欠时长 1600 ms', abs(yawns[1] - 1600.0) < 1e-6)
    check('哈欠概率 0.91', abs(yawns[2] - 0.91) < 1e-6)
    longs = conn.execute("SELECT COUNT(*) FROM eye_events"
                         " WHERE kind='long_closure'").fetchone()[0]
    check('长闭眼只记 1 行（计数器从 0→1）', longs == 1)
    conn.close()

    # 4) 重复 close 不炸、summary 能读
    again = store.close()
    check('重复 close 返回同一路径', again == store.path)
    info = summary(path3)
    check('summary 读出 1 个会话、90 帧', len(info) == 1 and info[0]['samples'] == 90)

    print('\n%d 项通过，%d 项失败' % (ok, len(bad)))
    if bad:
        print('失败：', bad)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
