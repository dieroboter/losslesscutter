import os
from collections.abc import Callable
from fractions import Fraction
from typing import Protocol, TypeAlias

import av
import numpy as np
from av.container.output import OutputContainer
from av.packet import Packet

from smartcut.media_container import MediaContainer
from smartcut.media_utils import VideoExportMode
from smartcut.misc_data import AudioExportInfo, CutSegment
from smartcut.track_cutters import (
    PassthruAudioCutter,
    SubtitleCutter,
    create_audio_output_stream,
    create_subtitle_output_stream,
)
from smartcut.video_cutter import (
    VideoCutter,
    VideoSettings,
    create_video_output_stream,
)

__version__ = "1.7"


class ProgressCallback(Protocol):
    """Protocol for progress callback objects."""
    def emit(self, value: int) -> None:
        """Emit progress update."""
        ...


class StreamGenerator(Protocol):
    """Protocol for stream generators that produce packets for output."""
    def segment(self, cut_segment: CutSegment) -> list[Packet]: ...
    def finish(self) -> list[Packet]: ...


StreamGeneratorFactory: TypeAlias = Callable[[OutputContainer], StreamGenerator]


class CancelObject:
    cancelled: bool = False


def segment_frame_count(media_container: MediaContainer, c: CutSegment,
                        fps: Fraction) -> int:
    """Actual video frames in [c.start_time, c.end_time).

    Duration x fps overcounts when audio outlasts video (the final
    segment's end extends to the container duration) and drifts on
    VFR; counting frame times is exact.
    """
    times = getattr(media_container, "video_frame_times", None)
    if times is not None and len(times) > 0:
        lo = int(np.searchsorted(times, c.start_time, side="left"))
        hi = int(np.searchsorted(times, c.end_time, side="left"))
        return max(0, hi - lo)
    return round((c.end_time - c.start_time) * fps) if fps else 0


def make_adjusted_segment_times(positive_segments: list[tuple[Fraction, Fraction]], media_container: MediaContainer) -> list[tuple[Fraction, Fraction]]:
    adjusted_segment_times = []
    EPSILON = Fraction(1, 1_000_000)
    for (s, e) in positive_segments:
        if s <= EPSILON:
            s = -10
        if e >= media_container.duration - EPSILON:
            e = media_container.duration + 10
        adjusted_segment_times.append((s + media_container.start_time, e + media_container.start_time))
    return adjusted_segment_times

def make_cut_segments(media_container: MediaContainer,
        positive_segments: list[tuple[Fraction, Fraction]],
        keyframe_mode: bool = False
        ) -> list[CutSegment]:
    cut_segments = []
    if media_container.video_stream is None:
        first_audio_track = media_container.audio_tracks[0]
        min_time = first_audio_track.frame_times[0]
        max_time = first_audio_track.frame_times[-1] + Fraction(1,10000)
        for p in positive_segments:
            s = max(p[0], min_time)
            e = min(p[1], max_time)
            while s + 20 < e:
                cut_segments.append(CutSegment(False, s, s + 19))
                s += 19
            cut_segments.append(CutSegment(False, s, e))
        return cut_segments

    source_cutpoints = [*media_container.gop_start_times_pts_s, media_container.start_time + media_container.duration + Fraction(1,10000)]
    p = 0
    for gop_idx, (i, o, i_dts, o_dts) in enumerate(zip(source_cutpoints[:-1], source_cutpoints[1:], media_container.gop_start_times_dts, media_container.gop_end_times_dts)):
        while p < len(positive_segments) and positive_segments[p][1] <= i:
            p += 1

        # Three cases: no overlap, complete overlap, and partial overlap
        if p == len(positive_segments) or o <= positive_segments[p][0]:
            pass
        elif keyframe_mode or (i >= positive_segments[p][0] and o <= positive_segments[p][1]):
            # A keep range that starts exactly at an open GOP's span
            # start cannot copy that GOP: its leading pictures are
            # presented first but reference the previous GOP, which
            # is not in the output, so decoders silently drop them
            # and the cut lands that many frames late. Recode the
            # segment instead - the recode path primes the decoder
            # from the previous GOP and reproduces them exactly.
            recode = (not keyframe_mode
                      and i == positive_segments[p][0]
                      and gop_idx < len(media_container.gop_has_leading_pictures)
                      and media_container.gop_has_leading_pictures[gop_idx])
            cut_segments.append(CutSegment(recode, i, o, i_dts, o_dts, gop_idx))
        else:
            if i > positive_segments[p][0]:
                cut_segments.append(CutSegment(True, i, positive_segments[p][1], i_dts, o_dts, gop_idx))
                p += 1
            while p < len(positive_segments) and positive_segments[p][1] < o:
                cut_segments.append(CutSegment(True, positive_segments[p][0], positive_segments[p][1], i_dts, o_dts, gop_idx))
                p += 1
            if p < len(positive_segments) and positive_segments[p][0] < o:
                cut_segments.append(CutSegment(True, positive_segments[p][0], o, i_dts, o_dts, gop_idx))

    return cut_segments


def smart_cut(media_container: MediaContainer, positive_segments: list[tuple[Fraction, Fraction]],
              out_path: str, audio_export_info: AudioExportInfo | None = None, log_level: str | None = None, progress: ProgressCallback | None = None,
              video_settings: VideoSettings | None = None, segment_mode: bool = False, cancel_object: CancelObject | None = None,
              external_generator_factories: list[StreamGeneratorFactory] | None = None,
              stats_out: dict | None = None) -> Exception | None:
    if video_settings is None:
        video_settings = VideoSettings(VideoExportMode.SMARTCUT, VideoExportQuality.NORMAL)

    if not positive_segments:
        return ValueError("No segments to export.")

    adjusted_segment_times = make_adjusted_segment_times(positive_segments, media_container)
    cut_segments = make_cut_segments(media_container, adjusted_segment_times, video_settings.mode == VideoExportMode.KEYFRAMES)
    if not cut_segments:
        return ValueError("No segments to export.")

    if video_settings.mode == VideoExportMode.RECODE:
        for c in cut_segments:
            c.require_recode = True

    if stats_out is not None:
        # LosslessCutter: report how much of the output was recoded vs copied,
        # so the UI can prove the cut stayed smart (only cut-point bits recoded).
        try:
            fps = Fraction(0)
            if media_container.video_stream is not None:
                fps = media_container.video_stream.average_rate or media_container.video_stream.guessed_rate or Fraction(0)
                # Some files declare no real rate and the guessed rate
                # is just the stream time base (a "1000 fps" MP4 whose
                # true rate is 28); every estimate below would then be
                # garbage. When the declared rate wildly disagrees with
                # the actual frame count over the duration, use that.
                try:
                    n_frames = len(media_container.video_frame_times)
                    duration = Fraction(media_container.duration)
                    if fps and n_frames > 0 and duration > 0:
                        actual = Fraction(n_frames, 1) / duration
                        if not (Fraction(1, 2) <= fps / actual <= 2):
                            fps = actual
                except Exception:
                    pass
            recode_segments = [c for c in cut_segments if c.require_recode]
            stats_out['segments_total'] = len(cut_segments)
            stats_out['segments_recoded'] = len(recode_segments)
            # Split of recoded frames: beginning of the output, end of the
            # output, and internal cut points in between. A segment that
            # spans the whole output (kept range inside a single GOP) goes
            # to its own bucket - counting it as both beginning and end
            # would double-report the same frames.
            # Compare against the planned segments' own boundaries, not
            # the adjusted keep times: make_adjusted_segment_times
            # replaces a keep touching frame 0 / the last frame with
            # -10 / duration+10 sentinels, which no cut segment ever
            # equals, so boundary recodes were miscounted as middle/end.
            first_start = cut_segments[0].start_time if cut_segments else None
            last_end = cut_segments[-1].end_time if cut_segments else None
            start_frames = end_frames = middle_frames = whole_frames = 0
            for c in recode_segments:
                n = segment_frame_count(media_container, c, fps)
                at_start = first_start is not None and c.start_time == first_start
                at_end = last_end is not None and c.end_time == last_end
                if at_start and at_end:
                    whole_frames += n
                elif at_start:
                    start_frames += n
                elif at_end:
                    end_frames += n
                else:
                    middle_frames += n
            stats_out['frames_recoded_start'] = start_frames
            stats_out['frames_recoded_end'] = end_frames
            stats_out['frames_recoded_middle'] = middle_frames
            stats_out['frames_recoded_whole'] = whole_frames
            stats_out['frames_recoded_approx'] = (
                start_frames + end_frames + middle_frames + whole_frames)
            stats_out['frames_kept_approx'] = sum(
                segment_frame_count(media_container, c, fps)
                for c in cut_segments)
            stats_out['frames_total'] = int(len(media_container.video_frame_times)) if media_container.video_stream is not None else 0
        except Exception:
            pass

    if segment_mode:
        output_files = []
        padding = len(str(len(adjusted_segment_times)))
        for i, s in enumerate(adjusted_segment_times):
            segment_index = str(i + 1).zfill(padding)  # Zero-pad the segment index
            if "#" in out_path:
                pound_index = out_path.rfind("#")
                output_file = out_path[:pound_index] + segment_index + out_path[pound_index + 1:]
            else:
                # Insert the segment index right before the last '.'
                dot_index = out_path.rfind(".")
                output_file = out_path[:dot_index] + segment_index + out_path[dot_index:] if dot_index != -1 else f"{out_path}{segment_index}"

            output_files.append((output_file, s))

    else:
        output_files = [(out_path, adjusted_segment_times[-1])]
    previously_done_segments = 0
    for output_path_segment in output_files:
        if cancel_object is not None and cancel_object.cancelled:
            break
        opened = False
        completed = False
        try:
            with av.open(output_path_segment[0], 'w') as output_av_container:
                opened = True
                output_av_container.metadata['ENCODED_BY'] = f'LosslessCutter (smartcut {__version__})'

                include_video = True
                if output_av_container.format.name in ['ogg', 'mp3', 'm4a', 'ipod', 'flac', 'wav']: #ipod is the real name for m4a, I guess
                    include_video = False

                # Preserve container attachments (e.g., MKV attachments) when supported by the output format
                container_name = (output_av_container.format.name or "").lower()
                supports_attachments = any(x in container_name for x in ("matroska", "webm"))

                if supports_attachments:
                    # Copy attachment streams from the primary input container
                    for in_stream in media_container.av_container.streams:
                        if getattr(in_stream, "type", None) != "attachment":
                            continue

                        output_av_container.add_stream_from_template(in_stream)

                generators = []
                try:
                    if media_container.video_stream is not None and include_video:
                        video_stream_setup = create_video_output_stream(media_container, output_av_container, video_settings)
                        generators.append(VideoCutter(media_container, video_stream_setup, output_av_container, video_settings, log_level, cancel_object=cancel_object))

                    if external_generator_factories:
                        for factory in external_generator_factories:
                            generators.append(factory(output_av_container))

                    if audio_export_info is not None:
                        for track_i, track_export_settings in enumerate(audio_export_info.output_tracks):
                            if track_export_settings is not None and track_export_settings.codec == 'passthru':
                                audio_out_stream = create_audio_output_stream(media_container, output_av_container, track_i)
                                generators.append(PassthruAudioCutter(media_container, audio_out_stream, track_i))

                    for sub_track_i in range(len(media_container.subtitle_tracks)):
                        subtitle_out_stream = create_subtitle_output_stream(media_container, output_av_container, sub_track_i)
                        generators.append(SubtitleCutter(media_container, subtitle_out_stream, sub_track_i))

                    output_av_container.start_encoding()
                    if progress is not None:
                        progress.emit(len(cut_segments))
                    try:
                        for s in cut_segments[previously_done_segments:]:
                            if cancel_object is not None and cancel_object.cancelled:
                                break
                            if s.start_time >= output_path_segment[1][1]: # Go to the next output file
                                break

                            if progress is not None:
                                progress.emit(previously_done_segments)
                            previously_done_segments += 1
                            assert s.start_time < s.end_time, f"Invalid segment: start_time {s.start_time} >= end_time {s.end_time}"
                            for g in generators:
                                for packet in g.segment(s):
                                    if packet.dts is not None and packet.dts < -900_000:
                                        packet.dts = None
                                    if packet.dts is not None and packet.dts > 1_000_000_000_000:
                                        print(f"BAD DTS: seg {s.start_time:.3f}-{s.end_time:.3f} gop={s.gop_index} recode={s.require_recode} pts={packet.pts} dts={packet.dts}")
                                    output_av_container.mux(packet)
                        if not (cancel_object is not None and cancel_object.cancelled):
                            for g in generators:
                                for packet in g.finish():
                                    if packet.dts is not None and packet.dts > 1_000_000_000_000:
                                        print(f"BAD DTS in finish: pts={packet.pts} dts={packet.dts}", flush=True)
                                    output_av_container.mux(packet)
                    except InterruptedError:
                        # Cancelled mid-segment (the fetch/recode loops
                        # check the cancel object); fall through to the
                        # partial-file cleanup below.
                        pass
                    if progress is not None:
                        progress.emit(previously_done_segments)
                finally:
                    # VideoCutter holds a private input container
                    # that finish() normally closes; on setup
                    # failure, cancel, or exception finish() is
                    # skipped and the open handle would lock the
                    # source file on Windows until GC. Close every
                    # generator created so far, however far setup
                    # got.
                    for g in generators:
                        close = getattr(g, "close", None)
                        if close is not None:
                            close()
            # Only after the with block exits cleanly is the
            # trailer flushed; a failure there still leaves a
            # corrupt partial file.
            completed = not (
                cancel_object is not None and cancel_object.cancelled)
        finally:
            if (opened and not completed
                    and os.path.isfile(output_path_segment[0])):
                # Cancelled or failed mid-export: the partial file
                # is corrupt, remove it. Never remove a path this
                # call did not open.
                try:
                    os.remove(output_path_segment[0])
                except OSError:
                    pass


# Re-export commonly used types for convenience
from smartcut.media_utils import VideoExportQuality  # noqa: E402
