#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""422 转发帧格式回归：编码/解码可逆、CRC 校验、空载荷不发、通道映射。

帧格式见 `devices/serial_forward.py` 文件头（自定义 v1）。改 ICD 时最容易错的是
序号/时间戳的字节序和 CRC 覆盖范围，这里都钉住。

运行：
    .venv\\Scripts\\python.exe tools/test_forward_frame.py
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from devices.serial_forward import (CH_ECG, CH_GSR, CH_PPG, CH_PUPIL_AVG,  # noqa: E402
                                    CH_PUPIL_L, CH_PUPIL_R, HEADER, SerialForwarder,
                                    TYPE_ECG, TYPE_EYE, channels_of_bracelet,
                                    channels_of_ecg, channels_of_eye,
                                    decode_frame, encode_frame)

PASSED, FAILED = [], []


def check(name, condition, detail=''):
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


print('\n[1] 编码与解码可逆')
frame = encode_frame(TYPE_ECG, seq=7, ts_ms=1794907160312,
                     channels={CH_ECG: [1.5, -2.5, 3.25], CH_PUPIL_AVG: [3.52]})
check('帧头 A5 5A', frame[:2] == HEADER, frame[:2])
decoded = decode_frame(frame)
check('能解回', decoded is not None)
check('类型 = 心电', decoded and decoded['kind'] == TYPE_ECG)
check('序号 = 7', decoded and decoded['seq'] == 7, str(decoded and decoded['seq']))
check('时间戳低 32 位对得上',
      decoded and decoded['ts_ms'] == (1794907160312 & 0xFFFFFFFF),
      str(decoded and decoded['ts_ms']))
check('心电 3 个点、值一致',
      decoded and [round(v, 2) for v in decoded['channels'][CH_ECG]] == [1.5, -2.5, 3.25],
      str(decoded and decoded['channels'].get(CH_ECG)))
check('瞳孔通道也在', decoded and CH_PUPIL_AVG in decoded['channels'])

print('\n[2] 校验与边界')
bad = bytearray(frame)
bad[-1] ^= 0xFF
check('CRC 不对 → 返回 None', decode_frame(bytes(bad)) is None)
check('空载荷不产帧', encode_frame(TYPE_EYE, 0, 1, {CH_ECG: []}) == b'')
check('全 None 也不产帧', encode_frame(TYPE_EYE, 0, 1, {CH_ECG: [None, None]}) == b'')

print('\n[3] 解码结果与载荷长度一致')
length = int.from_bytes(frame[10:12], 'little')
check('载荷长度字段 = 实际长度', len(frame) == 12 + length + 2,
      '{} vs {}'.format(len(frame), 12 + length + 2))

print('\n[4] 通道映射')
ecg = channels_of_ecg({'ECG': {'ECG': [1.0, 2.0], '体温': 36.6}, '呼吸': [3.0],
                       '三轴': {'x': 0.1, 'y': 0.2, 'z': 0.9}})
check('心电/体温/呼吸/三轴都摊开', ecg.get(CH_ECG) == [1.0, 2.0] and 6 in ecg and 2 in ecg and 3 in ecg,
      str(sorted(ecg)))
bracelet = channels_of_bracelet({'PPG': [{'PPG1': 1, 'PPG2': 2}, {'PPG1': 3, 'PPG2': 4}],
                                 'GSR': [10, 11], '肤温': 34.2})
check('PPG 按通道聚合', bracelet.get(CH_PPG[0]) == [1.0, 3.0], str(bracelet.get(CH_PPG[0])))
check('GSR 摊开', bracelet.get(CH_GSR) == [10.0, 11.0], str(bracelet.get(CH_GSR)))
eye = channels_of_eye({'left_pupil': 3.2, 'right_pupil': 3.4})
check('左右瞳孔 + 平均', eye.get(CH_PUPIL_L) == [3.2] and eye.get(CH_PUPIL_AVG) == [3.3],
      str(eye))
check('单眼有效时平均取该眼',
      channels_of_eye({'left_pupil': 3.2})[CH_PUPIL_AVG] == [3.2])

print('\n[5] 队列满时丢弃并计数')
fwd = SerialForwarder('COM_TEST', queue_size=1)
fwd.queue.put_nowait((TYPE_ECG, {}, 0))
ok = fwd.offer(TYPE_ECG, {CH_ECG: [1.0]})
check('入队失败返回 False', ok is False)
check('丢弃数 +1', fwd.dropped == 1, str(fwd.dropped))

total = len(PASSED) + len(FAILED)
print('\n{} / {} 通过'.format(len(PASSED), total))
raise SystemExit(0 if not FAILED else 1)
