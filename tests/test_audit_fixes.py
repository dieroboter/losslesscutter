"""Regression tests for the Dec 14, 2026 static-analysis audit fixes.

Each check pins one finding: progress-bar protocol, boundary recode
stats, 3-byte Annex B NAL parsing, x265 SEI filtering, subtitle/audio
cutter edges, MPEG-2 extension scan order, multichannel audio layout,
full-range VP9 export, Go-to input validation, update-check shutdown,
and the 0-frame file rejection.

Run: .venv/bin/python tests/test_audit_fixes.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import av
import numpy as np
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parent.parent
H264 = ROOT / "test-media" / "h264.mp4"
TMP = Path(tempfile.gettempdir()) / "losslesscutter-audit-test"
TMP.mkdir(parents=True, exist_ok=True)


def check_progress_protocol():
    from losslesscutter.export_worker import _Progress

    seen = []
    progress = _Progress(SimpleNamespace(emit=seen.append))
    # smart_cut emits total first, then segment indices 0..total
    for value in [20, 0, 1, 10, 19, 20]:
        progress.emit(value)
    assert seen == [0, 5, 50, 95, 100], seen
    print("progress protocol OK")


def check_boundary_stats():
    from smartcut.media_container import MediaContainer
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.smart_cut import smart_cut
    from smartcut.video_cutter import VideoSettings
    from losslesscutter.segments import frame_time

    assert H264.exists(), "missing fixture - run: python tools/make_test_media.py"
    cases = [
        # (keep, expected bucket, expected frames)
        ((0, 10), "frames_recoded_whole", 11),
        ((130, 143), "frames_recoded_whole", 14),
        ((26, 53), None, None),  # start 22 + end 6, checked below
    ]
    for (a, b), bucket, n in cases:
        mc = MediaContainer(str(H264))
        end = frame_time(mc, b + 1) if b + 1 < 144 else mc.duration
        stats = {}
        err = smart_cut(
            mc, [(frame_time(mc, a), end)], str(TMP / "stats.mp4"),
            video_settings=VideoSettings(
                VideoExportMode.SMARTCUT, VideoExportQuality.LOSSLESS,
                speed="medium"),
            stats_out=stats)
        assert err is None, err
        if bucket is not None:
            assert stats[bucket] == n, (a, b, stats)
            for other in ("frames_recoded_start", "frames_recoded_end",
                          "frames_recoded_middle"):
                assert stats[other] == 0, (a, b, stats)
        else:
            assert stats["frames_recoded_start"] == 22, stats
            assert stats["frames_recoded_end"] == 6, stats
            assert stats["frames_recoded_whole"] == 0, stats
        mc.close()
    print("boundary recode stats OK")


def check_nal_parsing():
    from smartcut.nal_tools import get_h264_nal_unit_type, get_h265_nal_unit_type

    # 3-byte Annex B start codes must not be read as MP4 lengths
    pkt = b"\x00\x00\x01\x65\x88" + b"\x11" * 1000  # H.264 IDR
    assert get_h264_nal_unit_type(pkt) == 5
    pkt = b"\x00\x00\x01\x2a\x01" + b"\x11" * 1000  # H.265 CRA (21)
    assert get_h265_nal_unit_type(pkt) == 21
    # A genuine MP4 packet whose first NAL is 300 bytes starts with
    # 00 00 01 2c; the clean length walk must still be trusted.
    nal = b"\x65" + b"\x22" * 299  # IDR, 300 bytes
    pkt = len(nal).to_bytes(4, "big") + nal
    assert get_h264_nal_unit_type(pkt) == 5
    nal = b"\x26\x01" + b"\x22" * 298  # H.265 IDR_W_RADL (19), 300 bytes
    pkt = len(nal).to_bytes(4, "big") + nal
    assert get_h265_nal_unit_type(pkt) == 19
    print("NAL parsing OK")


def check_x265_filter():
    from smartcut.video_cutter import _filter_x265_params

    scraped = ("cpuid=0 frame-threads=4 pass=2 stats=x265.log "
               "open-gop=1 crf=20.0 qp=0 bitrate=0 vbv-maxrate=5000 "
               "vbv-bufsize=10000 lossless no-lossless keyint=250 "
               "scenecut=40 bframes=4")
    kept = _filter_x265_params(scraped)
    assert kept == ["cpuid=0", "frame-threads=4", "keyint=250",
                    "scenecut=40", "bframes=4"], kept
    print("x265 SEI filter OK")


def check_subtitle_cutter():
    from smartcut.misc_data import CutSegment
    from smartcut.track_cutters import SubtitleCutter

    def sub_packet(pts, payload=b"hi"):
        p = av.Packet(payload)
        p.pts = pts
        p.dts = pts
        p.time_base = Fraction(1, 1000)
        return p

    packets = [sub_packet(None), sub_packet(500), sub_packet(1500)]
    mc = SimpleNamespace(
        subtitle_tracks=[packets],
        av_container=SimpleNamespace(streams=SimpleNamespace(
            subtitles=[SimpleNamespace(time_base=Fraction(1, 1000))])))
    out_container = av.open(str(TMP / "sub-stub.mkv"), "w")
    out_stream = out_container.add_stream("srt")
    cutter = SubtitleCutter(mc, out_stream=out_stream, track_index=0)
    out = cutter.segment(CutSegment(
        require_recode=False, start_time=Fraction(0), end_time=Fraction(1)))
    assert len(out) == 1 and out[0].pts == 500, [p.pts for p in out]
    # The container's own packets are untouched (cloned, not mutated)
    assert packets[1].pts == 500
    assert packets[2].pts == 1500
    out_container.close()
    print("subtitle cutter OK")


def check_audio_negative_start():
    from smartcut.misc_data import CutSegment
    from smartcut.track_cutters import PassthruAudioCutter

    tb = Fraction(1, 48000)
    # Audio packets every 1024 samples starting at pts -2048, as in a
    # container whose start_time is negative.
    pts_list = list(range(-2048, 48000, 1024))
    out_container = av.open(str(TMP / "audio-stub.m4a"), "w")
    out_stream = out_container.add_stream("aac", rate=48000)
    packets = []
    for pts in pts_list:
        p = av.Packet(b"\x00" * 16)
        p.pts = pts
        p.dts = pts
        p.time_base = tb
        p.stream = out_stream
        packets.append(p)
    track = SimpleNamespace(
        av_stream=SimpleNamespace(time_base=tb),
        frame_times_pts=np.array(pts_list),
        packets=packets)
    mc = SimpleNamespace(audio_tracks=[track])
    cutter = PassthruAudioCutter(mc, out_stream, 0)
    # Two consecutive segments, both with start_time <= 0 (negative
    # container start). The second must not restart from packet 0.
    seg1 = CutSegment(require_recode=False,
                      start_time=Fraction(-2048, 48000),
                      end_time=Fraction(-1024, 48000))
    seg2 = CutSegment(require_recode=False,
                      start_time=Fraction(-1024, 48000),
                      end_time=Fraction(0))
    out1 = cutter.segment(seg1)
    out2 = cutter.segment(seg2)
    assert len(out1) == 1, len(out1)
    assert len(out2) == 1, len(out2)
    assert out2[0].pts > out1[0].pts, (out1[0].pts, out2[0].pts)
    out_container.close()
    print("audio negative-start OK")


def check_tff_scan():
    from losslesscutter.player import _tff_from_packet

    def extension(ext_id, tff=0):
        # 4-byte start code + ID nibble + 36 bits of payload; the
        # picture coding layout puts top_field_first at bit 15 of
        # the 36 (after f_code 16 + intra_dc 2 + structure 2).
        payload = (tff << 15) if ext_id == 8 else 0
        bits = (ext_id << 36) | payload
        return b"\x00\x00\x01\xb5" + bits.to_bytes(5, "big")

    pic = b"\x00\x00\x01\x00" + b"\x00" * 4
    # Coding extension first (the conformant order)
    assert _tff_from_packet(pic + extension(8, tff=1)) is True
    assert _tff_from_packet(pic + extension(8, tff=0)) is False
    # Quant matrix extension ahead of the coding extension
    assert _tff_from_packet(
        pic + extension(3) + extension(8, tff=1)) is True
    assert _tff_from_packet(pic + extension(3)) is None
    assert _tff_from_packet(b"\x00" * 16) is None
    print("top_field_first scan OK")


def check_multichannel_layout():
    from losslesscutter.audio_player import PcmDecoder

    assert H264.exists(), "missing fixture - run: python tools/make_test_media.py"
    decoder = PcmDecoder(str(H264), rate=48000, channels=6)
    total = sum(len(chunk) for chunk in decoder.read_chunks(0.0))
    decoder.close()
    # ~6 s of 48 kHz 6-channel s16; mono-in-6ch would give 1/6 of this
    expected = 6 * 48000 * 6 * 2
    assert abs(total - expected) < expected * 0.05, (total, expected)
    try:
        PcmDecoder(str(H264), rate=48000, channels=3)
        raise AssertionError("channels=3 should be rejected")
    except ValueError:
        pass
    print("multichannel layout OK")


def check_fullrange_vp9():
    from smartcut.media_container import MediaContainer
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.smart_cut import smart_cut
    from smartcut.video_cutter import VideoSettings
    from losslesscutter.segments import frame_time

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required to build the full-range fixture"
    src = TMP / "fullrange.webm"
    subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-f", "lavfi",
         "-i", "testsrc2=duration=2:size=320x240:rate=24",
         "-vf", "format=yuvj420p,setparams=range=full",
         "-c:v", "libvpx-vp9",
         "-pix_fmt", "yuvj420p", "-g", "24", "-b:v", "0", "-crf", "20",
         "-color_range", "pc", str(src)], check=True)
    mc = MediaContainer(str(src))
    # Full-range source (range 2 = JPEG). Depending on the ffmpeg
    # build the pixel format reads yuvj420p or yuv420p+range; the
    # export must succeed either way and keep the range flag.
    assert mc.video_stream.codec_context.color_range == 2, \
        mc.video_stream.codec_context.color_range
    out = TMP / "fullrange-out.webm"
    err = smart_cut(
        mc, [(frame_time(mc, 5), frame_time(mc, 40))],
        str(out),
        video_settings=VideoSettings(
            VideoExportMode.SMARTCUT, VideoExportQuality.LOSSLESS,
            speed="medium"))
    assert err is None, err
    mc.close()
    with av.open(str(out)) as c:
        vs = c.streams.video[0]
        assert vs.codec_context.color_range == 2, \
            vs.codec_context.color_range
    print("full-range VP9 export OK")


def check_zero_frame_file():
    import struct

    from losslesscutter.probe import probe_media

    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required to build the 0-frame fixture"
    assert H264.exists(), "missing fixture - run: python tools/make_test_media.py"
    # Faststart MP4 truncated right after moov: stream headers are
    # present, every sample is gone (a truncated download).
    faststart = TMP / "faststart.mp4"
    subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-i", str(H264), "-c", "copy",
         "-movflags", "+faststart", str(faststart)], check=True)
    data = faststart.read_bytes()
    pos = 0
    path = TMP / "no-frames.mp4"
    while pos + 8 <= len(data):
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        if data[pos + 4:pos + 8] == b"moov":
            path.write_bytes(data[:pos + size])
            break
        assert size > 0
        pos += size
    else:
        raise AssertionError("no moov box found in faststart fixture")
    try:
        probe_media(str(path))
        raise AssertionError("0-frame file should be rejected")
    except ValueError as exc:
        assert "No video frames" in str(exc), exc
    print("0-frame rejection OK")


def wait_loaded(app, win, path):
    if not Path(path).exists():
        raise AssertionError(
            f"missing test fixture {path} - "
            "run: python tools/make_test_media.py")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        app.processEvents()
        if win._load_thread is None and win.info is not None \
                and Path(win.info.path) == Path(path):
            return
        time.sleep(0.005)
    raise AssertionError(f"timed out loading {path}")


def check_gui(app):
    from _mpeg2_fixtures import write_mpeg2
    from losslesscutter.main_window import MainWindow
    import losslesscutter.update_check as update_check

    # Go-to validation on an interlaced file: "--5" used to crash
    # int() unhandled in the slot.
    fixture = TMP / "interlaced.mpg"
    write_mpeg2(str(fixture), seconds=1, interlaced=True, top_first=True)
    win = MainWindow()
    win.load_file(str(fixture))
    wait_loaded(app, win, fixture)
    assert win.player.is_interlaced
    for entry in ("--5", "+-1", "-5", "++3"):
        win.goto_edit.setText(entry)
        win._on_goto()  # must not raise
    win.goto_edit.setText("10")
    win._on_goto()
    assert win.current_frame == 5, win.current_frame
    print("go-to validation OK")

    # Closing while the update check is still fetching must return
    # at once and not abort (daemon thread, not a QThread child).
    real_fetch = update_check.fetch_latest
    real_already = update_check.already_checked_today
    real_mark = update_check.mark_checked_today
    update_check.fetch_latest = lambda timeout=5.0: (
        time.sleep(2), None)[1]
    update_check.already_checked_today = lambda settings, today: False
    update_check.mark_checked_today = lambda settings, today: None
    try:
        win.start_update_check()
        started = time.monotonic()
        win.close()
        app.processEvents()
        assert time.monotonic() - started < 1.5
    finally:
        update_check.fetch_latest = real_fetch
        update_check.already_checked_today = real_already
        update_check.mark_checked_today = real_mark
    print("update-check shutdown OK")


def main():
    check_progress_protocol()
    check_nal_parsing()
    check_x265_filter()
    check_subtitle_cutter()
    check_audio_negative_start()
    check_tff_scan()
    check_boundary_stats()
    check_multichannel_layout()
    check_fullrange_vp9()
    check_zero_frame_file()
    app = QApplication(sys.argv)
    check_gui(app)
    print("AUDIT FIXES TEST PASSED")


if __name__ == "__main__":
    main()
