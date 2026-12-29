"""Frame-synchronous G.711 to mono Opus, using the system libopus ABI."""

import ctypes as C
import os
import sys

FRAME = 160  # 20 ms at 8000 Hz, equivalent to 960 ticks of the Opus RTP clock.
OPUS_APPLICATION_VOIP = 2048
OPUS_SET_BITRATE_REQUEST = 4002
BITRATE = 24_000  # VBR target in bits/s, also used by the FFmpeg fallback.


def _mulaw(byte):
    code = byte ^ 0xFF
    magnitude = (((code & 15) * 8 + 132) << ((code >> 4) & 7)) - 132
    return -magnitude if code & 128 else magnitude


def _alaw(byte):
    code = byte ^ 0x55
    segment = (code >> 4) & 7
    value = (code & 15) * 16
    magnitude = (value + 264) << (segment - 1) if segment else value + 8
    return magnitude if code & 128 else -magnitude


TABLES = {"PCMU": tuple(map(_mulaw, range(256))), "PCMA": tuple(map(_alaw, range(256)))}


def _load_opus():
    # Alpine may lack ldconfig and the unversioned development symlink.
    if os.environ.get("LIBOPUS_PATH"):
        names = (os.environ["LIBOPUS_PATH"],)
    elif sys.platform == "win32":
        names = ("libopus-0.dll", "opus.dll", "libopus.dll")
    elif sys.platform == "darwin":
        names = ("libopus.0.dylib", "libopus.dylib")
    else:
        names = ("libopus.so.0", "libopus.so")
    for name in names:
        try:
            lib = C.CDLL(name)
            lib.opus_encoder_create.argtypes = [C.c_int32, C.c_int, C.c_int, C.POINTER(C.c_int)]
            lib.opus_encoder_create.restype = C.c_void_p
            # opus_encoder_ctl uses the C variadic calling convention. Declare
            # only the fixed parameters and pass opus_int32 explicitly below.
            lib.opus_encoder_ctl.argtypes = [C.c_void_p, C.c_int]
            lib.opus_encoder_ctl.restype = C.c_int
            lib.opus_encoder_destroy.argtypes = [C.c_void_p]
            lib.opus_encoder_destroy.restype = None
            lib.opus_encode.argtypes = [
                C.c_void_p,
                C.POINTER(C.c_int16),
                C.c_int,
                C.POINTER(C.c_ubyte),
                C.c_int32,
            ]
            lib.opus_encode.restype = C.c_int32
            return lib
        except (OSError, AttributeError):
            continue
    return None


_LIB = _load_opus()
BACKEND = "libopus" if _LIB is not None else "ffmpeg"


def _pcm_frames(chunks, table):
    pcm = (C.c_int16 * FRAME)()
    n = 0
    for chunk in chunks:
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError("Expected G.711 payload bytes")
        for sample in bytes(chunk):
            pcm[n] = table[sample]
            n += 1
            if n == FRAME:
                yield pcm
                n = 0
    if n:
        # Pad a partial final frame in linear PCM so either law ends in silence.
        for i in range(n, FRAME):
            pcm[i] = 0
        yield pcm


def encode_opus(chunks, codec="PCMU"):
    """Yield raw 20 ms Opus packets. Each call owns a separate encoder.

    Input consists of 8 kHz mono PCMU or PCMA payload bytes, without headers.
    With libopus, a full frame is emitted before requesting another chunk.
    If libopus is unavailable, use the FFmpeg adapter, which may buffer.
    """
    if not isinstance(codec, str) or codec.upper() not in TABLES:
        raise ValueError("Expected PCMU or PCMA at 8000 Hz")
    codec = codec.upper()
    lib = _LIB
    if lib is None:
        from voice_codec import encode_opus as encode_ffmpeg

        yield from encode_ffmpeg(chunks, codec)
        return
    error = C.c_int()
    encoder = lib.opus_encoder_create(8000, 1, OPUS_APPLICATION_VOIP, C.byref(error))
    if not encoder:
        raise RuntimeError(f"opus_encoder_create failed ({error.value})")
    try:
        status = lib.opus_encoder_ctl(encoder, OPUS_SET_BITRATE_REQUEST, C.c_int32(BITRATE))
        if status != 0:
            raise RuntimeError(f"OPUS_SET_BITRATE failed ({status})")
        out = (C.c_ubyte * 4000)()
        for pcm in _pcm_frames(chunks, TABLES[codec]):
            count = lib.opus_encode(encoder, pcm, FRAME, out, len(out))
            if count <= 0:
                raise RuntimeError(f"opus_encode failed ({count})")
            yield bytes(out[:count])
    finally:
        lib.opus_encoder_destroy(encoder)
