"""RTP ordering, tail latency and gate tests. No real audio device."""

import random
import threading
import time
import unittest
from unittest.mock import patch

import voice
from fast_codec import TABLES
from playout import Packet, Playout, bridge_gap, reserve_ms
from test_voice import pkt


def sample(i, length=160, mark=False):
    return Packet(
        i & 65535, (0xFFFFEC00 + i * length) & 0xFFFFFFFF, bytes([i & 255]) * length, mark, 1.0
    )


class QueueTests(unittest.TestCase):
    def test_packet_size_budget_bounds(self):
        self.assertEqual(reserve_ms("clean40", 160), 320)
        self.assertEqual(reserve_ms("clean40", 1120), 560)
        self.assertEqual(reserve_ms("native40", 1120), 360)
        self.assertEqual(reserve_ms("mono20", 1120), 120)
        for n in range(1, 1601):
            self.assertLessEqual(reserve_ms("clean40", n), 560)

    def test_randomized_order_with_many_wraps(self):
        rng = random.Random(160008)
        q, s = Playout(), voice._Stats()
        for start in range(0, 196608, 16):
            batch = list(range(start, start + 16))
            rng.shuffle(batch)
            for i in batch:
                p = sample(i, mark=i == 0)
                self.assertTrue(q.push(p, s))
                self.assertFalse(q.push(p, s))
            for i in range(start, start + 16):
                p = q.pop()
                self.assertEqual(p, sample(i, mark=i == 0))
                self.assertFalse(q.push(p, s))
            self.assertFalse(q)
            self.assertEqual(q.samples, 0)
        self.assertEqual(s.overflow, 0)
        self.assertGreater(s.reordered, 140000)
        self.assertEqual((s.duplicates, s.behind), (196608, 196608))

    def test_memory_and_backtrack_bounds(self):
        for size, limit in ((80, 160), (1600, 20)):
            q, s = Playout(), voice._Stats()
            for i in range(300):
                self.assertTrue(q.push(sample(i, size), s))
                self.assertLessEqual(q.samples, 32000)
                self.assertLessEqual(len(q), 160)
            self.assertEqual((len(q), s.overflow, q.peek().seq), (limit, 300 - limit, 300 - limit))
            self.assertFalse(q.push(sample(1, size), s))
            self.assertFalse(q.push(sample(100, size), s))

    def test_plausible_start_only(self):
        for mark in (False, True):
            q, s = Playout(), voice._Stats()
            q.push(sample(5, mark=mark), s)
            self.assertFalse(q.push(sample(-12), s))
            self.assertFalse(q.push(sample(4, 80), s))
            self.assertEqual(q.push(sample(4), s), not mark)
            self.assertEqual(q.pop().seq, 5 if mark else 4)
            self.assertFalse(q.push(sample(3), s))

    def test_no_reordering_in_compatibility_mode(self):
        q, s = Playout(False), voice._Stats()
        for i in (1, 2, 4, 5):
            self.assertTrue(q.push(sample(i), s))
        self.assertFalse(q.push(sample(3), s))
        self.assertEqual([q.pop().seq for _ in range(4)], [1, 2, 4, 5])

    def test_both_laws_any_boundary_value_and_missing_length(self):
        for law, table in TABLES.items():
            for left, right in zip(table, table[::-1]):
                for n in (80, 160, 320, 1120):
                    block = bridge_gap(law, n, left, right)
                    self.assertEqual(len(block), n)
                    self.assertEqual(
                        block[16:-16], (b"\xff" if law == "PCMU" else b"\xd5") * (n - 32)
                    )
                    vals = [left] + [table[b] for b in block[:16]] + [0]
                    vals += [table[b] for b in block[-16:]] + [right]
                    self.assertLessEqual(
                        max(abs(u - v) for u, v in zip(vals, vals[1:])),
                        max(abs(left), abs(right)) * 0.16 + 16,
                    )
            with self.assertRaises(ValueError):
                bridge_gap(law, 12, 0, 0)

    def test_idle_law_diagnostic_and_hard_edges(self):
        for pt in (0, 8):
            with patch.object(voice, "SPEAKER"), patch.object(voice.threading, "Thread"):
                v = voice.Voice("unused", False, "native40")
                for i, b in enumerate((voice.SILENCE[pt], voice.SILENCE[8 - pt], b"\x00", b"\x80")):
                    v.feed(pkt(i, pt, b * 160))
                v.close()
                count = sum(len(x) for x in v.chunks())
            self.assertEqual(count, 640)
            self.assertEqual((v.stats.expected_idle, v.stats.alternate_idle), (160, 160))
            self.assertEqual(v.stats.boundary_count, 3)
            if pt == 0:
                self.assertGreater(v.stats.hard_edges, 0)
            self.assertGreater(v.stats.signal_sq, 0)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.gate = voice._SpeakerGate()
        self.enterContext(patch.object(voice, "SPEAKER", self.gate))

    def make(self, target="test", silent=True, mode="native40"):
        v = voice.Voice(target, silent, mode)
        self.addCleanup(v.close)
        return v

    def test_one_draining_predecessor_only(self):
        a, b, c = [self.make() for _ in range(3)]
        self.assertTrue(self.gate.acquire(a))
        self.assertFalse(self.gate.acquire(b))
        a.close()
        for other in (self.make("different"), self.make(silent=False), self.make(mode="legacy20")):
            self.assertFalse(self.gate.acquire(other))
        self.assertTrue(self.gate.acquire(b))
        self.assertFalse(self.gate.acquire(c))
        with patch.object(voice, "HANDOFF", 0.002):
            self.assertFalse(self.gate.turn(b))
        self.gate.release(b)
        self.assertTrue(self.gate.locked())
        self.gate.release(a)
        self.assertFalse(self.gate.locked())

    def test_quick_reopen_and_no_speech_overlap(self):
        a, b, c = [self.make() for _ in range(3)]
        started, gate = threading.Event(), threading.Event()
        events = []

        class Session:
            def __init__(self, *args, **kwargs):
                self.first = not events

            def __enter__(self):
                events.append("start")
                if self.first:
                    started.set()
                    gate.wait(2)
                return self

            def send(self, frame, duration):
                events.append("packet")

            def __exit__(self, *args):
                events.append("end")

        with patch.object(voice, "Uplink", Session):
            a.feed(pkt(1, body=b"a" * 1120))
            self.assertTrue(started.wait(1))
            c.feed(pkt(1))
            self.assertEqual(c.stats.busy, 1)
            a.close()
            b.feed(pkt(1, body=b"b" * 320))
            b.close()
            b.feed(pkt(2))
            self.assertEqual(events, ["start"])
            gate.set()
            end = time.monotonic() + 3
            while (a.active or b.active) and time.monotonic() < end:
                time.sleep(0.005)
        self.assertEqual(events, ["start"] + ["packet"] * 4 + ["end", "start", "packet", "end"])
        self.assertFalse(self.gate.locked())

    def test_worker_failure_leaves_speaker_free(self):
        with patch.object(voice.threading, "Thread") as thread:
            thread.return_value.start.side_effect = RuntimeError("no thread")
            v = self.make()
            v.feed(pkt())
            self.assertFalse(v.active)
            self.assertEqual(v.stats.rejected, 1)
            self.assertFalse(self.gate.locked())

    def test_partial_frame_drains_without_hangup(self):
        for profile in ("native40", "clean40"):
            with patch.object(voice, "Uplink") as up, patch.object(voice, "IDLE_TAIL", 0.03):
                ready = threading.Event()
                sends = []

                def record(frame, duration):
                    sends.append(duration)
                    if len(sends) == 4:
                        ready.set()

                up.return_value.__enter__.return_value.send.side_effect = record
                v = self.make(mode=profile)
                s = v.stats
                v.feed(pkt(0, body=b"a" * 1120))
                self.assertTrue(ready.wait(1.25))
                self.assertTrue(v.active)
                self.assertEqual(s.idle_flush, 320 if profile == "clean40" else 160)
                v.close()
                end = time.monotonic() + 1
                while v.active and time.monotonic() < end:
                    time.sleep(0.005)
                self.assertFalse(self.gate.locked())

    def test_closed_session_expired_during_handoff_cannot_open(self):
        v = self.make()
        with patch.object(voice.threading, "Thread"), patch.object(voice, "Uplink") as up:
            v.feed(pkt(1))
            v.close()
            v.drain_until = time.monotonic() - 1
            v._run()
            up.assert_not_called()
        self.assertFalse(self.gate.locked())

    def test_live_gap_holds_only_a_recent_plausible_hole(self):
        for marker, offset, age, hold in (
            (False, 160, 0, True),
            (True, 160, 0, False),
            (False, 0, 0, False),
            (False, 160, 0.8, False),
        ):
            v = self.make()
            v.prev_seq = 65535
            v.next_ts = 0
            v.prev_size = 160
            v.q.push(Packet(1, offset, b"s" * 160, marker, time.monotonic() - age), v.stats)
            with patch.object(v.ready, "wait_for") as wait:
                self.assertEqual(v._next(False).seq, 1)
                self.assertEqual(wait.called, hold)
                if hold:
                    self.assertLessEqual(wait.call_args.kwargs["timeout"], 0.05501)

    def test_use_time_before_send_slot_when_old_packet_has_a_hole(self):
        v = self.make()
        v.prev_seq = 8
        v.prev_size = 1120
        v.next_ts = 1000
        v.encode_by = 5.025
        v.q.push(Packet(10, 2120, b"t" * 1120, False, time.monotonic() - 0.48), v.stats)
        with (
            patch.object(v.ready, "wait_for") as wait,
            patch.object(voice.time, "perf_counter", return_value=5.0),
        ):
            self.assertEqual(v._next(False).seq, 10)
            self.assertAlmostEqual(wait.call_args.kwargs["timeout"], 0.025)

    def test_slow_handshake_has_no_extra_start_delay(self):
        for ms in (20, 140):
            v = self.make(mode="clean40")
            v.first_at = time.monotonic() - 1
            v.stats.max_input_samples = ms * 8
            v.q.push(sample(2, ms * 8), v.stats)
            with patch.object(v.ready, "wait_for") as wait:
                self.assertEqual(v._next(True).seq, 2)
                wait.assert_not_called()

    def test_filter_lookahead_counts_toward_media_end_not_input_time(self):
        v = self.make(mode="clean40")
        v.encode_by = 100.0 - voice.ENCODE_BUDGET
        v.stats.output_samples = 3200
        with patch.object(voice.time, "perf_counter", return_value=100.019):
            self.assertTrue(v._still_buffered(99.90, 3360, 100.019))
            self.assertFalse(v._still_buffered(99.90, 3200, 100.019))
            self.assertFalse(v._still_buffered(None, 3360, 100.019))
        with patch.object(voice.time, "perf_counter", return_value=100.045):
            self.assertFalse(v._still_buffered(99.90, 3360, 100.045))

    def test_late_packet_wakes_reader_without_restarting_deadline(self):
        v = self.make()
        v.prev_seq = 9
        v.next_ts = 11200
        v.prev_size = 1120
        v.q.push(sample(11, 1120), v.stats)
        v.q.peek().ts = 12320
        v.q.peek().at = time.monotonic()
        resumed = threading.Event()
        original = v.ready.wait_for

        def waiting(*args, **kwargs):
            resumed.set()
            return original(*args, **kwargs)

        result = []
        with patch.object(v.ready, "wait_for", waiting):
            t = threading.Thread(target=lambda: result.append(v._next(False).seq), daemon=True)
            t.start()
            self.assertTrue(resumed.wait(0.5))
            with v.ready:
                v.q.push(Packet(10, 11200, b"a" * 1120, False, time.monotonic()), v.stats)
                v.ready.notify()
            t.join(0.5)
        self.assertEqual(result, [10])
        self.assertEqual(v.q.pop().seq, 11)
        self.assertEqual(v.stats.reordered, 1)


if __name__ == "__main__":
    unittest.main()
