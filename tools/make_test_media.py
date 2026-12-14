#!/usr/bin/env python3
"""Generate the synthetic test media used by tests/ into test-media/.

Cross-platform counterpart of make_test_media.sh: uses PyAV (already a
project dependency) instead of a system ffmpeg, so it runs anywhere the
app runs. Every file is 320x240 with a moving pattern and a 440 Hz sine
audio track, 6 seconds. The fixtures are binary, so they are not kept in
git; run this once after cloning:

    python tools/make_test_media.py
"""
from fractions import Fraction
from pathlib import Path

import av
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "test-media"
W, H = 320, 240
SECONDS = 6

# (filename, video codec, fps, gop, video bitrate or None,
#  audio codec, audio sample rate)
FIXTURES = [
    ("h264.mp4", "libx264", 24, 24, None, "aac", 44100),
    ("h264long.mp4", "libx264", 24, 300, None, "aac", 44100),
    ("hevc.mp4", "libx265", 24, 24, None, "aac", 44100),
    ("mpeg2.mpg", "mpeg2video", 25, 15, None, "mp2", 44100),
    ("vp9.webm", "libvpx-vp9", 24, 24, 400_000, "libopus", 48000),
    ("vp8.webm", "libvpx", 24, 24, 400_000, "libopus", 48000),
    ("av1.mp4", "libsvtav1", 24, 24, None, "aac", 44100),
    ("mpeg4.avi", "mpeg4", 24, 24, None, "libmp3lame", 44100),
]


def make_frame(index: int, fps: int) -> av.VideoFrame:
    """One 320x240 frame: gradient, a moving box, and a binary frame
    counter along the bottom, so every frame differs from its neighbours."""
    xs = np.linspace(0, 255, W, dtype=np.float32)
    ys = np.linspace(0, 255, H, dtype=np.float32)
    r = np.tile(xs, (H, 1))
    g = np.tile(ys[:, None], (1, W))
    b = (r + g) / 2
    img = np.stack([r, g, b], axis=-1).astype(np.uint8)
    bx = (index * 7) % (W - 60)
    by = (index * 5) % (H - 60)
    img[by:by + 50, bx:bx + 50] = (255, 255, 255)
    img[by + 5:by + 45, bx + 5:bx + 45] = (0, 0, 0)
    for bit in range(12):
        x0 = 8 + bit * 24
        img[H - 24:H - 4, x0:x0 + 18] = \
            (255, 255, 0) if (index >> bit) & 1 else (40, 40, 40)
    frame = av.VideoFrame.from_ndarray(img, format="rgb24")
    frame = frame.reformat(format="yuv420p")
    frame.pts = index
    frame.time_base = Fraction(1, fps)
    return frame


def sine_chunks(rate: int, chunk: int):
    """Yield (pts_in_samples, s16 mono samples) for SECONDS of 440 Hz."""
    total = rate * SECONDS
    t = np.arange(total, dtype=np.float64) / rate
    samples = (0.5 * 32767 * np.sin(2 * np.pi * 440 * t)).astype(np.int16)
    for start in range(0, total, chunk):
        yield start, samples[start:start + chunk]


def write_fixture(name, vcodec, fps, gop, vbitrate, acodec, arate):
    path = OUT / name
    container = av.open(str(path), "w")

    vstream = container.add_stream(vcodec, rate=fps)
    vstream.width = W
    vstream.height = H
    vstream.pix_fmt = "yuv420p"
    vstream.gop_size = gop
    if vbitrate:
        vstream.bit_rate = vbitrate
    if vcodec == "libx265":
        vstream.options = {"x265-params": "log-level=none"}

    astream = container.add_stream(acodec, rate=arate)
    astream.layout = "mono"

    # Audio encoder frame size; fall back to 1024 for codecs that do not
    # declare one (the encoder buffers partial frames itself).
    chunk = astream.codec_context.frame_size or 1024
    audio = sine_chunks(arate, chunk)
    next_audio = next(audio, None)

    def encode_audio_until(seconds: float) -> None:
        nonlocal next_audio
        while next_audio is not None and next_audio[0] / arate < seconds:
            pts, samples = next_audio
            frame = av.AudioFrame.from_ndarray(
                samples.reshape(1, -1), format="s16", layout="mono")
            frame.sample_rate = arate
            frame.pts = pts
            frame.time_base = Fraction(1, arate)
            for packet in astream.encode(frame):
                container.mux(packet)
            next_audio = next(audio, None)

    for index in range(fps * SECONDS):
        encode_audio_until((index + 1) / fps)
        for packet in vstream.encode(make_frame(index, fps)):
            container.mux(packet)
    encode_audio_until(SECONDS + 1)
    for packet in astream.encode(None):
        container.mux(packet)
    for packet in vstream.encode(None):
        container.mux(packet)
    container.close()
    print(f"wrote {path.name} ({path.stat().st_size} bytes)")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for fixture in FIXTURES:
        write_fixture(*fixture)
    print(f"test media written to {OUT}")


if __name__ == "__main__":
    main()
