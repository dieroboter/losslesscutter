"""Regression tests for the third Gemini audit round (lcanalysis3.md,
Dec 14, 2026): AUD-first NAL parsing, audio past-end hang, PCM frame
alignment, fetch_packet seek-back recovery, VP8 bit_rate cap, stats
rounding, MediaContainer leak on cancel, corrupt-packet preview
skip, QTimer leak, resizeEvent re-decode, empty smart_cut, cancel
checks inside the engine loops.

Run: .venv/bin/python tests/test_audit3_fixes.py
"""
import os
import sys
import time
from fractions import Fraction
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-out"
H264 = ROOT / "test-media" / "h264.mp4"
VP8 = ROOT / "test-media" / "vp8.webm"


def lp(*nals):
    out = b""
    for n in nals:
        out += len(n).to_bytes(4, "big") + n
    return out


def main():
    OUT.mkdir(exist_ok=True)
    app = QApplication([])

    # --- 1. AUD-first length-prefixed packets parse ---------------
    from smartcut.nal_tools import (get_h264_nal_unit_type as h264,
                                    get_h265_nal_unit_type as h265)
    assert h264(lp(bytes([0x09, 0xF0]),
                   bytes([0x65]) + b"\x88" * 100)) == 5
    assert h264(lp(bytes([0x65, 0x88, 0x84, 0x00]))) == 5
    assert h265(lp(bytes([0x46, 0x01, 0x50]),
                   bytes([0x2A, 0x01]) + b"\x00" * 100)) == 21
    assert h265(lp(bytes([0x46, 0x01, 0x50]),
                   bytes([0x26, 0x01]) + b"\x00" * 100)) == 19
    assert h265(lp(bytes([0x46, 0x01, 0x50]),
                   bytes([0x10, 0x01]) + b"\x00" * 50)) == 8
    # Annex B forms still parse; a genuine MP4 packet whose first
    # NAL is 256-511 bytes (starts 00 00 01 XX) still parses.
    assert h264(b"\x00\x00\x00\x01\x65" + b"\x88" * 100) == 5
    assert h264(b"\x00\x00\x01\x65" + b"\x88" * 100) == 5
    assert h265(b"\x00\x00\x01\x2a\x01" + b"\x00" * 100) == 21
    assert h264(lp(bytes([0x65]) + b"\x88" * 299)) == 5
    print("1. AUD-first NAL parsing OK")

    # --- 2/3/10. AudioPlayer: past-end fail, alignment, timer -----
    from losslesscutter.audio_player import AudioPlayer

    player = AudioPlayer()
    failures = []
    player.failed.connect(lambda pid, msg: failures.append((pid, msg)))
    player._play_id = 7
    player._eof = True
    player._pending = b""
    player._wrote_any = False

    class FakeIO:
        def __init__(self):
            self.writes = []

        def write(self, data):
            self.writes.append(len(data))
            return len(data)

    class FakeSink:
        def __init__(self, free):
            self._free = free

        def bytesFree(self):
            return self._free

        def bufferSize(self):
            return 1 << 15

        def state(self):
            from PySide6.QtMultimedia import QAudio
            return QAudio.State.ActiveState

        def processedUSecs(self):
            return 0

        def error(self):
            from PySide6.QtMultimedia import QAudio
            return QAudio.Error.NoError

        def stop(self):
            pass

    player._sink = FakeSink(free=1 << 15)
    player._io = FakeIO()
    player._pump()
    assert failures and failures[0][0] == 7, failures
    print("2. audio past-end fails over OK")

    # 3. Writes align to whole PCM frames (5.1 = 12 bytes/frame).
    player2 = AudioPlayer()
    player2._frame_bytes = 12
    player2._eof = False
    player2._pending = b"\x00" * (12 * 4000)
    player2._chunks = iter((b"\x00" * (12 * 4000),))
    sink2 = FakeSink(free=32768)  # not a multiple of 12
    sink2.bufferSize = lambda: 1 << 20  # keep _track_finished out
    player2._sink = sink2
    io2 = FakeIO()
    player2._io = io2
    player2._bytes_per_sec = 48000 * 12
    player2._pump()
    assert io2.writes, "nothing written"
    assert all(n % 12 == 0 for n in io2.writes), io2.writes
    print("3. PCM write alignment OK")

    # 10. Teardown deletes the pump timer.
    player3 = AudioPlayer()
    player3._timer = QTimer(player3)
    player3._teardown()
    from PySide6.QtCore import QEvent
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    assert not player3.findChildren(QTimer), "timer leaked"
    print("10. QTimer cleanup OK")

    # --- 4/14. fetch_packet seek-back + cancel checks -------------
    import av
    from smartcut.media_container import MediaContainer
    from smartcut.smart_cut import CancelObject, smart_cut
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.video_cutter import VideoCutter, VideoSettings

    mc = MediaContainer(str(H264))
    with av.open(str(OUT / "audit3_probe.mp4"), "w") as out_c:
        from smartcut.video_cutter import create_video_output_stream
        settings = VideoSettings(VideoExportMode.SMARTCUT,
                                 VideoExportQuality.LOSSLESS)
        setup = create_video_output_stream(mc, out_c, settings)
        cutter = VideoCutter(mc, setup, out_c, settings, None)
        # Simulate a seek that landed at EOF: exhaust the demux,
        # then fetch an early range. Old code yielded nothing.
        for _ in cutter.demux_iter:
            pass
        pkts = list(cutter.fetch_packet(
            mc.gop_start_times_dts[0], mc.gop_end_times_dts[0]))
        assert pkts, "fetch_packet did not recover from late seek"
        print("4. fetch_packet seek-back OK")

        cancel = CancelObject()
        cancel.cancelled = True
        cutter.cancel_object = cancel
        try:
            list(cutter.fetch_packet(
                mc.gop_start_times_dts[0], mc.gop_end_times_dts[0]))
            raise AssertionError("cancel not checked in fetch_packet")
        except InterruptedError:
            pass
        print("14. cancel check in fetch loop OK")
    mc.close()

    # --- 5. No bit_rate cap on the VP8 CRF encoder ----------------
    mc = MediaContainer(str(VP8))
    with av.open(str(OUT / "audit3_vp8.webm"), "w") as out_c:
        from smartcut.video_cutter import create_video_output_stream
        settings = VideoSettings(VideoExportMode.SMARTCUT,
                                 VideoExportQuality.LOSSLESS)
        setup = create_video_output_stream(mc, out_c, settings)
        # Pretend the source header declares a bitrate.
        setup.out_stream.codec_context.bit_rate = 200_000
        cutter = VideoCutter(mc, setup, out_c, settings, None)
        cutter.init_encoder()
        cutter._ensure_enc_codec()
        assert not cutter.enc_codec.bit_rate, \
            f"bit_rate leaked into CRF encoder: {cutter.enc_codec.bit_rate}"
    mc.close()
    print("5. VP8 encoder bit_rate OK")

    # --- 7/12. Stats rounding/consistency, empty segments ---------
    from losslesscutter.segments import positive_segments

    mc = MediaContainer(str(H264))
    segs = positive_segments(mc, [(5, 60)], "keep")
    stats = {}
    err = smart_cut(mc, segs, str(OUT / "audit3_cut.mkv"),
                    video_settings=VideoSettings(
                        VideoExportMode.SMARTCUT,
                        VideoExportQuality.LOSSLESS, speed="medium"),
                    stats_out=stats)
    assert err is None, err
    buckets = (stats["frames_recoded_start"] + stats["frames_recoded_end"]
               + stats["frames_recoded_middle"]
               + stats["frames_recoded_whole"])
    assert stats["frames_recoded_approx"] == buckets, stats
    err = smart_cut(mc, [], str(OUT / "audit3_empty.mkv"))
    assert isinstance(err, ValueError), err
    mc.close()
    print("7/12. stats consistency + empty guard OK")

    # --- 8. Cancelled load closes the container -------------------
    import smartcut.media_container as mc_mod

    closed = []
    real_open = mc_mod.av_open

    class ContainerProxy:
        def __init__(self, container):
            self._container = container

        def __getattr__(self, name):
            return getattr(self._container, name)

        def close(self):
            closed.append(True)
            self._container.close()

    def wrapping_open(*a, **kw):
        return ContainerProxy(real_open(*a, **kw))

    mc_mod.av_open = wrapping_open
    try:
        try:
            MediaContainer(str(H264), progress_cb=lambda frac: False)
            raise AssertionError("cancel did not raise")
        except InterruptedError:
            pass
    finally:
        mc_mod.av_open = real_open
    assert closed, "container leaked on cancelled load"
    print("8. container closed on cancel OK")

    # --- 9. Corrupt packet skipped in preview decode --------------
    from losslesscutter.player import PreviewPlayer

    mc = MediaContainer(str(H264))
    player = PreviewPlayer()
    player.open(str(H264), mc)
    assert player.get_frame(0) is not None
    real_decoder = player._decoder

    def flaky_decoder():
        raise av.error.InvalidDataError(1094995529, "Invalid data")
        yield  # pragma: no cover

    # First fetch after a seek hits the corrupt packet, then the
    # retry/fallback path must still produce a frame, not raise.
    player._decoder = flaky_decoder()
    player._next_index = 0
    player._raw_index = -1
    player._raw_frame = None
    try:
        img = player.get_frame(10)
    except av.error.InvalidDataError:
        raise AssertionError("InvalidDataError escaped _fetch_frame")
    assert img is not None
    player.close()
    mc.close()
    print("9. corrupt packet skip OK")

    # --- 11. Resize does not re-show the frame --------------------
    from losslesscutter.main_window import MainWindow

    win = MainWindow()
    win.show()
    app.processEvents()
    win.load_file(str(H264))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        app.processEvents()
        if win._load_thread is None and win.info is not None:
            break
        time.sleep(0.01)
    assert win.info is not None
    calls = []
    real_show = win.show_frame
    win.show_frame = lambda *a, **kw: calls.append(a)
    win.resize(900, 600)
    app.processEvents()
    win.show_frame = real_show
    assert not calls, f"resize re-showed frame: {calls}"
    win.close()
    print("11. resizeEvent OK")

    print("AUDIT3 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
