"""One on-demand talkback session. Audio is never stored on disk."""

import logging
import math
import struct
import threading
import time
from contextlib import closing
from dataclasses import dataclass

from fast_codec import BACKEND, TABLES, encode_opus
from playout import Packet, Playout, bridge_gap, reserve_ms
from speaker_codec import PROFILES, encode_speaker, silent_packet
from talk_rtsp import Uplink

LOG = logging.getLogger("voice")
TIMEOUT = 2.5
MAX_AGE = 4.0
MAX_PAD = 1120  # One SS 140 ms packet, at most this much per second.
SILENCE = {0: b"\xff", 8: b"\xd5"}
HANDOFF = 1.25
IDLE_TAIL = 0.12
MAX_REORDER_WAIT = 0.36
ENCODE_BUDGET = 0.012
_FLUSH = object()


class _SpeakerGate:
    """Serialize the physical speaker, including the tail of a previous call."""

    def __init__(self):
        self._ready = threading.Condition()
        self.owner = self.pending = None

    def locked(self):
        with self._ready:
            return self.owner is not None

    def acquire(self, call):
        # Never block the NVR's event loop. Queue exactly one successor, only
        # when the previous call has stopped accepting speech and is draining.
        with self._ready:
            if self.owner is None:
                self.owner = call
                return True
            if (
                self.pending is None
                and self.owner.closed.is_set()
                and call.profile != "legacy20"
                and call.target == self.owner.target
                and call.silent == self.owner.silent
            ):
                self.pending = call
                return True
            return False

    def turn(self, call):
        with self._ready:
            if self.owner is call:
                return True
            if self.pending is not call:
                return False
            return self._ready.wait_for(lambda: self.owner is call, timeout=HANDOFF)

    def release(self, call):
        with self._ready:
            if self.owner is call:
                self.owner, self.pending = self.pending, None
                self._ready.notify_all()
            elif self.pending is call:
                self.pending = None


SPEAKER = _SpeakerGate()


@dataclass(slots=True)
class _Stats:
    """Counters only. No RTP contents, endpoints, timestamps or identifiers."""

    packets: int = 0
    samples: int = 0
    rejected: int = 0
    busy: int = 0
    seq_gaps: int = 0
    missing: int = 0
    ts_jumps: int = 0
    expired: int = 0
    overflow: int = 0
    padded: int = 0
    dequeued: int = 0
    wait_sum: float = 0
    wait_max: float = 0
    open_ms: int = 0
    handoff_ms: int = 0
    idle_flush: int = 0
    gap_wait_ms: int = 0
    reordered: int = 0
    duplicates: int = 0
    behind: int = 0
    span_ms: int = 0
    max_input_samples: int = 0
    input_gap_ms: int = 0
    quiet_samples: int = 0
    quiet_run: int = 0
    longest_quiet: int = 0
    peak: int = 0
    hot: int = 0
    late_frames: int = 0
    max_send_ms: int = 0
    max_gap_ms: int = 0
    wait_start_ms: int = 0
    queue_empty: int = 0
    output_samples: int = 0
    input_intervals: int = 0
    input_outliers: int = 0
    expected_idle: int = 0
    alternate_idle: int = 0
    boundary_count: int = 0
    hard_edges: int = 0
    signal_sq: int = 0
    measured: int = 0

    def levels(self, data, table):
        # Monitor only the audio entering the encoder. Never store audio data.
        mu = data.count(255) + data.count(127)
        a = data.count(213) + data.count(85)
        if table is TABLES["PCMA"]:
            mu, a = a, mu
        self.expected_idle += mu
        self.alternate_idle += a
        self.measured += len(data)
        for start in range(0, len(data), 160):
            block = [abs(table[b]) for b in data[start : start + 160]]
            self.signal_sq += sum(x * x for x in block)
            peak = max(block)
            self.peak = max(self.peak, peak)
            if peak >= 31000:
                self.hot += sum(x >= 31000 for x in block)
            if peak < 96:
                self.quiet_run += len(block)
                self.longest_quiet = max(self.longest_quiet, self.quiet_run)
                self.quiet_samples += len(block)
            else:
                self.quiet_run = 0

    def log(self, frames):
        LOG.info(
            "Talk ended: %d frames packets=%d samples=%d rejected=%d busy=%d "
            "seq_gaps=%d missing=%d ts_jumps=%d expired=%d overflow=%d "
            "pending=%d pad_samples=%d open_ms=%d queue_avg_ms=%d queue_max_ms=%d "
            "reordered=%d input_gap_ms=%d peak=%d hot_samples=%d quiet_ms=%d "
            "longest_quiet_ms=%d late=%d max_gap_ms=%d max_send_ms=%d "
            "input_outliers=%d intervals=%d start_wait_ms=%d empty=%d "
            "output_ms=%d rms_dbfs=%.1f idle_pct=%.1f alt_idle_pct=%.1f "
            "hard_edges=%d boundaries=%d handoff_ms=%d idle_flush_ms=%d "
            "duplicates=%d behind=%d span_ms=%d max_input_ms=%.1f gap_wait_ms=%d "
            "unplayed_ms=%.1f",
            frames,
            self.packets,
            self.samples,
            self.rejected,
            self.busy,
            self.seq_gaps,
            self.missing,
            self.ts_jumps,
            self.expired,
            self.overflow,
            self.packets - self.dequeued - self.overflow - self.expired,
            self.padded,
            self.open_ms,
            round(1000 * self.wait_sum / max(1, self.dequeued)),
            round(1000 * self.wait_max),
            self.reordered,
            self.input_gap_ms,
            self.peak,
            self.hot,
            self.quiet_samples // 8,
            self.longest_quiet // 8,
            self.late_frames,
            self.max_gap_ms,
            self.max_send_ms,
            self.input_outliers,
            self.input_intervals,
            self.wait_start_ms,
            self.queue_empty,
            self.output_samples // 8,
            10 * math.log10(max(1.0, self.signal_sq / max(1, self.measured)) / 32768**2),
            100 * self.expected_idle / max(1, self.measured),
            100 * self.alternate_idle / max(1, self.measured),
            self.hard_edges,
            self.boundary_count,
            self.handoff_ms,
            self.idle_flush // 8,
            self.duplicates,
            self.behind,
            self.span_ms,
            self.max_input_samples / 8,
            self.gap_wait_ms,
            max(0, self.samples + self.padded + self.idle_flush - self.output_samples) / 8,
        )


def parse_rtp(packet):
    if len(packet) < 13:
        return
    b, pt, seq, ts, ssrc = struct.unpack_from("!BBHII", packet)
    pt &= 127
    if pt not in (0, 8) or b >> 6 != 2:
        return
    start = 12 + 4 * (b & 15)
    if b & 16:
        if len(packet) < start + 4:
            return
        start += 4 + 4 * int.from_bytes(packet[start + 2 : start + 4], "big")
    pad = packet[-1] if b & 32 else 0
    if (b & 32 and not pad) or not 0 < len(packet) - pad - start <= 1600:
        return
    return pt, seq, ts, ssrc, packet[start : len(packet) - pad]


class Voice:
    def __init__(self, target, silent=True, profile="legacy20"):
        if profile not in PROFILES:
            raise ValueError("Unknown speaker profile")
        self.profile = profile
        self.duration = PROFILES[profile][2]
        self.target, self.silent = target, silent
        self.lock = threading.Lock()
        self.ready = threading.Condition(self.lock)
        self.closed = threading.Event()
        self.drain_until = 0.0
        self.q = Playout(self.profile != "legacy20")
        self.active = False
        self.retry_at = 0.0
        self.codec = self.source = self.prev_seq = None
        self.stats = _Stats()
        self.next_ts = self.prev_size = 0
        self.prev_at = self.first_at = 0.0
        self.received_at = None
        self.received_size = 0
        self.encode_by = 0.0

    def _gap(self, delta, ts, size, marker, now):
        # A timestamp jump alone can be DTX. A sequence jump alone might be
        # non-audio traffic. Only repair unambiguous short, fixed-size losses.
        missing = delta - 1
        offset = (ts - self.next_ts) & 0xFFFFFFFF
        if missing:
            self.stats.seq_gaps += 1
            self.stats.missing += missing
        if offset:
            self.stats.ts_jumps += 1
        if (
            not marker
            and 1 <= missing <= 2
            and size == self.prev_size
            and size % 80 == 0
            and 0 < offset == missing * size <= MAX_PAD
            and now - self.prev_at <= 0.5
        ):
            return offset
        return 0

    def feed(self, rtp):
        item = parse_rtp(rtp)
        now = time.monotonic()
        with self.lock:
            if self.closed.is_set():
                return
            if not item or now < self.retry_at:
                self.stats.rejected += 1
                return
            pt, seq, ts, source, data = item
            if not self.active:
                if not SPEAKER.acquire(self):
                    self.stats.rejected += 1
                    self.stats.busy += 1
                    return
                self.codec = "PCMU" if pt == 0 else "PCMA"
                self.source = (pt, source)
                self.prev_seq = None
                self.first_at = now
                self.active = True
                try:
                    threading.Thread(target=self._run, daemon=True, name="talkback").start()
                except RuntimeError:
                    self.active = False
                    SPEAKER.release(self)
                    self.stats.rejected += 1
                    self.retry_at = now + 3
                    return
            if self.source != (pt, source):
                self.stats.rejected += 1
                return
            if self.silent:
                data = SILENCE[pt] * len(data)
            if not self.q.push(Packet(seq, ts, data, bool(rtp[1] & 128), now), self.stats):
                self.stats.rejected += 1
                return
            if self.received_at is not None:
                gap_ms = round(1000 * (now - self.received_at))
                self.stats.input_gap_ms = max(self.stats.input_gap_ms, gap_ms)
                self.stats.input_intervals += 1
                if gap_ms > self.received_size / 8 + 35:
                    self.stats.input_outliers += 1
            self.received_at, self.received_size = now, len(data)
            self.stats.span_ms = round(1000 * (now - self.first_at))
            self.stats.max_input_samples = max(self.stats.max_input_samples, len(data))
            self.stats.packets += 1
            self.stats.samples += len(data)
            self.ready.notify()

    def _next(self, first, partial=False):
        with self.ready:
            if first and self.q.reorder and not self.closed.is_set():
                # The camera's one-second handshake normally pays for the entire
                # reorder window. Only a fast opener with little audio needs priming.
                before = time.monotonic()
                reserve = reserve_ms(self.profile, self.stats.max_input_samples)
                wait = self.first_at + reserve / 1000 - before
                enough = reserve * 8 + self.stats.max_input_samples
                if wait > 0 and self.q.samples < enough:
                    self.ready.wait_for(
                        lambda: self.closed.is_set() or self.q.samples >= enough, wait
                    )
                    self.stats.wait_start_ms = round(1000 * (time.monotonic() - before))
            if not self.q and not self.closed.is_set():
                self.stats.queue_empty += 1
                # A 140 ms input packet can leave half a 40 ms output packet.
                # On an open but idle mic don't strand its last consonant until
                # the next word or the 2.5 s session timeout.
                # With a very fast handshake, a single delayed SS packet can
                # temporarily empty the queue. Don't mistake it for mic idle.
                tail_wait = IDLE_TAIL if self.stats.open_ms >= 500 else max(IDLE_TAIL, 0.32)
                wait = min(tail_wait, TIMEOUT) if partial else TIMEOUT
                arrived = self.ready.wait_for(lambda: self.closed.is_set() or bool(self.q), wait)
                if not arrived and partial:
                    return _FLUSH
            if self.q:
                if self.q.reorder and self.prev_seq is not None and not self.closed.is_set():
                    self._wait_for_gap()
                return self.q.pop()
            return None

    def _wait_for_gap(self):
        """Only wait for a plausible hole not yet covered by startup buffering.

        Limit the extra time from the arrival of the *first* later packet.
        Later arrivals must not extend this deadline. Never block the receiver.
        Caller holds the session condition; waiting releases its lock.
        """
        head = self.q.peek()
        expected = (self.prev_seq + 1) & 65535
        count = (head.seq - expected) & 65535
        offset = (head.ts - self.next_ts) & 0xFFFFFFFF
        if head.marker or not 1 <= count <= self.q.BACKTRACK or not 0 < offset <= count * 1600:
            return
        duration = self.prev_size / 8000
        observed = self.stats.input_gap_ms / 1000 - duration
        window = min(MAX_REORDER_WAIT, max(0.055, 1.1 * duration, observed + 0.04))
        now = time.monotonic()
        # Encoding normally starts one send slot early. If that time is still
        # available, use it before declaring a loss, even if the oldest
        # following packet has spent its entire reorder window in the queue.
        spare = self.encode_by - time.perf_counter()
        remaining = max(head.at + window - now, spare)
        if remaining <= 0:
            return
        self.ready.wait_for(
            lambda: self.closed.is_set() or self.q.peek().seq == expected, timeout=remaining
        )
        self.stats.gap_wait_ms += round((time.monotonic() - now) * 1000)

    def _still_buffered(self, idle_until, consumed, now):
        if idle_until is None:
            return False
        if self.profile != "legacy20" and self.encode_by:
            # A packet may be partly in the PCM resampler, the noise filter
            # or the first half of an Opus pair. Read-ahead timestamps alone
            # do not tell us how much of it has actually been played.
            pending = max(0, consumed - self.stats.output_samples)
            end = self.encode_by + ENCODE_BUDGET + pending / 8000
            return time.perf_counter() <= end + 0.010
        return now <= idle_until + 0.010

    def chunks(self):
        stats = self.stats
        idle_until = last_pad = None
        last_sample = None
        pending = consumed = 0
        table = TABLES[self.codec]
        while self._authorized():
            packet = self._next(stats.dequeued == 0, bool(pending))
            if packet is None:
                return
            if packet is _FLUSH:
                stats.idle_flush += pending
                consumed += pending
                tail = SILENCE[self.source[0]] * pending
                pending = 0
                idle_until = None
                yield tail
                continue
            chunk = packet.data
            now = time.monotonic()
            age = max(0.0, now - packet.at)
            if age > MAX_AGE:
                stats.expired += 1
                idle_until = None
                self.prev_seq = last_sample = None
                continue
            pad = 0
            if self.prev_seq is not None:
                delta = (packet.seq - self.prev_seq) & 65535
                pad = self._gap(delta, packet.ts, len(chunk), packet.marker, packet.at)
                if delta == 1 and packet.ts == self.next_ts:
                    stats.boundary_count += 1
                    if abs(table[chunk[0]] - last_sample) > 12000:
                        stats.hard_edges += 1
            self.prev_seq = packet.seq
            self.next_ts = (packet.ts + len(chunk)) & 0xFFFFFFFF
            self.prev_size, self.prev_at = len(chunk), max(packet.at, self.prev_at)
            stats.dequeued += 1
            stats.wait_sum += age
            stats.wait_max = max(stats.wait_max, age)
            stats.levels(chunk, table)
            # Never fill pauses already spent waiting for input, an expired
            # queue, or an overloaded sender. Taper only *inside* the lost
            # interval; keep the legacy and test paths entirely silent there.
            if (
                pad
                and self._still_buffered(idle_until, consumed, now)
                and age <= 1.5
                and not stats.overflow
                and (last_pad is None or now - last_pad >= 1)
            ):
                if self.silent or self.profile == "legacy20":
                    prefix = SILENCE[self.source[0]] * pad
                else:
                    prefix = bridge_gap(self.codec, pad, last_sample, table[chunk[0]])
                chunk = prefix + chunk
                stats.padded += pad
                last_pad = now
            last_sample = table[chunk[-1]]
            # The encoder can read one partial frame ahead. Carry at most
            # one packet of credit across unequal 140/40 ms boundaries.
            credit = min(self.duration / 1000, max(0.0, (idle_until or now) - now))
            idle_until = now + credit + len(chunk) / 8000
            if self.profile != "legacy20":
                consumed += len(chunk)
                pending = -consumed % (self.duration * 8)
                if self.profile == "clean40":
                    # One full 20 ms input block supplies the last half-window.
                    pending += 160
            yield chunk

    def _authorized(self):
        return not self.closed.is_set() or time.monotonic() < self.drain_until

    def _run(self):
        count, talk = 0, None
        try:
            before = time.monotonic()
            if not SPEAKER.turn(self):
                self.stats.busy += self.stats.packets
                return
            self.stats.handoff_ms = round((time.monotonic() - before) * 1000)
            if not self._authorized():
                return
            with Uplink(self.target, timeout=8) as talk:
                self.stats.open_ms = round(1000 * (time.monotonic() - self.first_at))
                if not self._authorized():
                    return
                LOG.info(
                    "Talk channel ready: %s to Opus via %s, test_mode=%s profile=%s packet_ms=%d",
                    self.codec,
                    BACKEND,
                    self.silent,
                    self.profile,
                    self.duration,
                )
                encoded = (
                    encode_opus(self.chunks(), self.codec)
                    if self.profile == "legacy20"
                    else encode_speaker(self.chunks(), self.codec, self.profile)
                )
                silence = silent_packet(self.profile) if self.silent else None
                with closing(encoded) as frames:
                    for frame in frames:
                        if not self._authorized():
                            break
                        # During verification both ingress and egress are silent.
                        if silence is not None:
                            frame = silence
                        if self.profile != "legacy20":
                            # A hint only, never a reason to block RTP intake.
                            talk.buffered_ms = self.q.samples // 8
                        talk.send(frame, self.duration)
                        due = getattr(talk, "next_frame", None)
                        if isinstance(due, (int, float)):
                            # Reserve 12 ms for the heaviest DSP and packet I/O.
                            self.encode_by = due - ENCODE_BUDGET
                        count += 1
                        self.stats.output_samples += self.duration * 8
        except Exception as e:
            self.retry_at = time.monotonic() + 3
            LOG.warning("Talk failed: %s", type(e).__name__)
        finally:
            with self.lock:
                stats, self.stats = self.stats, _Stats()
                if talk is not None:
                    for name in ("late_frames", "max_gap_ms", "max_send_ms"):
                        value = getattr(talk, name, 0)
                        if isinstance(value, int):
                            setattr(stats, name, value)
                self.active = False
                self.q = Playout(self.profile != "legacy20")
                self.received_at = None
                self.prev_at = 0.0
                self.encode_by = 0.0
                SPEAKER.release(self)
            stats.log(count)

    def close(self):
        # Stop accepting input immediately. Xiaomi's speaker takes ~1.5 seconds
        # to open. Allow already-received syllables to drain, even for short taps.
        if self.closed.is_set():
            return
        with self.lock:
            if self.closed.is_set():
                return
            self.drain_until = time.monotonic() + 2.5
            self.closed.set()
            self.ready.notify_all()
            if not self.active:
                if self.stats.rejected:
                    self.stats.log(0)
                return
