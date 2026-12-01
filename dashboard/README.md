# 实时数据看板

给主程序（PyQt5 采集端）配的旁路看板：主程序把样本 POST 过来，浏览器里实时出曲线，
带通道统计、文件上传与下载。

设计前提：**看板是独立进程，主程序只上报，互不影响**。采集链路出问题不会因为看板崩；
看板挂了也不会中断采集。

---

## 快速开始

```bash
cd dashboard
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

浏览器打开 <http://127.0.0.1:8000>。

没有数据时先跑模拟器（另开一个终端）：

```bash
python simulate.py              # 跑 60 秒，5 批/秒
python simulate.py --duration 0 # 一直跑，Ctrl+C 停
```

模拟器做的事和主程序完全一样（建会话 → 批量上报 → 结束会话），所以它能跑通，
主程序接进来就没问题。

---

## 目录结构

```
dashboard/
├── app/
│   ├── main.py              应用装配、CORS、健康检查、静态托管
│   ├── config.py            环境变量集中校验（启动即失败）
│   ├── db.py                SQLite 连接（每线程一个）+ 写事务串行
│   ├── migrate.py           按 migrations/*.sql 顺序执行，幂等
│   ├── errors.py            类型化错误 + 全局处理器
│   ├── jsonlog.py           JSON 日志 + request_id 中间件
│   ├── schemas.py           Pydantic 入参 / 出参
│   ├── realtime.py          SSE 广播中心
│   ├── utils.py             文件名收敛
│   └── features/
│       ├── sessions/        router → service → repo
│       ├── metrics/         样本写入（幂等）与查询
│       └── files/           流式上传、限大小、sha256
├── migrations/001_init.sql
├── static/                  index.html / app.js / style.css / vendor/chart.umd.min.js
├── tests/test_api.py        9 个接口冒烟用例
├── simulate.py              模拟上报
└── requirements.txt
```

分层约定：**router 只解析请求和格式化响应**，业务判断在 service，SQL 在 repo。
service 不 import 任何 HTTP 类型，可以直接单测。

---

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 存活 + 数据库可查 |
| GET | `/ready` | 迁移完成、上传目录可写 |
| POST | `/api/v1/sessions` | 建会话（`id` 可自带；重复返回 409） |
| GET | `/api/v1/sessions` | 最近会话（带样本数、通道数） |
| GET | `/api/v1/sessions/{id}` | 会话详情 |
| POST | `/api/v1/sessions/{id}/finish` | 标记结束 |
| DELETE | `/api/v1/sessions/{id}` | 删除会话及其样本（级联） |
| POST | `/api/v1/sessions/{id}/samples` | **批量上报**（单批 ≤ 2 万点，幂等） |
| GET | `/api/v1/sessions/{id}/samples` | 按时间/通道取，按通道分组返回 |
| GET | `/api/v1/sessions/{id}/summary` | 各通道 min/max/mean/last |
| GET | `/api/v1/sessions/{id}/stream` | **SSE 实时推送** |
| POST | `/api/v1/files` | 上传（multipart，`session_id` 可选） |
| GET | `/api/v1/files` | 文件列表 |
| GET | `/api/v1/files/{id}/download` | 下载 |

交互式文档：<http://127.0.0.1:8000/api/docs>

### 上报格式

```json
POST /api/v1/sessions/{id}/samples
{
  "samples": [
    {"ts": 12.5, "channel": "pupil_mm", "value": 4.62},
    {"ts": 12.5, "channel": "hr_bpm",   "value": 73.1}
  ]
}
```

`ts` 是**会话内相对时间（秒）**，同一个会话内可比即可。主键是
`(session_id, channel, ts)`，所以重复上报同一批不会写进重复点——
主程序网络抖动重试是安全的，返回里的 `duplicated` 会告诉你被忽略了多少条。

---

## 主程序怎么接

只加一个上报函数，不引入任何第三方依赖（用标准库）：

```python
# AAAwindows_code/devices/dashboard_reporter.py
import json, threading, time, urllib.request

BASE = 'http://127.0.0.1:8000/api/v1'

def _post(path, payload, timeout=3.0):
    body = json.dumps(payload).encode('utf-8')
    req = urllib.request.Request(BASE + path, data=body, method='POST',
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())

class DashboardReporter(threading.Thread):
    """后台批量上报：攒够 0.5 秒或 200 个点再发，网络失败直接丢这一批，绝不阻塞采集。"""
    def __init__(self, session_id, interval=0.5, batch=200):
        super().__init__(daemon=True)
        self.session_id, self.interval, self.batch = session_id, interval, batch
        self.buffer, self._stop = [], threading.Event()

    def push(self, ts, channel, value):
        self.buffer.append({'ts': float(ts), 'channel': str(channel), 'value': float(value)})

    def run(self):
        while not self._stop.is_set():
            time.sleep(self.interval)
            if not self.buffer:
                continue
            chunk, self.buffer = self.buffer[:self.batch], self.buffer[self.batch:]
            try:
                _post('/sessions/%s/samples' % self.session_id, {'samples': chunk})
            except Exception:
                pass          # 看板不可用不影响采集，丢掉这一批
    def stop(self):
        self._stop.set()
```

在采集循环里是同步的轻量调用，不会拖慢主线程：

```python
reporter = DashboardReporter(session_id)
reporter.start()
# ... 每来一个样本
reporter.push(t, 'pupil_mm', pupil_mm)
```

融合第三步（可选）：把页面塞进主程序需要 `PyQtWebEngine`，打包体积会 +100~150 MB。
先按现在这样把浏览器打开用着，等数据链路稳定了再决定要不要嵌。

---

## 配置

复制 `.env.example` 为 `.env` 按需改；也可以直接用环境变量。

| 变量 | 默认 | 说明 |
|---|---|---|
| `DASH_DB_PATH` | `./data/dashboard.db` | 看板自己的库，**不要指向采集库** |
| `DASH_UPLOAD_DIR` | `./data/uploads` | 上传落地目录 |
| `DASH_MAX_UPLOAD_MB` | 512 | 单文件上限，写入过程中累计判断 |
| `DASH_CORS_ORIGINS` | 本机两个来源 | 显式来源，不用通配符 |
| `DASH_STREAM_QUEUE` | 2000 | 每个 SSE 订阅者的队列长度，满了丢最旧 |
| `DASH_LOG_LEVEL` | INFO | 日志级别 |

**为什么看板不用采集库**：主程序每秒几十行在写采集库，看板还要读还要写上传记录，
SQLite 只有一个写者，共用一个文件迟早撞 `database is locked`。分开两个 `.db`，
各写各的，互不干扰。

---

## 测试

```bash
# 服务起着，另开一个终端
python tests/test_api.py
```

9 个用例：健康检查、建会话与重复冲突、批量幂等（100 点 → 重复上报 accepted=0）、
查询与统计、404/422、上传下载与 sha256、扩展名白名单、**SSE 真收到推送**、
结束与级联删除。

---

## 已知限制 / 下一步

- **没有登录认证**：目前只监听 `127.0.0.1`，等于单机自用。要给别人访问，
  先加认证（JWT）再把 CORS 来源写明确，别直接换 `--host 0.0.0.0`。
- **点位没有降采样**：一次拉 40 万点会卡浏览器。现在默认取最近 4000 点，
  需要看长时段时按 `ts_from/ts_to` 分段拉，或后续加后端降采样接口。
- `metric_samples` 会一直长：`DASH_RETENTION_HOURS` 已留了口子（默认 0 = 不清理），
  需要时加一个定时清理任务。
