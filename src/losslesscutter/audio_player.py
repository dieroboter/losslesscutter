"""Audio preview playback: PyAV decodes, Qt's QAudioSink plays.

The video preview (player.py) is a custom frame-accurate PyAV decoder, so
audio follows the same route instead of a second media player: PyAV
decodes the first audio track to PCM and QAudioSink writes it to the
default output device. Playback position comes from the sink (samples
actually played), which makes audio the master clock for the video
frames while sound is on.

QAudioSink lives in QtMultimedia, which ships in PySide6-Addons, not
PySide6-Essentials. When it (or an output device) is unavailable the app
still runs: QT_AUDIO_AVAILABLE is False / play() fails with a message
and the window falls back to silent, timer-clocked playback.

Times everywhere are seconds relative to the container start, the same
units as PreviewPlayer.frame_time.
"""
from __future__ import annotations

import av
from PySide6.QtCore import QObject, QTimer, Signal, Slot

try:
    from PySide6.QtMultimedia import (
        QAudio, QAudioFormat, QAudioSink, QMediaDevices,
    )
    QT_AUDIO_AVAILABLE = True
except Exception:  # PySide6-Addons not installed
    QT_AUDIO_AVAILABLE = False

OUT_RATE = 48000
OUT_CHANNELS = 2
_BYTES_PER_SAMPLE = 2  # s16
# Channel count -> PyAV resampler layout, for devices whose
# preferred format is not stereo.
_LAYOUTS = {1: "mono", 2: "stereo", 4: "quad", 6: "5.1", 8: "7.1"}
_PUMP_MS = 20
_BUFFER_BYTES = 1 << 15
# End-of-track slack for the processed-time check in _track_finished:
# the sink may report up to this far behind the bytes handed to it.
_FINISH_EPSILON_US = 100_000


class PcmDecoder:
    """Seekable PCM source over a file's first audio track. Pure PyAV
    (no Qt), so the decode/resample pipeline is testable headless."""

    def __init__(self, path: str, rate: int = OUT_RATE,
                 channels: int = OUT_CHANNELS) -> None:
        self._container = av.open(path)
        stream = next(
            (s for s in self._container.streams
             if s.type == "audio" and s.time_base is not None), None)
        if stream is None:
            self._container.close()
            raise ValueError("No audio stream in this file.")
        self._stream = stream
        self.rate = rate
        self.channels = channels
        start = self._container.start_time
        self.start_offset = (start / av.time_base) if start is not None else 0.0
        try:
            self._resampler = self._new_resampler()
        except Exception:
            # Construction failed: nobody else holds the container
            # to close it (the player's _decoder stays None).
            self._container.close()
            raise

    def _new_resampler(self) -> av.AudioResampler:
        # The layout must match the sink's channel count exactly:
        # when the device rejects 48 kHz stereo and prefers a
        # multichannel format, feeding mono PCM into a 6-channel
        # sink played everything 6x too fast.
        layout = _LAYOUTS.get(self.channels)
        if layout is None:
            raise ValueError(
                f"Unsupported audio channel count: {self.channels}")
        return av.AudioResampler(format="s16", layout=layout, rate=self.rate)

    def close(self) -> None:
        try:
            self._container.close()
        except Exception:
            pass

    def _frames(self):
        """Yield decoded frames from the current position, skipping
        packets the decoder rejects as invalid data. Real files can
        carry a stray corrupt audio packet (a DVD merge tool left
        one as the very first packet of a file: valid stream, one
        240-byte fragment). PyAV's bulk decode aborts the whole
        track on such a packet, silencing playback entirely; other
        decoders skip it and resync on the next frame. Any other
        error still propagates."""
        stream = self._stream
        for packet in self._container.demux(stream):
            if packet.size == 0:
                continue
            try:
                frames = packet.decode()
            except av.error.InvalidDataError:
                continue
            yield from frames
        try:
            yield from stream.codec_context.decode(None)
        except av.error.InvalidDataError:
            pass

    def read_chunks(self, start_time: float):
        """Yield PCM byte chunks starting at start_time (relative
        seconds), trimmed to sample accuracy at the head."""
        stream = self._stream
        tb = stream.time_base
        target_abs = start_time + self.start_offset
        self._container.seek(
            max(0, int(target_abs / float(tb))), stream=stream,
            backward=True, any_frame=False)
        codec_context = getattr(stream, "codec_context", None)
        if codec_context is not None:
            codec_context.flush_buffers()
        # The seek invalidates anything the resampler had buffered.
        self._resampler = self._new_resampler()
        frame_bytes = self.channels * _BYTES_PER_SAMPLE
        drop = 0          # samples still to trim from the head
        silence = 0       # silent samples to prepend (late audio)
        armed = False     # drop computed from the first kept frame
        for frame in self._frames():
            if frame.pts is not None:
                f_start = float(frame.pts * tb) - self.start_offset
                f_dur = frame.samples / frame.sample_rate
                if f_start + f_dur <= start_time:
                    continue
                if not armed:
                    # First kept frame decides the head trim. Arm
                    # unconditionally: a later out-of-order frame
                    # starting before start_time must not trigger
                    # trimming mid-playback.
                    if f_start < start_time:
                        drop = int(round((start_time - f_start) * self.rate))
                    elif f_start > start_time:
                        # Audio begins after the requested position
                        # (track starts late, or the seek landed
                        # forward): pad with silence so the player's
                        # media clock stays aligned instead of the
                        # video lagging by the gap.
                        silence = int(round(
                            (f_start - start_time) * self.rate))
                    armed = True
            while silence > 0:
                n = min(silence, self.rate // 2)
                yield bytes(n * frame_bytes)
                silence -= n
            for out in self._resampler.resample(frame):
                data = out.to_ndarray().tobytes()
                if drop:
                    n = min(drop, len(data) // frame_bytes)
                    data = data[n * frame_bytes:]
                    drop -= n
                if data:
                    # Audio already emitted: a later timestamped
                    # frame must not insert the silence pad
                    # mid-stream (PTS-less leading frames yield
                    # before armed is set above).
                    armed = True
                    yield data
        for out in self._resampler.resample(None):
            data = out.to_ndarray().tobytes()
            if drop:
                n = min(drop, len(data) // frame_bytes)
                data = data[n * frame_bytes:]
                drop -= n
            if data:
                yield data


class AudioPlayer(QObject):
    """Plays a file's audio track from a given position. Lives on its
    own QThread; the window drives it through the command signals it is
    connected to (play/stop/set_volume/set_muted are slots)."""

    # Every signal carries the play_id of the run it belongs to, so
    # the window can drop signals queued by a run that has already
    # been stopped and replaced.
    position_changed = Signal(int, float)  # play_id, seconds played
    finished = Signal(int)                 # play_id; track played out
    failed = Signal(int, str)              # play_id; stay silent

    def __init__(self) -> None:
        super().__init__()
        self._decoder: PcmDecoder | None = None
        self._chunks = None
        self._sink = None
        self._io = None
        self._timer: QTimer | None = None
        self._pending = b""
        self._base = 0.0
        self._eof = False
        self._wrote_any = False
        self._written_bytes = 0
        self._bytes_per_sec = 0
        self._volume = 1.0
        self._muted = False
        self._frame_bytes = OUT_CHANNELS * _BYTES_PER_SAMPLE
        self._play_id = 0
        self.active = False

    # ------------------------------------------------------------ commands
    @Slot(int, str, float)
    def play(self, play_id: int, path: str, start_time: float) -> None:
        self._play_id = play_id
        self._teardown()
        if not QT_AUDIO_AVAILABLE:
            self.failed.emit(self._play_id, "Audio preview needs PySide6-Addons, which is not installed.")
            return
        device = QMediaDevices.defaultAudioOutput()
        if device.isNull():
            self.failed.emit(self._play_id, "No audio output device found.")
            return
        fmt = QAudioFormat()
        fmt.setSampleRate(OUT_RATE)
        fmt.setChannelCount(OUT_CHANNELS)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
        if not device.isFormatSupported(fmt):
            pref = device.preferredFormat()
            fmt.setSampleRate(pref.sampleRate())
            fmt.setChannelCount(pref.channelCount())
            fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
            if not device.isFormatSupported(fmt):
                self.failed.emit(self._play_id, "No usable audio output format found.")
                return
        try:
            self._decoder = PcmDecoder(
                path, rate=fmt.sampleRate(), channels=fmt.channelCount())
            self._chunks = self._decoder.read_chunks(start_time)
        except Exception as exc:
            self.failed.emit(self._play_id,
                             f"Audio preview unavailable: {exc}")
            self._teardown()
            return
        self._sink = QAudioSink(device, fmt)
        # Whole PCM frames only: 32768 is not a multiple of a
        # 5.1 frame (12 bytes), and a write split mid-frame can
        # corrupt channel alignment on multichannel devices.
        self._frame_bytes = fmt.channelCount() * _BYTES_PER_SAMPLE
        self._sink.setBufferSize(
            (_BUFFER_BYTES // self._frame_bytes) * self._frame_bytes)
        self._sink.setVolume(0.0 if self._muted else self._volume)
        self._io = self._sink.start()
        if self._io is None:
            self.failed.emit(self._play_id, "Could not open the audio output device.")
            self._teardown()
            return
        self._base = start_time
        self._eof = False
        self._wrote_any = False
        self._written_bytes = 0
        self._bytes_per_sec = (
            fmt.sampleRate() * fmt.channelCount() * _BYTES_PER_SAMPLE)
        self._pending = b""
        self.active = True
        self._timer = QTimer(self)
        self._timer.setInterval(_PUMP_MS)
        self._timer.timeout.connect(self._pump)
        self._timer.start()
        self._pump()

    @Slot()
    def stop(self) -> None:
        self._teardown()

    @Slot(float)
    def set_volume(self, volume: float) -> None:
        self._volume = max(0.0, min(1.0, volume))
        if self._sink is not None and not self._muted:
            self._sink.setVolume(self._volume)

    @Slot(bool)
    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        if self._sink is not None:
            self._sink.setVolume(0.0 if muted else self._volume)

    # ------------------------------------------------------------- pumping
    def _position(self) -> float:
        if self._sink is None:
            return self._base
        return self._base + self._sink.processedUSecs() / 1_000_000.0

    def _track_finished(self) -> bool:
        """True when the audio track has played out: every decoded
        chunk written to the sink and the sink has played it.

        The sink reaching IdleState is the direct signal, but it is
        not the only one: some backends never report Idle when the
        buffer drains, which left preview playback stuck on Pause
        at the end of a file (the window never got `finished`, so
        the first Space only stopped the already-ended playback
        and a second one was needed to restart). Two more signals
        cover that case, both gated on the decoder being exhausted
        with nothing left pending, so neither can fire mid-track:
        the sink has processed essentially all the bytes written
        to it, or its buffer is entirely free again.
        """
        if not (self._eof and not self._pending and self._wrote_any):
            return False
        if self._sink is None:
            return False
        if self._sink.state() == QAudio.State.IdleState:
            return True
        if self._bytes_per_sec > 0:
            total_us = self._written_bytes * 1_000_000 // self._bytes_per_sec
            processed = self._sink.processedUSecs()
            if total_us > _FINISH_EPSILON_US:
                if processed >= total_us - _FINISH_EPSILON_US:
                    return True
            elif processed > 0 and processed >= total_us:
                # Under an epsilon of audio in total (starting in
                # the last 0.1 s): total - epsilon is <= 0, so the
                # check above would fire at processed=0 on the
                # first pump, before the tail plays. Require the
                # sink to have actually processed it all.
                return True
        return self._sink.bytesFree() >= self._sink.bufferSize()

    def _pump(self) -> None:
        if self._sink is None or self._io is None:
            return
        try:
            while True:
                if not self._pending:
                    if self._eof:
                        break
                    try:
                        self._pending = next(self._chunks)
                    except StopIteration:
                        self._eof = True
                        break
                free = self._sink.bytesFree()
                free -= free % self._frame_bytes
                if free <= 0:
                    break
                n = self._io.write(self._pending[:free])
                if n <= 0:
                    break
                self._wrote_any = True
                self._written_bytes += n
                self._pending = self._pending[n:]
        except Exception as exc:
            self._teardown()
            self.failed.emit(self._play_id, f"Audio preview stopped: {exc}")
            return
        if self._eof and not self._pending and not self._wrote_any:
            # No audio at this position (the track ended before the
            # video did and playback started past it): _track_finished
            # requires wrote_any, so without this the pump would emit
            # the same position forever with the button stuck on
            # Pause. Fail instead; the window falls back to silent
            # timer-clocked playback for the remaining video.
            self._teardown()
            self.failed.emit(self._play_id, "No audio at this position.")
            return
        self.position_changed.emit(self._play_id, self._position())
        if self._track_finished():
            self._teardown()
            self.finished.emit(self._play_id)
        elif (self._sink.error() != QAudio.Error.NoError
                and self._sink.state() == QAudio.State.StoppedState):
            self._teardown()
            self.failed.emit(self._play_id, "Audio output error.")

    def _teardown(self) -> None:
        self.active = False
        if self._timer is not None:
            self._timer.stop()
            # Parented to self, so dropping the Python reference
            # alone leaves the C++ timer alive; one stopped timer
            # accumulated per Play press.
            self._timer.deleteLater()
            self._timer = None
        if self._sink is not None:
            try:
                self._sink.stop()
            except Exception:
                pass
            self._sink = None
            self._io = None
        if self._decoder is not None:
            self._decoder.close()
            self._decoder = None
        self._chunks = None
        self._pending = b""
