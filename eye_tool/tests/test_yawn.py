# -*- coding: utf-8 -*-
"""哈欠判定的单元测试：只测状态机，不依赖模型与摄像头。

运行：
    python tests/test_yawn.py
"""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eyetool.yawn import (STATE_HIDDEN, STATE_NO_FACE, STATE_NORMAL,  # noqa: E402
                          STATE_OPEN, STATE_YAWNING, YawnDetector, YawnParams)


def feed(detector, probs, step=0.15, visible=True, start=0.0):
    t = start
    for prob in probs:
        snap = detector.update(t, prob, visible=visible)
        t = round(t + step, 4)
    return snap


class YawnDetectorTest(unittest.TestCase):
    def test_continuous_open_counts_once(self):
        """连续张嘴超过 1.5 秒 → 恰好 1 次。"""
        det = YawnDetector(YawnParams())
        feed(det, [0.9] * 15)          # 15 × 0.15 = 2.25 秒
        self.assertEqual(det.count, 1)
        self.assertIn(det.state, (STATE_YAWNING, STATE_NORMAL))

    def test_short_open_not_counted(self):
        """只张 1 秒 → 不算哈欠，状态最多是 open。"""
        det = YawnDetector(YawnParams())
        feed(det, [0.9] * 6)           # 0.9 秒
        self.assertEqual(det.count, 0)
        self.assertEqual(det.state, STATE_OPEN)

    def test_cooldown_blocks_duplicate(self):
        """计数后冷却期内继续张嘴 → 不再累加。"""
        det = YawnDetector(YawnParams())
        feed(det, [0.9] * 15)
        self.assertEqual(det.count, 1)
        feed(det, [0.9] * 20, start=2.3)   # 冷却 5 秒内
        self.assertEqual(det.count, 1)

    def test_dip_grace_tolerates_drop(self):
        """中间掉一帧不该打断计时（0.3 秒容忍）。"""
        det = YawnDetector(YawnParams())
        seq = [0.9] * 6 + [0.05] + [0.9] * 8
        feed(det, seq)
        self.assertEqual(det.count, 1)

    def test_mouth_hidden_does_not_count(self):
        """低头 / 嘴不可见 → 不判定、不计数。"""
        det = YawnDetector(YawnParams())
        feed(det, [None] * 20, visible=False)
        self.assertEqual(det.count, 0)
        self.assertEqual(det.state, STATE_HIDDEN)

    def test_no_face_after_timeout(self):
        """连续无人脸超过 1 秒 → no_face。"""
        det = YawnDetector(YawnParams())
        feed(det, [None] * 10)
        self.assertEqual(det.state, STATE_NO_FACE)

    def test_second_yawn_after_cooldown(self):
        """冷却结束后的第二次张嘴 → 计数 +1。"""
        det = YawnDetector(YawnParams())
        feed(det, [0.9] * 15)                 # 第 1 次，约在 t=1.5
        feed(det, [0.9] * 15, start=8.0)      # 冷却早已结束
        self.assertEqual(det.count, 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
