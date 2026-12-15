"""Regression tests for the fourth Gemini audit round
(lcanalysis4.md, Dec 14, 2026): same-GOP second-segment crash,
VideoCutter container leak, playback surviving file swap, audio
shutdown race, export scan cancel, frame-count overcount, libdav1d
stream mapping, corrupt-packet recode skip, MPEG-2 bogus rate,
audio priming start_time, bitrate estimate negative PTS, focus and
audio-offset edges.

Run: .venv/bin/python tests/test_audit4_fixes.py
"""
import os
import sys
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
AV1 = ROOT / "test-media" / "av1.mp4"


def export(path, selections, out_name):
    import av
    from smartcut.media_container import MediaContainer
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.smart_cut import smart_cut
    from smartcut.video_cutter import VideoSettings
    from losslesscutter.segments import positive_segments

    mc = MediaContainer(str(path))
    try:
        segs = positive_segments(mc, selections, "keep")
        out = OUT / out_name
        stats = {}
        err = smart_cut(
            mc, segs, str(out),
            video_settings=VideoSettings(
                VideoExportMode.SMARTCUT, VideoExportQuality.LOSSLESS,
                speed="medium"),
            stats_out=stats)
        assert err is None, err
        n = 0
        with av.open(str(out)) as c:
            for _ in c.decode(video=0):
                n += 1
        return n, stats
    finally:
        mc.close()


def main():
    OUT.mkdir(exist_ok=True)
    app = QApplication([])

    # --- 1. Two selections inside one GOP --------------------------
    # First segment drains the GOP and flushes the decoder; the
    # second must drain the frame buffer, not re-demux (EOFError /
    # duplicate frames before the fix).
    n, _ = export(MPEG2, [(2, 5), (8, 11)], "audit4_samegop.mpg")
    assert n == 8, n
    n, _ = export(H264, [(2, 5), (8, 11)], "audit4_samegop.mp4")
    assert n == 8, n
    n, _ = export(H264, [(2, 20), (21, 23)], "audit4_samegop2.mp4")
    assert n == 22, n
    print("1. same-GOP second segment OK")

    # --- 2. VideoCutter container closed on cancel -----------------
    import smartcut.video_cutter as vc_mod
    from smartcut.media_container import MediaContainer
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.smart_cut import CancelObject, smart_cut
    from smartcut.video_cutter import VideoSettings
    from losslesscutter.segments import positive_segments

    opened = []
    real_open = vc_mod.av.open

    class RecordingContainer:
        def __init__(self, inner):
            self._inner = inner
            self.closed = False

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            self.closed = True
            self._inner.close()

    def recording_open(*a, **kw):
        c = real_open(*a, **kw)
        if a and len(a) > 1 and a[1] == "r":
            rc = RecordingContainer(c)
            opened.append(rc)
            return rc
        return c

    mc = MediaContainer(str(H264))
    cancel = CancelObject()

    class CancellingProgress:
        def emit(self, value):
            cancel.cancelled = True

    vc_mod.av.open = recording_open
    try:
        segs = positive_segments(mc, [(10, 100)], "keep")
        smart_cut(mc, segs, str(OUT / "audit4_cancel.mp4"),
                  video_settings=VideoSettings(
                      VideoExportMode.SMARTCUT,
                      VideoExportQuality.LOSSLESS, speed="medium"),
                  progress=CancellingProgress(), cancel_object=cancel)
    finally:
        vc_mod.av.open = real_open
        mc.close()
    assert opened and all(c.closed for c in opened), opened
    print("2. container closed on cancel OK")

    # --- 6. Frame counts with audio outlasting video ---------------
    long_audio = OUT / "audit2_longaudio.mp4"
    if long_audio.exists():
        mc = MediaContainer(str(long_audio))
        last = len(mc.video_frame_times) - 1
        mc.close()
        n, stats = export(long_audio, [(120, last)],
                          "audit4_longaudio.mp4")
        assert n == 24, n
        assert stats["frames_kept_approx"] == 24, stats
        print("6. frame-count exact with long audio OK")
    else:
        print("6. skipped (no long-audio fixture)")

    # --- 7. libdav1d mapping copies pix_fmt/extradata --------------
    import av
    from smartcut.video_cutter import create_video_output_stream
    mc = MediaContainer(str(AV1))
    try:
        in_ctx = mc.video_stream.codec_context
        assert in_ctx.name == "libdav1d", in_ctx.name
        with av.open(str(OUT / "audit4_av1.mp4"), "w") as out_c:
            setup = create_video_output_stream(
                mc, out_c,
                VideoSettings(VideoExportMode.SMARTCUT,
                              VideoExportQuality.LOSSLESS))
            out_ctx = setup.out_stream.codec_context
            assert out_ctx.pix_fmt == in_ctx.pix_fmt, (
                out_ctx.pix_fmt, in_ctx.pix_fmt)
            assert out_ctx.extradata == in_ctx.extradata
    finally:
        mc.close()
    print("7. libdav1d mapping copies stream properties OK")

    # --- 8. Corrupt packet during recode decode is skipped ---------
    from smartcut.video_cutter import VideoCutter
    mc = MediaContainer(str(H264))
    try:
        with av.open(str(OUT / "audit4_corrupt.mp4"), "w") as out_c:
            setup = create_video_output_stream(
                mc, out_c,
                VideoSettings(VideoExportMode.SMARTCUT,
                              VideoExportQuality.LOSSLESS))
            cutter = VideoCutter(mc, setup, out_c,
                                 VideoSettings(
                                     VideoExportMode.SMARTCUT,
                                     VideoExportQuality.LOSSLESS),
                                 None)

            class FlakyDecoder:
                def __init__(self):
                    self.calls = 0

                def flush_buffers(self):
                    pass

                def decode(self, packet):
                    self.calls += 1
                    if packet is not None and self.calls <= 3:
                        raise av.error.InvalidDataError(
                            1094995529, "Invalid data")
                    return []

            cutter.decoder = FlakyDecoder()
            frames = list(cutter.fetch_frame(
                mc.gop_start_times_dts[0], mc.gop_end_times_dts[0],
                Fraction(10)))
            assert frames == []
            cutter.close()
            cutter.close()  # idempotent
            assert cutter.input_av_container is None
    finally:
        mc.close()
    print("8. corrupt recode packet skipped OK")

    # --- 9. MPEG-2 bogus 1000 fps rate corrected -------------------
    mc = MediaContainer(str(MPEG2))
    try:
        with av.open(str(OUT / "audit4_rate.mpg"), "w") as out_c:
            setup = create_video_output_stream(
                mc, out_c,
                VideoSettings(VideoExportMode.SMARTCUT,
                              VideoExportQuality.LOSSLESS))
            cutter = VideoCutter(mc, setup, out_c,
                                 VideoSettings(
                                     VideoExportMode.SMARTCUT,
                                     VideoExportQuality.LOSSLESS),
                                 None)
            cutter.init_encoder()
            setup.out_stream.codec_context.rate = Fraction(1000)
            cutter._ensure_enc_codec()
            assert abs(float(cutter.enc_codec.rate) - 25) < 0.5, \
                cutter.enc_codec.rate
            cutter.close()
    finally:
        mc.close()
    print("9. MPEG-2 bogus rate corrected OK")

    # --- 10. Audio priming vs container start_time + rounding ------
    import numpy as np
    from smartcut.misc_data import CutSegment
    from smartcut.track_cutters import PassthruAudioCutter, SubtitleCutter

    def fake_packet(pts):
        return SimpleNamespace(pts=pts, dts=pts, stream=None)

    # copy_packet needs real packets; patch it to a shallow clone.
    import smartcut.track_cutters as tc_mod
    real_copy = tc_mod.copy_packet
    tc_mod.copy_packet = lambda p: SimpleNamespace(
        pts=p.pts, dts=p.dts, stream=None)
    try:
        cutter = PassthruAudioCutter.__new__(PassthruAudioCutter)
        cutter.track = SimpleNamespace(
            av_stream=SimpleNamespace(time_base=Fraction(1, 1000)),
            frame_times_pts=np.array([9900, 9950, 10000, 10050]),
            packets=[fake_packet(t) for t in
                     (9900, 9950, 10000, 10050)],
        )
        cutter.out_stream = object()
        cutter.media_start_time = Fraction(10)
        cutter.segment_start_in_output = Fraction(0)
        cutter.prev_dts = -100_000
        cutter.prev_pts = -100_000
        cutter._segments_done = 0
        seg = CutSegment(True, Fraction(10), Fraction(11))
        packets = cutter.segment(seg)
        # Priming packets before start_time are kept on segment 1.
        assert [p.pts for p in packets] == [-100, -50, 0, 50], packets

        sub = SubtitleCutter.__new__(SubtitleCutter)
        sub.packets = [fake_packet(1500)]
        sub.in_stream = SimpleNamespace(time_base=Fraction(1, 1000))
        sub.out_stream = object()
        sub.segment_start_in_output = Fraction(0)
        sub.prev_pts = -100_000
        sub.current_packet_i = 0
        seg = CutSegment(False, Fraction(1, 2), Fraction(2))
        packets = sub.segment(seg)
        assert packets[0].pts == 1000, packets[0].pts
    finally:
        tc_mod.copy_packet = real_copy
    print("10. audio priming start_time + rounding OK")

    # --- 11. Bitrate estimate with negative PTS --------------------
    import losslesscutter.probe as probe_mod

    class FakeContainer:
        def __init__(self):
            self.streams = [SimpleNamespace(
                type="video", bit_rate=None,
                time_base=Fraction(1, 1000))]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def demux(self, vs):
            for i in range(100):
                yield SimpleNamespace(
                    pts=-5000 + i * 40, duration=40, size=1000)

    real_av_open = probe_mod.av.open
    probe_mod.av.open = lambda path: FakeContainer()
    try:
        rate = probe_mod.estimate_video_bitrate("fake")
    finally:
        probe_mod.av.open = real_av_open
    # 100 packets x 1000 bytes over 4.0 s = 200,000 bit/s. The old
    # last_end=0 init measured a 5 s span and reported 160,000.
    assert rate == 200_000, rate
    print("11. bitrate estimate negative PTS OK")

    # --- 12.2 Silence prepended when audio starts late -------------
    from losslesscutter.audio_player import PcmDecoder
    dec = PcmDecoder.__new__(PcmDecoder)
    dec._stream = SimpleNamespace(time_base=Fraction(1, 48000))
    dec.start_offset = 0.0
    dec.rate = 48000
    dec.channels = 2
    dec._container = SimpleNamespace(seek=lambda *a, **kw: None)

    class FakeResampler:
        def resample(self, frame):
            if frame is None:
                return []
            return [SimpleNamespace(
                to_ndarray=lambda: np.zeros((2, 480), dtype=np.int16))]

    dec._new_resampler = lambda: FakeResampler()
    late = SimpleNamespace(pts=24000, samples=480, sample_rate=48000)
    dec._frames = lambda: iter([late])
    chunks = list(dec.read_chunks(0.0))
    # 0.5 s of stereo silence (48000 samples x 4 bytes) comes first.
    assert chunks[0] == bytes(24000 * 4), len(chunks[0])
    assert len(chunks) == 2
    print("12.2 late-audio silence prepend OK")

    # --- 3/4/5/12.1 GUI: swap stop, shutdown, scan cancel, focus ---
    from losslesscutter.main_window import MainWindow
    win = MainWindow()
    win.show()
    app.processEvents()
    win.load_file(str(H264))
    for _ in range(200):
        app.processEvents()
        if win.info is not None and win._load_thread is None:
            break
        import time
        time.sleep(0.05)
    assert win.info is not None
    # Playback started during a load must not survive the swap.
    win._playing = True
    win.play_btn.setText("Pause")
    info, mc = win.info, win.mc
    win._on_loaded(info, mc)
    assert not win._playing
    assert win.play_btn.text() == "Play"
    print("3. playback stopped on file swap OK")

    if win._setup_audio():
        win._shutdown_audio()
        assert not win._audio_thread.isRunning()
        win._shutdown_audio()  # second call is a no-op, no hang
        print("4. audio shutdown blocking stop OK")
    else:
        print("4. skipped (no audio output in this environment)")

    from losslesscutter.export_worker import ExportWorker
    import losslesscutter.export_worker as ew_mod
    worker = ExportWorker(str(H264), [(Fraction(0), Fraction(1))],
                          str(OUT / "audit4_worker.mp4"),
                          VideoSettings(VideoExportMode.SMARTCUT,
                                        VideoExportQuality.LOSSLESS))
    failures = []
    worker.failed.connect(failures.append)
    seen_kwargs = {}

    class CancellingContainer:
        def __init__(self, path, progress_cb=None):
            seen_kwargs["progress_cb"] = progress_cb
            assert progress_cb is not None
            assert progress_cb(None) is False
            raise InterruptedError("media scan cancelled by caller")

    real_mc = ew_mod.MediaContainer
    ew_mod.MediaContainer = CancellingContainer
    try:
        worker.cancel()
        worker.run()
    finally:
        ew_mod.MediaContainer = real_mc
    assert failures == ["Export cancelled."], failures
    print("5. export scan cancel OK")

    win.out_edit.setFocus()
    app.processEvents()
    assert win.out_edit.hasFocus()
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    win.mousePressEvent(QMouseEvent(
        QEvent.Type.MouseButtonPress, QPointF(5, 5),
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier))
    assert not win.out_edit.hasFocus()
    print("12.1 out_edit focus released OK")

    win.close()
    app.processEvents()
    print("AUDIT4 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
