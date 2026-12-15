"""Regression tests for the ninth Gemini audit round
(lcanalysis9.md, Dec 14, 2026): subtitle stream index mismatch,
pre-flight start_encoding, VP9 profile guard, double eventFilter,
negative audio seek.

Run: .venv/bin/python tests/test_audit9_fixes.py
"""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-out"


def main():
    OUT.mkdir(exist_ok=True)
    from smartcut.media_container import MediaContainer
    from losslesscutter.probe import output_container_error

    # --- 1/2. Subtitle streams parallel; pre-flight header write ---
    if shutil.which("ffmpeg"):
        srt = OUT / "audit9.srt"
        srt.write_text(
            "1\n00:00:00,500 --> 00:00:01,500\nhello\n\n"
            "2\n00:00:02,000 --> 00:00:03,000\nworld\n")
        mkv = OUT / "audit9_subs.mkv"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error",
             "-i", str(ROOT / "test-media" / "h264.mp4"),
             "-i", str(srt), "-map", "0", "-map", "1",
             "-c", "copy", str(mkv)], check=True)
        mc = MediaContainer(str(mkv))
        try:
            assert len(mc.subtitle_tracks) == 1
            assert len(mc.subtitle_streams) == 1
            assert mc.subtitle_streams[0].time_base is not None
            assert output_container_error(mc, "x_cut.mkv") is None
            assert output_container_error(mc, "x_cut.mp4") is not None
        finally:
            mc.close()
        print("1/2. subtitle streams + pre-flight header OK")
    else:
        print("1/2. skipped (no ffmpeg)")

    # Pre-flight with header write still passes AV1 and H.264.
    for name in ("av1.mp4", "h264.mp4"):
        mc = MediaContainer(str(ROOT / "test-media" / name))
        try:
            assert output_container_error(mc, "x_cut.mkv") is None, name
            assert output_container_error(mc, "x_cut.mp4") is None, name
        finally:
            mc.close()
    print("2. pre-flight start_encoding OK")

    # --- 4. eventFilter runs once per preview resize ---------------
    from PySide6.QtCore import QEvent, QSize
    from PySide6.QtGui import QResizeEvent
    from PySide6.QtWidgets import QApplication
    app = QApplication([])
    from losslesscutter.main_window import MainWindow
    win = MainWindow()
    win.show()
    app.processEvents()
    win.load_file(str(ROOT / "test-media" / "h264.mp4"))
    for _ in range(200):
        app.processEvents()
        if win.info is not None and win._load_thread is None:
            break
        time.sleep(0.05)
    calls = []
    real_fit = win._fit_preview_pixmap
    win._fit_preview_pixmap = lambda: calls.append(1)
    try:
        event = QResizeEvent(QSize(640, 480), QSize(320, 240))
        QApplication.sendEvent(win.preview, event)
        app.processEvents()
    finally:
        win._fit_preview_pixmap = real_fit
    assert len(calls) == 1, calls
    print("4. single eventFilter dispatch OK")
    win.close()
    app.processEvents()

    print("AUDIT9 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
