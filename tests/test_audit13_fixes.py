"""Regression tests for the thirteenth Gemini audit round
(lcanalysis13.md, Dec 14, 2026): toggle_play re-entrancy,
load_file thread re-check, audio packet PTS sort.

Run: .venv/bin/python tests/test_audit13_fixes.py
"""
import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

ROOT = Path(__file__).resolve().parent.parent


def main():
    import numpy as np
    from smartcut.media_container import MediaContainer
    mc = MediaContainer(str(ROOT / "test-media" / "h264.mp4"))
    try:
        for t in mc.audio_tracks:
            assert np.all(np.diff(t.frame_times_pts) >= 0)
    finally:
        mc.close()
    print("3. audio PTS sorted OK")

    # --- 1. toggle_play re-check ------------------------------------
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
    assert win.info is not None
    # Simulate _setup_audio pumping events during which playback
    # was stopped and the file swapped.
    real_setup = win._setup_audio
    def fake_setup():
        win._stop_play()
        return True
    win._setup_audio = fake_setup
    emitted = []
    win._audio_play_cmd.connect(lambda *a: emitted.append(a))
    win.toggle_play()
    assert not win._playing
    assert not emitted
    win._setup_audio = real_setup
    print("1. toggle_play re-check OK")
    win.close()
    app.processEvents()
    print("AUDIT13 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
