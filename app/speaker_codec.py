"""Opus output formats for one talk session, independent of recording."""

import ctypes as C
import math
from functools import lru_cache
from operator import mul

import fast_codec

# Rate for the encoder API, channels, packet length in ms, bits/s.
# The RTP clock always runs at 48000 Hz. The NVR input stays at 8 kHz.
PROFILES = {
    "native40": (16000, 1, 40, 80000),
    "clean40": (16000, 1, 40, 80000),
    "compact40": (16000, 1, 40, 64000),
    "mono20": (16000, 1, 20, 80000),
    "stereo20": (48000, 2, 20, 64000),
    "legacy20": (8000, 1, 20, fast_codec.BITRATE),
}
DEFAULT = "clean40"
_LOWDELAY = 2051
_RADIUS = 16


def silent_packet(profile):
    """A fixed, input-independent Opus silence packet for a verification call.

    Match the live packet length, bandwidth and channels for every CBR mode.
    Zero padding on each CELT frame is identical to encoding digital silence.
    """
    if profile == "legacy20":
        return b"\xf8\xff\xfe"
    _, channels, duration, bitrate = PROFILES[profile]
    frame = b"\xff\xfe" + bytes(bitrate // 400 - 3)
    if duration == 40:
        return b"\xb9" + frame + frame
    return (b"\xfc" if channels == 2 else b"\xb8") + frame


@lru_cache(maxsize=2)
def _phases(ratio):
    """Windowed sinc, 2 or 6 phases. Constant two ms group delay at 8 kHz."""
    filters = []
    for phase in range(ratio):
        taps = []
        for i in range(2 * _RADIUS + 1):
            x = i - _RADIUS - phase / ratio
            if abs(x) >= _RADIUS:
                taps.append(0.0)
                continue
            a = math.pi * x
            window = 0.42 + 0.5 * math.cos(a / _RADIUS) + 0.08 * math.cos(2 * a / _RADIUS)
            taps.append(window * (1.0 if x == 0 else math.sin(a) / a))
        scale = 1.0 / sum(taps)
        filters.append(tuple(x * scale for x in taps))
    return filters


def _upsample(chunks, table, ratio, channels, clean=False):
    # The integer phase of a sinc interpolator is the original sample.
    phases = _phases(ratio)[1:]
    hist = [0] * (2 * _RADIUS)
    frame = (C.c_int16 * (160 * ratio * channels))()
    source = fast_codec._pcm_frames(chunks, table)
    if clean:
        from speech_filter import filter_pcm

        source = filter_pcm(source)
    for pcm in source:
        samples = hist + list(pcm)
        hist = samples[-2 * _RADIUS :]
        pos = 0
        for i in range(160):
            row = samples[i : i + 2 * _RADIUS + 1]
            values = [row[_RADIUS]]
            for taps in phases:
                values.append(sum(map(mul, row, taps)))
            for y in values:
                # Only soften unusually hot peaks, including inter-sample overs.
                # Normal speech and pauses pass at unity gain.
                if abs(y) > 24576:
                    y = math.copysign(24576 + 6144 * math.tanh((abs(y) - 24576) / 6144), y)
                if not isinstance(y, int):
                    y = round(y)
                frame[pos] = y
                if channels == 2:
                    frame[pos + 1] = y
                pos += channels
        yield frame


def encode_speaker(chunks, codec, profile=DEFAULT):
    """Emit complete packets. Short tails get less than one packet of zeros."""
    if profile == "legacy20":
        yield from fast_codec.encode_opus(chunks, codec)
        return
    if profile not in PROFILES or codec not in fast_codec.TABLES:
        raise ValueError("Unsupported talk format")
    rate, channels, duration, bitrate = PROFILES[profile]
    lib = fast_codec._LIB
    if not lib:
        raise RuntimeError("Talk encoder unavailable")
    err = C.c_int()
    enc = lib.opus_encoder_create(rate, channels, _LOWDELAY, C.byref(err))
    if not enc:
        raise RuntimeError("Cannot create talk encoder")
    try:
        # CELT, constant bitrate, no DTX. Keep a fixed TOC throughout each call.
        complexity = 10 if bitrate == 80000 else 6
        for req, value in (
            (4002, bitrate),
            (4006, 0),
            (4022, channels),
            (4008, 1103 if channels == 1 else 1105),
            (4010, complexity),
        ):
            if lib.opus_encoder_ctl(enc, req, C.c_int32(value)) != 0:
                raise RuntimeError(f"Opus setting {req} failed")
        out = (C.c_ubyte * 1275)()
        length = rate // 50
        frames = iter(
            _upsample(
                chunks, fast_codec.TABLES[codec], rate // 8000, channels, clean=profile == "clean40"
            )
        )
        zero = (C.c_int16 * (length * channels))()

        def encode(pcm):
            n = lib.opus_encode(enc, pcm, length, out, len(out))
            if n != bitrate // 400 or out[0] & 3 or (out[0] >> 2 & 1) != channels - 1:
                raise RuntimeError("Unexpected Opus frame")
            return bytes(out[:n])

        for pcm in frames:
            first = encode(pcm)
            if duration == 20:
                yield first
                continue
            # RFC 6716 §3.2.3, code 1: two equal-length frames with one TOC.
            second = encode(next(frames, zero))
            if first[0] != second[0] or first[0] >> 3 != 23:
                raise RuntimeError("Unexpected Opus wideband mode")
            yield bytes([first[0] | 1]) + first[1:] + second[1:]
    finally:
        lib.opus_encoder_destroy(enc)
