#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网络设置回归测试：改 ini 只动目标行，注释和其余配置一律原样保留。

为什么单独测这个：config.ini 里每一条都有中文注释（阈值、退避间隔为什么这么设），
用 configparser 回写一次就会把注释全抹掉，以后没人看得懂。所以写回是「按行替换」，
这个测试就是钉住这条约束。

运行：
    .venv\\Scripts\\python.exe tools/test_network_settings.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from core.config import CONFIG_PATH, Config         # noqa: E402
from ui.network import save_network, update_ini_values, with_network  # noqa: E402

PASSED = []
FAILED = []


def check(name: str, condition: bool, detail: str = '') -> None:
    if condition:
        PASSED.append(name)
        print('  [PASS] {}'.format(name))
    else:
        FAILED.append(name)
        print('  [FAIL] {} {}'.format(name, detail))


def read(path: str) -> str:
    with open(path, 'r', encoding='utf-8') as handle:
        return handle.read()


def test_update_keeps_comments(tmp: str) -> None:
    print('\n[1] 按行替换：只改目标键，注释不动')
    path = os.path.join(tmp, 'config.ini')
    shutil.copyfile(CONFIG_PATH, path)
    before = read(path)

    errors = update_ini_values(path, {
        ('devices', 'eye_tcp_host'): '10.1.2.3',
        ('devices', 'eye_tcp_port'): '7910',
        ('server', 'host'): '10.1.2.9',
        ('server', 'port'): '9100',
    })
    after = read(path)

    check('没有报错', errors == [], str(errors))
    check('眼动仪地址已改', 'eye_tcp_host=10.1.2.3' in after)
    check('眼动仪端口已改', 'eye_tcp_port=7910' in after)
    check('服务器地址已改', '\nhost=10.1.2.9' in after)
    check('服务器端口已改', '\nport=9100' in after)

    # 注释行数不应减少（按行替换不该吞注释）
    count_before = len([l for l in before.splitlines() if l.strip().startswith('#')])
    count_after = len([l for l in after.splitlines() if l.strip().startswith('#')])
    check('注释行数不变（{} → {}）'.format(count_before, count_after),
          count_before == count_after)

    # 其余键不受影响
    check('蓝牙设备名没被动', 'device_names=' in after)
    check('提交间隔没被动', 'commit_interval=0.5' in after)

    # 再改一次（幂等）：同一个键改两次不应产生重复行
    update_ini_values(path, {('devices', 'eye_tcp_host'): '10.1.2.4'})
    again = read(path)
    check('重复修改不产生重复键', again.count('eye_tcp_host=') == 1, str(again.count('eye_tcp_host=')))
    check('第二次修改生效', 'eye_tcp_host=10.1.2.4' in again)


def test_missing_key_appended(tmp: str) -> None:
    print('\n[2] 键不存在时补在该段末尾（不新建重复段）')
    path = os.path.join(tmp, 'mini.ini')
    with open(path, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write('# 顶部注释\n[devices]\n# 眼动\neye_enabled=true\n\n[ui]\nscale=1.0\n')

    update_ini_values(path, {('devices', 'eye_tcp_host'): '1.2.3.4'})
    text = read(path)
    check('补进了 [devices] 段', 'eye_tcp_host=1.2.3.4' in text)
    check('段只出现一次', text.count('[devices]') == 1, str(text.count('[devices]')))
    check('[ui] 仍在后面', text.index('[ui]') > text.index('eye_tcp_host=1.2.3.4'))
    check('注释保留', '# 眼动' in text and '# 顶部注释' in text)


def test_save_network_syncs_cfg(tmp: str) -> None:
    print('\n[3] save_network：写盘 + 同步 cfg 对象')
    path = os.path.join(tmp, 'config2.ini')
    shutil.copyfile(CONFIG_PATH, path)
    cfg = Config.load(path)

    values = {'eye_host': '192.168.9.9', 'eye_port': 7902,
              'server_host': '192.168.9.10', 'server_port': 9200}
    errors = save_network(values, path=path)
    cfg = with_network(cfg, values)          # Config 是 frozen，换新对象
    check('没有报错', errors == [], str(errors))
    check('cfg.eye_tcp_host 同步', cfg.eye_tcp_host == '192.168.9.9', cfg.eye_tcp_host)
    check('cfg.eye_tcp_port 同步', cfg.eye_tcp_port == 7902, str(cfg.eye_tcp_port))
    check('cfg.server_host 同步', cfg.server_host == '192.168.9.10', cfg.server_host)
    check('cfg.server_port 同步', cfg.server_port == 9200, str(cfg.server_port))

    reloaded = Config.load(path)
    check('重新读盘能读回新值',
          reloaded.eye_tcp_host == '192.168.9.9' and reloaded.server_port == 9200,
          '{} / {}'.format(reloaded.eye_tcp_host, reloaded.server_port))


def main() -> int:
    tmp = tempfile.mkdtemp(prefix='hcp_net_')
    try:
        test_update_keeps_comments(tmp)
        test_missing_key_appended(tmp)
        test_save_network_syncs_cfg(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    total = len(PASSED) + len(FAILED)
    print('\n{} / {} 通过'.format(len(PASSED), total))
    if FAILED:
        print('失败项：' + '、'.join(FAILED))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
