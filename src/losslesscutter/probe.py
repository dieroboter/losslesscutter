"""Media probing helpers shared by the GUI and tests."""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import av

from smartcut.media_container import MediaContainer


@dataclass
class MediaInfo:
    path: str
    codec: str
    width: int
    height: int
    fps: Fraction
    frame_count: int
    duration: Fraction
    keyframe_indices: list[int] = field(default_factory=list)
    video_bitrate: int | None = None
    has_audio: bool = False

    def frame_time(self, mc: MediaContainer, index: int) -> Fraction:
        """Presentation time of a frame in smartcut segment-time units
        (seconds relative to the container start time)."""
        return Fraction(mc.video_frame_times[index]) - Fraction(mc.start_time)


def estimate_video_bitrate(path: str, progress_cb=None) -> int | None:
    """Average video bitrate in bits/s: the stream's own value when the
    container stores one (MP4, MPEG-PS usually do); otherwise estimated
    from a sample of the first ~10 seconds of packets. MKV stores no
    per-stream bitrate, and measuring the whole file there meant reading
    every video packet once just for this number."""
    try:
        with av.open(path) as c:
            vs = next((s for s in c.streams if s.type == "video"), None)
            if vs is None:
                return None
            if vs.bit_rate:
                return int(vs.bit_rate)
            if vs.time_base is None:
                return None
            total = 0
            first_pts: int | None = None
            last_end: int | None = None
            count = 0
            for p in c.demux(vs):
                if p.pts is None:
                    continue
                if first_pts is None:
                    first_pts = p.pts
                total += p.size
                count += 1
                if (progress_cb is not None and count % 1024 == 0
                        and progress_cb(None) is False):
                    raise InterruptedError("load cancelled by caller")
                end = p.pts + (p.duration or 0)
                last_end = end if last_end is None else max(last_end, end)
                span = float((last_end - first_pts) * vs.time_base)
                if span >= 10.0 or count >= 20000:
                    break
            if first_pts is None or last_end is None:
                return None
            dur = float((last_end - first_pts) * vs.time_base)
            return int(total * 8 / dur) if dur > 0 else None
    except InterruptedError:
        raise
    except Exception:
        return None


def effective_fps(declared, frame_count: int,
                  duration: Fraction) -> Fraction:
    """The frame rate frame/time conversions should use. Some files
    declare no real rate - one real-world MP4 declares nothing, and
    the guessed rate falls back to its 1/1000 stream time base, making
    the file look like 1000 fps when its true rate is 28 (frame
    stepping and Go to then multiply by 1000 and clamp to the ends).
    Trust the declared rate only when it roughly agrees with the
    actual frame count over the duration; otherwise use that."""
    if frame_count <= 0 or duration <= 0:
        return Fraction(declared) if declared else Fraction(25, 1)
    actual = Fraction(frame_count, 1) / duration
    if not declared:
        return actual
    ratio = Fraction(declared) / actual
    return Fraction(declared) if Fraction(1, 2) <= ratio <= 2 else actual


def output_container_error(mc: MediaContainer, out_path: str) -> str | None:
    """Dry-run the output stream creation an export would perform, in a
    throwaway file with the same extension. Some containers cannot hold
    a source's streams at all (VP8 video has no MP4 tag, AAC audio has
    no WebM tag), and the engine only finds out when it creates the
    output streams - surfacing that here lets the GUI refuse up front
    with a usable message. Returns the raw error text, or None when
    the container accepts every stream."""
    suffix = Path(out_path).suffix
    if not suffix:
        # FFmpeg cannot infer an output format from an
        # extensionless path; refuse here instead of letting the
        # export die inside av.open.
        return ("Output file must have a format extension "
                "(for example .mp4 or .mkv).")
    fd, tmp = tempfile.mkstemp(prefix="lc-probe-", suffix=suffix)
    os.close(fd)
    try:
        # Mirror the engine's own stream setup, not a bare template
        # copy: AV1 streams decode via libdav1d (decoder-only), so
        # add_stream_from_template raised UnknownCodecError and
        # every AV1 export was refused here, while the engine maps
        # it to libaom-av1. Same for truncated avcC repair and
        # MPEG-TS codec tags.
        from smartcut.media_utils import (
            VideoExportMode, VideoExportQuality,
        )
        from smartcut.track_cutters import (
            create_audio_output_stream, create_subtitle_output_stream,
        )
        from smartcut.video_cutter import (
            VideoSettings, _normalize_output_codec_tag,
            create_video_output_stream, setup_remux_bitstream_filter,
        )
        with av.open(tmp, "w") as out:
            if mc.video_stream is not None:
                setup = create_video_output_stream(
                    mc, out, VideoSettings(
                        VideoExportMode.SMARTCUT,
                        VideoExportQuality.LOSSLESS))
                # Same bitstream-filter/extradata transform the
                # engine applies; without it start_encoding sees
                # avcC extradata and falsely refuses Annex B
                # containers (.mpg) that export fine.
                setup_remux_bitstream_filter(
                    mc, mc.video_stream, setup.out_stream)
                _normalize_output_codec_tag(
                    setup.out_stream, out, mc.video_stream)
            for i in range(len(mc.audio_tracks)):
                create_audio_output_stream(mc, out, i)
            # Subtitles are copied through too; without this check an
            # incompatible subtitle codec (srt/ass/pgs into .mp4)
            # passed pre-flight and failed mid-export instead of
            # triggering the save-as-.mkv warning.
            for i in range(len(mc.subtitle_tracks)):
                create_subtitle_output_stream(mc, out, i)
            # Exercise header validation too: several muxers defer
            # codec-tag/extradata checks to avformat_write_header,
            # which stream creation alone never reaches.
            out.start_encoding()
        return None
    except Exception as exc:
        return str(exc)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _estimate_or_close(mc, path, progress_cb):
    try:
        return estimate_video_bitrate(path, progress_cb)
    except InterruptedError:
        mc.close()
        raise


def probe_media(path: str, progress_cb=None) -> tuple[MediaInfo, MediaContainer]:
    mc = MediaContainer(path, progress_cb=progress_cb)
    if mc.video_stream is None:
        mc.close()
        raise ValueError("No video stream found in this file.")
    vs = mc.video_stream
    frame_count = int(len(mc.video_frame_times))
    if frame_count <= 0:
        # Stream header but no frames (truncated file): the window
        # would clamp show_frame(0) to frame -1 and crash.
        mc.close()
        raise ValueError("No video frames found in this file.")
    duration = Fraction(mc.duration)
    fps = effective_fps(vs.average_rate or vs.guessed_rate,
                        frame_count, duration)
    info = MediaInfo(
        path=path,
        codec=vs.codec_context.name,
        width=vs.codec_context.width,
        height=vs.codec_context.height,
        fps=fps,
        frame_count=frame_count,
        duration=duration,
        keyframe_indices=list(mc.video_keyframe_indices),
        video_bitrate=_estimate_or_close(mc, path, progress_cb),
        has_audio=len(mc.audio_tracks) > 0,
    )
    return info, mc
