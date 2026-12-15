"""Regression tests for the fifth Gemini audit round
(lcanalysis5.md, Dec 14, 2026): extensionless output rejection,
interlaced H.264 recode flag, DTS clamp step, manual duration,
seek-back backoff, profile strings + AV1 rate validation,
_stop_play redundant redraw, bwdif tail flush / duplicate PTS,
stale preview / closing dialogs / Unicode digits, window clamp
(code-only).

Run: .venv/bin/python tests/test_audit5_fixes.py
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

from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-out"
H264 = ROOT / "test-media" / "h264.mp4"
MPEG2 = ROOT / "test-media" / "mpeg2.mpg"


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

    from smartcut.media_container import MediaContainer
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.smart_cut import smart_cut
    from smartcut.video_cutter import VideoCutter, VideoSettings
    from losslesscutter.probe import output_container_error
    from losslesscutter.segments import positive_segments

    # --- 1. Extensionless output rejected up front -----------------
    mc = MediaContainer(str(H264))
    err = output_container_error(mc, "movie_cut")
    assert err is not None and "extension" in err, err
    assert output_container_error(mc, "movie_cut.mp4") is None
    mc.close()
    print("1. extensionless output rejected OK")

    # --- 2. Interlaced H.264 recode stays interlaced ---------------
    if shutil.which("ffmpeg"):
        src = OUT / "audit5_interlaced.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
             "testsrc2=320x240:rate=25:duration=4", "-c:v", "libx264",
             "-x264-params", "interlaced=1", "-g", "25",
             "-pix_fmt", "yuv420p", str(src)], check=True)
        mc = MediaContainer(str(src))
        segs = positive_segments(mc, [(30, 60)], "keep")
        out = OUT / "audit5_interlaced_cut.mp4"
        err = smart_cut(mc, segs, str(out), video_settings=VideoSettings(
            VideoExportMode.SMARTCUT, VideoExportQuality.LOSSLESS,
            speed="medium"))
        assert err is None, err
        mc.close()
        import av
        with av.open(str(out)) as c:
            flags = [f.interlaced_frame for f in c.decode(video=0)]
        assert flags and all(flags), flags
        print("2. interlaced H.264 recode OK")
    else:
        print("2. skipped (no ffmpeg)")

    # --- 3. DTS clamp advances a muxer tick ------------------------
    mc = MediaContainer(str(H264))
    try:
        import av
        from smartcut.video_cutter import create_video_output_stream
        with av.open(str(OUT / "audit5_dts.mp4"), "w") as out_c:
            setup = create_video_output_stream(
                mc, out_c, VideoSettings(VideoExportMode.SMARTCUT,
                                         VideoExportQuality.LOSSLESS))
            cutter = VideoCutter(
                mc, setup, out_c,
                VideoSettings(VideoExportMode.SMARTCUT,
                              VideoExportQuality.LOSSLESS), None)
            # Cached base 1/90000, muxer base coarsened to 1/1000:
            # a clamp step must be 90 cached ticks, not 1.
            cutter.out_time_base = Fraction(1, 90000)
            setup.out_stream.time_base = Fraction(1, 1000)
            cutter.last_dts = 90000
            cutter._dts_started = True
            packet = SimpleNamespace(dts=90000, pts=90000,
                                     duration=3750, stream=None,
                                     time_base=None)
            cutter._fix_packet_timestamps(packet)
            assert packet.dts == 90090, packet.dts
            assert packet.pts >= packet.dts
            cutter.close()
    finally:
        mc.close()
    print("3. DTS clamp step OK")

    # --- 4. Manual duration extends past last frame ----------------
    if shutil.which("ffmpeg"):
        raw = OUT / "audit5_raw.m2v"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(MPEG2),
             "-c:v", "copy", "-an", str(raw)], check=True)
        mc = MediaContainer(str(raw))
        try:
            last_rel = (Fraction(mc.video_frame_times[-1])
                        - mc.start_time)
            assert mc.duration > last_rel, (mc.duration, last_rel)
            print("4. manual duration OK")
        finally:
            mc.close()
    else:
        print("4. skipped (no ffmpeg)")

    # --- 5. Seek-back backoff --------------------------------------
    mc = MediaContainer(str(H264))
    try:
        with av.open(str(OUT / "audit5_seek.mp4"), "w") as out_c:
            setup = create_video_output_stream(
                mc, out_c, VideoSettings(VideoExportMode.SMARTCUT,
                                         VideoExportQuality.LOSSLESS))
            cutter = VideoCutter(
                mc, setup, out_c,
                VideoSettings(VideoExportMode.SMARTCUT,
                              VideoExportQuality.LOSSLESS), None)
            seeks = []
            real_container = cutter.input_av_container

            class SeekRecorder:
                def seek(self, t, stream=None):
                    seeks.append(t)

                def demux(self, stream):
                    return iter([])

            cutter.input_av_container = SeekRecorder()
            target = int(300 / cutter.in_time_base)
            for attempt in range(3):
                assert cutter._seek_back(target, attempt)
            cutter.input_av_container = real_container
            assert seeks[0] > seeks[1] > seeks[2] == 0, seeks
            cutter.close()
    finally:
        mc.close()
    print("5. seek-back backoff OK")

    # --- 6. Profile strings + validated rate -----------------------
    from smartcut.video_cutter import _validated_rate
    fake_mc = SimpleNamespace(video_frame_times=[0] * 240,
                              duration=Fraction(10))
    bogus = SimpleNamespace(average_rate=None,
                            guessed_rate=Fraction(1000))
    assert _validated_rate(fake_mc, bogus) == Fraction(24)
    zero = SimpleNamespace(average_rate=None, guessed_rate=Fraction(0))
    assert _validated_rate(fake_mc, zero) == Fraction(24)

    mc = MediaContainer(str(H264))
    try:
        with av.open(str(OUT / "audit5_profile.mp4"), "w") as out_c:
            setup = create_video_output_stream(
                mc, out_c, VideoSettings(VideoExportMode.SMARTCUT,
                                         VideoExportQuality.LOSSLESS))
            cutter = VideoCutter(
                mc, setup, out_c,
                VideoSettings(VideoExportMode.SMARTCUT,
                              VideoExportQuality.LOSSLESS), None)
            for raw_profile, want in [
                    ("Constrained High", "high"),
                    ("Progressive High", "high"),
                    ("High 10 Intra", "high10"),
                    ("Extended", None)]:
                setup.out_stream.codec_context.profile = raw_profile
                cutter.encoding_options = {}
                cutter.init_encoder()
                got = cutter.encoding_options.get("profile")
                assert got == want, (raw_profile, got, want)
            cutter.close()
    finally:
        mc.close()
    print("6. profile strings + validated rate OK")

    # --- 7/8/9. GUI + player ---------------------------------------
    from _mpeg2_fixtures import write_mpeg2
    interlaced = OUT / "audit5_deint.mpg"
    write_mpeg2(interlaced, seconds=2, interlaced=True, top_first=True)

    from losslesscutter.main_window import MainWindow
    win = MainWindow()
    win.show()
    app.processEvents()
    win.load_file(str(interlaced))
    wait_loaded(app, win)
    assert win.player.is_interlaced

    # 7. Paused _stop_play does not re-decode; playing does.
    shown = []
    real_show = win.show_frame
    win.show_frame = lambda *a, **kw: shown.append(a)
    win._playing = False
    win._stop_play()
    assert shown == [], shown
    win._playing = True
    win._stop_play()
    assert len(shown) == 1, shown
    win.show_frame = real_show
    print("7. _stop_play redraw only when playing OK")

    # 8. bwdif: last frame field 1 resolves; duplicate-PTS fallback
    # frames do not stall the graph.
    last = win.info.frame_count - 1
    img = win.player.get_frame_2x(last, 1)
    assert img is not None
    print("8. bwdif tail OK")

    # 9. Unicode digit goto does not crash; closing guard blocks
    # dialogs; stale preview cleared on swap.
    win.goto_edit.setText("²")
    win._on_goto()  # must not raise
    print("9a. unicode goto OK")

    import losslesscutter.main_window as mw_mod
    dialogs = []
    real_critical = mw_mod.QMessageBox.critical
    mw_mod.QMessageBox.critical = staticmethod(
        lambda *a, **kw: dialogs.append(a))
    try:
        win._closing = True
        win._export_failed("Export cancelled.")
        win._on_load_failed("nope")
        assert dialogs == [], dialogs
        win._closing = False
    finally:
        mw_mod.QMessageBox.critical = real_critical
    print("9b. closing dialog guard OK")

    win._current_image = object()
    info, mc2 = win.info, win.mc
    real_show = win.show_frame
    win.show_frame = lambda *a, **kw: None
    win._on_loaded(info, mc2)
    win.show_frame = real_show
    assert win._current_image is None
    print("9c. stale preview cleared OK")

    win.close()
    app.processEvents()
    print("AUDIT5 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
