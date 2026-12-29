"""Low-latency Xiaomi audio for Surveillance Station. No A/V mux queues.

One instance per RTSP session. The native HEVC payloads are never decoded.
Both media clocks are anchored to monotonic time and survive source restarts.
"""

import ctypes as C
import logging
import struct
import time

from fast_codec import _LIB

LOG = logging.getLogger("relay")
HEADER = struct.Struct("!BBHII")


def _alaw(sample):
    sign = 0xD5 if sample >= 0 else 0x55
    value = sample if sample >= 0 else -sample - 1
    exponent = max(0, value.bit_length() - 8)
    return sign ^ ((exponent << 4) | ((value >> max(4, exponent + 3)) & 15))


ALAW = bytes(_alaw(v) for v in range(-32768, 32768))

if _LIB:
    _LIB.opus_decoder_create.argtypes = [C.c_int32, C.c_int, C.POINTER(C.c_int)]
    _LIB.opus_decoder_create.restype = C.c_void_p
    _LIB.opus_decoder_destroy.argtypes = [C.c_void_p]
    _LIB.opus_decoder_destroy.restype = None
    _LIB.opus_decode.argtypes = [
        C.c_void_p,
        C.c_char_p,
        C.c_int32,
        C.POINTER(C.c_int16),
        C.c_int,
        C.c_int,
    ]
    _LIB.opus_decode.restype = C.c_int


def _rtp(p):
    if len(p) < 13 or p[0] >> 6 != 2:
        return None
    b, pt, seq, ts, ssrc = HEADER.unpack_from(p)
    start = 12 + 4 * (b & 15)
    if b & 16:
        if start + 4 > len(p):
            return None
        start += 4 + 4 * int.from_bytes(p[start + 2 : start + 4], "big")
    pad = p[-1] if b & 32 else 0
    if (b & 32 and not pad) or start >= len(p) - pad:
        return None
    return pt, seq, ts, ssrc, start, len(p) - pad


class _Clock:
    """Keep cadence and wraparound. Re-anchor after a jump, never wait for a peer."""

    def __init__(self, rate_in, rate_out):
        self.rate_in, self.rate_out = rate_in, rate_out
        self.source = self.ssrc = self.seq = self.last_in = None
        self.stamp = 0
        self.last_time = 0
        self.resets = 0
        self.offset = 0

    def stamp_for(self, seq, stamp, ssrc, elapsed, samples=0):
        target = round(elapsed * self.rate_out)
        audio = self.rate_out == 8000
        new_source = ssrc != self.source
        if self.source is None:
            self.ssrc, self.seq, self.next_seq = ssrc, seq, seq
            result = target
        else:
            step = (stamp - self.last_in) & 0xFFFFFFFF
            if not new_source and not audio and step == 0:
                # All fragments of a frame must have the same timestamp.
                result = self.stamp
            else:
                result = self.stamp + round(step * self.rate_out / self.rate_in)
                min_stamp = self.stamp + (self.last_samples if audio else 1)
                if (
                    new_source
                    or step > 2 * self.rate_in
                    or elapsed - self.last_time > 1
                    or result < self.stamp
                    or abs(result - target) > self.rate_out * 0.24
                ):
                    self.resets += 1
                    result = max(target, min_stamp)
                    if self.resets in (1, 10) or self.resets % 100 == 0:
                        LOG.info("RTP clock re-anchored hz=%d count=%d", self.rate_out, self.resets)
                elif audio:
                    # Use sample lengths when timestamp rounding or a repeated
                    # stamp would cause an overlap, but never build up a backlog.
                    result = max(result, min_stamp)
                    if result > target + self.rate_out * 0.24:
                        result = max(self.stamp + 1, target)
            if new_source or ((seq - self.seq) & 65535) > 4096:
                self.offset = (self.next_seq - seq) & 65535
        self.last_samples = samples
        self.stamp, self.last_in, self.last_time = result, stamp, elapsed
        self.source, self.seq = ssrc, seq
        outseq = (seq + self.offset) & 65535
        self.next_seq = (outseq + 1) & 65535
        return outseq, result & 0xFFFFFFFF, self.ssrc


class LiveTracks:
    def __init__(self, opus_pt):
        if not _LIB:
            raise OSError("libopus required for direct audio")
        self.opus_pt = opus_pt
        self.origin = None
        self.video = _Clock(90000, 90000)
        self.audio = _Clock(48000, 8000)
        self.decoder = None
        self.pcm = (C.c_int16 * 960)()  # maximum 120 ms Opus packet at 8 kHz
        self.gain = 1.0
        self.bad = self.good = self.samples = 0
        self.listen = self.audible = self.boosted = 0
        self.last_good = None

    def _open(self):
        self._release()
        status = C.c_int()
        self.decoder = _LIB.opus_decoder_create(8000, 1, C.byref(status))
        if not self.decoder:
            raise OSError("Opus decoder unavailable")

    def _release(self):
        if self.decoder:
            _LIB.opus_decoder_destroy(self.decoder)
            self.decoder = None

    def _summary(self):
        if self.listen:
            LOG.info(
                "Listen during talk pcma=%d above_floor=%d soft_gain=%d",
                self.listen,
                self.audible,
                self.boosted,
            )
        self.listen = self.audible = self.boosted = 0
        self.gain = 1.0

    def close(self):
        self._release()
        self._summary()

    def _linear_to_pcma(self, n, talking):
        values = self.pcm[:n]
        if not talking:
            if self.listen:
                self._summary()
            return bytes(ALAW[s + 32768] for s in values)
        # Assist soft local sounds while speaking. Never lift digital silence,
        # normal/loud frames or the microphone signal sent to the speaker.
        self.listen += 1
        peak = max(abs(min(values)), abs(max(values)))
        if peak >= 128:
            self.audible += 1
        goal = 1.4 if 128 <= peak <= 4096 else 1.0
        if goal > 1:
            self.boosted += 1
        initial = min(self.gain, max(1.0, 30000.0 / max(1, peak)))
        self.gain = goal
        if initial == goal == 1.0:
            return bytes(ALAW[s + 32768] for s in values)
        return bytes(
            ALAW[32768 + round(s * (initial + (goal - initial) * (i + 1) / n))]
            for i, s in enumerate(values)
        )

    def forward(self, track, data, talking=False, now=None):
        meta = _rtp(data)
        if meta is None:
            return None
        pt, seq, ts, ssrc, start, end = meta
        now = time.monotonic() if now is None else now
        if self.origin is None:
            self.origin = now
        elapsed = now - self.origin
        if track == 0:
            ids = self.video.stamp_for(seq, ts, ssrc, elapsed)
            return HEADER.pack(data[0], pt, *ids) + data[12:]
        if (pt & 127) != self.opus_pt:
            return None
        if not self.decoder or self.audio.source != ssrc or now - self.last_good > 1.0:
            self._open()
        payload = data[start:end]
        n = _LIB.opus_decode(self.decoder, payload, len(payload), self.pcm, 960, 0)
        if n <= 0:
            self.bad += 1
            if self.bad == 1 or self.bad % 100 == 0:
                LOG.warning("Invalid Opus input code=%d count=%d", n, self.bad)
            self._release()
            return None
        self.good += 1
        self.samples += n
        self.last_good = now
        ids = self.audio.stamp_for(seq, ts, ssrc, elapsed, n)
        return HEADER.pack(128, (pt & 128) | 8, *ids) + self._linear_to_pcma(n, talking)
