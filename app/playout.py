"""Bounded RTP ordering for one talk session. Caller owns the session lock."""

from bisect import bisect_left
from dataclasses import dataclass
from math import cos, pi

from fast_codec import TABLES

_ZERO = {"PCMU": b"\xff", "PCMA": b"\xd5"}
_RAMP = tuple(0.5 + 0.5 * cos(pi * (i + 1) / 16) for i in range(16))
_CODES = {
    law: sorted((sample, code) for code, sample in enumerate(table))
    for law, table in TABLES.items()
}


def reserve_ms(profile, samples):
    """One startup budget measured from the first input, including RTSP setup."""
    packet_ms = samples / 8
    if profile == "clean40":
        # Absorb delay bursts of 240 ms with small packets, up to 490 ms
        # with 140 ms SS packets. Includes the overlap, encoding and I/O.
        return round(min(560, max(320, 3.5 * packet_ms + 70)))
    if profile in ("native40", "compact40"):
        return round(min(360, max(120, 2 * packet_ms + 80)))
    return 120


def _fade(law, value):
    """2 ms down to silence. Use the closest representable G.711 value."""
    if abs(value) <= 8:
        return _ZERO[law] * len(_RAMP)
    codes = _CODES[law]
    out = bytearray()
    for weight in _RAMP:
        target = value * weight
        hi = bisect_left(codes, (target,))
        lo = hi - 1
        out.append(codes[lo if target - codes[lo][0] < codes[hi][0] - target else hi][1])
    return bytes(out)


def bridge_gap(law, size, left, right):
    """Taper inside an unambiguous loss. Never overwrite received speech."""
    if size < 2 * len(_RAMP):
        raise ValueError("gap too short")
    return _fade(law, left) + _ZERO[law] * (size - 2 * len(_RAMP)) + _fade(law, right)[::-1]


@dataclass(slots=True)
class Packet:
    seq: int
    ts: int
    data: bytes
    marker: bool
    at: float


class Playout:
    """Keep undecoded media in order until it is needed, never replay committed audio."""

    MAX_PACKETS = 160
    MAX_SAMPLES = 32000  # Never accumulate over four seconds of audio.
    BACKTRACK = 16

    def __init__(self, reorder=True):
        self.reorder = reorder
        self._items = {}
        self._keys = []
        self._highest = self._committed = None
        self.samples = 0

    def __bool__(self):
        return bool(self._keys)

    def __len__(self):
        return len(self._keys)

    def push(self, packet, stats):
        """Unwrap the 16-bit sequence around the newest accepted packet."""
        highest = self._highest
        if highest is None:
            key = packet.seq
        else:
            delta = ((packet.seq - highest + 32768) & 65535) - 32768
            key = highest + delta
            if key in self._items:
                stats.duplicates += 1
                return False
            if self._committed is not None and key <= self._committed:
                stats.behind += 1
                return False
            if delta < 0:
                if not self.reorder or delta < -self.BACKTRACK:
                    return False
                if self._committed is None and key < self._keys[0]:
                    # At the very start, reject stray packets from a previous
                    # talkspurt. Earlier audio must plausibly lead to the head.
                    head = self.peek()
                    distance = self._keys[0] - key
                    dt = (head.ts - packet.ts) & 0xFFFFFFFF
                    if head.marker or dt < len(packet.data) or dt > 1600 * distance:
                        return False
                    if distance == 1 and dt != len(packet.data):
                        return False
                stats.reordered += 1
        self._highest = key if highest is None else max(key, highest)
        self._items[key] = packet
        self._keys.insert(bisect_left(self._keys, key), key)
        self.samples += len(packet.data)
        while len(self._keys) > self.MAX_PACKETS or self.samples > self.MAX_SAMPLES:
            self.pop()
            stats.overflow += 1
        return True

    def peek(self):
        return self._items[self._keys[0]]

    def pop(self):
        self._committed = self._keys.pop(0)
        packet = self._items.pop(self._committed)
        self.samples -= len(packet.data)
        return packet
