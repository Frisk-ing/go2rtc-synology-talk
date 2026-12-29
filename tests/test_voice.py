import struct
import time
import unittest
from unittest.mock import patch

import voice


def pkt(seq=1, pt=0, body=b"\x11" * 160, bits=0, ssrc=3, ts=None):
    return struct.pack("!BBHII", 128 | bits, pt, seq, seq * 160 if ts is None else ts, ssrc) + body


class GapTests(unittest.TestCase):
    def collect(self, packets, wait=1.003, after=None):
        # Simulate the handshake and drain in one thread with a virtual clock.
        # All device I/O is replaced by mocks, including the encoder.
        chunks = []

        def collect_frames(source, codec):
            for data in source:
                chunks.append(data)
                yield b"frame"
                if after:
                    clock.monotonic.return_value += after

        with (
            patch.object(voice.threading, "Thread") as launch,
            patch.object(voice, "SPEAKER"),
            patch.object(voice, "Uplink"),
            patch.object(voice, "encode_opus", collect_frames),
            patch.object(voice, "time") as clock,
            self.assertLogs("voice") as logs,
        ):
            clock.monotonic.return_value = 100.0
            v = voice.Voice("secret-address", False)
            for data in packets:
                v.feed(data)
            self.assertEqual(launch.call_count, 1)
            counters = v.stats
            clock.monotonic.return_value += wait
            v.close()
            v._run()
        return chunks, counters, logs.output[-1]

    def test_actual_size_wrap_and_final_short_packet(self):
        a = b"no-logging!" * 100 + b"!" * 20
        self.assertEqual(len(a), 1120)
        tail = a[:800]
        data, s, summary = self.collect(
            [
                pkt(65535, body=a, ts=0xFFFFFF00),
                pkt(1, body=a, ts=1984),  # one packet lost across both wraps
                pkt(2, body=tail, ts=3104),
            ]
        )
        self.assertEqual(data, [a, b"\xff" * 1120 + a, tail])
        self.assertEqual((s.seq_gaps, s.missing, s.ts_jumps), (1, 1, 1))
        self.assertEqual((s.packets, s.samples, s.padded), (3, 3040, 1120))
        self.assertIn("queue_avg_ms=1003 queue_max_ms=1003", summary)
        self.assertIn("samples=3040", summary)
        self.assertIn("pad_samples=1120 open_ms=1003", summary)
        self.assertNotIn("no-logging", summary)
        self.assertNotIn("secret-address", summary)

    def test_short_alaw_gap_and_rate_limit(self):
        data, s, _ = self.collect([pkt(i, 8) for i in (0, 3, 5)])
        self.assertEqual(data, [b"\x11" * 160, b"\xd5" * 320 + b"\x11" * 160, b"\x11" * 160])
        self.assertEqual((s.padded, s.missing, s.seq_gaps), (320, 3, 2))

    def test_no_padding_for_ambiguous_gap_or_marker(self):
        for second in [
            pkt(1, ts=320),
            pkt(2, ts=160),
            pkt(2, ts=321),
            pkt(2, ts=23),
            pkt(2, ts=0xFFFFFF00),
            pkt(2, 128),
            pkt(2, body=b"a" * 80),
            pkt(4),
        ]:
            data, s, _ = self.collect([pkt(0), second])
            self.assertEqual(s.padded, 0)
            self.assertEqual(data, [b"\x11" * 160, second[12:]])
        _, s, _ = self.collect([pkt(0, body=b"x" * 1120), pkt(3, ts=3360, body=b"x" * 1120)])
        self.assertEqual((s.missing, s.padded), (2, 0))

    def test_no_late_padding_and_no_arbitrary_boost(self):
        for wait, after in ((1.8, 0), (0, 0.050)):
            data, s, _ = self.collect([pkt(0), pkt(2)], wait=wait, after=after)
            self.assertEqual(data, [b"\x11" * 160] * 2)
            self.assertEqual(s.padded, 0)

    def test_rejections_no_padding_and_no_identifiers_in_log(self):
        data, s, summary = self.collect(
            [b"invalid", pkt(9), pkt(9), pkt(8), pkt(10, 8), pkt(10, ssrc=999), pkt(10)]
        )
        self.assertEqual((len(data), s.rejected, s.samples, s.padded), (2, 5, 320, 0))
        self.assertIn("rejected=5", summary)
        self.assertNotIn("999", summary)
        self.assertNotIn("invalid", summary)

    def test_expiry_overflow_and_closed_queue(self):
        data, s, summary = self.collect([pkt(i) for i in range(161)], wait=4.2)
        self.assertEqual((data, s.expired, s.overflow), ([], 160, 1))
        self.assertIn("expired=160 overflow=1 pending=0", summary)

    def test_no_open_for_invalid_packet_or_busy_speaker(self):
        with (
            patch.object(voice, "SPEAKER") as speaker,
            patch.object(voice, "Uplink") as up,
            self.assertLogs("voice") as logs,
        ):
            v = voice.Voice("unused")
            v.feed(b"short")
            v.feed(pkt(pt=9))
            speaker.acquire.assert_not_called()
            speaker.acquire.return_value = False
            v.feed(pkt())
            v.close()
            up.assert_not_called()
            self.assertIn("rejected=3 busy=1", logs.output[-1])


class VoiceTests(unittest.TestCase):
    def test_ss_seven_frames_and_five_frame_tail(self):
        with patch.object(voice, "Uplink") as endpoint:
            link = endpoint.return_value.__enter__.return_value
            v = voice.Voice("unused", False)
            for seq, size in enumerate([1120] * 5 + [800]):
                v.feed(pkt(seq, body=b"\xff" * size, ts=seq * 1120))
            v.close()
            until = time.monotonic() + 4
            while v.active and time.monotonic() < until:
                time.sleep(0.01)
            self.assertFalse(v.active)
            self.assertEqual(link.send.call_count, 40)
            self.assertFalse(voice.SPEAKER.locked())

    def test_rtp_fields(self):
        bits = 32 + 16 + 1
        body = b"abcd" + bytes.fromhex("bede0001") + b"abcd" + b"data" + b"\0\x02"
        self.assertEqual(voice.parse_rtp(pkt(123, 136, body, bits)), (8, 123, 19680, 3, b"data"))
        for broken in [b"", pkt(1, 9), pkt(bits=16), pkt(body=b""), pkt(body=b"\0", bits=32)]:
            self.assertIsNone(voice.parse_rtp(broken))

    def test_silent_and_live(self):
        for silent in (True, False):
            with patch.object(voice, "Uplink") as endpoint, patch.object(voice, "TIMEOUT", 0.1):
                link = endpoint.return_value.__enter__.return_value
                v = voice.Voice("unused", silent)
                for seq in (65535, 0, 0, 1, 2, 3, 4, 5, 6, 7, 8):
                    v.feed(pkt(seq))
                v.feed(pkt(9, 8))
                v.feed(pkt(9, 0, ssrc=4))
                end = time.monotonic() + 5
                while v.active and time.monotonic() < end:
                    time.sleep(0.02)
                v.close()
                self.assertFalse(v.active)
                self.assertEqual(link.send.call_count, 10)
                for call in link.send.call_args_list:
                    self.assertEqual(call.args[0] == b"\xf8\xff\xfe", silent)
                self.assertFalse(voice.SPEAKER.locked())

    def test_close_and_missing_track(self):
        with patch.object(voice, "Uplink", side_effect=OSError("No reverse track")) as up:
            v = voice.Voice("unused")
            v.feed(pkt())
            time.sleep(0.2)
            self.assertFalse(v.active)
            v.feed(pkt(2))
            v.close()
            v.feed(pkt(3))
            self.assertEqual(up.call_count, 1)

    def test_short_tap_only_drains_previously_received_packets(self):
        with patch.object(voice, "Uplink") as endpoint:

            def slow_open():
                time.sleep(0.12)
                return endpoint.return_value.link

            endpoint.return_value.__enter__.side_effect = slow_open
            v = voice.Voice("unused", True)
            for i in range(15):
                v.feed(pkt(i))
            v.close()
            v.feed(pkt(15))
            until = time.monotonic() + 3
            while v.active and time.monotonic() < until:
                time.sleep(0.02)
            self.assertEqual(endpoint.return_value.link.send.call_count, 15)
            self.assertFalse(voice.SPEAKER.locked())


if __name__ == "__main__":
    unittest.main()
