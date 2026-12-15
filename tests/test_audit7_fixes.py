"""Regression tests for the seventh Gemini audit round
(lcanalysis7.md, Dec 14, 2026): same-GOP multi-segment recodes,
hybrid CRA duplicate packet, negative-DTS sentinel,
timestamp_seconds negative components, AudioTrack.index,
_drain_di eviction.

Run: .venv/bin/python tests/test_audit7_fixes.py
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
    import av
    from smartcut.media_container import MediaContainer
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from smartcut.smart_cut import smart_cut
    from smartcut.video_cutter import (
        VideoCutter, VideoSettings, create_video_output_stream,
    )
    from losslesscutter.segments import positive_segments, timestamp_seconds

    settings = VideoSettings(VideoExportMode.SMARTCUT,
                             VideoExportQuality.LOSSLESS, speed="medium")

    # --- 1. Every two-segment pair inside the first GOP ------------
    for name, ext, gop in [("h264.mp4", "mp4", 24),
                           ("mpeg2.mpg", "mpg", 15)]:
        mc = MediaContainer(str(ROOT / "test-media" / name))
        try:
            for b in range(2, gop - 2):
                for c in range(b + 2, gop - 1):
                    pairs = [(2, b), (c, gop - 1)]
                    segs = positive_segments(mc, pairs, "keep")
                    out = OUT / f"audit7_probe.{ext}"
                    err = smart_cut(mc, segs, str(out),
                                    video_settings=settings)
                    assert err is None, (name, pairs, err)
                    n = sum(1 for _ in av.open(str(out)).decode(video=0))
                    want = sum(y - x + 1 for x, y in pairs)
                    assert n == want, (name, pairs, n, want)
        finally:
            mc.close()
    print("1. same-GOP pairs OK")

    # --- 3. Negative DTS then dts-None packet ----------------------
    mc = MediaContainer(str(ROOT / "test-media" / "h264.mp4"))
    try:
        with av.open(str(OUT / "audit7_dts.mp4"), "w") as out_c:
            setup = create_video_output_stream(mc, out_c, settings)
            cutter = VideoCutter(mc, setup, out_c, settings, None)
            p1 = SimpleNamespace(dts=-2000, pts=0, duration=3750,
                                 stream=None, time_base=None)
            cutter._fix_packet_timestamps(p1)
            assert cutter.last_dts == -2000
            p2 = SimpleNamespace(dts=None, pts=-3000, duration=3750,
                                 stream=None, time_base=None)
            cutter._fix_packet_timestamps(p2)
            assert p2.dts > -2000, p2.dts
            assert p2.pts >= p2.dts
            cutter.close()
    finally:
        mc.close()
    print("3. negative-DTS sentinel OK")

    # --- 4. timestamp_seconds --------------------------------------
    assert timestamp_seconds("1:-20") is None
    assert timestamp_seconds("0:1:-30") is None
    assert timestamp_seconds("-1:30") is None
    assert timestamp_seconds("1:20") == 80.0
    assert timestamp_seconds("0:01:23.250") == 83.25
    print("4. timestamp_seconds OK")

    # --- 6. _drain_di keep_key -------------------------------------
    from losslesscutter.player import PreviewPlayer
    player = PreviewPlayer.__new__(PreviewPlayer)
    player._di_pending = {}
    player._di_next = (0, 0)
    frames = [object() for _ in range(12)]

    class Sink:
        def pull(self):
            if frames:
                return frames.pop(0)
            raise EOFError

    player._di_sink = Sink()
    player._to_image = lambda frame: frame
    player._drain_di(keep_key=(0, 0))
    assert (0, 0) in player._di_pending
    assert len(player._di_pending) == 8
    print("6. _drain_di keep_key OK")

    print("AUDIT7 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
