"""Regression tests for the second Gemini audit round (lcanalysis2.md,
Dec 14, 2026): 2x deinterlace forward-jump freeze, 0-keyframe seek
crash, keep-to-end last-GOP recode when audio outlasts video, MPEG-2
recode packet duration rescaling, stale audio signals (play_id),
mute/volume sync on first Play, sub-0.1 s audio tail, typical frame
duration preference, subtitle pre-flight, stale plan text.

Run: .venv/bin/python tests/test_audit2_fixes.py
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


def wait_loaded(app, win, path):
    if not Path(path).exists():
        raise AssertionError(
            f"missing test fixture {path} - run "
            "python tools/make_test_media.py first")
    win.load_file(str(path))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        app.processEvents()
        if win._load_thread is None and win.info is not None \
                and Path(win.info.path) == Path(path):
            return
        time.sleep(0.01)
    raise AssertionError("file did not finish loading")


def main():
    OUT.mkdir(exist_ok=True)
    app = QApplication([])

    # --- 1. get_frame_2x forward jump does not decode the gap -----
    from _mpeg2_fixtures import write_mpeg2
    from smartcut.media_container import MediaContainer
    from losslesscutter.player import PreviewPlayer

    deint = OUT / "audit2_deint.mpg"
    write_mpeg2(deint, seconds=3, interlaced=True, top_first=True)
    mc = MediaContainer(str(deint))
    player = PreviewPlayer()
    player.open(str(deint), mc)
    for i in range(6):
        assert player.get_frame_2x(i, 0) is not None
        assert player.get_frame_2x(i, 1) is not None
    fetches = []
    real_fetch = player._fetch_frame

    def counting_fetch(index):
        fetches.append(index)
        return real_fetch(index)

    player._fetch_frame = counting_fetch
    img = player.get_frame_2x(70, 0)
    assert img is not None, "2x picture after forward jump missing"
    # Old behavior decoded frames 6..70 through bwdif (~65 fetches).
    assert len(fetches) < 10, \
        f"forward jump decoded the gap: {len(fetches)} fetches"
    print("1. 2x forward jump OK")
    player.close()
    mc.close()

    # --- 2. seek with 0 keyframes / target before first keyframe --
    mc = MediaContainer(str(H264))
    player = PreviewPlayer()
    player.open(str(H264), mc)
    saved = mc.video_keyframe_indices
    mc.video_keyframe_indices = []
    player._seek_to_keyframe(10)  # used to raise IndexError
    assert player._next_index == 0
    mc.video_keyframe_indices = [50]
    player._seek_to_keyframe(10)
    assert player._next_index == 0, \
        "target before first keyframe did not restart from beginning"
    mc.video_keyframe_indices = saved
    print("2. keyframe seek guards OK")
    player.close()
    mc.close()

    # --- 3. keep-to-end extends to container duration -------------
    from losslesscutter.segments import positive_segments

    stub = SimpleNamespace(
        video_frame_times=[Fraction(i, 24) for i in range(144)],
        start_time=Fraction(0),
        duration=Fraction(13, 2))  # audio 0.5 s past the video
    segs = positive_segments(stub, [(120, 143)], "keep")
    assert segs[0][1] == Fraction(13, 2), segs
    segs = positive_segments(stub, [(120, 130)], "keep")
    assert segs[0][1] == Fraction(131, 24), segs  # mid-file unchanged
    print("3. keep-to-end segment end OK (unit)")

    if shutil.which("ffmpeg"):
        long_audio = OUT / "audit2_longaudio.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error",
             "-f", "lavfi", "-i",
             "testsrc2=duration=6:size=320x240:rate=24",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=6.5",
             "-c:v", "libx264", "-g", "24", "-c:a", "aac",
             str(long_audio)], check=True)
        from smartcut.smart_cut import smart_cut
        from smartcut.media_utils import (VideoExportMode,
                                          VideoExportQuality)
        from smartcut.video_cutter import VideoSettings

        mc = MediaContainer(str(long_audio))
        n = len(mc.video_frame_times)
        segs = positive_segments(mc, [(120, n - 1)], "keep")
        stats = {}
        err = smart_cut(
            mc, segs, str(OUT / "audit2_longaudio_cut.mp4"),
            video_settings=VideoSettings(
                VideoExportMode.SMARTCUT, VideoExportQuality.LOSSLESS,
                speed="medium"),
            stats_out=stats)
        assert err is None, err
        assert stats["frames_recoded_approx"] == 0, stats
        mc.close()
        print("3. keep-to-end export copies last GOP OK")
    else:
        print("3. export check skipped (no ffmpeg)")

    # --- 4. MPEG-2 recode packet duration rescaling ---------------
    from smartcut.video_cutter import VideoCutter

    cutter = VideoCutter.__new__(VideoCutter)
    cutter.out_time_base = Fraction(1, 90000)
    pkt = SimpleNamespace(pts=25, dts=25, duration=1,
                          time_base=Fraction(1, 25))
    cutter._rescale_mpeg2_packets([pkt])
    assert pkt.pts == 90000 and pkt.dts == 90000, pkt
    assert pkt.duration == 3600, pkt  # was left at 1
    assert pkt.time_base == Fraction(1, 90000)
    pkt2 = SimpleNamespace(pts=None, dts=None, duration=0,
                           time_base=Fraction(1, 25))
    cutter._rescale_mpeg2_packets([pkt2])  # None guards, no crash
    print("4. mpeg2 packet rescale OK")

    # --- 8. typical frame duration beats a bogus stream rate ------
    cutter = VideoCutter.__new__(VideoCutter)
    cutter.out_stream = None
    cutter.out_time_base = Fraction(1, 1000)
    cutter.last_dts = -1
    cutter.typical_frame_duration = 36
    cutter.media_container = SimpleNamespace(video_stream=SimpleNamespace(
        average_rate=Fraction(1000), guessed_rate=Fraction(1000)))
    pkt = SimpleNamespace(stream=None, time_base=None, duration=0,
                          pts=100, dts=100)
    cutter._fix_packet_timestamps(pkt)
    assert pkt.duration == 36, pkt  # rate fallback would give 1
    print("8. typical duration preference OK")

    # --- 7. sub-0.1 s audio tail is not finished at processed=0 ---
    from PySide6.QtMultimedia import QAudio
    from losslesscutter.audio_player import AudioPlayer

    class FakeSink:
        def __init__(self, processed=0, free=0, bufsize=1 << 15):
            self._processed = processed
            self._free = free
            self._bufsize = bufsize

        def state(self):
            return QAudio.State.ActiveState

        def processedUSecs(self):
            return self._processed

        def bytesFree(self):
            return self._free

        def bufferSize(self):
            return self._bufsize

    def make_player(written, sink):
        p = AudioPlayer()
        p._eof = True
        p._pending = b""
        p._wrote_any = True
        p._written_bytes = written
        p._bytes_per_sec = 48000 * 2 * 2
        p._sink = sink
        return p

    tail_bytes = 48000 * 2 * 2 // 20  # 0.05 s
    assert not make_player(tail_bytes, FakeSink(processed=0)) \
        ._track_finished(), "tiny tail finished before playing"
    assert make_player(tail_bytes, FakeSink(processed=50_000)) \
        ._track_finished(), "tiny tail never finished"
    print("7. tiny audio tail OK")

    # --- 9. subtitle streams in the container pre-flight ----------
    if shutil.which("ffmpeg"):
        from losslesscutter.probe import output_container_error

        subs = OUT / "audit2_subs.mkv"
        srt = OUT / "audit2_subs.srt"
        srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error",
             "-f", "lavfi", "-i",
             "testsrc2=duration=2:size=320x240:rate=24",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
             "-i", str(srt),
             "-map", "0:v", "-map", "1:a", "-map", "2:s",
             "-c:v", "libx264", "-c:a", "aac", "-c:s", "srt",
             str(subs)], check=True)
        mc = MediaContainer(str(subs))
        assert output_container_error(mc, "out.mp4") is not None, \
            "srt subtitles into .mp4 passed pre-flight"
        assert output_container_error(mc, "out.mkv") is None
        mc.close()
        print("9. subtitle pre-flight OK")
    else:
        print("9. skipped (no ffmpeg)")

    # --- GUI: 5 play_id, 6 mute/volume sync, 10 stale plan text ---
    from losslesscutter.main_window import MainWindow

    win = MainWindow()
    win.show()
    app.processEvents()
    wait_loaded(app, win, H264)

    # 10. Clearing selections resets the status line.
    win.mark_in, win.mark_out = 10, 50
    win.add_selection()
    assert win.status_label.text().startswith("Plan:"), \
        win.status_label.text()
    win.clear_selections()
    assert win.status_label.text().startswith("No selections"), \
        win.status_label.text()
    print("10. stale plan text OK")

    # 5. Stale play_id signals are dropped.
    win._playing = True
    win._audio_mode = True
    win._audio_play_id = 5
    win._on_audio_finished(4)
    assert win._playing, "stale finished stopped the new run"
    frame_before = win.current_frame
    win._on_audio_position(4, 3.0)
    assert win.current_frame == frame_before, \
        "stale position moved the preview"
    win._on_audio_failed(4, "stale")
    assert win._audio_mode, "stale failed dropped audio mode"
    # At the last frame, a current finished stops playback (with
    # video remaining it hands off to silent timer playback
    # instead - audit round 6).
    win.current_frame = win.info.frame_count - 1
    win._on_audio_finished(5)
    assert not win._playing, "current finished did not stop playback"
    print("5. play_id stale-signal guard OK")

    # 6. Mute/volume set before first Play sync into the player.
    win.volume_slider.setValue(40)
    win.mute_btn.setChecked(True)
    captured = {}
    win._audio_volume_cmd.connect(
        lambda v: captured.__setitem__("volume", v))
    win._audio_mute_cmd.connect(
        lambda m: captured.__setitem__("muted", m))
    if win._setup_audio():
        assert captured.get("volume") == 0.4, captured
        assert captured.get("muted") is True, captured
        print("6. mute/volume sync OK")
    else:
        print("6. skipped (audio setup unavailable here)")
    win.close()

    print("AUDIT2 FIXES TEST PASSED")


if __name__ == "__main__":
    main()
