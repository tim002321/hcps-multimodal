"""Three-class physiological fatigue analysis for acquisition and playback."""
import math
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from PyQt5.QtCore import QThread, pyqtSignal
from PyQt5.QtWidgets import (QComboBox, QFileDialog, QHBoxLayout, QLineEdit, QMessageBox,
                             QPushButton, QSizePolicy, QWidget)

from analysis.physio_files import FRAME_TABLE, analyze_file, export
from analysis.physio_live import LiveAnalysis
from analysis.physio_model import MODEL_FILE, load_model
from core import paths
from ui import theme
from ui.base import BasePage
from ui.widgets import StatTile, label, mono

COLORS = {0: theme.PALETTE["green"], 1: "#E08A00", 2: theme.PALETTE["red"]}


class _BatchWorker(QThread):
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, path, model, parent):
        super().__init__(parent)
        self.path, self.model = path, model

    def run(self):
        try:
            self.done.emit(analyze_file(self.path, self.model, self.isInterruptionRequested))
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.failed.emit(str(exc))


class FatiguePage(BasePage):
    title = "疲劳分析"
    subtitle = ""

    def __init__(self, window, allow_live=True):
        self.allow_live = allow_live
        self.engine = self.batch_worker = self.file_bundle = None
        self.last_live_bundle = None
        self.file_rows = {}
        self.mode = "live" if allow_live else "file"
        self.model_error = ""
        try:
            self.model = load_model()
        except Exception as exc:
            self.model = None
            self.model_error = f"{MODEL_FILE} 加载失败：{exc}"
        super().__init__(window)

    def build(self):
        bar = QHBoxLayout()
        bar.addWidget(label("数据源", "Dim"))
        self.source_combo = QComboBox()
        if self.allow_live:
            self.source_combo.addItem("实时", "live")
        self.source_combo.addItem("文件", "file")
        self.source_combo.currentIndexChanged.connect(self._on_source)
        bar.addWidget(self.source_combo)
        self.session_combo = QComboBox()
        self.session_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.session_combo.setMinimumContentsLength(6)
        self.session_combo.setToolTip("选择文件内的会话")
        self.session_combo.currentIndexChanged.connect(self._show_file)
        bar.addWidget(self.session_combo)
        bar.addStretch()
        self.content.addLayout(bar)

        self.file_row = QWidget()
        files = QHBoxLayout(self.file_row)
        files.setContentsMargins(0, 0, 0, 0)
        files.addWidget(label("待分析文件", "Dim"))
        self.file_edit = QLineEdit()
        self.file_edit.setReadOnly(True)
        self.file_edit.setPlaceholderText("尚未选择文件")
        self.file_edit.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        files.addWidget(self.file_edit, 1)
        self.choose_file_button = QPushButton("选择文件…")
        self.choose_file_button.clicked.connect(self._choose_file)
        files.addWidget(self.choose_file_button)
        self.analyze_button = QPushButton("开始分析")
        self.analyze_button.clicked.connect(lambda: self._run_batch(self.file_edit.text()))
        files.addWidget(self.analyze_button)
        self.content.addWidget(self.file_row)

        save = QHBoxLayout()
        save.addWidget(label("数据保存地址", "Dim"))
        self.save_edit = QLineEdit("")
        self.save_edit.setPlaceholderText("可在保存时选择目录")
        save.addWidget(self.save_edit, 1)
        self.browse_button = QPushButton("选择保存目录…")
        self.browse_button.clicked.connect(self._choose_dir)
        save.addWidget(self.browse_button)
        self.content.addLayout(save)
        self.tile_level = StatTile("疲劳等级", "", "", theme.PALETTE["text_dim"])
        self.content.addWidget(self.tile_level)
        self.hint = mono("")
        self.hint.setWordWrap(True)
        self.content.addWidget(self.hint)
        actions = QHBoxLayout()
        self.save_button = QPushButton("保存分析结果")
        self.save_button.clicked.connect(self._save_current)
        actions.addWidget(self.save_button)
        actions.addStretch()
        self.content.addLayout(actions)
        self.save_hint = mono("")
        self.save_hint.setWordWrap(True)
        self.content.addWidget(self.save_hint)
        self.content.addStretch()
        self._on_source()

    def _on_source(self):
        self.mode = self.source_combo.currentData()
        self.file_row.setVisible(self.mode == "file")
        self._sync_file_controls()
        self.session_combo.setVisible(self.mode == "file" and len(self.file_rows) > 1)
        self._display(None)
        self.save_hint.clear()
        hint = "开始采集后自动建立前5分钟基线"
        if self.mode == "file":
            if self.batch_worker and self.batch_worker.isRunning():
                hint = "正在分析…"
            else:
                hint = "点击「开始分析」" if self.file_edit.text() else "请选择待分析文件"
        self.hint.setText(self.model_error or hint)
        if self.mode == "file" and self.file_rows:
            self._show_file()
        elif self.mode == "live":
            if self.engine:
                self.on_tick({})
            elif self.last_live_bundle and self.last_live_bundle["rows"]:
                self._display(self.last_live_bundle["rows"][-1])
        self._sync_save_button()

    def _choose_dir(self):
        path = QFileDialog.getExistingDirectory(self, "选择数据保存地址", self.save_edit.text() or paths.DATA_DIR)
        if path:
            self.save_edit.setText(path)

    def start_live(self):
        if not self.allow_live or self.model is None or not getattr(self.window_ref.cfg, "fatigue_enabled", True):
            return
        self.stop_live()
        info = self.window_ref.session_info
        start = info.get("acq_started_at") or time.time()
        name = f"{info.get('subject') or '实时'} · {datetime.fromtimestamp(start):%Y%m%d_%H%M%S_%f}"
        writer = self.window_ref.writer
        save_frame = None
        if writer is not None and getattr(self.window_ref.cfg, "fatigue_write_db", True):
            storage = writer.recorder.storage
            def save_frame(frame):
                writer.submit(lambda: storage.insert(FRAME_TABLE, frame))
        self.engine = LiveAnalysis(self.model, name, start, save_frame)
        self.last_live_bundle = None
        self.window_ref.buffers.fatigue_feed = self.engine.feed
        self.engine.start()
        if self.mode == "live":
            self._on_source()

    def stop_live(self):
        if self.engine is None:
            return
        self.window_ref.buffers.fatigue_feed = None
        engine, self.engine = self.engine, None
        engine.stop()
        self.last_live_bundle = engine.bundle()
        if self.mode == "live":
            row, error = engine.snapshot()
            self._display(row)
            if error:
                self.hint.setText(error)
        self._sync_save_button()
        self._save_bundle(self.last_live_bundle)

    def finish_analysis(self):
        self.stop_live()
        if self.batch_worker and self.batch_worker.isRunning():
            self.batch_worker.requestInterruption()
            self.batch_worker.wait()

    def feed_eye(self, payload, stamp):
        engine = self.engine
        if engine:
            engine.feed("eye", payload, stamp)

    def on_tick(self, snapshot):
        if self.mode == "live" and self.engine:
            row, error = self.engine.snapshot()
            self._display(row)
            self.save_button.setEnabled(row is not None)
            if error:
                self._display(None)
                self.hint.setText(error)

    def _display(self, row):
        level = row.get("level") if row else None
        color = COLORS.get(level, theme.PALETTE["text_dim"])
        self.tile_level.set_value((row.get("label") if row else None) or "", accent=color)
        if row:
            end = row["t"]+1
            window = (f"窗口 [{row['window_start']}, {end}) 秒" if row["window_start"] is not None
                      else f"已记录 {end} 秒")
            self.hint.setText(f"{row['session']}　{window}　{row['status']}")

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择待分析文件", self.file_edit.text() or paths.DATA_DIR,
                                             "数据表或采集库 (*.csv *.csv.gz *.db)")
        if path and path != self.file_edit.text():
            self.file_edit.setText(path)
            self.file_edit.setToolTip(path)
            self._clear_file_results()
            self._on_source()

    def _sync_file_controls(self):
        busy = bool(self.batch_worker and self.batch_worker.isRunning())
        self.choose_file_button.setEnabled(not busy)
        self.analyze_button.setEnabled(not busy and bool(self.file_edit.text()) and self.model is not None)

    def _sync_save_button(self):
        if self.mode == "live" and self.engine:
            self.save_button.setEnabled(self.engine.snapshot()[0] is not None)
        else:
            bundle = self.file_bundle if self.mode == "file" else self.last_live_bundle
            self.save_button.setEnabled(bool(bundle and bundle["rows"]))

    def _clear_file_results(self):
        self.file_bundle = None
        self.file_rows.clear()
        self.session_combo.clear()
        self.session_combo.hide()
        self._display(None)
        self._sync_save_button()
        self.save_hint.clear()

    def _run_batch(self, path):
        if not path or self.model is None or (self.batch_worker and self.batch_worker.isRunning()):
            return
        self._clear_file_results()
        self.hint.setText("正在分析…")
        self.batch_worker = _BatchWorker(path, self.model, self)
        self.batch_worker.done.connect(self._batch_done)
        self.batch_worker.failed.connect(self._batch_failed)
        self.batch_worker.finished.connect(self._sync_file_controls)
        self.batch_worker.start()
        self._sync_file_controls()

    def _batch_done(self, bundle):
        self.file_bundle = bundle
        for row in bundle["rows"]:
            self.file_rows.setdefault(row["session"], []).append(row)
        self.session_combo.blockSignals(True)
        self.session_combo.clear()
        self.session_combo.addItems(list(self.file_rows))
        self.session_combo.blockSignals(False)
        self.session_combo.setVisible(self.mode == "file" and len(self.file_rows) > 1)
        self._show_file()
        self._sync_save_button()
        self._save_bundle(bundle)

    def _batch_failed(self, msg):
        if self.mode == "file":
            self._display(None)
            self.hint.setText("分析失败：" + msg)
        QMessageBox.warning(self, "文件分析失败", msg)

    def _show_file(self):
        if self.mode == "file":
            rows = self.file_rows.get(self.session_combo.currentText())
            if rows:
                self._display(rows[-1])

    def _save_current(self):
        if self.mode == "file":
            bundle = self.file_bundle
        elif self.engine:
            bundle = self.engine.bundle()
        else:
            bundle = self.last_live_bundle
        if not bundle or not bundle["rows"]:
            return
        if not self.save_edit.text().strip():
            self._choose_dir()
        self._save_bundle(bundle)

    def _save_bundle(self, bundle):
        raw = self.save_edit.text().strip()
        if raw and bundle.get("rows"):
            try:
                root = Path(raw).expanduser().resolve()
                root.mkdir(parents=True, exist_ok=True)
                dest = root / datetime.now().strftime("疲劳分析_%Y%m%d_%H%M%S_%f")
                with TemporaryDirectory(dir=root) as staging:
                    ready = Path(staging) / "结果"
                    ready.mkdir()
                    export(bundle, ready)
                    ready.rename(dest)
                self.save_hint.setText(f"已保存到 {dest}")
            except OSError as exc:
                self.save_hint.setText(f"保存失败：{exc}")

    def start_demo(self, interval=0.2):
        if self.model is None:
            return
        self.stop_live()
        self.engine = LiveAnalysis(self.model, "演示被试", time.time(),
                                   demo=self._demo_frame, interval=interval)
        self.last_live_bundle = None
        self.engine.start()
        if self.mode == "live":
            self._on_source()

    @staticmethod
    def _demo_frame(i):
        offset = min(1., max(0., (i-300)/600))
        return [.30+.02*math.sin(i/37)-.04*offset, .08+.02*math.sin(i/28)+.03*offset,
                4+.25*math.sin(i/50), 1.5+.12*math.sin(i/70)+.25*offset, 70+5*math.sin(i/40)]

