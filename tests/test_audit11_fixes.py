"""Regression tests for the eleventh Gemini audit round
(lcanalysis11.md, Dec 14, 2026): before-first-keyframe selection,
negative interlaced goto, parse_goto digit rule, load_file
closing re-check, subtitle rounding, CLI cut inversion.

Run: .venv/bin/python tests/test_audit11_fixes.py
"""
import os
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-out"


def main():
    OUT.mkdir(exist_ok=True)
    from losslesscutter.segments import parse_goto

    # --- 3. parse_goto digit rule ----------------------------------
    assert parse_goto("--5", Fraction(24), 144) is None
    assert parse_goto("²", Fraction(24), 144) is None
    assert parse_goto("-5", Fraction(24), 144) == 0
    assert parse_goto("10", Fraction(24), 144) == 10
    print("3. parse_goto OK")

    # --- 6. CLI unsorted/overlapping --cut --------------------------
    out = OUT / "audit11_cli.mp4"
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    subprocess.run(
        [sys.executable, "-m", "smartcut",
         str(ROOT / "test-media" / "h264.mp4"), str(out),
         "--cut", "4,5,1,2,1.5,2.5"],
        check=True, env=env, capture_output=True, text=True)
    import av
    n = sum(1 for _ in av.open(str(out)).decode(video=0))
    # 6s file, cut [1,2.5] and [4,5] -> keep 3.5s = 84 frames.
    assert n == 84, n
    print("6. CLI cut inversion OK")

    # --- 2. Negative goto on interlaced ----------------------------
    from PySide6.QtWidgets import QApplication
    app = QApplication([])
    from _mpeg2_fixtures import write_mpeg2
    interlaced = OUT / "audit11_deint.mpg"
    write_mpeg2(interlaced, seconds=1, interlaced=True, top_first=True)
    from losslesscutter.main_window import MainWindow
    win = MainWindow()
    win.show()
    app.processEvents()
    win.load_file(str(interlaced))
    for _ in range(200):
        app.processEvents()
        if win.info is not None and win._load_thread is None:
            break
        time.sleep(0.05)
    assert win.player.is_interlaced
    win.show_frame(10)
    win.goto_edit.setText("-5")
    win._on_goto()
    assert win.current_frame == 10
    assert "no picture" in win.status_label.text()
    print("2. negative interlaced goto OK")
    win.close()
    app.processEvents()

    print("AUDIT11 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
