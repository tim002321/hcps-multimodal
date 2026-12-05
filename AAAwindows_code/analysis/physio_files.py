"""File adapters and exports for the physiological monitor."""
import csv
import gzip
import heapq
import html
import json
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from itertools import groupby
from pathlib import Path
from statistics import median

from analysis.physio_model import CHANNELS, LABELS, MODEL_FILE, SessionScorer
from analysis.physio_signals import ALIASES, NAN, RawReducer, grid_values, number, stamp

FRAME_TABLE = "fatigue_input_1hz"
RAW_TABLES = {"ecg_data": "ecg", "bracelet_gsr_data": "eda", "eye_data": "eye"}
EMPTY = [NAN] * len(CHANNELS)


def quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _packets(db, table, kind):
    rows = db.execute(f"SELECT time,value FROM {quoted(table)} ORDER BY time,rowid")
    for ts, packet in groupby(rows, key=lambda r: r[0]):
        when = stamp(ts)
        if kind == "eye":
            for _, value in packet:
                payload = json.loads(value)
                if isinstance(payload, dict):
                    yield when, kind, payload
        else:
            yield when, kind, [number(value) for _, value in packet]


def _face_packets(db, metrics):
    # The research CSV uses camera basenames; many historical CSV timestamps are zero.
    times = {Path(name).name: stamp(ts) for name, ts in
             db.execute("SELECT file_name,time FROM camera_frames WHERE file_name != ''")}
    with metrics.open(encoding="utf-8-sig", newline="") as f:
        seen = set()
        samples = []
        for row in csv.DictReader(f):
            name = row.get("frame")
            if name in times and name not in seen:
                seen.add(name)
                samples.append((times[name], "face", row))
    yield from sorted(samples, key=lambda x: x[0])


def raw_events(db, tables, path):
    sources = [_packets(db, table, kind) for table, kind in RAW_TABLES.items() if table in tables
               and {"time", "value"} <= {r[1] for r in db.execute(f"PRAGMA table_info({quoted(table)})")}]
    metrics = path.with_name("metrics.csv")
    if "camera_frames" in tables and metrics.is_file():
        columns = {r[1] for r in db.execute("PRAGMA table_info(camera_frames)")}
        if {"time", "file_name"} <= columns:
            sources.append(_face_packets(db, metrics))
    return heapq.merge(*sources, key=lambda e: e[0])


def reduce_events(events):
    reducer = RawReducer()
    sec = None
    for when, kind, payload in events:
        current = math.floor(when)
        if sec is None:
            sec = current
        while sec < current:
            yield sec, reducer.second(sec)
            sec += 1
        reducer.add(when, kind, payload)
    if sec is not None:
        yield sec, reducer.second(sec)


def _group_frames(records, default_name, *, recorded=False):
    grouped = defaultdict(dict)
    origins = {}
    for row in records:
        session = str(row.get("session") or row.get("session_id") or default_name)
        subject = str(row.get("subject") or "")
        key = (subject, session)
        time_value = next((row[k] for k in ("utc_s", "second", "ts", "time", "t", "t_rel")
                           if row.get(k) not in ("", None)), None)
        if time_value is None:
            raise ValueError("缺少逐秒时间列 utc_s、time 或 t")
        sec = math.floor(stamp(time_value))
        values = grid_values(row)
        if sec in grouped[key]:
            raise ValueError(f"会话 {session} 第 {sec} 秒重复，请提供一秒一行的特征表")
        grouped[key][sec] = values
        relative = number(row.get("t", row.get("t_rel")))
        if recorded or 0 <= relative < 1e9:
            origin = sec - math.floor(relative)
            if key in origins and abs(origins[key]-origin) > 1:
                raise ValueError(f"会话 {session} 的相对秒与时间戳不一致")
            origins.setdefault(key, origin)
    for key, data in grouped.items():
        name = " · ".join(s for s in key if s)
        start = origins.get(key, min(data))
        yield name, ((sec, data.get(sec, EMPTY)) for sec in range(start, max(data)+1))


def _column_db(db, tables):
    # Direct-column SQLite files can contain separate tables for each modality.
    # Only map true raw EAR/MAR; eye-sample open_ratio and blink bpm are distinct.
    bins = defaultdict(lambda: defaultdict(list))
    time_keys = ("utc_s", "ts", "time", "timestamp", "t", "t_rel")
    for table in sorted(tables):
        cols = {r[1] for r in db.execute(f"PRAGMA table_info({quoted(table)})")}
        time_col = next((k for k in time_keys if k in cols), None)
        if not time_col or not any(k in cols for aliases in ALIASES for k in aliases):
            continue
        for record in db.execute(f"SELECT * FROM {quoted(table)}"):
            row = dict(record)
            when = row.get(time_col)
            if when is None:
                continue
            subject = row.get("subject") or ""
            session = row.get("session") or row.get("session_id") or "__single__"
            sec = math.floor(stamp(when))
            dest = bins[(subject, session, sec)]
            for channel, value in zip(CHANNELS, grid_values(row)):
                if math.isfinite(value):
                    dest[channel].append(value)
    for (subject, session, sec), channels in sorted(bins.items()):
        yield dict(session=session, subject=subject, utc_s=sec,
                   **{k: median(v) for k, v in channels.items()})


def file_sessions(path, cancelled=lambda: False):
    path = Path(path)
    if path.suffix.lower() == ".db":
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.set_progress_handler(lambda: int(cancelled()), 20000)
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if FRAME_TABLE in tables:
                frames = (json.loads(r[0]) for r in db.execute(f"SELECT value FROM {FRAME_TABLE} ORDER BY rowid"))
                yield from _group_frames(frames, path.stem, recorded=True)
            elif any({"time", "value"} <= {r[1] for r in db.execute(f"PRAGMA table_info({quoted(t)})")}
                     for t in tables.intersection(RAW_TABLES)):
                yield path.stem, reduce_events(raw_events(db, tables, path))
            else:
                yield from _group_frames(_column_db(db, tables), path.stem)
    else:
        opener = gzip.open if path.suffix.lower() == ".gz" else open
        with opener(path, "rt", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            columns = set(reader.fieldnames or ())
            if not any(key in columns for aliases in ALIASES for key in aliases):
                raise ValueError("文件缺少模型可识别的逐秒通道，需提供原始 EAR、MAR、瞳孔、皮电或心率列")
            yield from _group_frames(_until_cancelled(reader, cancelled), path.stem)


def _until_cancelled(records, cancelled):
    for record in records:
        if cancelled():
            raise InterruptedError("文件分析已结束")
        yield record


def analyze_file(path, model, cancelled=lambda: False):
    rows = []
    for name, frames in file_sessions(path, cancelled):
        scorer = SessionScorer(model, name)
        rows.extend(scorer.step(sec, values) for sec, values in _until_cancelled(frames, cancelled))
    if not rows:
        raise ValueError("文件没有可用于疲劳分析的带时间数据")
    return {"rows": rows, "input": str(path)}


def _csv(path, columns, rows):
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _html_table(columns, rows):
    headers = "".join(f"<th>{html.escape(col)}</th>" for col in columns)
    body = []
    for row in rows:
        cells = "".join("<td>" + (html.escape(str(row[col])) if row[col] is not None else "")
                        + "</td>" for col in columns)
        body.append(f"<tr>{cells}</tr>")
    return f"<table><thead><tr>{headers}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def export(bundle, folder):
    rows = bundle["rows"]
    _csv(folder/"评分_逐秒.csv", ("session", "t", "second", "window_start", "window_end", "label", "status"), rows)
    summaries, alarms = [], []
    for name, group in groupby(rows, key=lambda r: r["session"]):
        records = list(group)
        counts = [sum(r["level"] == i for r in records) for i in range(3)]
        summaries.append(dict(会话=name, 记录秒数=len(records), 已预测窗口=sum(counts),
                              清醒=counts[0], 中度疲劳=counts[1], 重度疲劳=counts[2],
                              末窗状态=records[-1]["status"],
                              末窗等级=records[-1]["label"]))
        for alarm, segment in groupby(records, lambda r: r["level"] in (1, 2)):
            if alarm:
                span = list(segment)
                alarms.append(dict(会话=name, 首次报警窗口结束秒=span[0]["window_end"],
                                   最后报警窗口结束秒=span[-1]["window_end"], 最高等级=LABELS[max(r["level"] for r in span)]))
    summary_cols = list(summaries[0])
    alarm_cols = ("会话", "首次报警窗口结束秒", "最后报警窗口结束秒", "最高等级")
    _csv(folder/"会话汇总.csv", summary_cols, summaries)
    _csv(folder/"报警事件.csv", alarm_cols, alarms)
    alarm_table = _html_table(alarm_cols, alarms) if alarms else "<p>本次记录无报警事件。</p>"
    content = ("<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>疲劳等级分析</title>"
               "<style>body{font-family:sans-serif;margin:2em;color:#22303c}table{border-collapse:collapse}"
               "td,th{border:1px solid #ccd3d9;padding:.45em .7em;text-align:left}"
               "th{background:#eef2f5}</style>"
               "<h1>疲劳等级分析</h1><p>"+MODEL_FILE+" · 前5分钟个人基线 · 180秒窗口</p>"
               "<h2>会话汇总</h2>"+_html_table(summary_cols, summaries)
               +"<h2>报警事件</h2>"+alarm_table+"</html>")
    (folder/"评分结果.html").write_text(content, encoding="utf-8")

