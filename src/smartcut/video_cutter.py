import heapq
from collections.abc import Generator
from dataclasses import dataclass
from fractions import Fraction
from typing import cast

import av
import av.bitstream
from av import VideoCodecContext, VideoStream
from av.codec.context import CodecContext
from av.container.input import InputContainer
from av.container.output import OutputContainer
from av.packet import Packet
from av.stream import Disposition
from av.video.frame import PictureType, VideoFrame

from smartcut.media_container import MediaContainer
from smartcut.media_utils import VideoExportMode, VideoExportQuality, get_crf_for_quality
from smartcut.misc_data import CutSegment
from smartcut.nal_tools import (
    get_h265_nal_unit_type, is_leading_picture_nal_type,
    is_rasl_nal_type,
)


@dataclass
class FrameHeapItem:
    """Wrapper for frames in the heap, sorted by PTS"""
    pts: int | None
    frame: VideoFrame

    def __lt__(self, other: 'FrameHeapItem') -> bool:
        # Handle None PTS values by treating them as -1 (earliest)
        self_pts = self.pts if self.pts is not None else -1
        other_pts = other.pts if other.pts is not None else -1
        return self_pts < other_pts

def is_annexb(packet: Packet | bytes | None) -> bool:
        if packet is None:
            return False
        data = bytes(packet)
        return data[:3] == b'\0\0\x01' or data[:4] == b'\0\0\0\x01'

# Deprecated full-range pixel formats. libx264/libx265 accept them,
# but libvpx (VP8/VP9), libaom-av1, mpeg2video and mpeg4 refuse to
# open with them, so a full-range source in those codecs failed every
# export that needed a recode. The modern spelling is the limited
# format plus color_range = JPEG; the sample data is unchanged.
_DEPRECATED_YUVJ = {
    'yuvj420p': 'yuv420p',
    'yuvj422p': 'yuv422p',
    'yuvj444p': 'yuv444p',
}

# x265 options scraped from a source's SEI that must not be forwarded
# into the recode: 2-pass state (pass/stats point at a log file that
# does not exist here), open GOP (recoded segments must be closed),
# and rate control (the recode sets its own; lossless=1 alongside a
# scraped crf/qp/bitrate conflicts).
_X265_DROP_KEYS = {
    'pass', 'stats', 'open-gop', 'no-open-gop', 'lossless',
    'no-lossless', 'crf', 'qp', 'bitrate',
}


def _filter_x265_params(options_str: str) -> list[str]:
    """Scraped x265 'options:' entries, minus the ones that break or
    unclean a cut-point recode (see _X265_DROP_KEYS)."""
    params = []
    for o in options_str.split(' '):
        if not o:
            continue
        if ':' in o:
            o = o.replace(':', ',')
        if '=' not in o:
            o = o + '=1'
        key = o.split('=', 1)[0]
        if key in _X265_DROP_KEYS or key.startswith('vbv-'):
            continue
        params.append(o)
    return params


def copy_packet(p: Packet) -> Packet:
    # return p
    packet = Packet(bytes(p))
    packet.pts = p.pts
    packet.dts = p.dts
    packet.duration = p.duration
    # packet.pos = p.pos
    packet.time_base = p.time_base
    if p.stream is not None:
        packet.stream = p.stream
    packet.is_keyframe = p.is_keyframe
    for side_data in p.iter_sidedata():
        packet.set_sidedata(side_data)
    # packet.is_discard = p.is_discard

    return packet


@dataclass
class VideoSettings:
    mode: VideoExportMode
    quality: VideoExportQuality
    codec_override: str = 'copy'
    # LosslessCutter additions:
    speed: str = 'medium'                 # Encoder speed preset name: ultrafast/fast/medium/slow/slower
    source_bitrate: int | None = None     # Measured source video bitrate (bits/s); used by SOURCE_MATCHED quality


def _validated_rate(media_container: MediaContainer,
                    in_stream) -> Fraction | None:
    """Declared frame rate, sanity-checked against frame count
    over duration. guessed_rate can be 0/None or the stream time
    base in disguise ("1000 fps"); add_stream fails or configures
    nonsense on those."""
    rate = in_stream.average_rate or in_stream.guessed_rate
    try:
        n_frames = len(media_container.video_frame_times)
        duration = Fraction(media_container.duration)
        if n_frames > 0 and duration > 0:
            actual = Fraction(n_frames, 1) / duration
            if not rate or not (Fraction(1, 2) <= rate / actual <= 2):
                return actual
    except Exception:
        pass
    return rate if rate and rate > 0 else None


@dataclass
class VideoStreamSetup:
    """Result of creating a video output stream, used to initialize VideoCutter."""
    out_stream: VideoStream
    codec_name: str
    is_full_recode: bool  # True if VideoExportMode.RECODE with codec override


def create_video_output_stream(
    media_container: MediaContainer,
    output_av_container: OutputContainer,
    video_settings: VideoSettings,
) -> VideoStreamSetup:
    """
    Create output video stream from source media container.

    Separated from VideoCutter to allow reuse in joining operations where
    multiple input files write to the same output stream.
    """
    in_stream = cast(VideoStream, media_container.video_stream)
    assert in_stream.time_base is not None, "Video stream must have a time_base"

    if video_settings.mode == VideoExportMode.RECODE and video_settings.codec_override != 'copy':
        # Full recode mode with explicit codec
        out_stream = cast(VideoStream, output_av_container.add_stream(
            video_settings.codec_override,
            rate=_validated_rate(media_container, in_stream),
            options={'x265-params': 'log_level=error'}
        ))
        out_stream.width = in_stream.width
        out_stream.height = in_stream.height
        if in_stream.sample_aspect_ratio is not None:
            out_stream.sample_aspect_ratio = in_stream.sample_aspect_ratio
        out_stream.metadata.update(in_stream.metadata)
        out_stream.disposition = cast(Disposition, in_stream.disposition.value)
        out_stream.time_base = in_stream.time_base
        codec_name = video_settings.codec_override
        is_full_recode = True
    else:
        # Smartcut/copy mode - preserve codec from input
        original_codec_name = in_stream.codec_context.name

        codec_mapping = {
            'libdav1d': 'libaom-av1',  # AV1 decoder to encoder
        }
        mapped_codec_name = codec_mapping.get(original_codec_name, original_codec_name)

        if mapped_codec_name != original_codec_name:
            # Need to create stream with mapped codec name
            out_stream = cast(VideoStream, output_av_container.add_stream(
                mapped_codec_name,
                rate=_validated_rate(media_container, in_stream)
            ))
            out_stream.width = in_stream.width
            out_stream.height = in_stream.height
            if in_stream.sample_aspect_ratio is not None:
                out_stream.sample_aspect_ratio = in_stream.sample_aspect_ratio
            out_stream.metadata.update(in_stream.metadata)
            out_stream.disposition = cast(Disposition, in_stream.disposition.value)
            out_stream.time_base = in_stream.time_base
            # add_stream does not carry these over (the template
            # path does): without extradata the remuxed segments
            # lack av1C, and without pix_fmt a 10-bit source
            # recodes as 8-bit.
            in_ctx = in_stream.codec_context
            out_ctx = out_stream.codec_context
            if in_ctx.pix_fmt:
                out_ctx.pix_fmt = in_ctx.pix_fmt
            if in_ctx.extradata:
                out_ctx.extradata = in_ctx.extradata
            for attr in ("color_range", "color_primaries",
                         "color_trc", "colorspace"):
                val = getattr(in_ctx, attr, None)
                if val is not None:
                    try:
                        setattr(out_ctx, attr, val)
                    except Exception:
                        pass
            codec_name = mapped_codec_name
        else:
            # Copy the stream if no mapping needed
            out_stream = output_av_container.add_stream_from_template(
                in_stream,
                options={'x265-params': 'log_level=error'}
            )
            out_stream.metadata.update(in_stream.metadata)
            out_stream.disposition = cast(Disposition, in_stream.disposition.value)
            out_stream.time_base = in_stream.time_base
            codec_name = original_codec_name
            # Some files carry a truncated H.264 avcC (header only, no
            # SPS/PPS) while the parameter sets only exist in-band in
            # the keyframes. Decoders tolerate that, but the muxer
            # rejects the output header, failing the export with
            # "Invalid data found when processing input" against the
            # output path. Repair the extradata from the first
            # keyframe so the export can proceed.
            _repair_h264_extradata(out_stream, media_container)

        is_full_recode = False

    # Note: Codec tag normalization is done in VideoCutter.__init__ after bitstream filter setup

    assert out_stream.time_base is not None, "Output stream must have a time_base"

    return VideoStreamSetup(
        out_stream=out_stream,
        codec_name=codec_name,
        is_full_recode=is_full_recode,
    )


def _split_h264_annexb(data: bytes) -> list[bytes]:
    """Split Annex B data into NAL payloads (start codes removed)."""
    nals: list[bytes] = []
    start: int | None = None
    pos = 0
    while True:
        i4 = data.find(b"\x00\x00\x00\x01", pos)
        i3 = data.find(b"\x00\x00\x01", pos)
        if i4 == -1 and i3 == -1:
            break
        if i4 != -1 and (i3 == -1 or i4 <= i3):
            i, adv = i4, 4
        else:
            i, adv = i3, 3
        if start is not None:
            nals.append(data[start:i])
        start = i + adv
        pos = start
    if start is not None and start < len(data):
        nals.append(data[start:])
    return [n for n in nals if n]


def _h264_extradata_param_sets(data: bytes | None) -> tuple[list[bytes], list[bytes]]:
    """SPS and PPS NAL payloads from H.264 extradata, whether it is
    avcC (length-prefixed) or Annex B (start codes)."""
    if not data:
        return [], []
    if data[0] == 1 and len(data) >= 7:
        # avcC: version(1) profile(1) compat(1) level(1)
        # lengthSizeMinusOne(1) numSPS(1) then length-prefixed sets.
        try:
            sps: list[bytes] = []
            pps: list[bytes] = []
            pos = 5
            num_sps = data[pos] & 0x1F
            pos += 1
            for _ in range(num_sps):
                if pos + 2 > len(data):
                    return [], []
                n = int.from_bytes(data[pos:pos + 2], "big")
                pos += 2
                if pos + n > len(data):
                    return [], []
                sps.append(data[pos:pos + n])
                pos += n
            if pos >= len(data):
                return [], []
            num_pps = data[pos]
            pos += 1
            for _ in range(num_pps):
                if pos + 2 > len(data):
                    return [], []
                n = int.from_bytes(data[pos:pos + 2], "big")
                pos += 2
                if pos + n > len(data):
                    return [], []
                pps.append(data[pos:pos + n])
                pos += n
            return sps, pps
        except Exception:
            return [], []
    sps = []
    pps = []
    for nal in _split_h264_annexb(data):
        t = nal[0] & 0x1F
        if t == 7:
            sps.append(nal)
        elif t == 8:
            pps.append(nal)
    return sps, pps


def _split_h264_avcc(data: bytes) -> list[bytes]:
    """Split AVCC (length-prefixed) packet data into NAL payloads."""
    nals: list[bytes] = []
    pos = 0
    while pos + 4 <= len(data):
        n = int.from_bytes(data[pos:pos + 4], "big")
        if n <= 0 or pos + 4 + n > len(data):
            break
        nals.append(data[pos + 4:pos + 4 + n])
        pos += 4 + n
    return nals


def _split_h264_avcc_exact(data: bytes) -> list[bytes]:
    """AVCC split only when the length walk frames the packet
    exactly; [] otherwise. An Annex B packet starting 00 00 00 01
    otherwise parses as a 1-byte NAL and shadows the Annex B
    fallback."""
    nals: list[bytes] = []
    pos = 0
    while pos + 4 <= len(data):
        n = int.from_bytes(data[pos:pos + 4], "big")
        if n <= 0 or pos + 4 + n > len(data):
            return []
        nals.append(data[pos + 4:pos + 4 + n])
        pos += 4 + n
    return nals if pos == len(data) else []


def _build_h264_avcc(sps_list: list[bytes], pps_list: list[bytes]) -> bytes:
    """Build avcC extradata from SPS/PPS NAL payloads (4-byte NAL lengths)."""
    sps0 = sps_list[0]
    if len(sps0) < 4:
        return b""
    out = bytes([
        1,              # configurationVersion
        sps0[1],        # AVCProfileIndication
        sps0[2],        # profile_compatibility
        sps0[3],        # AVCLevelIndication
        0xFF,           # lengthSizeMinusOne (4-byte NAL lengths)
        0xE0 | len(sps_list),
    ])
    for s in sps_list:
        out += len(s).to_bytes(2, "big") + s
    out += bytes([len(pps_list)])
    for p in pps_list:
        out += len(p).to_bytes(2, "big") + p
    return out


def _first_keyframe_param_sets(path: str) -> tuple[list[bytes], list[bytes]]:
    """SPS/PPS from the first keyframe packet of an H.264 file.

    Some files carry a truncated avcC (header only, no parameter sets)
    while the sets only exist in-band in the keyframes; decoders
    tolerate that, but a muxer writing the output header does not.
    Returns ([], []) when no keyframe with parameter sets is found."""
    try:
        with av.open(path, "r", metadata_errors="ignore") as c:
            vs = next((s for s in c.streams if s.type == "video"), None)
            if vs is None:
                return [], []
            for packet in c.demux(vs):
                if not packet.is_keyframe:
                    continue
                data = bytes(packet)
                nals: list[bytes] = []
                if not data.startswith((b"\x00\x00\x00\x01",
                                        b"\x00\x00\x01")):
                    nals = _split_h264_avcc_exact(data)
                if not nals:
                    nals = _split_h264_annexb(data)
                sps = [n for n in nals if n and (n[0] & 0x1F) == 7]
                pps = [n for n in nals if n and (n[0] & 0x1F) == 8]
                if sps and pps:
                    return sps, pps
                return [], []
    except Exception:
        return [], []
    return [], []


def _repair_h264_extradata(out_stream, media_container,
                           annexb: bool = False) -> bool:
    """Repair a broken H.264 output extradata from the source's first
    keyframe, so the output header can be written. Returns True when
    the extradata was replaced. Leaves it untouched when the output
    extradata already carries parameter sets or none can be found.
    annexb=True writes the parameter sets in Annex B form, matching
    what the h264_mp4toannexb remux filter leaves behind; the default
    avcC form matches a plain template copy before any filter runs."""
    in_ctx = media_container.video_stream.codec_context
    if in_ctx.name != "h264":
        return False
    out_ctx = out_stream.codec_context
    existing = bytes(out_ctx.extradata) if out_ctx.extradata else None
    sps, _ = _h264_extradata_param_sets(existing)
    if sps:
        return False
    sps, pps = _first_keyframe_param_sets(media_container.path)
    if not sps or not pps:
        return False
    if annexb:
        out_ctx.extradata = b"".join(
            b"\x00\x00\x00\x01" + n for n in sps + pps)
    else:
        built = _build_h264_avcc(sps, pps)
        if not built:
            return False
        out_ctx.extradata = built
    return True


def _normalize_output_codec_tag(
    out_stream: VideoStream,
    output_av_container: OutputContainer,
    in_stream: VideoStream,
) -> None:
    """Ensure codec tags are compatible with output container format."""
    container_name = output_av_container.format.name.lower() if output_av_container.format.name else ''
    out_codec_ctx = cast(CodecContext, out_stream.codec_context)
    in_codec_ctx = in_stream.codec_context
    in_codec_name = in_codec_ctx.name

    is_mp4_mov_mkv = any(name in container_name for name in ('mp4', 'mov', 'matroska', 'webm'))
    is_mp4_or_mov = any(name in container_name for name in ('mp4', 'mov'))

    # Normalize MPEG-TS codec tags for MP4/MOV/MKV containers
    # Check INPUT stream's codec_tag since output may not have been populated yet
    if is_mp4_mov_mkv and in_codec_name == 'h264' and _is_mpegts_h264_tag(in_codec_ctx.codec_tag):
        out_codec_ctx.codec_tag = 'avc1'

    # For HEVC in MP4/MOV: use hev1 to keep VPS/SPS/PPS inline
    if is_mp4_or_mov and in_codec_name in ('hevc', 'h265'):
        out_codec_ctx.codec_tag = 'hev1'
    elif is_mp4_mov_mkv and in_codec_name in ('hevc', 'h265') and _is_mpegts_hevc_tag(in_codec_ctx.codec_tag):
        out_codec_ctx.codec_tag = 'hvc1'


def _is_mpegts_h264_tag(codec_tag: str) -> bool:
    """Check if codec tag is MPEG-TS style H.264 tag."""
    return codec_tag == '\x1b\x00\x00\x00'


def _is_mpegts_hevc_tag(codec_tag: str) -> bool:
    """Check if codec tag is MPEG-TS style HEVC tag."""
    return codec_tag in ('HEVC', '\x24\x00\x00\x00')


def setup_remux_bitstream_filter(media_container, in_stream, out_stream):
    """Bitstream filter for remuxed packets, plus Annex B extradata
    repair. Shared by VideoCutter and the GUI pre-flight check so
    the dry run sees the same extradata the muxer will."""
    filt = av.bitstream.BitStreamFilterContext('null', in_stream, out_stream)
    if in_stream.codec_context.name == 'h264' and not is_annexb(in_stream.codec_context.extradata):
        filt = av.bitstream.BitStreamFilterContext('h264_mp4toannexb', in_stream, out_stream)
    elif in_stream.codec_context.name == 'hevc' and not is_annexb(in_stream.codec_context.extradata):
        filt = av.bitstream.BitStreamFilterContext('hevc_mp4toannexb', in_stream, out_stream)
    elif in_stream.codec_context.name in {'mpeg4', 'msmpeg4v3', 'msmpeg4v2', 'msmpeg4v1'}:
        filt = av.bitstream.BitStreamFilterContext('dump_extra', in_stream, out_stream)
    # The remux filter derives the output extradata from the
    # input's. When the input avcC is truncated (header only, no
    # SPS/PPS), the filter leaves the output extradata empty and
    # the muxer then rejects the output header, so repair it
    # here, after the filter setup, in the Annex B form the
    # filter leaves behind on a healthy file.
    _repair_h264_extradata(out_stream, media_container, annexb=True)
    return filt


class VideoCutter:
    def __init__(
        self,
        media_container: MediaContainer,
        stream_setup: VideoStreamSetup,
        output_av_container: OutputContainer,
        video_settings: VideoSettings,
        log_level: str | None,
        initial_position: Fraction = Fraction(0),
        initial_last_dts: int = -100_000_000,
        cancel_object=None,
    ) -> None:
        self.media_container = media_container
        self.log_level = log_level
        # Checked inside the fetch/recode loops so cancelling an
        # export (or closing the window) stops promptly even in
        # the middle of one long segment, instead of only between
        # segments.
        self.cancel_object = cancel_object
        self.encoder_inited = False
        self.video_settings = video_settings

        self.enc_codec = None
        self._source_interlaced: bool | None = None

        self.in_stream = cast(VideoStream, media_container.video_stream)
        # Assert time_base is not None once at initialization
        assert self.in_stream.time_base is not None, "Video stream must have a time_base"
        self.in_time_base: Fraction = self.in_stream.time_base

        # Open another container because seeking to beginning of the file is unreliable...
        self.input_av_container: InputContainer = av.open(media_container.path, 'r', metadata_errors='ignore')

        self.demux_iter = self.input_av_container.demux(self.in_stream)
        self.demux_saved_packet = None

        # Frame buffering for fetch_frame (using heap for efficient PTS ordering)
        self.frame_buffer: list[FrameHeapItem] = []
        self.frame_buffer_gop_dts = -1
        self.decoder = self.in_stream.codec_context

        # Use pre-created output stream from stream_setup
        self.out_stream = stream_setup.out_stream
        self.codec_name = stream_setup.codec_name

        if stream_setup.is_full_recode:
            # Full recode mode - initialize encoder immediately
            self.init_encoder()
            self.enc_codec = self.out_stream.codec_context
            self.enc_codec.options.update(self.encoding_options)
            self.enc_codec.time_base = self.in_time_base
            self.enc_codec.thread_type = "FRAME"
            self.enc_last_pts = -1
        else:
            # Smartcut mode - set up bitstream filter for remuxing
            self.remux_bitstream_filter = setup_remux_bitstream_filter(
                media_container, self.in_stream, self.out_stream)

        # Normalize codec tags for container compatibility (must be done after bitstream filter setup)
        _normalize_output_codec_tag(self.out_stream, output_av_container, self.in_stream)

        # Assert out_stream time_base is not None once at initialization
        assert self.out_stream.time_base is not None, "Output stream must have a time_base"
        self.out_time_base: Fraction = self.out_stream.time_base

        # Track typical frame duration for fixing missing/zero durations
        # MP4 muxer uses duration to calculate edit list boundaries, so
        # packets without proper duration cause last-frame discard issues
        self.typical_frame_duration: int | None = None

        # Output position state - can be set for joining multiple files
        self.last_dts = initial_last_dts
        self.segment_start_in_output = initial_position

        # Track stream continuity for hybrid CRA recoding
        self.last_remuxed_segment_gop_index = None
        self.is_first_remuxed_segment = True
        # Track decoder continuity between GOPs: last GOP end DTS consumed
        self._last_fetch_end_dts: int | None = None
        self._fetch_last_yielded_dts: int | None = None
        # End DTS of the GOP most recently demuxed in full into
        # frame_buffer (decoder flushed). A second segment in that
        # same GOP must drain the buffer, not re-demux: re-decoding
        # into a flushed decoder raises EOFError, and into the
        # populated buffer duplicates frames.
        self._gop_drained_end_dts: int | None = None

    def init_encoder(self) -> None:
        self.encoder_inited = True
        # v_codec = self.in_stream.codec_context
        profile = self.out_stream.codec_context.profile

        codec_name = self.codec_name or ''
        if 'av1' in codec_name:
            self.codec_name = 'av1'
            profile = None
        if self.codec_name == 'vp9':
            if profile is not None:
                tail = profile[-1:]
                if tail.isascii() and tail.isdigit():
                    profile = tail
                    if int(profile) > 1:
                        raise ValueError("VP9 Profile 2 and Profile 3 are not supported by the encoder. Please select cutting on keyframes mode.")
                else:
                    profile = None  # unrecognized profile string
        elif profile is not None:
            if 'Baseline' in profile:
                profile = 'baseline'
            elif 'High 4:4:4' in profile:
                profile = 'high444'
            elif 'Rext' in profile or 'Simple' in profile: # This is some sort of h265 extension. This might be the source of some issues I've had?
                profile = None
            else:
                profile = profile.lower().replace(':', '').replace(' ', '')
            if self.codec_name == 'h264':
                # libx264 accepts only these names; FFmpeg profile
                # strings like "Constrained High" / "Progressive
                # High" / "High 10 Intra" normalize to names it
                # rejects at avcodec_open2.
                profile = {
                    'constrainedhigh': 'high',
                    'progressivehigh': 'high',
                    'high10intra': 'high10',
                    'high422intra': 'high422',
                }.get(profile, profile)
                if profile not in ('baseline', 'main', 'high',
                                   'high10', 'high422', 'high444'):
                    profile = None
            elif self.codec_name == 'hevc':
                if profile not in ('main', 'main10', 'main444-8',
                                   'main444-10', 'main422-10',
                                   'mainintra', 'main10intra'):
                    profile = None
            elif self.codec_name == 'mpeg2video':
                # "High 1440" normalizes to 'high1440', which the
                # encoder rejects at avcodec_open2.
                if profile not in ('422', 'high', 'ss', 'snr',
                                   'spatial', 'main', 'simple'):
                    profile = None
            elif self.codec_name == 'mpeg4':
                # Decoder strings ("Main Profile", "Advanced
                # Simple Profile") never match encoder AVOption
                # names; let the encoder infer the profile.
                profile = None

        source_matched = self.video_settings.quality == VideoExportQuality.SOURCE_MATCHED

        if source_matched:
            # LosslessCutter / VideoReDo-style: no fixed CRF. The encoder runs
            # in bitrate mode at the source stream's own bitrate (applied in
            # _ensure_enc_codec), so a recoded cut-point segment matches the
            # copied material around it instead of a generic quality guess.
            self.encoding_options = {}
        else:
            # Get CRF value for quality setting
            crf_value = get_crf_for_quality(self.video_settings.quality)

            # Adjust CRF for newer codecs that are more efficient
            if self.codec_name in ['hevc', 'av1', 'vp9']:
                crf_value += 4
            if self.video_settings.quality == VideoExportQuality.LOSSLESS:
                crf_value = 0
            if self.codec_name == 'vp8':
                # libvpx (VP8) rejects crf below 4 outright
                # (avcodec_open2 fails with EINVAL) and VP8 has no
                # lossless mode at all; crf 4 is the finest setting it
                # accepts - the same "finest the codec offers" mapping
                # MPEG-2/MPEG-4 ASP get via q=1 below.
                crf_value = max(crf_value, 4)

            self.encoding_options = {'crf': str(crf_value)}
            if self.codec_name == 'vp9' and self.video_settings.quality == VideoExportQuality.LOSSLESS:
                self.encoding_options['lossless'] = '1'
            if self.codec_name in ('mpeg2video', 'mpeg4'):
                # MPEG-2 / MPEG-4 ASP encoders have no CRF; they use a fixed
                # quantizer. Map the quality preset onto it (1 = highest
                # quality the codec offers; MPEG-2 has no lossless mode).
                del self.encoding_options['crf']
                q_map = {
                    VideoExportQuality.LOSSLESS: '1',
                    VideoExportQuality.NEAR_LOSSLESS: '2',
                    VideoExportQuality.INDISTINGUISHABLE: '2',
                    VideoExportQuality.HIGH: '3',
                    VideoExportQuality.NORMAL: '4',
                    VideoExportQuality.LOW: '6',
                    VideoExportQuality.SOURCE_MATCHED: '2',
                }
                self.encoding_options['q'] = q_map.get(self.video_settings.quality, '2')
        if self.codec_name == 'h264' and self.video_settings.quality == VideoExportQuality.LOSSLESS and profile != 'high444':
            # x264 lossless (CRF 0) requires High 4:4:4 Predictive, which
            # switches the stream's profile mid-file at each recode: the
            # recoded segment carries a High 4:4:4 SPS while the copied
            # material uses the source's profile. Players that cannot
            # re-initialize mid-stream (VLC, MPC-HC/LAV) corrupt the
            # recoded tail, even though the pixels are exact and the
            # header declares both profiles. So H.264 recodes at the
            # LOSSLESS preset use CRF 1 instead: the finest lossy step,
            # visually indistinguishable from lossless, in the source's
            # own profile (kept as computed above), so the stream never
            # switches profile. A source that is already High 4:4:4
            # keeps true CRF 0 lossless, since there is no switch.
            self.encoding_options['crf'] = '1'
        if profile is not None:
            self.encoding_options['profile'] = profile

        # Encoder speed (LosslessCutter): map the generic speed name per codec.
        speed = (self.video_settings.speed or 'medium').lower()
        if self.codec_name in ('h264', 'hevc'):
            if speed in ('ultrafast', 'superfast', 'veryfast', 'faster', 'fast', 'medium', 'slow', 'slower', 'veryslow'):
                self.encoding_options['preset'] = speed
        elif self.codec_name in ('vp9', 'av1'):
            cpu_used = {'ultrafast': '8', 'fast': '6', 'medium': '4', 'slow': '2', 'slower': '1'}
            if speed in cpu_used:
                self.encoding_options['cpu-used'] = cpu_used[speed]

        if self.codec_name == 'h264':
            # sps-id = 3. We try to avoid collisions with the existing SPS ids.
            # Particularly 0 is very commonly used. Technically we should probably try
            # to dynamically set this to a safe number, but it can be difficult to know
            # our detection is robust / correct.
            self.encoding_options['x264-params'] = 'sps-id=3'

        elif self.codec_name == 'hevc':
            # Get the encoder settings from input stream extradata.
            # In theory this should not work. The stuff in extradata is technically just comments set by the encoder.
            # Another issue is that the extradata format is going to be different depending on the encoder.
            # So this will likely only work if the input stream is encoded with x265 ¯\_(ツ)_/¯
            # However, this does make the testcases from fails -> passes.
            # And I've tested that it works on some real videos as well.
            # Maybe there is some option that I'm not setting correctly and there is a better way to get the correct value?

            assert self.in_stream is not None
            assert self.in_stream.codec_context is not None
            extradata = self.in_stream.codec_context.extradata
            x265_params = []
            try:
                if extradata is None:
                    raise ValueError("No extradata")
                # The options string is NUL-terminated inside the SEI;
                # stop there instead of trimming a byte off the end of
                # the whole extradata. Entries that break the recode
                # (2-pass state, open GOP, rate control) are dropped.
                options_str = str(
                    extradata.split(b'options: ', 1)[1].split(b'\x00', 1)[0],
                    'ascii')
                x265_params = _filter_x265_params(options_str)
            except Exception:
                pass

            # Repeat headers. This should be the same as `global_headers = False`,
            # but for some reason setting this explicitly is necessary with x265.
            x265_params.append('repeat-headers=1')
            # Recoded segments must be closed GOPs even when the
            # source was encoded open-gop.
            x265_params.append('no-open-gop=1')

            # Disable encoder info SEI. Since smartcut only re-encodes frames at cut points,
            # having x265 write its encoding settings would be misleading - it doesn't
            # represent the original video's settings.
            x265_params.append('info=0')

            if self.log_level is not None:
                x265_params.append(f'log_level={self.log_level}')

            if self.video_settings.quality == VideoExportQuality.LOSSLESS:
                x265_params.append('lossless=1')

            self.encoding_options['x265-params'] = ':'.join(x265_params)


    def _fix_packet_timestamps(self, packet: Packet) -> None:
        """Fix packet DTS/PTS to ensure monotonic increase and PTS >= DTS."""
        packet.stream = self.out_stream
        packet.time_base = self.out_time_base

        # LosslessCutter: encoder flush packets can arrive with no duration.
        # Muxers then write a zero-duration sample and decoders skip the
        # final frame of the file. Give such packets one frame interval:
        # the duration observed on earlier packets when there is one
        # (a stream's guessed_rate can be garbage - 1000 fps on a
        # 28 fps MP4 - which would give a 1-tick duration), else the
        # stream rate, before any valid duration has been seen.
        if packet.duration is None or packet.duration <= 0:
            if self.typical_frame_duration is not None:
                packet.duration = self.typical_frame_duration
            elif self.media_container.video_stream is not None:
                rate = _validated_rate(
                    self.media_container,
                    self.media_container.video_stream)
                if rate:
                    packet.duration = max(1, int(round((Fraction(1, 1) / rate) / packet.time_base)))

        # Treat garbage DTS values as None (can occur during encoder flush due to PyAV
        # reading uninitialized memory when frame is None during flush)
        # See: https://github.com/PyAV-Org/PyAV/issues/397
        #      https://github.com/PyAV-Org/PyAV/discussions/933
        if packet.dts is not None and (packet.dts < -900_000 or packet.dts > 1_000_000_000_000):
            packet.dts = None

        # Advance by at least one tick of the muxer's time base,
        # which start_encoding may have coarsened (MP4/TS into
        # AVI/MKV): +1 in the cached finer base can round to the
        # same muxer tick and strict muxers reject the
        # non-monotonic DTS.
        step = 1
        out_tb = (self.out_stream.time_base
                  if self.out_stream is not None else None)
        if out_tb is not None and self.out_time_base:
            ratio = out_tb / self.out_time_base
            step = max(1, -(-ratio.numerator // ratio.denominator))

        if packet.dts is not None:
            if packet.dts <= self.last_dts:
                packet.dts = self.last_dts + step
        else:
            # When DTS is None, use PTS as fallback (common for keyframes without B-frame reordering)
            # Ensure we don't use the sentinel value to avoid extremely negative DTS
            pts_value = packet.pts if packet.pts is not None else 0
            if not getattr(self, '_dts_started', False):
                # First packet with None DTS, use PTS. (last_dts
                # < 0 cannot mean "nothing emitted": B-frame
                # streams legitimately start at negative DTS.)
                packet.dts = pts_value
            else:
                # Subsequent packets, ensure monotonic increase
                packet.dts = self.last_dts + step
        # Ensure PTS >= DTS (required by all container formats).
        # Separate from the monotonicity check above because
        # remux_segment may produce packets with DTS > PTS when
        # adjusting for B-frame delays after an encoded segment.
        if packet.pts is not None and packet.pts < packet.dts:
            packet.pts = packet.dts
        self.last_dts = packet.dts
        self._dts_started = True

        # Track the typical duration from valid packets; the fill-in
        # for missing durations happens at the top of this method.
        if packet.duration is not None and packet.duration > 0:
            self.typical_frame_duration = packet.duration

    def _probe_source_interlaced(self) -> bool:
        """Whether the source video is interlaced, from its first
        decodable frame. The encoder flags in _ensure_enc_codec need
        this before the first recode runs. PyAV does not expose the
        stream's field order, but decoded frames carry
        interlaced_frame, so probe with a throwaway container (the
        cutter's own input container keeps its position)."""
        if self._source_interlaced is None:
            self._source_interlaced = False
            try:
                with av.open(self.media_container.path, 'r',
                             metadata_errors='ignore') as probe:
                    stream = next(s for s in probe.streams
                                  if s.type == 'video')
                    for frame in probe.decode(stream):
                        self._source_interlaced = bool(frame.interlaced_frame)
                        break
            except Exception:
                self._source_interlaced = False
        return self._source_interlaced

    def _ensure_enc_codec(self) -> None:
        """Initialize enc_codec if not already set."""
        if self.enc_codec is not None:
            return

        muxing_codec = self.out_stream.codec_context
        enc_codec = cast(VideoCodecContext, CodecContext.create(self.codec_name, 'w'))

        # A missing or zero declared rate must not reach the encoder
        # (Fraction(1, rate) below raises on both); fall back to the
        # stream's measured rates.
        rate = muxing_codec.rate
        if not rate and self.in_stream is not None:
            rate = self.in_stream.average_rate or self.in_stream.guessed_rate
        # A declared rate can be the stream time base in disguise
        # ("1000 fps" from a 1/1000 time base when no frame rate is
        # declared); mpeg2video refuses to open at such a rate.
        # When it wildly disagrees with frame count over duration,
        # use the measured rate.
        try:
            n_frames = len(self.media_container.video_frame_times)
            duration = Fraction(self.media_container.duration)
            if n_frames > 0 and duration > 0:
                actual = Fraction(n_frames, 1) / duration
                if not rate or not (Fraction(1, 2) <= rate / actual <= 2):
                    rate = actual
        except Exception:
            pass
        if rate:
            enc_codec.rate = rate
        enc_codec.options.update(self.encoding_options)
        if 'q' in self.encoding_options:
            # The 'q' options entry alone does not put the MPEG-2 /
            # MPEG-4 encoder into fixed-quantizer mode under PyAV:
            # the encoder stays in bitrate mode at whatever bitrate
            # the context happens to carry (the 200 kb/s factory
            # default when the source stream declares none), and the
            # recode comes out visibly blockier than the source -
            # measured on a DVD cut, the head I-frame was 23 KB at
            # 40 dB where a true q=1 encode gives 72 KB at 45 dB.
            # The context's qscale flag is what actually engages
            # fixed-quantizer mode; the 'q' value then applies.
            enc_codec.qscale = True

        # Leaving this here for future consideration: manually setting the bframe count seems to make sense in principle.
        # But atleast in the test suite, it seemed to cause more issues that in solves.
        # metadata_b_frames = max(self.in_stream.codec_context.max_b_frames, 1 if self.in_stream.codec_context.has_b_frames else 0)
        # enc_codec.max_b_frames = metadata_b_frames

        enc_codec.width = muxing_codec.width
        enc_codec.height = muxing_codec.height
        # pix_fmt can be None when the demuxer did not populate it
        # from the stream header; assigning None raises TypeError.
        # Fall back to yuv420p; _scale_frame_if_needed converts
        # decoded frames to the encoder format.
        raw_pix_fmt = muxing_codec.pix_fmt or 'yuv420p'
        pix_fmt = _DEPRECATED_YUVJ.get(raw_pix_fmt, raw_pix_fmt)
        enc_codec.pix_fmt = pix_fmt
        # Color metadata follows the source, so recoded segments
        # signal the same range/primaries/transfer/matrix as the
        # copied material around them. A full-range source spelled
        # yuvj* (see _DEPRECATED_YUVJ) forces JPEG range.
        for attr in ('color_range', 'color_primaries', 'color_trc',
                     'colorspace'):
            try:
                value = getattr(muxing_codec, attr, None)
                if attr == 'color_range' and pix_fmt != muxing_codec.pix_fmt:
                    value = 2  # AVCOL_RANGE_JPEG
                if value is not None:
                    setattr(enc_codec, attr, value)
            except Exception:
                pass

        if muxing_codec.sample_aspect_ratio is not None:
            enc_codec.sample_aspect_ratio = muxing_codec.sample_aspect_ratio
        # MPEG-2 always encodes at the frame-rate time base.
        # MPEG-4 Visual caps vop_time_increment_resolution
        # (time_base.den) at 16 bits, so a 1/90000 output base
        # fails avcodec_open2 there too; use the frame-rate base
        # and rescale packets back (see _rescale_mpeg2_packets).
        self._enc_frame_rate_tb = (
            self.codec_name == 'mpeg2video'
            or (self.codec_name == 'mpeg4'
                and self.out_time_base.denominator > 65535))
        if self._enc_frame_rate_tb:
            # rate can be a measured frames/duration fraction
            # whose reciprocal denominator exceeds MPEG-4's
            # 16-bit vop_time_increment_resolution limit.
            tb = Fraction(1, rate) if rate else Fraction(1, 25)
            enc_codec.time_base = tb.limit_denominator(65535)
        else:
            enc_codec.time_base = self.out_time_base

        if self.video_settings.quality == VideoExportQuality.SOURCE_MATCHED and self.video_settings.source_bitrate:
            # LosslessCutter: drive the recode at the measured source bitrate.
            enc_codec.bit_rate = self.video_settings.source_bitrate
        elif (muxing_codec.bit_rate is not None
                and self.video_settings.quality
                != VideoExportQuality.LOSSLESS):
            # Not in LOSSLESS mode: a non-zero bit_rate alongside
            # crf puts libvpx into constrained-quality mode, capping
            # VP8 recodes at the source bitrate instead of encoding
            # at crf quality (measured 20% smaller at crf 4 with a
            # 200 kb/s cap). VP9 lossless / AV1 crf 0 ignore it, but
            # there is no reason to pass it in CRF mode at all.
            enc_codec.bit_rate = muxing_codec.bit_rate
        if muxing_codec.bit_rate_tolerance is not None:
            enc_codec.bit_rate_tolerance = muxing_codec.bit_rate_tolerance
        enc_codec.codec_tag = muxing_codec.codec_tag
        enc_codec.thread_type = "FRAME"
        # libx264 reads the same flag (b_interlaced); Baseline
        # profile has no interlacing in the H.264 spec.
        if self.codec_name in ('mpeg2video', 'mpeg4', 'h264') \
                and self.encoding_options.get('profile') != 'baseline' \
                and self._probe_source_interlaced():
            # Interlaced source: without this flag the encoder
            # writes the recoded cut-point frames as progressive
            # pictures even though their content is two fields, so
            # players show them un-deinterlaced (visible combing)
            # while the copied frames around them are flagged
            # correctly. AV_CODEC_FLAG_INTERLACED_DCT makes the
            # encoder honour each frame's interlaced /
            # top-field-first properties (which the decoder already
            # supplies) at no quality cost - measured identical MAD
            # to the progressive encode. INTERLACED_ME must NOT be
            # added: with frame pictures it wrecked quality in
            # testing (MAD ~13 vs ~1-2 at q=1 on DVD material).
            enc_codec.flags |= 1 << 18  # AV_CODEC_FLAG_INTERLACED_DCT
        self.enc_last_pts = -1
        self.enc_codec = enc_codec

    def segment(self, cut_segment: CutSegment) -> list[Packet]:
        if cut_segment.require_recode:
            packets = self.recode_segment(cut_segment)
        elif self._should_hybrid_recode_cra(cut_segment):
            # CRA GOP with leading pictures: recode leading pics, remux rest.
            # Flush first: if the previous segment was a recode, its
            # buffered frames are still in the encoder, and feeding
            # this GOP's leading pictures into the same instance would
            # let it reference/reorder across the cut. After a remux
            # segment there is no encoder and this is a no-op.
            packets = self.flush_encoder()
            packets.extend(self.hybrid_recode_cra_segment(cut_segment))
            # Update tracking variables (same as remux path)
            self.last_remuxed_segment_gop_index = cut_segment.gop_index
            self.is_first_remuxed_segment = False
        else:
            packets = self.flush_encoder()
            packets.extend(self.remux_segment(cut_segment))
            # Update tracking variables for hybrid CRA recoding
            self.last_remuxed_segment_gop_index = cut_segment.gop_index
            self.is_first_remuxed_segment = False

        self.segment_start_in_output += cut_segment.end_time - cut_segment.start_time

        for packet in packets:
            self._fix_packet_timestamps(packet)

        return packets

    def close(self) -> None:
        if self.input_av_container is not None:
            try:
                self.input_av_container.close()
            except Exception:
                pass
            self.input_av_container = None

    def finish(self) -> list[Packet]:
        packets = self.flush_encoder()
        for packet in packets:
            self._fix_packet_timestamps(packet)

        self.close()

        return packets

    def recode_segment(self, s: CutSegment) -> list[Packet]:
        if not self.encoder_inited:
            self.init_encoder()
        result_packets = []

        self._ensure_enc_codec()
        assert self.enc_codec is not None

        # Prime decoder from the previous GOP. Upstream did this only for
        # HEVC RASL frames, but open-GOP streams (MPEG-4 ASP in AVI, many
        # broadcast captures) have trailing B-frames that reference the
        # previous GOP's last P frame; without priming the decoder drops
        # them and the cut silently loses frames. Priming costs one extra
        # GOP of decoding per recode segment; frames before the segment
        # start are filtered out below by pts.
        decoder_priming_dts = None
        if s.gop_index > 0:
            decoder_priming_dts = self.media_container.gop_start_times_dts[s.gop_index - 1]

        for frame in self.fetch_frame(s.gop_start_dts, s.gop_end_dts, s.end_time, decoder_priming_dts):
            self._check_cancelled()
            assert frame.pts is not None, "Frame pts should not be None after decoding"
            in_tb = frame.time_base if frame.time_base is not None else self.in_time_base
            if frame.pts * in_tb < s.start_time:
                continue
            if frame.pts * in_tb >= s.end_time:
                break

            out_tb = (self.enc_codec.time_base
                      if getattr(self, '_enc_frame_rate_tb', False)
                      else self.out_time_base)

            # Exact Fraction math, rounded once. Three separate int()
            # truncations (subtract, rescale, offset) each dropped up
            # to a tick; when the time bases differ (MKV 1/1000 in,
            # 1/25 out) consecutive frames could collide onto one pts
            # and get bumped a full tick late by the guard below.
            pts_sec = frame.pts * in_tb - s.start_time + self.segment_start_in_output
            frame.pts = round(pts_sec / out_tb)
            frame.time_base = out_tb

            if frame.pts <= self.enc_last_pts:
                frame.pts = int(self.enc_last_pts + 1)
            self.enc_last_pts = frame.pts

            frame.pict_type = PictureType.NONE
            frame = self._scale_frame_if_needed(frame)
            result_packets.extend(self.enc_codec.encode(frame))

        if getattr(self, '_enc_frame_rate_tb', False):
            self._rescale_mpeg2_packets(result_packets)
        return result_packets

    def _rescale_mpeg2_packets(self, packets: list[Packet]) -> None:
        """MPEG-2 encoder packets carry the frame-rate time base
        (1/25), not the output stream's (1/90000 in .mpg, 1/1000 in
        .mkv). Rescale pts, dts and duration into the output time
        base; duration used to be left at 1 tick of 1/25 relabeled
        as output units, which also poisoned typical_frame_duration
        with that 1."""
        for p in packets:
            if p.time_base is not None:
                if p.pts is not None:
                    p.pts = round(p.pts * p.time_base / self.out_time_base)
                if p.dts is not None:
                    p.dts = round(p.dts * p.time_base / self.out_time_base)
                if p.duration is not None and p.duration > 0:
                    p.duration = max(
                        1, round(p.duration * p.time_base
                                 / self.out_time_base))
            p.time_base = self.out_time_base

    def remux_segment(self, s: CutSegment) -> list[Packet]:
        result_packets = []

        for packet in self.fetch_packet(s.gop_start_dts, s.gop_end_dts):
            # LosslessCutter: a GOP's decode range can contain packets whose
            # pts belongs to a neighbouring segment (open-GOP trailing
            # B-frames). Copying them here as well would duplicate frames
            # the neighbouring recode segment already emitted.
            if packet.pts is not None:
                pkt_time = packet.pts * self.in_time_base
                if pkt_time < s.start_time or pkt_time >= s.end_time:
                    continue
            # GOP 0 of a CRA stream: RASL leading pictures were
            # dropped from the frame grid as head orphans (their
            # references are not in the file), but interleaved
            # RASL packets pass the pts filter above. Never copy
            # them out.
            if (s.gop_index == 0 and self.codec_name == 'hevc'
                    and self.media_container.gop_has_rasl
                    and self.media_container.gop_has_rasl[0]
                    and is_rasl_nal_type(
                        get_h265_nal_unit_type(bytes(packet)))):
                continue
            # Exact Fraction math, rounded once into the output
            # time base (same as recode_segment): truncating the
            # segment start to whole input ticks first drifted
            # timestamps by a tick on time bases that do not divide
            # the frame duration evenly (24 fps in 1/1000 MKV).
            pts = packet.pts if packet.pts else 0
            packet.pts = round(
                (pts * self.in_time_base - s.start_time
                 + self.segment_start_in_output) / self.out_time_base)
            if packet.dts is not None:
                packet.dts = round(
                    (packet.dts * self.in_time_base - s.start_time
                     + self.segment_start_in_output)
                    / self.out_time_base)

            result_packets.extend(self.remux_bitstream_filter.filter(packet))

        result_packets.extend(self.remux_bitstream_filter.filter(None))

        self.remux_bitstream_filter.flush()
        return result_packets

    def _should_hybrid_recode_cra(self, s: CutSegment) -> bool:
        """
        Check if this segment should use hybrid recode (recode leading pictures only).
        This is needed when:
        1. GOP has RASL frames (they reference frames before the CRA)
        2. There's discontinuity before this point (content was skipped/cut)
        """
        # Check 1: GOP must have RASL frames
        if s.gop_index < 0 or s.gop_index >= len(self.media_container.gop_has_rasl):
            return False
        if not self.media_container.gop_has_rasl[s.gop_index]:
            return False

        # Check 2: Must have discontinuity before this point
        has_discontinuity = (
            (self.is_first_remuxed_segment and s.gop_index > 0) or
            (self.last_remuxed_segment_gop_index is not None and s.gop_index > self.last_remuxed_segment_gop_index + 1)
        )
        return has_discontinuity

    def hybrid_recode_cra_segment(self, s: CutSegment) -> list[Packet]:
        """
        Hybrid recode for CRA GOPs: recode only leading pictures (RASL/RADL),
        remux CRA + trailing pictures unchanged.
        """
        if not self.encoder_inited:
            self.init_encoder()

        result_packets: list[Packet] = []

        # Same reference point as remux_segment

        # Get leading boundary
        leading_end_dts = self.media_container.gop_leading_end_dts[s.gop_index]
        assert leading_end_dts is not None, "hybrid_recode_cra_segment called without leading pictures"

        self._ensure_enc_codec()
        assert self.enc_codec is not None

        # Decoder priming for RASL reference frames
        decoder_priming_dts = None
        if s.gop_index > 0:
            decoder_priming_dts = self.media_container.gop_start_times_dts[s.gop_index - 1]

        # Decode leading + CRA frames, collect packets for later remux
        collected_packets: list[Packet] = []
        all_frames: list[VideoFrame] = []

        for frame in self.fetch_frame(s.gop_start_dts, leading_end_dts, s.end_time,
                                       decoder_priming_dts, collected_packets):
            if frame.pts is not None:
                all_frames.append(frame)

        # Get CRA PTS (collected_packets has only non-leading packets, i.e., just CRA)
        assert len(collected_packets) > 0, "No CRA packet found in GOP"
        cra_pts = collected_packets[0].pts
        assert cra_pts is not None, "CRA packet has no PTS"

        # Get GOP start time to filter out priming frames from previous GOPs
        gop_start_time = self.media_container.gop_start_times_pts_s[s.gop_index]

        # Leading frames: PTS >= GOP start AND PTS < CRA PTS (will be encoded)
        # Filter by GOP start to exclude priming frames from previous GOPs
        leading_frames = [
            f for f in all_frames
            if f.pts is not None
            and f.pts * (f.time_base if f.time_base is not None else self.in_time_base) >= gop_start_time
            and f.pts < cra_pts
        ]
        leading_frames.sort(key=lambda f: f.pts if f.pts is not None else 0)

        # Encode leading frames with same timing formula as remux_segment
        for frame in leading_frames:
            assert frame.pts is not None
            in_tb = (frame.time_base if frame.time_base is not None
                     else self.in_time_base)
            frame.pts = round(
                (frame.pts * in_tb - s.start_time
                 + self.segment_start_in_output) / self.out_time_base)
            frame.time_base = self.out_time_base

            if frame.pts <= self.enc_last_pts:
                frame.pts = int(self.enc_last_pts + 1)
            self.enc_last_pts = frame.pts

            frame.pict_type = PictureType.NONE
            frame = self._scale_frame_if_needed(frame)
            result_packets.extend(self.enc_codec.encode(frame))

        result_packets.extend(self.flush_encoder())

        # Fix encoder DTS
        for p in result_packets:
            if p.dts is None or p.dts > 1_000_000_000_000:
                p.dts = p.pts

        # Remux: collected packets (CRA, leading already filtered in fetch_frame) + trailing
        # Handle in one loop with same timing as remux_segment
        remux_packets = list(collected_packets)
        # When the CRA packet is also the GOP's last, fetch_frame
        # already collected it; fetching again would seek back
        # and append it a second time.
        if leading_end_dts < s.gop_end_dts:
            # leading_end_dts is already in collected_packets;
            # fetch strictly after it, and not at all when the
            # demux is already past the GOP (fetch_packet would
            # seek back and re-yield the CRA packet).
            saved = self.demux_saved_packet
            saved_dts = None
            if saved is not None:
                saved_dts = (saved.dts if saved.dts is not None
                             else saved.pts)
            if saved_dts is None or saved_dts <= s.gop_end_dts:
                remux_packets.extend(self.fetch_packet(
                    leading_end_dts + 1, s.gop_end_dts))

        for packet in remux_packets:
            pts = packet.pts if packet.pts else 0
            packet.pts = round(
                (pts * self.in_time_base - s.start_time
                 + self.segment_start_in_output) / self.out_time_base)
            if packet.dts is not None:
                packet.dts = round(
                    (packet.dts * self.in_time_base - s.start_time
                     + self.segment_start_in_output)
                    / self.out_time_base)
            result_packets.extend(self.remux_bitstream_filter.filter(packet))

        result_packets.extend(self.remux_bitstream_filter.filter(None))
        self.remux_bitstream_filter.flush()

        return result_packets

    def flush_encoder(self) -> list[Packet]:
        if self.enc_codec is None:
            return []

        result_packets = self.enc_codec.encode()

        if getattr(self, '_enc_frame_rate_tb', False):
            self._rescale_mpeg2_packets(result_packets)

        self.enc_codec = None
        return result_packets

    def _scale_frame_if_needed(self, frame: VideoFrame) -> VideoFrame:
        """Scale/convert frame to the encoder's dimensions and pixel
        format if needed, using bilinear interpolation.

        The format conversion covers full-range sources: decoded
        frames arrive as yuvj420p while the encoder is set to
        yuv420p + JPEG range (see _DEPRECATED_YUVJ), and encoders
        that reject yuvj420p also reject yuvj420p frames.
        """
        if self.enc_codec is None:
            return frame

        if (frame.width == self.enc_codec.width
                and frame.height == self.enc_codec.height
                and frame.format.name == self.enc_codec.pix_fmt):
            return frame

        if (frame.width == self.enc_codec.width
                and frame.height == self.enc_codec.height
                and _DEPRECATED_YUVJ.get(frame.format.name)
                == self.enc_codec.pix_fmt):
            # Same samples, deprecated full-range name: relabel by
            # copying planes. reformat() would run libswscale,
            # which converts full-range [0..255] samples down to
            # limited [16..235] while the encoder tags them JPEG
            # range, washing out recoded frames against the
            # copied GOPs around them.
            import numpy as np
            out = VideoFrame(frame.width, frame.height,
                             self.enc_codec.pix_fmt)
            for src_p, dst_p in zip(frame.planes, out.planes):
                src_arr = np.frombuffer(
                    src_p, dtype=np.uint8).reshape(
                        src_p.height, src_p.line_size)
                dst_arr = np.frombuffer(
                    dst_p, dtype=np.uint8).reshape(
                        dst_p.height, dst_p.line_size)
                w = min(src_p.width, dst_p.width)
                dst_arr[:, :w] = src_arr[:, :w]
            out.pts = frame.pts
            out.time_base = frame.time_base
            out.pict_type = frame.pict_type
            out.color_range = 2  # AVCOL_RANGE_JPEG
            return out

        # reformat() preserves pts/time_base
        return frame.reformat(
            width=self.enc_codec.width,
            height=self.enc_codec.height,
            format=self.enc_codec.pix_fmt,
            interpolation='BILINEAR'
        )

    def _check_cancelled(self) -> None:
        if self.cancel_object is not None and self.cancel_object.cancelled:
            raise InterruptedError("export cancelled")

    def _seek_back(self, target_dts: int, attempt: int = 0) -> bool:
        """Seek to well before target_dts and restart the demux
        iterator. False when the seek was refused. Each retry
        backs up further (30 s, 60 s, then the start): repeating
        the identical seek on a byte-estimated PS/TS stream lands
        on the identical late packet and drops the segment."""
        backoff_s = 30 * (2 ** attempt) if attempt < 2 else None
        t = (int(target_dts - backoff_s / self.in_time_base)
             if backoff_s is not None else 0)
        try:
            self.input_av_container.seek(max(0, t), stream=self.in_stream)
        except Exception:
            return False
        # An existing demux iterator does not honor a seek done
        # behind its back, so restart on a fresh one.
        self.demux_saved_packet = None
        self.demux_iter = self.input_av_container.demux(self.in_stream)
        return True

    def fetch_packet(self, target_dts: int, end_dts: int) -> Generator[Packet, None, None]:
        # Reset per call: a zero-yield call must not inherit the
        # previous call's last DTS (fetch_frame's drained check
        # would misclassify the GOP).
        self._fetch_last_yielded_dts = None
        yielded = False
        seeks = 0
        # First, check if we have a saved packet from previous call
        if self.demux_saved_packet is not None:
            saved_dts = (self.demux_saved_packet.dts
                         if self.demux_saved_packet.dts is not None
                         else (self.demux_saved_packet.pts
                               if self.demux_saved_packet.pts is not None
                               else -100_000_000))
            if saved_dts >= target_dts:
                if saved_dts <= end_dts:
                    packet = self.demux_saved_packet
                    self.demux_saved_packet = None
                    yielded = True
                    self._fetch_last_yielded_dts = saved_dts
                    yield packet
                elif seeks < 3 and self._seek_back(target_dts, seeks):
                    # The demux is already past this segment (a
                    # previous seek landed late, or the target moved
                    # backward): returning here would silently drop
                    # the whole segment. Seek back and retry.
                    seeks += 1
                else:
                    return
            else:
                # Saved packet is before our target, clear it
                self.demux_saved_packet = None

        while True:
            seeked = False
            for packet in self.demux_iter:
                self._check_cancelled()
                in_dts = (packet.dts if packet.dts is not None
                          else (packet.pts if packet.pts is not None
                                else -100_000_000))

                # Skip packets before target_dts
                if packet.pts is None or in_dts < target_dts:
                    diff = (target_dts - in_dts) * self.in_time_base
                    if in_dts > 0 and diff > 120 and seeks < 3:
                        if not self._seek_back(target_dts, seeks):
                            # Seek refused: keep scanning
                            # sequentially; the skip check above
                            # still lands on the right packet, just
                            # slower.
                            seeks = 3
                            continue
                        seeks += 1
                        seeked = True
                        break
                    continue

                # Check if packet exceeds end_dts
                if in_dts > end_dts:
                    if not yielded and seeks < 3 \
                            and self._seek_back(target_dts, seeks):
                        # Already past the segment having yielded
                        # nothing: a seek landed late (byte-estimated
                        # on MPEG-PS/TS). Seek back and retry instead
                        # of silently dropping the segment.
                        seeks += 1
                        seeked = True
                        break
                    # Save this packet for next call and stop iteration
                    self.demux_saved_packet = packet
                    return

                # Packet is in our target range, yield it
                yielded = True
                self._fetch_last_yielded_dts = in_dts
                yield packet
            if not seeked:
                if not yielded and seeks < 3 and self._seek_back(target_dts, seeks):
                    # Demux exhausted having yielded nothing: the
                    # iterator was already past the segment (late
                    # seek). Retry from before the target.
                    seeks += 1
                    continue
                return

    def fetch_frame(self, gop_start_dts: int, gop_end_dts: int, end_time: Fraction, decoder_priming_dts: int | None = None, collect_packets: list[Packet] | None = None) -> Generator[VideoFrame, None, None]:
        # Check if previous iteration consumed exactly to this GOP start
        continuous = self._last_fetch_end_dts is not None and (self._last_fetch_end_dts in (gop_end_dts, gop_start_dts))
        self._last_fetch_end_dts = gop_end_dts

        # Choose actual start DTS. Allow priming from previous GOP unless we're either still in the same GOP or continuing to the next one.
        start_dts = gop_start_dts if continuous else (decoder_priming_dts if decoder_priming_dts is not None else gop_start_dts)

        # Initialize or reset for new GOP boundary unless continuous
        if self.frame_buffer_gop_dts != gop_start_dts and not continuous:
            self.frame_buffer = []
            self.frame_buffer_gop_dts = gop_start_dts
            self._gop_drained_end_dts = None
            self.decoder.flush_buffers()

        # Same GOP already demuxed in full by a previous segment:
        # its remaining frames are in frame_buffer and the decoder
        # is flushed. Drain the buffer only; fetching again would
        # seek back and re-decode duplicates (or crash on the
        # flushed decoder). If only part of the GOP was drained
        # (hybrid leading pictures), reset and decode it afresh.
        if (self.frame_buffer_gop_dts == gop_start_dts
                and self._gop_drained_end_dts is not None):
            if (self._gop_drained_end_dts >= gop_end_dts
                    and collect_packets is None):
                # Frames may still sit in the decoder's delay
                # (early-return path); flush them into the buffer
                # before draining.
                try:
                    for frame in self.decoder.decode(None):
                        heapq.heappush(
                            self.frame_buffer,
                            FrameHeapItem(frame.pts, frame))
                except Exception:
                    pass
                while self.frame_buffer:
                    next_frame = self.frame_buffer[0]
                    frame = next_frame.frame
                    frame_time_base = frame.time_base if frame.time_base is not None else self.in_time_base
                    if (next_frame.pts is not None
                            and next_frame.pts * frame_time_base < end_time):
                        heapq.heappop(self.frame_buffer)
                        yield frame
                    else:
                        break
                return
            self.frame_buffer = []
            self._gop_drained_end_dts = None
            self.decoder.flush_buffers()
            self._seek_back(gop_start_dts)

        # If asked to start earlier than GOP, seek and clear state (skip if continuous)
        if start_dts < gop_start_dts and not continuous:
            try:
                self.decoder.flush_buffers()
                self.frame_buffer = []
                self._gop_drained_end_dts = None
                # Seek well before the priming point, clamped at 0:
                # start_dts is a DTS (seek takes PTS-domain values,
                # and DTS can be negative near the start), and
                # byte-estimated seeks on MPEG-PS/TS can land late.
                # Landing early is harmless - fetch_packet skips
                # packets before start_dts - while landing past it
                # loses priming frames or the whole segment.
                margin = int(30 / self.in_time_base)
                self.input_av_container.seek(
                    max(0, start_dts - margin), stream=self.in_stream)
                self.demux_saved_packet = None
              # Recreate demux iterator after an explicit seek to ensure position is honored
                self.demux_iter = self.input_av_container.demux(self.in_stream)

            except Exception:
                pass

        # Process packets and yield frames when safe
        current_dts = gop_start_dts

        for packet in self.fetch_packet(start_dts, gop_end_dts):
            current_dts = packet.dts if packet.dts is not None else current_dts

            # Collect packets for remuxing if requested (hybrid recode path)
            # Skip: priming packets (dts < gop_start_dts), leading pictures (RASL/RADL)
            if collect_packets is not None:
                packet_dts = packet.dts if packet.dts is not None else current_dts
                should_collect = packet_dts >= gop_start_dts  # Skip priming packets
                if should_collect and self.codec_name == 'hevc':
                    nal_type = get_h265_nal_unit_type(bytes(packet))
                    if is_leading_picture_nal_type(nal_type):
                        should_collect = False
                if should_collect:
                    collect_packets.append(copy_packet(packet))

            # Decode packet and add frames to buffer. One corrupt
            # packet must not abort the export; skip it like the
            # preview and audio paths do.
            try:
                frames = self.decoder.decode(packet)
            except av.error.InvalidDataError:
                frames = []
            for frame in frames:
                heap_item = FrameHeapItem(frame.pts, frame)
                heapq.heappush(self.frame_buffer, heap_item)

            # Release frames that are safe (buffer_lowest_pts <= current_dts)
            BUFFERED_FRAMES_COUNT = 15 # We need this to be quite high, b/c GENPTS is on and we can't know if the pts values are real or fake
            while len(self.frame_buffer) > BUFFERED_FRAMES_COUNT:
                lowest_heap_item = self.frame_buffer[0]  # Peek at heap minimum
                frame = lowest_heap_item.frame
                frame_pts = lowest_heap_item.pts if lowest_heap_item.pts is not None else -1
                frame_time_base = frame.time_base if frame.time_base is not None else self.in_time_base

                # Only process frames that are safe to release (frame_pts <= current_dts)
                if frame_pts <= current_dts:
                    if frame_pts * frame_time_base < end_time:
                        heapq.heappop(self.frame_buffer)  # Remove from heap
                        yield frame
                    else:
                        # Safe frame is beyond end_time - we're done since all frames from now would be beyond end time.
                        # If the whole GOP was already demuxed, mark
                        # it drained so a later same-GOP segment
                        # drains the buffer instead of seeking back
                        # and re-decoding duplicates into it.
                        if (getattr(self, '_fetch_last_yielded_dts', None)
                                is not None
                                and self._fetch_last_yielded_dts
                                >= gop_end_dts):
                            self._gop_drained_end_dts = gop_end_dts
                        return
                else:
                    break

        # The GOP is fully demuxed into frame_buffer; a later
        # segment in the same GOP drains the buffer (above)
        # instead of fetching again.
        self._gop_drained_end_dts = gop_end_dts

        # Final flush of the decoder
        try:
            for frame in self.decoder.decode(None):
                heap_item = FrameHeapItem(frame.pts, frame)
                heapq.heappush(self.frame_buffer, heap_item)
        except Exception:
            pass

        # Yield remaining frames within time range
        while self.frame_buffer:
            # Peek at the next frame without popping it
            next_frame = self.frame_buffer[0]
            frame = next_frame.frame
            frame_time_base = frame.time_base if frame.time_base is not None else self.in_time_base

            if (next_frame.pts is not None and
                next_frame.pts * frame_time_base < end_time):
                # Frame is within time range, pop and yield it
                heapq.heappop(self.frame_buffer)
                yield frame
            else:
                # Frame is outside time range, stop processing (leave it in buffer)
                break
