#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机 IP 配置回归：校验、改址计划、确认流程（不会真的改网卡）。

原则：**测试绝不调用 netsh 改地址**。只验证
  1. IPv4 校验规则；
  2. 改址计划里的旧地址/掩码/网关从系统读得到；
  3. 登录页确认流程：选「否」不执行、选「是」执行一次、地址没变则不执行。

运行：.venv\\Scripts\\python.exe tools/test_local_ip.py
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5 import QtWidgets                                  # noqa: E402

from core import netcfg                                     # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=''):
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


def test_validate():
    print('\n[1] IPv4 校验')
    check('192.168.1.10 合法', netcfg.validate_ip('192.168.1.10')[0])
    check('1.2.3 不合法', not netcfg.validate_ip('1.2.3')[0])
    check('256 段越界', not netcfg.validate_ip('192.168.1.256')[0])
    check('字母不合法', not netcfg.validate_ip('abc.def.1.1')[0])
    check('回环被拒', not netcfg.validate_ip('127.0.0.1')[0])


def test_plan():
    print('\n[2] 改址计划（只读系统，不执行）')
    plan = netcfg.plan_change('192.168.31.99')
    check('计划可生成', plan.get('ok'), str(plan))
    if plan.get('ok'):
        check('拿到网卡名', bool(plan.get('adapter')), str(plan.get('adapter')))
        check('掩码是 255.255.255.0 形态', plan['mask'].count('.') == 3, plan['mask'])
        check('掩码取自当前网卡', plan['mask_from'] == '当前网卡', plan['mask_from'])
        check('新地址已记录', plan['new_ip'] == '192.168.31.99')
        same = netcfg.plan_change(plan['old_ip'])
        check('填回原地址 → changed=False', same.get('changed') is False, str(same))


def test_confirm_flow():
    print('\n[3] 登录页确认流程（apply_ip 用桩，不碰系统）')
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from core.config import Config
    from ui.profile import ProfileDialog

    calls = []
    original_apply = netcfg.apply_ip
    original_question = QtWidgets.QMessageBox.question
    original_info = QtWidgets.QMessageBox.information
    netcfg.apply_ip = lambda plan: (calls.append(plan), (True, 'stub'))[1]
    QtWidgets.QMessageBox.information = staticmethod(lambda *a, **k: None)
    try:
        dialog = ProfileDialog(Config())
        dialog.ip_edit.setText(dialog.ip_edit.text())      # 不改
        check('地址没改 → 直接放行且不调用改址', dialog._confirm_local_ip() and not calls,
              str(len(calls)))

        dialog.ip_edit.setText('192.168.31.99')
        QtWidgets.QMessageBox.question = staticmethod(
            lambda *a, **k: QtWidgets.QMessageBox.No)
        check('选「否」→ 返回 False', dialog._confirm_local_ip() is False)
        check('选「否」→ 不执行改址', not calls, str(len(calls)))
        check('选「否」→ 输入框还原', dialog.ip_edit.text() != '192.168.31.99',
              dialog.ip_edit.text())

        dialog.ip_edit.setText('192.168.31.99')
        QtWidgets.QMessageBox.question = staticmethod(
            lambda *a, **k: QtWidgets.QMessageBox.Yes)
        check('选「是」→ 返回 True', dialog._confirm_local_ip() is True)
        check('选「是」→ 执行一次改址', len(calls) == 1, str(len(calls)))
        check('计划里新地址正确', calls and calls[0]['new_ip'] == '192.168.31.99',
              str(calls[0]['new_ip'] if calls else ''))
    finally:
        netcfg.apply_ip = original_apply
        QtWidgets.QMessageBox.question = original_question
        QtWidgets.QMessageBox.information = original_info


def test_prep_eye_card():
    print('\n[4] 设备准备页：眼动卡只在该勾选时出现')
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])  # noqa: F841
    from core.config import Config
    from ui.buffers import LiveBuffers
    from ui.window import MonitorWindow

    with_eye = MonitorWindow(LiveBuffers(),
                             session_info={'db_path': 'X:/d.db',
                                           'devices': ('ecg', 'eye')},
                             config=Config())
    page = with_eye.pages[0]
    check('勾了眼动 → 出现眼动地址卡', page.net_card is not None)
    check('卡片含眼动仪地址', hasattr(page, 'eye_host_edit'))
    check('本机 IP 是只读显示', page.local_ip_value.isReadOnly()
          and page.local_ip_value.text() == (netcfg.current_ip() or '未取到'),
          page.local_ip_value.text())
    check('流程含连接眼动仪', any('眼动仪' in text for text in page.step_texts),
          str(page.step_texts))
    with_eye.close()

    without = MonitorWindow(LiveBuffers(),
                            session_info={'db_path': 'X:/d.db',
                                          'devices': ('ecg', 'camera')},
                            config=Config())
    page = without.pages[0]
    check('没勾眼动 → 不出现眼动地址卡', page.net_card is None)
    check('没勾眼动 → 流程 5 步', len(page.step_labels) == 5, str(len(page.step_labels)))
    without.close()


if __name__ == '__main__':
    test_validate()
    test_plan()
    test_confirm_flow()
    test_prep_eye_card()
    total = len(PASSED) + len(FAILED)
    print('\n{} / {} 通过'.format(len(PASSED), total))
    raise SystemExit(0 if not FAILED else 1)
