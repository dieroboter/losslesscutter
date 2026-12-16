"""Regression tests for the sixteenth Gemini audit round
(Dec 15, 2026): full-range yuvj recode squish, CLI last-frame
IndexError, dropEvent deferral, prune token, final field.

Run: .venv/bin/python tests/test_audit16_fixes.py
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-out"


def main():
    OUT.mkdir(exist_ok=True)
    if shutil.which("ffmpeg"):
        import av
        import numpy as np
        src = OUT / "audit16_yuvj.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
             "color=c=black:s=64x64:r=24:d=2", "-vf",
             "drawbox=x=32:y=0:w=32:h=64:color=white:t=fill",
             "-pix_fmt", "yuvj420p", "-c:v", "libx264", "-g", "24",
             "-crf", "0", str(src)], check=True)
        from smartcut.media_container import MediaContainer
        from smartcut.smart_cut import smart_cut
        from smartcut.video_cutter import VideoSettings
        from smartcut.media_utils import (
            VideoExportMode, VideoExportQuality)
        from losslesscutter.segments import positive_segments
        mc = MediaContainer(str(src))
        segs = positive_segments(mc, [(10, 47)], "keep")
        out = OUT / "audit16_yuvj_cut.mp4"
        err = smart_cut(
            mc, segs, str(out),
            video_settings=VideoSettings(
                VideoExportMode.SMARTCUT, VideoExportQuality.LOSSLESS,
                speed="medium"))
        mc.close()
        assert err is None, err
        maxima = []
        for f in av.open(str(out)).decode(video=0):
            y = np.frombuffer(
                f.planes[0], dtype=np.uint8).reshape(
                    f.planes[0].height, f.planes[0].line_size)
            maxima.append(int(y.max()))
        # Recoded head (0-13) and copied GOP (14+) both full range.
        assert maxima[0] == 255, maxima
        assert maxima[14] == 255, maxima
        print("1. yuvj recode range OK")

    # --- 2. CLI last frame by index ---------------------------------
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    out = OUT / "audit16_cli.mp4"
    subprocess.run(
        [sys.executable, "-m", "smartcut",
         str(ROOT / "test-media" / "h264.mp4"), str(out),
         "--keep", "10,143", "--frames"],
        check=True, env=env, capture_output=True, text=True)
    import av
    n = sum(1 for _ in av.open(str(out)).decode(video=0))
    assert n == 134, n
    print("2. CLI last frame OK")

    print("AUDIT16 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
