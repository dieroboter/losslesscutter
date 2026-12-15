"""Regression tests for the sixth Gemini audit round
(lcanalysis6.md, Dec 14, 2026): AV1 pre-flight block, bwdif
duplicate-PTS clone crash, shortcut hijack while typing, Annex B
param-set parsing, DTS-None clamp step, MPEG-4 time_base limit,
audio-ends-early playback, dts-None fallbacks, minor GUI edges.

Run: .venv/bin/python tests/test_audit6_fixes.py
"""
import os
import shutil
import subprocess
import sys
import time
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-out"
H264 = ROOT / "test-media" / "h264.mp4"
AV1 = ROOT / "test-media" / "av1.mp4"
MPEG4 = ROOT / "test-media" / "mpeg4.avi"


def wait_loaded(app, win):
    for _ in range(200):
        app.processEvents()
        if win.info is not None and win._load_thread is None:
            return
        time.sleep(0.05)
    raise AssertionError("load timed out")


def main():
    OUT.mkdir(exist_ok=True)
    app = QApplication([])

    import av
    from smartcut.media_container import MediaContainer
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.smart_cut import smart_cut
    from smartcut.video_cutter import (
        VideoCutter, VideoSettings, _first_keyframe_param_sets,
        _split_h264_avcc_exact, create_video_output_stream,
    )
    from losslesscutter.probe import output_container_error
    from losslesscutter.segments import positive_segments

    # --- 1. AV1 passes pre-flight ----------------------------------
    mc = MediaContainer(str(AV1))
    assert output_container_error(mc, "x_cut.mp4") is None
    assert output_container_error(mc, "x_cut.mkv") is None
    mc.close()
    print("1. AV1 pre-flight OK")

    # --- 4. Annex B param sets -------------------------------------
    sps = bytes([0x67, 0x64, 0x00, 0x20]) + b"\x00" * 20
    pps = bytes([0x68, 0xEE]) + b"\x00" * 5
    annexb = b"\x00\x00\x00\x01" + sps + b"\x00\x00\x00\x01" + pps
    assert _split_h264_avcc_exact(annexb) == []
    avcc = (len(sps).to_bytes(4, "big") + sps
            + len(pps).to_bytes(4, "big") + pps)
    assert _split_h264_avcc_exact(avcc) == [sps, pps]
    if shutil.which("ffmpeg"):
        ts = OUT / "audit6_annexb.ts"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(H264),
             "-c", "copy", str(ts)], check=True)
        got_sps, got_pps = _first_keyframe_param_sets(str(ts))
        assert got_sps and got_pps, (got_sps, got_pps)
    print("4. Annex B param sets OK")

    # --- 5. DTS-None clamp step ------------------------------------
    mc = MediaContainer(str(H264))
    try:
        with av.open(str(OUT / "audit6_dts.mp4"), "w") as out_c:
            setup = create_video_output_stream(
                mc, out_c, VideoSettings(VideoExportMode.SMARTCUT,
                                         VideoExportQuality.LOSSLESS))
            cutter = VideoCutter(
                mc, setup, out_c,
                VideoSettings(VideoExportMode.SMARTCUT,
                              VideoExportQuality.LOSSLESS), None)
            cutter.out_time_base = Fraction(1, 90000)
            setup.out_stream.time_base = Fraction(1, 1000)
            cutter.last_dts = 90000
            cutter._dts_started = True
            packet = SimpleNamespace(dts=None, pts=90010,
                                     duration=3750, stream=None,
                                     time_base=None)
            cutter._fix_packet_timestamps(packet)
            assert packet.dts == 90090, packet.dts
            assert packet.pts >= packet.dts
            cutter.close()
    finally:
        mc.close()
    print("5. DTS-None clamp step OK")

    # --- 6. MPEG-4 with 1/90000 output time base -------------------
    if shutil.which("ffmpeg"):
        ts = OUT / "audit6_mpeg4.ts"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(MPEG4),
             "-c", "copy", str(ts)], check=True)
        mc = MediaContainer(str(ts))
        try:
            segs = positive_segments(mc, [(30, 60)], "keep")
            out = OUT / "audit6_mpeg4_cut.ts"
            err = smart_cut(mc, segs, str(out),
                            video_settings=VideoSettings(
                                VideoExportMode.SMARTCUT,
                                VideoExportQuality.LOSSLESS,
                                speed="medium"))
            assert err is None, err
            n = 0
            with av.open(str(out)) as c:
                for _ in c.decode(video=0):
                    n += 1
            assert n == 31, n
        finally:
            mc.close()
        print("6. MPEG-4 90kHz recode OK")
    else:
        print("6. skipped (no ffmpeg)")

    # --- 2/3/7/9. GUI ----------------------------------------------
    from _mpeg2_fixtures import write_mpeg2
    interlaced = OUT / "audit6_deint.mpg"
    write_mpeg2(interlaced, seconds=2, interlaced=True, top_first=True)

    from losslesscutter.main_window import MainWindow
    win = MainWindow()
    win.show()
    app.processEvents()
    win.load_file(str(interlaced))
    wait_loaded(app, win)
    assert win.player.is_interlaced

    # 2. Duplicate-PTS frames through bwdif do not crash.
    player = win.player
    real_fetch = player._fetch_frame
    first = real_fetch(0)
    assert first is not None
    orig_pts = first.pts
    player._fetch_frame = lambda index: first
    try:
        img = player.get_frame_2x(0, 0)
        img2 = player.get_frame_2x(0, 1)
        assert img is not None and img2 is not None
        assert first.pts == orig_pts  # restored after push
    finally:
        player._fetch_frame = real_fetch
    print("2. bwdif duplicate PTS OK")

    # 3. Typing i/o/space in Output box enters text.
    win.out_edit.setFocus()
    win.out_edit.setText("clip")
    win.out_edit.setCursorPosition(4)
    app.processEvents()
    for key in (Qt.Key.Key_I, Qt.Key.Key_O, Qt.Key.Key_Space):
        QTest.keyClick(win, key)
        app.processEvents()
    # Shortcuts must not fire while the field has focus (the key
    # press itself is delivered to the focus widget by Qt in real
    # use; QTest.keyClick(win) targets the window).
    assert win.mark_in is None and win.mark_out is None
    assert not win._playing
    QTest.keyClicks(win.out_edit, "io ")
    app.processEvents()
    assert win.out_edit.text() == "clipio ", repr(win.out_edit.text())
    print("3. shortcut hijack fixed OK")

    # 7. Audio ending early hands off to silent playback.
    win._playing = True
    win._audio_mode = True
    win.current_frame = 0
    win._on_audio_finished(win._audio_play_id)
    assert win._playing and not win._audio_mode
    win._stop_play()
    print("7. audio-ends-early handoff OK")

    # 9. Huge-digit goto, failed-open status.
    win.goto_edit.setText("9" * 5000)
    win._on_goto()  # must not raise
    import losslesscutter.main_window as mw_mod
    real_critical = mw_mod.QMessageBox.critical
    mw_mod.QMessageBox.critical = staticmethod(lambda *a, **kw: None)
    try:
        win.status_label.setText("Plan: something")
        win._on_load_failed("nope")
        assert win.status_label.text() != "Ready"
    finally:
        mw_mod.QMessageBox.critical = real_critical
    print("9. minor GUI edges OK")

    win.close()
    app.processEvents()
    print("AUDIT6 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
