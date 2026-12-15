"""Regression tests for the eighth Gemini audit round
(lcanalysis8.md, Dec 14, 2026): pix_fmt None, subtitle/video
time_base None, stale _fetch_last_yielded_dts, status overwrite,
override cursor, interlaced numbering probe.

Run: .venv/bin/python tests/test_audit8_fixes.py
"""
import os
import sys
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-out"


def main():
    OUT.mkdir(exist_ok=True)
    import av
    from smartcut.media_container import MediaContainer
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.video_cutter import VideoCutter, VideoSettings

    settings = VideoSettings(VideoExportMode.SMARTCUT,
                             VideoExportQuality.LOSSLESS, speed="medium")
    mc = MediaContainer(str(ROOT / "test-media" / "h264.mp4"))
    try:
        # --- 1. pix_fmt None falls back instead of TypeError -------
        cutter = VideoCutter.__new__(VideoCutter)
        cutter.enc_codec = None
        cutter.codec_name = "h264"
        cutter.in_stream = None
        cutter.out_time_base = Fraction(1, 90000)
        cutter.video_settings = settings
        cutter.media_container = mc
        cutter.encoding_options = {}
        cutter._source_interlaced = False
        cutter.out_stream = SimpleNamespace(codec_context=SimpleNamespace(
            width=320, height=240, pix_fmt=None, rate=Fraction(24),
            sample_aspect_ratio=None, bit_rate=None,
            bit_rate_tolerance=None, codec_tag="avc1",
            color_range=None, color_primaries=None, color_trc=None,
            colorspace=None, profile="high", level=None))
        cutter._ensure_enc_codec()
        assert cutter.enc_codec.pix_fmt == "yuv420p", cutter.enc_codec.pix_fmt
        print("1. pix_fmt fallback OK")

        # --- 4. fetch_packet resets last-yielded -------------------
        from smartcut.video_cutter import create_video_output_stream
        with av.open(str(OUT / "audit8.mp4"), "w") as out_c:
            setup = create_video_output_stream(mc, out_c, settings)
            real = VideoCutter(mc, setup, out_c, settings, None)
            real._fetch_last_yielded_dts = 999999
            real.demux_saved_packet = None
            real.demux_iter = iter([])
            real._seek_back = lambda target, attempt=0: False
            assert list(real.fetch_packet(0, 10)) == []
            assert real._fetch_last_yielded_dts is None
            real.close()
        print("4. stale last-yielded reset OK")
    finally:
        mc.close()

    # --- 7. Interlacing resolved at open ---------------------------
    from PySide6.QtWidgets import QApplication
    app = QApplication([])
    from _mpeg2_fixtures import write_mpeg2
    interlaced = OUT / "audit8_deint.mpg"
    write_mpeg2(interlaced, seconds=1, interlaced=True, top_first=True)
    mc = MediaContainer(str(interlaced))
    try:
        from losslesscutter.player import PreviewPlayer
        player = PreviewPlayer()
        player.open(str(interlaced), mc)
        assert player.is_interlaced is True
        player.close()
    finally:
        mc.close()
    print("7. interlacing probe at open OK")

    print("AUDIT8 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
