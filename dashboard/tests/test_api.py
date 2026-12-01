# -*- coding: utf-8 -*-
"""接口冒烟测试：不依赖 pytest / requests，直接对着跑起来的服务打。

用法：
    # 终端 1
    uvicorn app.main:app --port 8000
    # 终端 2
    python tests/test_api.py
"""
from __future__ import annotations

import json
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid

BASE = 'http://127.0.0.1:8000'


def call(method: str, path: str, payload=None, files=None):
    url = BASE + path
    headers = {}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    if files is not None:
        boundary = '----test' + uuid.uuid4().hex
        body = b''
        for name, (filename, content, ctype) in files.items():
            body += ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
                     'Content-Type: %s\r\n\r\n' % (boundary, name, filename, ctype)).encode()
            body += content + b'\r\n'
        body += ('--%s--\r\n' % boundary).encode()
        data = body
        headers['Content-Type'] = 'multipart/form-data; boundary=' + boundary
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return exc.code, raw.decode('utf-8', 'replace')


class ApiTest(unittest.TestCase):
    session_id = ''

    def test_01_health(self):
        status, body = call('GET', '/health')
        self.assertEqual(status, 200)
        self.assertEqual(body['status'], 'ok')

    def test_02_create_session(self):
        subject = 'test-' + uuid.uuid4().hex[:6]
        status, body = call('POST', '/api/v1/sessions',
                            {'subject': subject, 'task': '冒烟', 'source': 'test'})
        self.assertEqual(status, 201, body)
        self.assertTrue(body['id'])
        ApiTest.session_id = body['id']

        # 同一个 id 再建一次应该是 409，而不是静默覆盖
        status, body = call('POST', '/api/v1/sessions', {'id': ApiTest.session_id})
        self.assertEqual(status, 409, body)
        self.assertEqual(body['error']['code'], 'conflict')

    def test_03_ingest_and_idempotent(self):
        sid = ApiTest.session_id
        samples = [{'ts': i * 0.1, 'channel': 'pupil_mm', 'value': 4.5 + i * 0.001}
                   for i in range(100)]
        status, body = call('POST', '/api/v1/sessions/%s/samples' % sid,
                            {'samples': samples})
        self.assertEqual(status, 200, body)
        self.assertEqual(body['accepted'], 100)

        # 重复上报同一批：全部被判重，不能产生重复点
        status, body = call('POST', '/api/v1/sessions/%s/samples' % sid,
                            {'samples': samples})
        self.assertEqual(status, 200)
        self.assertEqual(body['accepted'], 0)
        self.assertEqual(body['duplicated'], 100)

    def test_04_query_and_summary(self):
        sid = ApiTest.session_id
        status, body = call('GET', '/api/v1/sessions/%s/samples?limit=1000' % sid)
        self.assertEqual(status, 200)
        self.assertEqual(body['points'], 100)
        self.assertIn('pupil_mm', body['series'])

        status, body = call('GET', '/api/v1/sessions/%s/summary' % sid)
        self.assertEqual(status, 200)
        self.assertEqual(len(body), 1)
        self.assertEqual(body[0]['channel'], 'pupil_mm')
        self.assertAlmostEqual(body[0]['min'], 4.5, places=6)

    def test_05_not_found_and_validation(self):
        status, body = call('GET', '/api/v1/sessions/does-not-exist')
        self.assertEqual(status, 404)
        self.assertEqual(body['error']['code'], 'not_found')

        # 通道名不合法 / value 是 NaN 字符串，都应在边界被挡下
        status, body = call('POST', '/api/v1/sessions/%s/samples' % ApiTest.session_id,
                            {'samples': [{'ts': 1, 'channel': 'bad channel!', 'value': 1}]})
        self.assertEqual(status, 422)
        self.assertEqual(body['error']['code'], 'invalid_payload')

    def test_06_upload_and_download(self):
        sid = ApiTest.session_id
        content = b'session,value\n1,4.5\n2,4.6\n'
        status, body = call('POST', '/api/v1/files',
                            files={'file': ('demo.csv', content, 'text/csv')})
        self.assertEqual(status, 201, body)
        self.assertEqual(body['filename'], 'demo.csv')
        self.assertEqual(body['size_bytes'], len(content))
        self.assertEqual(len(body['sha256']), 64)
        upload_id = body['id']

        with urllib.request.urlopen('%s/api/v1/files/%s/download' % (BASE, upload_id),
                                    timeout=15) as response:
            self.assertEqual(response.read(), content)

        status, body = call('GET', '/api/v1/files?limit=10')
        self.assertEqual(status, 200)
        self.assertTrue(any(item['id'] == upload_id for item in body))

    def test_07_upload_rejects_bad_ext(self):
        status, body = call('POST', '/api/v1/files',
                            files={'file': ('evil.exe', b'MZ', 'application/octet-stream')})
        self.assertEqual(status, 415)
        self.assertEqual(body['error']['code'], 'unsupported_media_type')

    def test_08_sse_pushes_samples(self):
        sid = ApiTest.session_id
        received = {'hit': False, 'error': ''}

        def reader():
            try:
                request = urllib.request.Request(
                    '%s/api/v1/sessions/%s/stream' % (BASE, sid),
                    headers={'Accept': 'text/event-stream'})
                with urllib.request.urlopen(request, timeout=10) as stream:
                    deadline = time.time() + 8
                    while time.time() < deadline:
                        line = stream.readline()
                        if not line:
                            break
                        if line.startswith(b'event: samples'):
                            received['hit'] = True
                            return
            except Exception as exc:                    # noqa: BLE001
                received['error'] = str(exc)

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        time.sleep(0.8)                                  # 等订阅建好
        call('POST', '/api/v1/sessions/%s/samples' % sid,
             {'samples': [{'ts': 99.9, 'channel': 'hr_bpm', 'value': 71.5}]})
        thread.join(timeout=10)

        self.assertEqual(received['error'], '', received['error'])
        self.assertTrue(received['hit'], 'SSE 没有收到 samples 事件')

    def test_09_finish_and_delete(self):
        sid = ApiTest.session_id
        status, body = call('POST', '/api/v1/sessions/%s/finish' % sid)
        self.assertEqual(status, 200)
        self.assertIsNotNone(body['ended_at'])

        status, _ = call('DELETE', '/api/v1/sessions/%s' % sid)
        self.assertEqual(status, 204)
        status, _ = call('GET', '/api/v1/sessions/%s' % sid)
        self.assertEqual(status, 404)


if __name__ == '__main__':
    unittest.main(verbosity=2)
