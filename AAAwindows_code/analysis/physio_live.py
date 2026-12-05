"""Wall-clock live scoring; persist the same 1 Hz input for file replay."""
import math
import threading
import time

from analysis.physio_model import CHANNELS, SessionScorer
from analysis.physio_signals import RawReducer, stamp


class LiveAnalysis:
    def __init__(self, model, session, start, save_frame=None, demo=None, interval=1.0):
        self.start_second = int(start)
        self.next_second = self.start_second
        self.session = session
        self.scorer = SessionScorer(model, session)
        self.reducer = RawReducer()
        self.save_frame = save_frame
        self.demo = demo
        self.interval = interval
        self.rows = []
        self.seen = False
        self.error = ""
        self.lock = threading.Lock()
        self.packet_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None

    def feed(self, kind, payload, ts):
        when = stamp(ts) if ts is not None else time.time()
        with self.packet_lock:
            if when >= self.next_second and not self.stop_event.is_set():
                self.reducer.add(when, kind, payload)
                self.seen = True

    def advance(self, end):
        """Finalize all complete seconds strictly before end, including empty seconds."""
        while self.next_second < end:
            with self.packet_lock:
                sec = self.next_second
                values = self.demo(sec-self.start_second) if self.demo else self.reducer.second(sec)
                self.next_second += 1
                persist = self.seen
            row = self.scorer.step(sec, values)
            with self.lock:
                self.rows.append(row)
            if self.save_frame and persist:
                frame = dict(zip(CHANNELS, (float(x) if math.isfinite(x) else None for x in values)))
                frame.update(session=self.session, t=row["t"], second=sec)
                # 把判定结论一并带上，库里逐秒既能看到输入、也能看到等级
                for key in ("window_start", "window_end", "status", "modalities",
                            "score", "level", "label"):
                    if key in row:
                        frame[key] = row[key]
                self.save_frame(frame)

    def _run(self):
        try:
            while not self.stop_event.wait(self.interval):
                # Leave one completed second for camera inference / the writer queue.
                self.advance(self.next_second + 1 if self.demo else int(time.time()) - 1)
            if not self.demo:
                self.advance(int(time.time()))
        except Exception as exc:
            with self.lock:
                self.error = f"实时分析失败：{exc}"

    def start(self):
        self.thread = threading.Thread(target=self._run, name="physio-model", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join()

    def snapshot(self):
        with self.lock:
            return (self.rows[-1] if self.rows else None, self.error)

    def bundle(self):
        with self.lock:
            return {"rows": list(self.rows), "input": self.session}

