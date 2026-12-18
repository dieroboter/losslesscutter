"""LosslessCutter main window: a VideoReDo-style cutting interface.

Layout follows the classic smart-editor workflow: preview on top, transport
with frame/GOP stepping, mark in/out, a selections list, then a save panel
with quality (SMC-style) and speed choices. Cutting only: there is no
full-recode mode anywhere in this app; if a file cannot be smart-cut the
export fails with an explanation instead of re-encoding the whole file.
"""
from __future__ import annotations

import html
import os
import threading
import time
from bisect import bisect_left, bisect_right
from datetime import date
from fractions import Fraction

from PySide6.QtCore import (
    QEvent, QEventLoop, QMetaObject, QSettings, QSize, Qt, QThread,
    QTimer, Signal,
)
from PySide6.QtGui import QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QMainWindow, QMessageBox, QProgressBar, QPushButton,
    QSizePolicy, QSlider, QVBoxLayout, QWidget,
)

from . import __version__
from .segments import (
    describe_cut, frame_end_time, frame_time, parse_goto, positive_segments,
    timestamp_seconds,
)

# NOTE: nothing from the cutting engine (smartcut, PyAV, numpy) or from
# QtMultimedia is imported at module level. On a cold start those imports
# cost ~2.7 s; they are deferred to first use instead (file load, export,
# audio playback), so the window itself opens with Qt only.

MEDIA_FILTER = (
    "Video files (*.mp4 *.mkv *.mov *.avi *.mpg *.mpeg *.m2ts *.mts *.ts "
    "*.webm *.flv *.wmv *.vob);;All files (*)"
)

SPEED_ITEMS = ["ultrafast", "fast", "medium", "slow", "slower"]


def format_timecode(t: Fraction) -> str:
    ms_total = int(round(float(t) * 1000))
    h, rem = divmod(ms_total, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


class MainWindow(QMainWindow):
    # Commands for the AudioPlayer on its own thread. The play
    # command carries a play_id that the player's signals echo
    # back, so signals queued by a stopped run can be told apart
    # from the current run's.
    _audio_play_cmd = Signal(int, str, float)
    _audio_stop_cmd = Signal()
    _audio_volume_cmd = Signal(float)
    _audio_mute_cmd = Signal(bool)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"LosslessCutter {__version__}")
        self.resize(1060, 760)
        self.setAcceptDrops(True)
        _icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico")
        if os.path.exists(_icon):
            self.setWindowIcon(QIcon(_icon))

        self.info = None
        self.mc = None
        self._player = None
        self._current_image = None   # last frame shown, unscaled
        self._closing = False        # set in closeEvent; queued
                                     # worker signals then no-op
        self.current_frame = 0
        self.mark_in: int | None = None
        self.mark_out: int | None = None
        self.selections: list[tuple[int, int]] = []
        self._playing = False
        self._display_key = None   # (frame, field) last shown in playback
        self._shown_field = None   # field of the picture on screen,
                                   # None for the paused field view
        self._thread: QThread | None = None
        self._worker: ExportWorker | None = None
        # Selections/mode as they were when the running export
        # started, so the done text describes what was exported even
        # if the selections are edited while it runs.
        self._export_snapshot: tuple[list[tuple[int, int]], str] | None = None
        self._update_checker: UpdateChecker | None = None
        self._frame_times: list[float] = []
        self._audio_mode = False   # current playback is audio-clocked
        # Audio is set up lazily at the first Play of a file with audio:
        # importing QtMultimedia at startup cost real cold-start time.
        self._audio = None
        self._audio_thread: QThread | None = None
        self._audio_setup_failed = False
        self._audio_note_shown = False
        self._audio_play_id = 0   # bumped on every play and stop
        self._load_thread: QThread | None = None
        self._load_worker = None
        self._libs_loaded = False      # engine imports done (first file)
        self._wait_cursor = False
        self._loading_name = ""
        self._play_base_mono = 0.0     # wall-clock playback (no-audio files)
        self._play_base_media = 0.0

        self._build_ui()
        # Application-level filter only: it receives events for
        # every widget, so widget-level installs would run
        # eventFilter twice per event.
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        self._build_shortcuts()
        self._play_timer = QTimer(self)
        self._play_timer.setSingleShot(True)
        self._play_timer.timeout.connect(self._play_tick)
        self._set_controls_enabled(False)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setSpacing(9)

        top = QHBoxLayout()
        self.open_btn = QPushButton("Open...")
        self.open_btn.clicked.connect(self.open_file_dialog)
        top.addWidget(self.open_btn)
        self.file_label = QLabel("No file loaded")
        self.file_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(self.file_label, 1)
        self.info_label = QLabel("")
        self.info_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(self.info_label)
        # Filled in (as a link to the release page) only when the startup
        # update check finds a newer version; empty otherwise.
        self.update_label = QLabel("")
        self.update_label.setOpenExternalLinks(True)
        top.addWidget(self.update_label)
        root.addLayout(top)

        self.preview = QLabel("Drop a video file here, or click Open...")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setStyleSheet("background: black; color: #888;")
        # The minimum heights in this window have to fit a maximized
        # 1080p screen at 150% scaling (a 1280x697 logical window):
        # when the layout's minimum total exceeds the window, Qt's
        # box layout overlaps rows instead of clipping them (the list
        # ran over the output row; the slider over the preview).
        self.preview.setMinimumHeight(180)
        # Ignored: a loaded frame's pixmap must not feed back into
        # the layout as a minimum size for the preview.
        self.preview.setSizePolicy(QSizePolicy.Policy.Ignored,
                                   QSizePolicy.Policy.Ignored)
        # When layout space is taken by text appearing below (the
        # cut-plan line), the preview shrinks without the window
        # resizing; the event filter rescales the picture to match
        # (see _fit_preview_pixmap).
        root.addWidget(self.preview, 1)

        # Everything under the preview lives on an opaque panel.
        # With the native Windows style, maximized, the preview's
        # black could paint down over the slider and transport rows;
        # the panel paints the normal background over its whole area
        # first, so the controls always sit on the window background.
        panel = QWidget()
        panel.setAutoFillBackground(True)
        broot = QVBoxLayout(panel)
        broot.setContentsMargins(0, 0, 0, 0)
        broot.setSpacing(9)
        root.addWidget(panel)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setEnabled(False)
        self.slider.valueChanged.connect(self._on_slider)
        broot.addWidget(self.slider)

        transport = QHBoxLayout()
        self.prev_gop_btn = QPushButton("Prev GOP")
        self.prev_gop_btn.clicked.connect(lambda: self.step_gop(-1))
        self.back_btn = QPushButton("-10 sec")
        self.back_btn.clicked.connect(lambda: self.step_seconds(-10))
        self.prev_frame_btn = QPushButton("-1 Frame")
        self.prev_frame_btn.clicked.connect(lambda: self.step_frames(-1))
        self.play_btn = QPushButton("Play")
        self.play_btn.clicked.connect(self.toggle_play)
        self.next_frame_btn = QPushButton("+1 Frame")
        self.next_frame_btn.clicked.connect(lambda: self.step_frames(1))
        self.fwd_btn = QPushButton("+10 sec")
        self.fwd_btn.clicked.connect(lambda: self.step_seconds(10))
        self.next_gop_btn = QPushButton("Next GOP")
        self.next_gop_btn.clicked.connect(lambda: self.step_gop(1))
        for b in (self.prev_gop_btn, self.back_btn, self.prev_frame_btn, self.play_btn,
                  self.next_frame_btn, self.fwd_btn, self.next_gop_btn):
            transport.addWidget(b)
        self.time_label = QLabel("00:00:00.000   Frame 0 / 0")
        self.time_label.setMinimumWidth(250)
        transport.addWidget(self.time_label)
        transport.addWidget(QLabel("Go to:"))
        self.goto_edit = QLineEdit()
        self.goto_edit.setPlaceholderText("frame # or 1:23.5")
        self.goto_edit.setToolTip(
            "Jump to a frame number (1250) or a timestamp (1:23.5). "
            "Type or paste, then press Enter."
        )
        self.goto_edit.setFixedWidth(120)
        self.goto_edit.returnPressed.connect(self._on_goto)
        transport.addWidget(self.goto_edit)
        self.mute_btn = QPushButton("Mute")
        self.mute_btn.setCheckable(True)
        self.mute_btn.setToolTip("Mute the preview audio")
        self.mute_btn.toggled.connect(self._on_mute_toggled)
        transport.addWidget(self.mute_btn)
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(100)
        self.volume_slider.setFixedWidth(80)
        self.volume_slider.setToolTip("Preview volume")
        self.volume_slider.valueChanged.connect(
            lambda v: self._audio_volume_cmd.emit(v / 100.0))
        transport.addWidget(self.volume_slider)
        broot.addLayout(transport)

        marks = QHBoxLayout()
        self.set_in_btn = QPushButton("Set Start  [ I ]")
        self.set_in_btn.clicked.connect(self.set_mark_in)
        self.set_out_btn = QPushButton("Set End  [ O ]")
        self.set_out_btn.clicked.connect(self.set_mark_out)
        self.marks_label = QLabel("Start: -    End: -")
        self.add_sel_btn = QPushButton("Add Selection")
        self.add_sel_btn.clicked.connect(self.add_selection)
        marks.addWidget(self.set_in_btn)
        marks.addWidget(self.set_out_btn)
        marks.addWidget(self.marks_label, 1)
        marks.addWidget(self.add_sel_btn)
        broot.addLayout(marks)

        sel_row = QHBoxLayout()
        self.sel_list = QListWidget()
        self.sel_list.setMinimumHeight(120)
        self.sel_list.setMaximumHeight(185)
        sel_row.addWidget(self.sel_list, 1)
        sel_btns = QVBoxLayout()
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Cut mode: keep the selected parts", "keep")
        self.mode_combo.addItem("Scene mode: remove the selected parts", "remove")
        self.mode_combo.currentIndexChanged.connect(self._update_plan)
        self.remove_sel_btn = QPushButton("Remove Selection")
        self.remove_sel_btn.clicked.connect(self.remove_selection)
        self.clear_sel_btn = QPushButton("Clear All")
        self.clear_sel_btn.clicked.connect(self.clear_selections)
        # Fill the column's full height (it matches the list beside
        # it): without this the controls bunch at the top and leave
        # dead space under Clear All. The speed selector lives at the
        # bottom of this column.
        for w in (self.mode_combo, self.remove_sel_btn, self.clear_sel_btn):
            w.setSizePolicy(QSizePolicy.Policy.Expanding,
                            QSizePolicy.Policy.Expanding)
        sel_btns.addWidget(self.mode_combo, 1)
        sel_btns.addWidget(self.remove_sel_btn, 1)
        sel_btns.addWidget(self.clear_sel_btn, 1)
        speed_row = QHBoxLayout()
        speed_row.addWidget(QLabel("Speed:"))
        self.speed_combo = QComboBox()
        for s in SPEED_ITEMS:
            self.speed_combo.addItem(s.capitalize(), s)
        self.speed_combo.setCurrentText("Medium")
        self.speed_combo.setSizePolicy(QSizePolicy.Policy.Expanding,
                                       QSizePolicy.Policy.Expanding)
        speed_row.addWidget(self.speed_combo, 1)
        sel_btns.addLayout(speed_row, 1)
        sel_row.addLayout(sel_btns)
        broot.addLayout(sel_row)

        self.cut_label = QLabel("")
        self.cut_label.setWordWrap(True)
        self.cut_label.setVisible(False)
        self.cut_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        broot.addWidget(self.cut_label)

        out_row = QHBoxLayout()
        out_row.addWidget(QLabel("Output:"))
        self.out_edit = QLineEdit()
        out_row.addWidget(self.out_edit, 1)
        self.browse_btn = QPushButton("Browse...")
        self.browse_btn.clicked.connect(self.browse_output)
        out_row.addWidget(self.browse_btn)
        self.save_btn = QPushButton("Save")
        self.save_btn.clicked.connect(self.start_export)
        out_row.addWidget(self.save_btn)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel_export)
        out_row.addWidget(self.cancel_btn)
        broot.addLayout(out_row)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        broot.addWidget(self.progress)
        self.status_label = QLabel("Ready")
        self.status_label.setWordWrap(True)
        # The bottom margin raises the text within the band under
        # the progress bar, where it otherwise sits low (measured
        # ~11 physical px below the band's middle at 150% scaling;
        # a 7 px margin lifts the centered text by that much).
        self.status_label.setContentsMargins(0, 0, 0, 7)
        # A long status text (e.g. the Done line with a full output path)
        # must wrap inside the window, never push the window wider.
        self.status_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        broot.addWidget(self.status_label)

        self.setCentralWidget(central)

    def _build_shortcuts(self) -> None:
        def sc(key, fn):
            s = QShortcut(QKeySequence(key), self)
            s.setContext(Qt.ShortcutContext.ApplicationShortcut)
            s.activated.connect(fn)
            return s
        self._shortcuts = [
            sc("Space", self.toggle_play),
            sc("I", self.set_mark_in),
            sc("O", self.set_mark_out),
            sc("Left", lambda: self.step_frames(-1)),
            sc("Right", lambda: self.step_frames(1)),
            sc("Shift+Left", lambda: self.step_seconds(-10)),
            sc("Shift+Right", lambda: self.step_seconds(10)),
        ]

    def _set_controls_enabled(self, enabled: bool) -> None:
        for w in (self.slider, self.prev_gop_btn, self.back_btn, self.prev_frame_btn,
                  self.play_btn, self.next_frame_btn, self.fwd_btn, self.next_gop_btn,
                  self.goto_edit, self.mute_btn, self.volume_slider,
                  self.set_in_btn, self.set_out_btn, self.add_sel_btn, self.remove_sel_btn,
                  self.clear_sel_btn, self.mode_combo, self.speed_combo,
                  self.out_edit, self.browse_btn, self.save_btn):
            w.setEnabled(enabled)

    def step_seconds(self, seconds: float) -> None:
        """Move by media time, not by frame count: ten seconds of
        playback whatever the local frame density. Frame-count
        stepping (seconds x fps) lands wrong on variable-density
        files and on any file whose declared rate is junk. The
        landing frame is the one starting at the target time, or
        the first frame after it when none starts exactly there -
        the same rule in both directions (his choice)."""
        self._stop_play()
        if self.info is None or not self._frame_times:
            return
        target = self._frame_times[self.current_frame] + seconds
        idx = bisect_left(self._frame_times, target)
        if idx == self.current_frame and seconds != 0:
            # Going back, the current frame itself can be the first
            # one at-or-after the target; still move one frame.
            idx += 1 if seconds > 0 else -1
        idx = max(0, min(idx, self.info.frame_count - 1))
        self.show_frame(idx)

    @property
    def player(self):
        """The preview decoder, created on first use: importing it pulls
        in PyAV and the engine, which startup must not pay for."""
        if self._player is None:
            from .player import PreviewPlayer
            self._player = PreviewPlayer()
        return self._player

    # -------------------------------------------------------------- loading
    def open_file_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open video", "", MEDIA_FILTER)
        if path:
            self.load_file(path)

    def load_file(self, path: str) -> None:
        """Start loading in the background: the packet-index scan takes
        seconds on long files and used to freeze the window solid."""
        if self._load_thread is not None:
            self.status_label.setText("Still loading the previous file...")
            return
        if self._thread is not None:
            # Loading swaps the file under the UI; mid-export that would
            # fight over the controls and the progress bar.
            self.status_label.setText(
                "Wait for the export to finish before loading another file.")
            return
        if self.info is not None:
            # A file is already open (and nothing is exporting): ask
            # before swapping it out from under the user's marks.
            answer = QMessageBox.question(
                self, "Open a different file",
                f"{os.path.basename(self.info.path)} is open. "
                f"Close it and open {os.path.basename(path)} instead?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            # The modal dialog runs a nested event loop; the
            # window may have started closing underneath it.
            if (answer != QMessageBox.StandardButton.Yes
                    or self._closing
                    or self._load_thread is not None
                    or self._thread is not None):
                return
        self._stop_play()
        self._loading_name = os.path.basename(path)
        if self._libs_loaded:
            self.status_label.setText(
                f"Loading {self._loading_name} - indexing frames...")
            self.progress.setRange(0, 100)
        else:
            # First file of the session: the worker thread spends
            # seconds importing PyAV/numpy/the engine before the scan
            # can start. Say so, with a busy bar and a wait cursor,
            # instead of sitting silent with the old status showing.
            self.status_label.setText(
                "Loading the video libraries...")
            self.progress.setRange(0, 0)
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
            self._wait_cursor = True
        self.progress.setValue(0)
        from .load_worker import LoadWorker
        self._load_worker = LoadWorker(path)
        self._load_thread = QThread(self)
        self._load_worker.moveToThread(self._load_thread)
        self._load_thread.started.connect(self._load_worker.run)
        self._load_worker.phase.connect(self._on_load_phase)
        self._load_worker.progress.connect(self.progress.setValue)
        self._load_worker.finished.connect(self._on_loaded)
        self._load_worker.failed.connect(self._on_load_failed)
        self._load_worker.cancelled.connect(self._on_load_cancelled)
        self._load_worker.finished.connect(self._load_thread.quit)
        self._load_worker.failed.connect(self._load_thread.quit)
        self._load_worker.cancelled.connect(self._load_thread.quit)
        # Finished thread/worker pairs otherwise stay parented to
        # the window for the whole session.
        self._load_thread.finished.connect(self._load_worker.deleteLater)
        self._load_thread.finished.connect(self._load_thread.deleteLater)
        self._load_thread.start()

    def _clear_wait_cursor(self) -> None:
        if self._wait_cursor:
            self._wait_cursor = False
            QApplication.restoreOverrideCursor()

    def _on_load_phase(self, phase: str) -> None:
        if phase == "indexing":
            # The library imports are done; the scan itself starts now.
            self._libs_loaded = True
            self._clear_wait_cursor()
            self.progress.setRange(0, 100)
            self.status_label.setText(
                f"Loading {self._loading_name} - indexing frames...")

    def _on_load_cancelled(self) -> None:
        self._load_thread = None
        self._load_worker = None
        self._clear_wait_cursor()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)

    def _on_load_failed(self, message: str) -> None:
        if self._closing:
            return
        self._load_thread = None
        self._load_worker = None
        self._clear_wait_cursor()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        QMessageBox.critical(self, "Cannot open file", message)
        if self.info is None:
            self.status_label.setText("Ready")
        else:
            # Previous file is still loaded; restore its plan text
            # instead of wiping the status to "Ready".
            self._update_plan()

    def _on_loaded(self, info, mc) -> None:
        if self._closing:
            try:
                mc.close()
            except Exception:
                pass
            return
        # Transport stayed enabled during the background scan, so
        # the previous file may be playing right now; stop it
        # before swapping mc/player or its audio clock would
        # drive the new file's preview.
        self._stop_play()
        self._load_thread = None
        self._load_worker = None
        self._clear_wait_cursor()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        path = info.path
        # Open a fresh preview before committing state: if the
        # file vanished between scan and here, the previous
        # file's state and preview stay intact instead of
        # half-swapped (PreviewPlayer.open closes itself first).
        from .player import PreviewPlayer
        new_player = PreviewPlayer()
        try:
            new_player.open(path, mc)
        except Exception as exc:
            new_player.close()
            try:
                mc.close()
            except Exception:
                pass
            self._on_load_failed(str(exc))
            return
        if self._player is not None:
            self._player.close()
        self._player = new_player
        if self.mc is not None and self.mc is not mc:
            try:
                self.mc.close()
            except Exception:
                pass
        self.info, self.mc = info, mc
        self._frame_times = [
            float(frame_time(mc, i)) for i in range(info.frame_count)]
        self.current_frame = 0
        self.mark_in = None
        self.mark_out = None
        self.selections = []
        self.sel_list.clear()
        self._set_cut_text("")
        self.file_label.setText(os.path.basename(path))
        self.info_label.setText(
            f"{info.codec}  {info.width}x{info.height}  {float(info.fps):.3f} fps  "
            f"{info.frame_count} frames  {format_timecode(info.duration)}"
        )
        # Block signals: setValue(0) would fire show_frame(0)
        # here, then the clear + show_frame(0) below repeats it.
        self.slider.blockSignals(True)
        self.slider.setRange(0, max(0, info.frame_count - 1))
        self.slider.setValue(0)
        self.slider.blockSignals(False)
        stem, ext = os.path.splitext(path)
        self.out_edit.setText(stem + "_cut" + ext)
        self._update_marks_label()
        self._set_controls_enabled(True)
        self.mute_btn.setEnabled(info.has_audio)
        self.volume_slider.setEnabled(info.has_audio)
        # Drop the outgoing file's frame: if frame 0 of the new
        # file fails to decode, the preview must not keep showing
        # (and rescaling) the previous file's picture.
        self._current_image = None
        self.preview.clear()
        self.show_frame(0)
        self.status_label.setText(
            "Loaded. Mark a start and end, add selections, then Save. "
            "Only the small bits at cut points are re-encoded; everything else is copied bit-identical."
        )

    # ---------------------------------------------------------- drag & drop
    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls() and any(
            url.isLocalFile() for url in event.mimeData().urls()
        ):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        for url in event.mimeData().urls():
            if url.isLocalFile():
                path = url.toLocalFile()
                # Accept first and defer: load_file may open a
                # modal confirmation, and running its nested loop
                # inside dropEvent stalls the drag source
                # (Explorer) until the user answers.
                event.acceptProposedAction()
                QTimer.singleShot(0, lambda p=path: self.load_file(p))
                return
        event.ignore()

    # ------------------------------------------------------------- playback
    def show_frame(self, index: int, field: int | None = None) -> None:
        if self.info is None or self.mc is None:
            return
        index = max(0, min(index, self.info.frame_count - 1))
        if field is not None:
            # Playback of interlaced video: the double-rate
            # deinterlaced picture for this field of the frame.
            image = self.player.get_frame_2x(index, field)
            if image is None:
                image = self.player.get_frame_display(index)
        else:
            image = self.player.get_frame_display(index)
        self.current_frame = index
        self._shown_field = field
        if image is not None:
            self._current_image = image
            self._fit_preview_pixmap()
        self.slider.blockSignals(True)
        self.slider.setValue(index)
        self.slider.blockSignals(False)
        t = frame_time(self.mc, index)
        if self.player.is_interlaced:
            # Interlaced files count pictures (fields), matching
            # players that deinterlace (e.g. MPC-HC): frame 500 of a
            # 25i file is pictures 1000 and 1001.
            picture = 2 * index + (field or 0)
            self.time_label.setText(
                f"{format_timecode(t)}   Frame {picture} / "
                f"{2 * self.info.frame_count - 1}")
        else:
            self.time_label.setText(
                f"{format_timecode(t)}   Frame {index} / "
                f"{self.info.frame_count - 1}")

    def _fit_preview_pixmap(self) -> None:
        """Scale the current frame into the preview's current size.

        The preview's size changes not only when the window resizes:
        when the cut-plan text appears below it, the layout takes the
        space from the preview. Without a rescale at that moment the
        label keeps painting the old, taller pixmap centered, and
        the top (and bottom) of the picture is clipped. Rescaling
        from the stored unscaled image keeps the whole frame visible
        at whatever size the preview currently has.
        """
        if self._current_image is None:
            return
        size = self.preview.size()
        if size.width() <= 0 or size.height() <= 0:
            return
        # Render at the display's physical resolution. `size` is in
        # logical pixels; on a scaled display (150% on the target
        # laptop) the label's backing store is larger by the device
        # pixel ratio. Scaling the frame down to the logical size and
        # letting the window system stretch that pixmap back up when
        # painting softens everything, most visibly crisp screen
        # recordings. Scaling straight to the physical size and
        # tagging the pixmap with the ratio makes the paint 1:1.
        dpr = self.preview.devicePixelRatioF()
        target = QSize(max(1, round(size.width() * dpr)),
                       max(1, round(size.height() * dpr)))
        pix = QPixmap.fromImage(self._current_image).scaled(
            target, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)
        pix.setDevicePixelRatio(dpr)
        self.preview.setPixmap(pix)

    def resizeEvent(self, event) -> None:
        # No show_frame here: the preview label's event filter
        # refits the stored image on resize. Re-showing the frame
        # re-decoded on every resize event and, during interlaced
        # playback, dropped the 2x picture back to the paused
        # field view.
        super().resizeEvent(event)

    def _set_cut_text(self, text: str) -> None:
        # The plan/result line takes layout space only when it
        # actually has something to say.
        self.cut_label.setText(text)
        self.cut_label.setVisible(bool(text))

    def keyPressEvent(self, event) -> None:
        # F11 toggles fullscreen; Esc leaves it. (Esc while the Go to
        # box is focused is consumed by its event filter first and
        # only releases the box, as before.)
        if event.key() == Qt.Key.Key_F11:
            if self.isFullScreen():
                self.showNormal()
            else:
                self.showFullScreen()
        elif event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            self.showNormal()
        else:
            super().keyPressEvent(event)

    def _on_slider(self, value: int) -> None:
        self._stop_play()
        self.show_frame(value)

    def _on_goto(self) -> None:
        if self.info is None:
            return
        target = None
        s = self.goto_edit.text().strip()
        # One optional sign, then digits. lstrip("+-") accepted
        # "--5", which then crashed int(s) unhandled.
        # isascii too: "²".isdigit() is True but int() rejects it.
        bare_number = (s.isascii() and s.isdigit()) or (
            len(s) > 1 and s[0] in "+-"
            and s[1:].isascii() and s[1:].isdigit())
        picture_number = None
        if bare_number:
            try:
                picture_number = int(s)
            except ValueError:
                # >4300 digits pasted: int() hits Python's
                # conversion limit.
                picture_number = None
        if self.player.is_interlaced and picture_number is not None:
            # On an interlaced file a bare number is a picture
            # (field) number, matching players that deinterlace,
            # e.g. MPC-HC: picture 1000 of a 25i file is its frame
            # 500, at 20 seconds, not 40.
            picture = picture_number
            if picture < 0 or picture > 2 * self.info.frame_count - 1:
                self.status_label.setText(
                    f"There is no picture {picture} - this file's "
                    f"pictures run from 0 to "
                    f"{2 * self.info.frame_count - 1}.")
                self.goto_edit.selectAll()
                return
            target = picture // 2
        seconds = timestamp_seconds(self.goto_edit.text())
        if target is None and seconds is not None and self._frame_times:
            # Land on the frame starting at that time, or the first
            # frame after it when none starts exactly there (his
            # chosen rule for time jumps). Frame-rate multiplication
            # lands frames late on irregular frame grids.
            target = max(0, min(
                bisect_left(self._frame_times, seconds),
                self.info.frame_count - 1))
        elif target is None:
            target = parse_goto(
                self.goto_edit.text(), self.info.fps, self.info.frame_count)
        if target is None:
            self.status_label.setText(
                "Could not understand the Go to entry - enter a frame number "
                "or a timestamp like 1:23.5.")
            self.goto_edit.selectAll()
            return
        self._stop_play()
        self.show_frame(target)
        # Hand the keyboard back to the window so the transport shortcuts
        # (arrows, Space, I/O) work again without another click.
        self.goto_edit.clearFocus()

    def mousePressEvent(self, event) -> None:
        # Clicking anywhere outside the Go to box (clicks on buttons and
        # other focus-taking widgets move focus by themselves; clicks on
        # labels or empty areas reach this handler) also releases it.
        if self.goto_edit.hasFocus():
            self.goto_edit.clearFocus()
        if self.out_edit.hasFocus():
            self.out_edit.clearFocus()
        super().mousePressEvent(event)

    def eventFilter(self, obj, event) -> bool:
        # getattr guards: the preview's filter is installed during
        # _build_ui, before goto_edit exists, and the preview can be
        # resized in that window.
        if (obj is getattr(self, "preview", None)
                and event.type() == QEvent.Type.Resize):
            # Layout-driven shrink/grow (e.g. the cut-plan text took
            # or released space): refit the picture instead of
            # clipping it. The window's own resizeEvent also lands
            # here; refitting from the stored image is cheap and the
            # subsequent show_frame keeps everything in sync.
            self._fit_preview_pixmap()
        # Transport shortcuts are ApplicationShortcuts; without
        # accepting ShortcutOverride, Space/I/O/arrows are hijacked
        # while typing in the text fields instead of entering text
        # / moving the cursor. This filter is also installed on
        # the application (see __init__), since the override event
        # does not reliably reach a filter on the field itself.
        if (event.type() == QEvent.Type.ShortcutOverride
                and event.key() in (
                    Qt.Key.Key_Space, Qt.Key.Key_I, Qt.Key.Key_O,
                    Qt.Key.Key_Left, Qt.Key.Key_Right)
                and QApplication.focusWidget() in (
                    getattr(self, "goto_edit", None),
                    getattr(self, "out_edit", None))):
            event.accept()
            return True
        if (obj in (getattr(self, "goto_edit", None),
                    getattr(self, "out_edit", None))
                and event.type() == QEvent.Type.KeyPress
                and event.key() == Qt.Key.Key_Escape):
            obj.clearFocus()
            return True
        # Not super().eventFilter: with this filter also installed
        # on the application, that recurses.
        return False

    # -------------------------------------------------------- update check
    def start_update_check(self) -> None:
        """Ask GitHub for the latest release, in the background, at most
        once a day. Called by the app entry point, not the constructor,
        so tests that build the window directly never trigger a network
        call. The module import is deferred like the engine's."""
        if self._update_checker is not None:
            return
        from .update_check import (
            UpdateChecker, already_checked_today, mark_checked_today,
        )
        settings = QSettings("LosslessCutter", "LosslessCutter")
        today = date.today().isoformat()
        if already_checked_today(settings, today):
            return
        mark_checked_today(settings, today)
        checker = UpdateChecker()
        self._update_checker = checker
        checker.finished.connect(self._on_update_checked)
        # Daemon thread, not a QThread child: the fetch blocks up to
        # its 5 s timeout, and a QThread destroyed while still
        # running aborts the process - closing the app right after
        # launch on a slow connection hit exactly that. A daemon
        # thread is simply abandoned at exit; the finished signal
        # still delivers to this window on the GUI thread, and Qt
        # drops the connection if the window is already gone.
        threading.Thread(target=checker.run, daemon=True).start()

    def _on_update_checked(self, result) -> None:
        if self._closing or not result:
            return
        from .update_check import is_newer
        version, url = result
        if is_newer(version, __version__):
            self.update_label.setText(
                f'<a href="{html.escape(url, quote=True)}">'
                f'Update available: LosslessCutter '
                f'{html.escape(version)}</a>')

    def step_frames(self, delta: int) -> None:
        self._stop_play()
        self.show_frame(self.current_frame + delta)

    def step_gop(self, direction: int) -> None:
        self._stop_play()
        if self.info is None:
            return
        keys = self.info.keyframe_indices
        if direction > 0:
            target = next((k for k in keys if k > self.current_frame), self.info.frame_count - 1)
        else:
            target = max([k for k in keys if k < self.current_frame], default=0)
        self.show_frame(target)

    def _setup_audio(self) -> bool:
        """Create the audio player and its thread on first use. Returns
        False when audio output is unavailable in this install (no
        PySide6-Addons); the caller then plays silently, as before."""
        if self._audio is not None:
            return True
        if self._audio_setup_failed:
            return False
        # First Play of the session: importing QtMultimedia and the
        # audio player takes a moment on this thread. Say so (and
        # paint it) instead of letting the click look ignored; the
        # previous status is restored when the import finishes.
        prev_status = self.status_label.text()
        self.status_label.setText("Loading audio playback...")
        # Paint the message without dispatching input: a second
        # Space/Play press landing here re-entered toggle_play,
        # flipped _playing off, and the outer call then started
        # audio anyway with the UI showing stopped.
        QApplication.processEvents(
            QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            from .audio_player import QT_AUDIO_AVAILABLE, AudioPlayer
        except Exception:
            self._audio_setup_failed = True
            return False
        finally:
            QApplication.restoreOverrideCursor()
            # processEvents above can dispatch queued worker
            # signals that set a newer status; only restore ours
            # if it is still showing.
            if self.status_label.text() == "Loading audio playback...":
                self.status_label.setText(prev_status)
        if not QT_AUDIO_AVAILABLE:
            self._audio_setup_failed = True
            return False
        self._audio = AudioPlayer()
        self._audio_thread = QThread(self)
        self._audio.moveToThread(self._audio_thread)
        self._audio_thread.finished.connect(self._audio.deleteLater)
        self._audio_play_cmd.connect(self._audio.play)
        self._audio_stop_cmd.connect(self._audio.stop)
        self._audio_volume_cmd.connect(self._audio.set_volume)
        self._audio_mute_cmd.connect(self._audio.set_muted)
        self._audio.position_changed.connect(self._on_audio_position)
        self._audio.finished.connect(self._on_audio_finished)
        self._audio.failed.connect(self._on_audio_failed)
        self._audio_thread.start()
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._shutdown_audio)
        # The mute/volume controls enable when a file loads, but
        # the player only exists from the first Play: changes made
        # before that were emitted to nothing. Sync the current
        # control values into the new player.
        self._audio_volume_cmd.emit(self.volume_slider.value() / 100.0)
        self._audio_mute_cmd.emit(self.mute_btn.isChecked())
        return True

    def toggle_play(self) -> None:
        if self.info is None:
            return
        if self._playing:
            self._stop_play()
        else:
            if self.current_frame >= self.info.frame_count - 1:
                # At the end: restart from the beginning instead of
                # starting playback that stops at once (the position
                # is already past the last frame's duration).
                self.show_frame(0)
            self._playing = True
            self._display_key = None
            self.play_btn.setText("Pause")
            expected_info = self.info
            audio_ready = self.info.has_audio and self._setup_audio()
            # _setup_audio pumps events on first Play; a load
            # finishing in that window stops playback and swaps
            # the file. Do not start audio for the new file with
            # playback already stopped.
            if (self._closing or not self._playing
                    or self.info is not expected_info):
                return
            if audio_ready:
                # Audio-clocked: the player's position signals drive
                # show_frame via _on_audio_position. If it reports a
                # failure, _on_audio_failed falls back to the timer.
                self._audio_mode = True
                self._audio_play_id += 1
                self._audio_play_cmd.emit(
                    self._audio_play_id,
                    self.info.path,
                    float(frame_time(self.mc, self.current_frame)))
            else:
                if self.info.has_audio and not self._audio_note_shown:
                    self._audio_note_shown = True
                    self.status_label.setText(
                        "Audio preview is off: PySide6-Addons is not "
                        "installed, so the preview stays silent.")
                self._audio_mode = False
                self._play_base_mono = time.monotonic()
                self._play_base_media = float(
                    frame_time(self.mc, self.current_frame))
                self._play_tick()

    def _stop_play(self) -> None:
        was_playing = self._playing
        self._playing = False
        self._audio_mode = False
        # Invalidate the stopped run's id: any of its signals still
        # queued are dropped by the handlers instead of acting on
        # a playback started after this stop.
        self._audio_play_id += 1
        self._audio_stop_cmd.emit()
        self._play_timer.stop()
        self.play_btn.setText("Play")
        if ((was_playing or self._shown_field is not None)
                and self.info is not None
                and self.player.is_interlaced):
            # Playback showed double-rate deinterlaced pictures; the
            # paused view is the frame's first field only. Only
            # when playback was running: stepping/scrubbing while
            # paused re-decoded the previous frame for nothing.
            self._display_key = None
            self.show_frame(self.current_frame)

    def _show_last_frame_if_near_end(self) -> None:
        """At a natural end of playback, put the playhead on the true
        last frame. Playback stops on time (position >= duration),
        not on the frame, so the last tick can leave the playhead a
        frame or two short; the preview then ends on the wrong frame
        and Space resumes from there, plays a frame or two, and stops
        again instead of restarting. Only when already within 0.15 s
        of the end, so an audio track ending early does not jump the
        preview ahead."""
        if self.info is None or self.mc is None:
            return
        remaining = float(self.info.duration) - float(
            frame_time(self.mc, self.current_frame))
        if remaining <= 0.15:
            self.show_frame(self.info.frame_count - 1)

    def _field_at(self, index: int, seconds: float) -> int:
        """Which field of frame `index` is on screen at `seconds`:
        the first field for the first half of the frame's interval,
        the second field for the rest."""
        times = self._frame_times
        if index + 1 < len(times):
            mid = (times[index] + times[index + 1]) / 2.0
        else:
            mid = times[index] + 0.5 / max(1.0, float(self.info.fps))
        return 1 if seconds >= mid else 0

    # ------------------------------------------------------------ audio in
    def _on_audio_position(self, play_id: int, seconds: float) -> None:
        if play_id != self._audio_play_id:
            return  # queued by a run that has been stopped/replaced
        if not self._playing or not self._audio_mode or self.info is None:
            return
        if seconds >= float(self.info.duration):
            self._stop_play()
            self._show_last_frame_if_near_end()
            return
        idx = bisect_right(self._frame_times, seconds) - 1
        idx = max(0, min(idx, self.info.frame_count - 1))
        if self.player.is_interlaced:
            key = (idx, self._field_at(idx, seconds))
            if key != self._display_key:
                self._display_key = key
                self.show_frame(idx, field=key[1])
        elif idx != self.current_frame:
            self.show_frame(idx)

    def _on_audio_finished(self, play_id: int) -> None:
        if play_id != self._audio_play_id:
            return  # queued by a run that has been stopped/replaced
        if not self._playing:
            return
        # Audio track shorter than the video: keep playing the
        # remaining frames silently on the timer clock, the same
        # handoff as starting past the audio's end.
        if self.info is not None and self.mc is not None:
            pos = float(frame_time(self.mc, self.current_frame))
            if float(self.info.duration) - pos > 0.15:
                self._audio_mode = False
                self._audio_play_id += 1
                self._audio_stop_cmd.emit()
                self._play_base_mono = time.monotonic()
                self._play_base_media = pos
                self._play_tick()
                return
        self._stop_play()
        self._show_last_frame_if_near_end()

    def _on_audio_failed(self, play_id: int, message: str) -> None:
        if play_id != self._audio_play_id:
            return  # queued by a run that has been stopped/replaced
        if not self._playing or not self._audio_mode:
            return  # stale failure from a playback already stopped
        # No sound available: keep playing, silently, on the frame timer.
        self._audio_mode = False
        self.status_label.setText(message + " Preview continues silently.")
        self._play_base_mono = time.monotonic()
        self._play_base_media = float(
            frame_time(self.mc, self.current_frame))
        self._play_tick()

    def _on_mute_toggled(self, muted: bool) -> None:
        self.mute_btn.setText("Unmute" if muted else "Mute")
        self._audio_mute_cmd.emit(muted)

    def _shutdown_audio(self) -> None:
        if self._audio_thread is not None and self._audio_thread.isRunning():
            if self._audio is not None:
                # Blocking: a queued stop() can lose the race with
                # quit() and never run, leaving the sink and the
                # decoder's container open.
                QMetaObject.invokeMethod(
                    self._audio, "stop",
                    Qt.ConnectionType.BlockingQueuedConnection)
            self._audio_thread.quit()
            self._audio_thread.wait(2000)

    def closeEvent(self, event) -> None:
        # Queued worker signals (cancelled export/load) must not
        # raise modal dialogs on the closing window.
        self._closing = True
        self._clear_wait_cursor()
        self._stop_play()
        # A QThread destroyed while still running can abort the process,
        # so background work is cancelled and waited out before the
        # window goes away. Both the load scan and the export check
        # their cancel flag at least every few thousand packets, so
        # this normally returns at once; the wait is capped regardless.
        if self._load_thread is not None and self._load_worker is not None:
            self._load_worker.cancel()
            self._load_thread.quit()
            # No timeout, like the export thread: cancellation is
            # honored in both the scan and the bitrate estimate,
            # and a capped wait that expires leaves a running
            # thread to be destroyed with the window.
            self._load_thread.wait()
        if self._thread is not None and self._worker is not None:
            self._worker.cancel()
            self._thread.quit()
            # No timeout: the export checks its cancel flag inside
            # the fetch/recode loops, so this returns promptly; a
            # capped wait that expires leaves a running thread to
            # be destroyed with the window, which aborts.
            self._thread.wait()
        self._shutdown_audio()
        # The load/export handlers clear their thread references when
        # the worker's finished signal lands, but the matching quit()
        # is queued behind it and the thread can still be winding
        # down when the window closes. A QThread child destroyed in
        # that state aborts the process ("QThread: Destroyed while
        # thread is still running" - the deinterlace test's flaky
        # teardown crash), so sweep any child thread still running.
        for thread in self.findChildren(QThread):
            if thread.isRunning():
                thread.quit()
                thread.wait(10000)
        # Release the source file handles even when the window is
        # closed without the process exiting.
        if self._player is not None:
            self._player.close()
        if self.mc is not None:
            try:
                self.mc.close()
            except Exception:
                pass
        super().closeEvent(event)

    def _play_tick(self) -> None:
        """Timer-clocked playback for files without audio. Driven by the
        wall clock, not by counting ticks: if a frame is expensive to
        decode or scale, the next tick jumps straight to the frame that
        should be on screen now instead of showing every late frame."""
        if not self._playing or self.info is None:
            return
        target = self._play_base_media + (
            time.monotonic() - self._play_base_mono)
        if target >= float(self.info.duration):
            self._stop_play()
            self._show_last_frame_if_near_end()
            return
        idx = bisect_right(self._frame_times, target) - 1
        idx = max(0, min(idx, self.info.frame_count - 1))
        if self.player.is_interlaced:
            key = (idx, self._field_at(idx, target))
            if key != self._display_key:
                self._display_key = key
                self.show_frame(idx, field=key[1])
        elif idx != self.current_frame:
            self.show_frame(idx)
        nxt = idx + 1
        if self.player.is_interlaced and self._display_key is not None \
                and self._display_key[1] == 0:
            # The next display change is the second field, halfway
            # through this frame's interval. On the last frame the
            # interval ends at the duration; skipping this check
            # there never showed the final field.
            end_t = (self._frame_times[nxt]
                     if nxt < self.info.frame_count
                     else float(self.info.duration))
            next_t = (self._frame_times[idx] + end_t) / 2.0
        elif nxt >= self.info.frame_count:
            self._play_timer.start(50)  # ride out the last frame's duration
            return
        else:
            next_t = self._frame_times[nxt]
        delay_ms = max(1, int((next_t - target) * 1000))
        self._play_timer.start(delay_ms)

    # --------------------------------------------------------------- marks
    def set_mark_in(self) -> None:
        if self.info is None:
            return
        self.mark_in = self.current_frame
        self._update_marks_label()

    def set_mark_out(self) -> None:
        if self.info is None:
            return
        self.mark_out = self.current_frame
        self._update_marks_label()

    def _num_scale(self) -> int:
        """Display multiplier for frame numbers: 2 on interlaced
        files, whose counter and Go to count pictures (fields) to
        match players like MPC-HC, else 1. Every frame number the
        UI prints goes through this so the surfaces agree."""
        if self.player is not None and self.player.is_interlaced:
            return 2
        return 1

    def _update_marks_label(self) -> None:
        scale = self._num_scale()
        def fmt(v):
            if v is None or self.mc is None:
                return "-"
            return f"{format_timecode(frame_time(self.mc, v))} (frame {v * scale})"
        self.marks_label.setText(f"Start: {fmt(self.mark_in)}    End: {fmt(self.mark_out)}")

    def add_selection(self) -> None:
        if self.info is None or self.mc is None:
            return
        if self.mark_in is None or self.mark_out is None:
            QMessageBox.information(self, "Add Selection", "Set a start (I) and an end (O) first.")
            return
        a, b = sorted((self.mark_in, self.mark_out))
        self.selections.append((a, b))
        scale = self._num_scale()
        # Both ends print the mark's own display number, exactly as
        # the marks label and counter show them: on an interlaced
        # file an out point set at picture 500 must read 500 here,
        # not 501 (the source frame's second picture belongs to the
        # frame, but the frame's number is its first picture).
        self.sel_list.addItem(
            f"{format_timecode(frame_time(self.mc, a))} - {format_timecode(frame_end_time(self.mc, b))}"
            f"   (frames {a * scale}-{b * scale})"
        )
        self._update_plan()

    def remove_selection(self) -> None:
        row = self.sel_list.currentRow()
        if row >= 0:
            self.sel_list.takeItem(row)
            del self.selections[row]
            self._update_plan()

    def clear_selections(self) -> None:
        self.sel_list.clear()
        self.selections = []
        self._update_plan()

    def _update_plan(self) -> None:
        """Show what is being cut (frame ranges), and how many frames will be
        re-encoded at the beginning, at the end, and at internal cut points,
        before exporting."""
        if self.info is None or self.mc is None:
            return
        if not self.selections:
            self._set_cut_text("")
            if self._thread is None:
                # Do not leave the previous plan summary sitting in
                # the status bar after the last selection goes.
                self.status_label.setText(
                    "No selections. Mark a start and end, add "
                    "selections, then Save.")
            return
        mode = self.mode_combo.currentData()
        cut_text = describe_cut(self.info.frame_count, self.selections, mode,
                                self._num_scale())
        self._set_cut_text(cut_text)
        if self._thread is not None:
            # Export running: selections may be edited for the next
            # cut, but the status line belongs to the export until
            # it finishes.
            return
        try:
            from smartcut.smart_cut import (
                make_adjusted_segment_times, make_cut_segments,
                segment_frame_count,
            )
            segments = positive_segments(self.mc, self.selections, mode)
            if not segments:
                self.status_label.setText("Nothing to keep with the current selections and mode.")
                return
            adjusted = make_adjusted_segment_times(segments, self.mc)
            cut_segments = make_cut_segments(self.mc, adjusted, False)
            if not cut_segments:
                self.status_label.setText(
                    "Nothing to keep: the selection falls before "
                    "the first keyframe.")
                return
            fps = self.info.fps
            # Planned segments' own boundaries, not the adjusted keep
            # times: a keep touching frame 0 / the last frame is
            # adjusted to -10 / duration+10 sentinels no cut segment
            # equals, which miscounted boundary recodes.
            first_start = cut_segments[0].start_time if cut_segments else None
            last_end = cut_segments[-1].end_time if cut_segments else None
            start = end = middle = whole = kept = 0
            for c in cut_segments:
                # Actual frame count, not duration x fps: the last
                # segment's end extends to the container duration,
                # which overcounts when audio outlasts video.
                n = segment_frame_count(self.mc, c, fps)
                kept += n
                if not c.require_recode:
                    continue
                at_start = first_start is not None and c.start_time == first_start
                at_end = last_end is not None and c.end_time == last_end
                if at_start and at_end:
                    whole += n
                elif at_start:
                    start += n
                elif at_end:
                    end += n
                else:
                    middle += n
            scale = self._num_scale()
            kept, start, end, middle, whole = (
                v * scale for v in (kept, start, end, middle, whole))
            if whole and not (start or end or middle):
                text = (f"Plan: {cut_text} Keeping {kept} frames. "
                        f"All {whole} kept frames will be re-encoded (at the highest quality): "
                        f"the kept range sits inside a single GOP of the source, "
                        f"so there is nothing that can be copied.")
            else:
                copied = kept - (start + end + middle + whole)
                text = (f"Plan: {cut_text} Keeping {kept} frames. "
                        f"Re-encodes: {start} frames at the beginning, {end} at the end")
                if middle:
                    text += f", {middle} at internal cut points"
                if copied > 0:
                    text += f". The other {copied} kept frames are copied bit-identical."
                else:
                    text += ". Every kept frame falls in a re-encoded part."
            self.status_label.setText(text)
        except Exception as exc:
            self.status_label.setText(
                f"Selections updated. (Could not estimate the re-encode "
                f"plan: {exc})")

    # -------------------------------------------------------------- export
    def browse_output(self) -> None:
        # No OS overwrite prompt: start_export refuses to overwrite
        # an existing file anyway, so confirming here only to be
        # refused there was a double prompt.
        path, _ = QFileDialog.getSaveFileName(
            self, "Save as", self.out_edit.text(), MEDIA_FILTER,
            options=QFileDialog.Option.DontConfirmOverwrite)
        if path:
            self.out_edit.setText(path)

    def start_export(self) -> None:
        if self._thread is not None:
            return
        if self._load_thread is not None:
            self.status_label.setText(
                "Still loading - wait for the file to finish loading "
                "before saving.")
            return
        if self.info is None or self.mc is None:
            return
        if not self.selections:
            QMessageBox.information(self, "Save", "Add at least one selection first.")
            return
        out_path = self.out_edit.text().strip()
        if not out_path:
            QMessageBox.information(self, "Save", "Choose an output file first.")
            return
        if os.path.normcase(os.path.abspath(out_path)) == \
                os.path.normcase(os.path.abspath(self.info.path)):
            QMessageBox.critical(self, "Save", "Output cannot overwrite the input file.")
            return
        if os.path.exists(out_path):
            QMessageBox.warning(
                self, "Save",
                f"{os.path.basename(out_path)} already exists. "
                "Rename the export first. "
                "The existing file will not be overwritten.")
            return
        mode = self.mode_combo.currentData()
        segments = positive_segments(self.mc, self.selections, mode)
        if not segments:
            QMessageBox.information(self, "Save", "Nothing to keep with the current selections and mode.")
            return
        from smartcut.smart_cut import (
            make_adjusted_segment_times, make_cut_segments,
        )
        if not make_cut_segments(
                self.mc, make_adjusted_segment_times(segments, self.mc),
                False):
            QMessageBox.information(
                self, "Save",
                "Nothing to keep: the selection falls before "
                "the first keyframe.")
            return
        from .probe import output_container_error
        problem = output_container_error(self.mc, out_path)
        if problem is not None:
            QMessageBox.warning(
                self, "Save",
                f"Can't export to {os.path.basename(out_path)}: {problem}\n\n"
                "If the output format can't hold this file's streams, "
                "saving as .mkv instead keeps the cut lossless.")
            return
        from smartcut.media_utils import VideoExportMode, VideoExportQuality
        from smartcut.video_cutter import VideoSettings

        from .export_worker import ExportWorker
        speed = self.speed_combo.currentData()
        settings = VideoSettings(
            VideoExportMode.SMARTCUT, VideoExportQuality.LOSSLESS,
            speed=speed, source_bitrate=self.info.video_bitrate,
        )
        self._export_snapshot = (list(self.selections), mode)
        self._worker = ExportWorker(self.info.path, segments, out_path, settings)
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self.progress.setValue)
        self._worker.succeeded.connect(self._export_done)
        self._worker.failed.connect(self._export_failed)
        self._worker.succeeded.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._thread.deleteLater)
        self.progress.setValue(0)
        self.status_label.setText("Exporting...")
        self.save_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self._thread.start()

    def cancel_export(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self.status_label.setText("Cancelling...")

    def _export_done(self, stats: dict, out_path: str) -> None:
        if self._closing:
            return
        # Clear the export state: leaving it set made every later
        # Open claim an export was still running.
        self._thread = None
        self._worker = None
        self.save_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        cut_text = ""
        scale = self._num_scale()
        # Describe the selections that were exported, not whatever
        # they were edited into while the export ran.
        snapshot = self._export_snapshot
        self._export_snapshot = None
        selections, mode = snapshot if snapshot else (
            self.selections, self.mode_combo.currentData())
        if self.info is not None and selections:
            cut_text = describe_cut(
                self.info.frame_count, selections, mode, scale) + " "
            self._set_cut_text(cut_text.strip())
        kept = stats.get("frames_kept_approx", 0) * scale
        recoded = stats.get("frames_recoded_approx", 0) * scale
        whole = stats.get("frames_recoded_whole", 0) * scale
        if whole and recoded >= kept and kept > 0:
            self.status_label.setText(
                f"Done: {out_path}   {cut_text}All {kept} kept frames were re-encoded "
                f"(at the highest quality): the kept range sits inside a single GOP "
                f"of the source, so there was nothing that could be copied."
            )
        else:
            start = stats.get("frames_recoded_start", 0) * scale
            end = stats.get("frames_recoded_end", 0) * scale
            middle = stats.get("frames_recoded_middle", 0) * scale
            copied = max(0, kept - recoded)
            parts = [f"{start} frames re-encoded at the beginning", f"{end} at the end"]
            if middle:
                parts.append(f"{middle} at internal cut points")
            self.status_label.setText(
                f"Done: {out_path}   {cut_text}" + ", ".join(parts) +
                f". The other {copied} kept frames were copied bit-identical."
            )
        self.progress.setValue(100)

    def _export_failed(self, message: str) -> None:
        if self._closing:
            return
        self._thread = None
        self._worker = None
        self._export_snapshot = None
        self.save_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.status_label.setText(message)
        QMessageBox.critical(self, "Export", message)


def create_window() -> MainWindow:
    return MainWindow()
