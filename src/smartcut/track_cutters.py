from fractions import Fraction
from typing import cast

import numpy as np
from av import AudioStream
from av.container.output import OutputContainer
from av.packet import Packet
from av.stream import Disposition, Stream

from smartcut.media_container import MediaContainer
from smartcut.misc_data import CutSegment
from smartcut.video_cutter import copy_packet



def _clamp_step(out_stream, in_tb) -> int:
    """Minimum monotonicity step in input ticks that still
    advances one tick after mux() rescales to the output
    stream's (possibly coarsened) time base."""
    out_tb = getattr(out_stream, "time_base", None)
    if out_tb is not None and in_tb:
        ratio = out_tb / in_tb
        return max(1, -(-ratio.numerator // ratio.denominator))
    return 1

def create_audio_output_stream(
    media_container: MediaContainer,
    output_av_container: OutputContainer,
    track_index: int,
) -> AudioStream:
    """
    Create output audio stream from source media container.

    Separated from PassthruAudioCutter to allow reuse in joining operations.
    """
    track = media_container.audio_tracks[track_index]
    out_stream = output_av_container.add_stream_from_template(
        track.av_stream,
        options={'x265-params': 'log_level=error'}
    )
    out_stream.metadata.update(track.av_stream.metadata)
    out_stream.disposition = cast(Disposition, track.av_stream.disposition.value)
    return out_stream


class PassthruAudioCutter:
    def __init__(
        self,
        media_container: MediaContainer,
        out_stream: AudioStream,
        track_index: int,
        initial_position: Fraction = Fraction(0),
        initial_prev_dts: int = -100_000,
        initial_prev_pts: int = -100_000,
    ) -> None:
        self.track = media_container.audio_tracks[track_index]
        self.out_stream = out_stream
        self.media_start_time = getattr(
            media_container, "start_time", Fraction(0))

        # Output position state - can be set for joining multiple files
        self.segment_start_in_output = initial_position
        self.prev_dts = initial_prev_dts
        self.prev_pts = initial_prev_pts
        self._segments_done = 0

    def segment(self, cut_segment: CutSegment) -> list[Packet]:
        in_tb = cast(Fraction, self.track.av_stream.time_base)
        if (cut_segment.start_time <= self.media_start_time
                and self._segments_done == 0):
            # Keep starts at the beginning: include audio from the
            # first packet, whose pts can sit before the first
            # video frame (AAC priming; on TS/VOB the container
            # start_time is well above 0).
            # Only the first segment gets this: with a negative
            # container start_time, later segments can also have
            # start_time <= 0, and resetting those to packet 0
            # duplicated the audio from the start.
            start = 0
        else:
            start_pts = round(cut_segment.start_time / in_tb)
            start = np.searchsorted(self.track.frame_times_pts, start_pts)
        end_pts = round(cut_segment.end_time / in_tb)
        end = np.searchsorted(self.track.frame_times_pts, end_pts)
        in_packets = self.track.packets[start : end]
        step = _clamp_step(self.out_stream, in_tb)
        packets = []
        for p in in_packets:
            if p.dts is None or p.pts is None:
                continue
            packet = copy_packet(p)
            # packet = p
            packet.stream = self.out_stream
            packet.pts = round(p.pts + (self.segment_start_in_output - cut_segment.start_time) / in_tb)
            packet.dts = round(p.dts + (self.segment_start_in_output - cut_segment.start_time) / in_tb)
            if packet.pts <= self.prev_pts:
                print("Correcting for too low pts in audio passthru")
                packet.pts = self.prev_pts + step
            if packet.dts <= self.prev_dts:
                print("Correcting for too low dts in audio passthru")
                packet.dts = self.prev_dts + step
            if packet.pts < packet.dts:
                # Independent upward clamps can leave DTS > PTS, which
                # strict muxers reject.
                packet.pts = packet.dts
            self.prev_pts = packet.pts
            self.prev_dts = packet.dts
            packets.append(packet)

        self._segments_done += 1
        self.segment_start_in_output += cut_segment.end_time - cut_segment.start_time
        return packets

    def finish(self) -> list[Packet]:
        return []


def create_subtitle_output_stream(
    media_container: MediaContainer,
    output_av_container: OutputContainer,
    track_index: int,
) -> Stream:
    """
    Create output subtitle stream from source media container.

    Separated from SubtitleCutter to allow reuse in joining operations.
    """
    in_stream = media_container.subtitle_streams[track_index]
    out_stream = output_av_container.add_stream_from_template(in_stream)
    out_stream.metadata.update(in_stream.metadata)
    out_stream.disposition = cast(Disposition, in_stream.disposition.value)
    return out_stream


class SubtitleCutter:
    def __init__(
        self,
        media_container: MediaContainer,
        out_stream: Stream,
        track_index: int,
        initial_position: Fraction = Fraction(0),
        initial_prev_pts: int = -100_000,
    ) -> None:
        self.track_i = track_index
        self.packets = media_container.subtitle_tracks[track_index]
        self.in_stream = media_container.subtitle_streams[track_index]
        self.out_stream = out_stream

        # Output position state - can be set for joining multiple files
        self.segment_start_in_output = initial_position
        self.prev_pts = initial_prev_pts

        self.current_packet_i = 0

    def segment(self, cut_segment: CutSegment) -> list[Packet]:
        in_tb = cast(Fraction, self.in_stream.time_base)
        segment_start_pts = round(cut_segment.start_time / in_tb)
        segment_end_pts = round(cut_segment.end_time / in_tb)

        out_packets = []

        # TODO: This is the simplest implementation of subtitle cutting. Investigate more complex logic.
        # We include subtitles for the whole original time if the subtitle start time is included in the output
        # Good: simple, Bad: 1) if start is cut it's not shown at all 2) we can show a subtitle for too long if there is cut after it's shown
        while self.current_packet_i < len(self.packets):
            p = self.packets[self.current_packet_i]
            if p.pts is None or p.pts < segment_start_pts:
                self.current_packet_i += 1
            elif p.pts >= segment_start_pts and p.pts < segment_end_pts:
                # Clone: the loop below rewrites stream/pts/dts, and
                # mutating the container's own packets would corrupt
                # their timestamps for any later export.
                out_packets.append(copy_packet(p))
                self.current_packet_i += 1
            else:
                break

        step = _clamp_step(self.out_stream, in_tb)
        for packet in out_packets:
            packet.stream = self.out_stream
            packet.pts = round((packet.pts * in_tb - cut_segment.start_time + self.segment_start_in_output) / in_tb)

            if packet.pts < self.prev_pts:
                print("Correcting for too low pts in subtitle passthru. This should not happen.")
                packet.pts = self.prev_pts + step
            packet.dts = packet.pts
            self.prev_pts = packet.pts
            self.prev_dts = packet.dts

        self.segment_start_in_output += cut_segment.end_time - cut_segment.start_time
        return out_packets

    def finish(self) -> list[Packet]:
        return []
