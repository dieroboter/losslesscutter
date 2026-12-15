"""Regression tests for the tenth Gemini audit round
(lcanalysis10.md, Dec 14, 2026): encoder profile allowlists,
RASL GOP0 remux, PcmDecoder time_base, double decode on switch,
track-cutter clamp step, avcC bounds.

Run: .venv/bin/python tests/test_audit10_fixes.py
"""
import os
import sys
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-out"


def main():
    OUT.mkdir(exist_ok=True)
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.track_cutters import _clamp_step
    from smartcut.video_cutter import (
        VideoCutter, VideoSettings, _h264_extradata_param_sets,
    )

    settings = VideoSettings(VideoExportMode.SMARTCUT,
                             VideoExportQuality.LOSSLESS, speed="medium")

    # --- 1. Profile allowlists -------------------------------------
    def profile_option(codec, profile):
        cutter = VideoCutter.__new__(VideoCutter)
        cutter.codec_name = codec
        cutter.video_settings = settings
        cutter.out_stream = SimpleNamespace(
            codec_context=SimpleNamespace(profile=profile))
        cutter.in_stream = SimpleNamespace(
            codec_context=SimpleNamespace(extradata=None))
        cutter.log_level = None
        cutter.init_encoder()
        return cutter.encoding_options.get("profile")

    assert profile_option("mpeg2video", "High 1440") is None
    assert profile_option("mpeg2video", "High") == "high"
    assert profile_option("mpeg2video", "Main") == "main"
    assert profile_option("mpeg4", "Advanced Simple Profile") is None
    assert profile_option("mpeg4", "Main Profile") is None
    assert profile_option("hevc", "Main 10") == "main10"
    assert profile_option("hevc", "Main Still Picture") is None
    print("1. profile allowlists OK")

    # --- 5. Clamp step ----------------------------------------------
    out_stream = SimpleNamespace(time_base=Fraction(1, 1000))
    assert _clamp_step(out_stream, Fraction(1, 44100)) == 45
    assert _clamp_step(out_stream, Fraction(1, 1000)) == 1
    assert _clamp_step(SimpleNamespace(time_base=None),
                       Fraction(1, 44100)) == 1
    print("5. clamp step OK")

    # --- 6. avcC bounds ---------------------------------------------
    sps = bytes([0x67, 0x64, 0x00, 0x20]) + b"\x00" * 10
    pps = bytes([0x68, 0xEE])
    good = (bytes([1, 0x64, 0, 0x20, 0xFF, 0xE1])
            + len(sps).to_bytes(2, "big") + sps
            + bytes([1]) + len(pps).to_bytes(2, "big") + pps)
    got_sps, got_pps = _h264_extradata_param_sets(good)
    assert got_sps == [sps] and got_pps == [pps]
    truncated = good[:10]  # mid-SPS
    assert _h264_extradata_param_sets(truncated) == ([], [])
    print("6. avcC bounds OK")

    print("AUDIT10 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
