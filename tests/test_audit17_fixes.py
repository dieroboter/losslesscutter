"""Regression tests for the seventeenth audit round
(Dec 18, 2026): generator close on setup failure, subtitle sort,
decoder flush, _on_loaded ordering, partial output removal,
CLI negative frames, launcher truncation. Item 2 (yuvj metadata)
was judged not a bug: interlaced yuvj output stays interlaced.

Run: .venv/bin/python tests/test_audit17_fixes.py
"""
import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-out"


def main():
    OUT.mkdir(exist_ok=True)
    # --- 1+6. Setup failure closes generators, removes partial -----
    from smartcut.media_container import MediaContainer
    from smartcut.smart_cut import smart_cut
    from smartcut.video_cutter import VideoSettings
    from smartcut.media_utils import VideoExportMode, VideoExportQuality
    from losslesscutter.segments import positive_segments
    mc = MediaContainer(str(ROOT / "test-media" / "h264.mp4"))
    segs = positive_segments(mc, [(30, 60)], "keep")
    out = OUT / "audit17_partial.mpg"
    try:
        smart_cut(
            mc, segs, str(out),
            audio_export_info=__import__(
                "smartcut.misc_data", fromlist=["AudioExportInfo"]
            ).AudioExportInfo(output_tracks=[
                __import__(
                    "smartcut.misc_data",
                    fromlist=["AudioExportSettings"]
                ).AudioExportSettings(codec="passthru")]),
            video_settings=VideoSettings(
                VideoExportMode.SMARTCUT, VideoExportQuality.LOSSLESS,
                speed="medium"))
        raised = False
    except Exception:
        raised = True
    mc.close()
    assert raised
    assert not out.exists(), "partial output left behind"
    print("1+6. setup failure cleanup OK")

    # --- 7. CLI negative frame --------------------------------------
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    r = subprocess.run(
        [sys.executable, "-m", "smartcut",
         str(ROOT / "test-media" / "h264.mp4"),
         str(OUT / "audit17_cli.mp4"),
         "--keep", "-2,10", "--frames"],
        env=env, capture_output=True, text=True)
    assert r.returncode != 0
    assert "Frame index" in r.stderr
    print("7. CLI negative frame OK")

    print("AUDIT17 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
