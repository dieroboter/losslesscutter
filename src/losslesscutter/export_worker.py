"""Runs the smartcut engine on a worker thread with progress + cancel."""
from __future__ import annotations

from fractions import Fraction

from PySide6.QtCore import QObject, Signal, Slot

from smartcut.media_container import MediaContainer
from smartcut.misc_data import AudioExportInfo, AudioExportSettings
from smartcut.smart_cut import CancelObject, smart_cut
from smartcut.video_cutter import VideoSettings


class _Progress:
    """Adapts the engine's progress protocol to 0..100 percent.

    smart_cut does not emit percentages: its first emit is the total
    segment count, and later emits are the index of the segment about
    to be processed (0..total). Forwarding those raw values to a
    0..100 progress bar made it jump to the segment count, fall back
    to 0, crawl, and snap to 100 at the end."""

    def __init__(self, signal):
        self._signal = signal
        self._total: int | None = None
        self._last_pct = -1

    def emit(self, value: int) -> None:
        if self._total is None:
            self._total = max(1, int(value))
            self._last_pct = 0
            self._signal.emit(0)
            return
        pct = max(0, min(100, int(int(value) * 100 / self._total)))
        if pct != self._last_pct:
            self._last_pct = pct
            self._signal.emit(pct)


class ExportWorker(QObject):
    progress = Signal(int)
    succeeded = Signal(dict, str)
    failed = Signal(str)

    def __init__(self, path: str, segments: list[tuple[Fraction, Fraction]],
                 out_path: str, settings: VideoSettings) -> None:
        super().__init__()
        self._path = path
        self._segments = segments
        self._out_path = out_path
        self._settings = settings
        self._cancel = CancelObject()

    def cancel(self) -> None:
        self._cancel.cancelled = True

    @Slot()
    def run(self) -> None:
        mc = None
        try:
            # progress_cb returning False aborts the scan with
            # InterruptedError, so Cancel/close during the
            # pre-export scan of a long file does not wait it out.
            mc = MediaContainer(
                self._path,
                progress_cb=lambda _frac: not self._cancel.cancelled,
            )
            stats: dict = {}
            # All audio tracks passthrough (the engine exports no audio at
            # all unless this is passed explicitly).
            audio_info = AudioExportInfo(output_tracks=[
                AudioExportSettings(codec="passthru") for _ in mc.audio_tracks
            ])
            err = smart_cut(
                mc, self._segments, self._out_path,
                audio_export_info=audio_info,
                video_settings=self._settings,
                progress=_Progress(self.progress),
                cancel_object=self._cancel,
                stats_out=stats,
            )
            if self._cancel.cancelled:
                self.failed.emit("Export cancelled.")
            elif err is not None:
                self.failed.emit(f"Export failed: {err}")
            else:
                self.succeeded.emit(stats, self._out_path)
        except InterruptedError:
            self.failed.emit("Export cancelled.")
        except Exception as exc:  # engine raises for unsupported streams etc.
            self.failed.emit(f"Export failed: {exc}")
        finally:
            if mc is not None:
                try:
                    mc.close()
                except Exception:
                    pass
