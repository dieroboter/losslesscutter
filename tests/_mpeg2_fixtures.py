"""Synthetic MPEG-2 fixtures for the preview tests, built with PyAV.

These used to shell out to a system ffmpeg with -top, which newer
ffmpeg builds reject ("Codec AVOption top is not a encoding option").
PyAV's mpeg2video encoder writes top_field_first=0 whatever options it
is given (field_order and top have no effect on the bit), so a
top-field-first fixture is encoded the same way and the
top_field_first bit is then set in every picture coding extension.
That bit is display-order metadata: decoders and bwdif honour it, and
the coded fields are untouched.
"""
from fractions import Fraction

import av
import numpy as np

W, H = 720, 576
FPS = 25


def _frame(index: int, top_first: bool) -> av.VideoFrame:
    """One woven 720x576 frame: gradient plus a white box that moves
    every field, so the two fields differ clearly on moving content.
    Even rows are the top field, odd rows the bottom field; which of
    them is temporally first follows `top_first`."""
    img = np.zeros((H, W, 3), dtype=np.uint8)
    img[:, :, 0] = np.linspace(0, 200, W, dtype=np.uint8)[None, :]
    img[:, :, 1] = np.linspace(0, 200, H, dtype=np.uint8)[:, None]
    for parity in (0, 1):
        order = parity if top_first else 1 - parity
        field_index = index * 2 + order
        bx = (field_index * 17) % (W - 140)
        rows = img[parity::2]
        rows[40:100, bx:bx + 120] = (255, 255, 255)
        rows[50:90, bx + 10:bx + 110] = (0, 0, 0)
        img[parity::2] = rows
    frame = av.VideoFrame.from_ndarray(img, format="rgb24")
    frame = frame.reformat(format="yuv420p")
    frame.pts = index
    frame.time_base = Fraction(1, FPS)
    return frame


def _with_top_field_first(packet) -> av.Packet:
    """Copy of an encoded packet with the top_field_first bit set in
    its picture coding extension. Layout after the 00 00 01 B5 start
    code: extension ID nibble (8 = picture coding), f_code 16 bits,
    intra_dc_precision 2 bits, picture_structure 2 bits, then the bit
    as the MSB of the fourth byte after the start code. Done at packet
    level, before muxing: in the muxed program stream a start code can
    straddle PES packets and stop being contiguous bytes."""
    data = bytearray(bytes(packet))
    count = 0
    start = 0
    while True:
        ext = data.find(b"\x00\x00\x01\xb5", start)
        if ext < 0:
            break
        if data[ext + 4] >> 4 == 8:
            data[ext + 7] |= 0x80
            count += 1
        start = ext + 4
    if count != 1:
        raise AssertionError(
            f"packet pts={packet.pts}: found {count} picture coding "
            f"extensions, expected 1")
    out = av.Packet(bytes(data))
    out.pts = packet.pts
    out.dts = packet.dts
    out.duration = packet.duration
    out.stream = packet.stream
    out.is_keyframe = packet.is_keyframe
    out.time_base = packet.time_base
    return out


def write_mpeg2(path, *, seconds: int, interlaced: bool = True,
                top_first: bool = True, sar: Fraction | None = None) -> None:
    """Write a 720x576 MPEG-2 program stream (VOB) fixture."""
    frames = FPS * seconds
    container = av.open(str(path), "w", format="vob")
    stream = container.add_stream("mpeg2video", rate=FPS)
    stream.width, stream.height = W, H
    stream.pix_fmt = "yuv420p"
    stream.codec_context.qmin = stream.codec_context.qmax = 2
    if interlaced:
        # INTERLACED_DCT | INTERLACED_ME
        stream.codec_context.flags |= (1 << 18) | (1 << 13)
    if sar is not None:
        stream.codec_context.sample_aspect_ratio = sar
    packets = []
    for index in range(frames):
        packets += stream.encode(_frame(index, top_first))
    packets += stream.encode(None)
    if len(packets) != frames:
        raise AssertionError(
            f"{path}: encoder produced {len(packets)} packets for "
            f"{frames} frames")
    for packet in packets:
        if interlaced and top_first:
            packet = _with_top_field_first(packet)
        container.mux(packet)
    container.close()
