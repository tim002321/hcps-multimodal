-- 001_init.sql —— 看板的初始表结构
--
-- 设计要点：
-- 1. metric_samples 以 (session_id, channel, ts) 为主键，重复上报天然幂等，
--    主程序重试不会写进重复点。
-- 2. ts 用 REAL（秒）。主程序内部可以用相对时间，看板只要求同一会话内可比。
-- 3. uploads 只存元数据，文件本体放在 DASH_UPLOAD_DIR 下，库不会被大文件撑爆。

CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    subject     TEXT NOT NULL DEFAULT '',
    task        TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',
    started_at  TEXT NOT NULL,
    ended_at    TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS metric_samples (
    session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    ts          REAL NOT NULL,
    channel     TEXT NOT NULL,
    value       REAL NOT NULL,
    PRIMARY KEY (session_id, channel, ts)
);

CREATE INDEX IF NOT EXISTS idx_samples_session_ts
    ON metric_samples (session_id, ts);

CREATE INDEX IF NOT EXISTS idx_samples_channel_ts
    ON metric_samples (session_id, channel, ts);

CREATE TABLE IF NOT EXISTS uploads (
    id            TEXT PRIMARY KEY,
    session_id    TEXT,
    filename      TEXT NOT NULL,
    stored_path   TEXT NOT NULL,
    content_type  TEXT NOT NULL DEFAULT '',
    size_bytes    INTEGER NOT NULL,
    sha256        TEXT NOT NULL DEFAULT '',
    uploaded_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_uploads_session
    ON uploads (session_id, uploaded_at DESC);
