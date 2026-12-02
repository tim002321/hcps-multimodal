#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""输出参数档位回归：三档只裁剪输出键，不改数值。

口径（协议 1.2a-4）：同一段数据换档位，留下来的特征值必须一模一样，
只是键的多少不同。这条最容易在有人"顺手改个计算"时被破坏。

运行：
    .venv\\Scripts\\python.exe tools/test_feature_presets.py
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from analysis.features import (FEATURE_PRESETS, PRESET_LABELS,       # noqa: E402
                               analyze_packets, filter_features)

PASSED, FAILED = [], []


def check(name, condition, detail=''):
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


HRV = {'状态': 'ok', '说明': 'ok', '采样率': 250.0, '采样点': 2500,
       '特征': {'心跳数': 10, 'bpm': 62.0, 'sdnn': 41.2, 'rmssd': 38.7, 'pnn50': 12.3,
                'sd1': 27.4, 'sd2': 98.1, 'lf': 512.3, 'hf': 301.2, 'lf/hf': 1.7}}

print('\n[1] 基础档：只留时域几个')
basic = filter_features(HRV, 'basic', '心电')
check('保留 bpm/sdnn/rmssd',
      set(basic['特征']) == {'心跳数', 'bpm', 'sdnn', 'rmssd'}, str(sorted(basic['特征'])))
check('去掉频域', 'lf' not in basic['特征'])
check('数值不变', basic['特征']['sdnn'] == 41.2, str(basic['特征'].get('sdnn')))
check('元信息保留', basic['状态'] == 'ok' and basic['采样率'] == 250.0)

print('\n[2] 标准档：时域 + 频域')
standard = filter_features(HRV, 'standard', '心电')
check('含 lf/hf/lf/hf', {'lf', 'hf', 'lf/hf'} <= set(standard['特征']),
      str(sorted(standard['特征'])))
check('仍不含 sd2 之外的越界键', set(standard['特征']) <= set(HRV['特征']))

print('\n[3] 完整档：一个键都不少')
full = filter_features(HRV, 'full', '心电')
check('键集合与原始一致', set(full['特征']) == set(HRV['特征']), str(sorted(full['特征'])))

print('\n[4] 其它模态按各自清单裁')
ppg = {'状态': 'ok', '说明': '', '特征': {'脉搏波个数': 30, '脉率': 72.0,
                                       '脉间期均值': 830.0, '脉间期标准差': 24.0,
                                       '脉搏幅度': 120.0}}
basic_ppg = filter_features(ppg, 'basic', '手环PPG')
check('PPG 基础档只剩脉率与均值',
      set(basic_ppg['特征']) == {'脉率', '脉间期均值'}, str(sorted(basic_ppg['特征'])))

print('\n[5] 档位定义自身自洽')
check('三档都有标签', [key for key, _ in PRESET_LABELS] == ['basic', 'standard', 'full'])
check('标准档包含基础档的全部键',
      set(FEATURE_PRESETS['basic']['心电']) <= set(FEATURE_PRESETS['standard']['心电']))

print('\n[6] analyze_packets 接受档位参数（空数据不炸）')
for preset in ('basic', 'standard', 'full'):
    result = analyze_packets([], preset=preset)
    check('{} 档空数据返回 dict'.format(preset), isinstance(result, dict) and '心电' in result)

total = len(PASSED) + len(FAILED)
print('\n{} / {} 通过'.format(len(PASSED), total))
raise SystemExit(0 if not FAILED else 1)
