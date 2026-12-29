"""Offline protocol tests for talk_rtsp. No sockets, microphone or camera used."""

import io
import struct
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import talk_rtsp as rtsp
else:
    import talk_rtsp as rtsp


BASE = "rtsp://test.invalid:18554/camera_1"
URI = BASE + "?audio=all&backchannel=1"
SESSION = "12345678"
FRAME = b"\xf8\xff\xfe"  # 20 ms Opus silence
DOUBLE = b"\xf9" + FRAME[1:] * 2  # Two equal-size silent frames in one packet.

# Modelled on AlexxIT/go2rtc v1.10.0 pkg/rtsp/{server,consumer,producer}.go,
# pkg/core/media.go and internal/rtsp/rtsp.go. The passive consumer's reverse
# codec has no explicit payload type, so OPUS can legitimately have PT zero.
LISTEN = (
    "v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=go2rtc/1.10.0\r\n"
    "c=IN IP4 0.0.0.0\r\nt=0 0\r\n"
    "m=audio 0 RTP/AVP 96\r\na=rtpmap:96 OPUS/48000/2\r\n"
    "a=recvonly\r\na=control:trackID=0\r\n"
)
REVERSE = "m=audio 0 RTP/AVP 0\r\na=rtpmap:0 OPUS/48000/2\r\na=sendonly\r\na=control:trackID=1\r\n"


def response(cseq, *headers, body="", status="200 OK"):
    data = body.encode("utf-8")
    lines = [f"RTSP/1.0 {status}", f"CSeq: {cseq}", *headers]
    if data:
        lines += ["Content-Type: application/sdp", f"Content-Length: {len(data)}"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + data


def setup_reply(channels="2-3", session=SESSION):
    return response(
        2,
        f"Session: {session};timeout=60",
        f"Transport: RTP/AVP/TCP;unicast;interleaved={channels}",
    )


DESCRIBE = response(1, body=LISTEN + REVERSE)
PLAY = response(3, "Session: " + SESSION)


class UplinkTests(unittest.TestCase):
    def setUp(self):
        # Patch the module's bindings, leaving other suites' clocks untouched.
        network = patch.object(rtsp, "socket")
        clock = patch.object(rtsp, "time")
        self.net = network.start()
        self.addCleanup(network.stop)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.perf_counter.return_value = 1.0
        self.clock.sleep.side_effect = self.advance

    def advance(self, seconds):
        self.clock.perf_counter.return_value += seconds

    def connect(self, *replies):
        self.reader = io.BytesIO(b"".join(replies))
        self.sock = Mock(spec=["sendall", "makefile", "setsockopt", "close"])
        self.sock.makefile.return_value = self.reader
        self.net.create_connection.return_value = self.sock
        return rtsp.Uplink(BASE, timeout=3)

    def sent(self):
        return [call.args[0] for call in self.sock.sendall.call_args_list]

    def assert_released(self):
        self.assertTrue(self.reader.closed)
        self.sock.close.assert_called_once_with()

    def test_handshake_frames_and_teardown(self):
        link = self.connect(DESCRIBE, setup_reply(), PLAY)
        with link as tx:
            self.net.create_connection.assert_called_once_with(("test.invalid", 18554), timeout=3)
            self.sock.setsockopt.assert_called_once_with(
                self.net.IPPROTO_TCP, self.net.TCP_NODELAY, 1
            )
            # Drive both sequence counters across their wrap boundaries.
            tx.seq, tx.ts, tx.ssrc = 65535, 0xFFFFFF00, 1234
            tx.send(FRAME)
            tx.send(FRAME)
            self.assertEqual(tx.count, 2)
            self.assertEqual((tx.max_send_ms, tx.max_gap_ms, tx.late_frames), (0, 20, 0))
        link.close()  # Must not duplicate TEARDOWN or close the socket twice.
        self.assert_released()
        describe, setup, play, first, second, teardown = self.sent()
        for n, (request, verb, target) in enumerate(
            [
                (describe, "DESCRIBE", URI),
                (setup, "SETUP", BASE + "/trackID=1"),
                (play, "PLAY", URI),
                (teardown, "TEARDOWN", URI),
            ],
            1,
        ):
            self.assertTrue(request.endswith(b"\r\n\r\n"))
            lines = request.decode("ascii").split("\r\n")
            self.assertEqual(lines[0], f"{verb} {target} RTSP/1.0")
            self.assertIn(f"CSeq: {n}", lines)
            self.assertEqual(
                [x for x in lines if x.startswith("Session:")],
                ["Session: " + SESSION] if n >= 3 else [],
            )
        self.assertIn(b"Accept: application/sdp\r\n", describe)
        self.assertIn(b"Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n", setup)
        # The server selected channel 2, overriding the request for 0.
        for wire, marker_pt, sequence, timestamp in (
            (first, 0x80, 65535, 0xFFFFFF00),
            (second, 0, 0, 704),
        ):
            self.assertEqual(wire[:2], b"$\x02")
            self.assertEqual(int.from_bytes(wire[2:4], "big"), len(wire) - 4)
            self.assertEqual(
                struct.unpack("!BBHII", wire[4:16]), (0x80, marker_pt, sequence, timestamp, 1234)
            )
            self.assertEqual(wire[16:], FRAME)
        self.clock.sleep.assert_called_once()
        self.assertAlmostEqual(self.clock.sleep.call_args.args[0], 0.020)

    def test_40ms_cadence_and_wrap(self):
        with self.connect(DESCRIBE, setup_reply(), PLAY) as tx:
            tx.seq, tx.ts, tx.ssrc = 65535, 0xFFFFFF00, 42
            for _ in range(3):
                tx.send(DOUBLE, duration_ms=40)
            self.assertEqual((tx.max_send_ms, tx.max_gap_ms, tx.late_frames), (0, 40, 0))
            self.assertEqual(self.clock.sleep.call_count, 2)
            for call in self.clock.sleep.call_args_list:
                self.assertAlmostEqual(call.args[0], 0.040)
            for i, wire in enumerate(self.sent()[3:]):
                self.assertEqual(
                    struct.unpack("!BBHII", wire[4:16]),
                    (
                        128,
                        128 if not i else 0,
                        (65535 + i) & 65535,
                        (0xFFFFFF00 + 1920 * i) & 0xFFFFFFFF,
                        42,
                    ),
                )
                self.assertEqual(wire[16:], DOUBLE)

    def test_invalid_duration_and_mid_session_changes(self):
        for initial, other in ((20, 40), (40, 20)):
            with self.connect(DESCRIBE, setup_reply(), PLAY) as tx:
                for bad in (0, 10, 30, 60, "20", None, 40.5):
                    with self.assertRaises(rtsp.TalkError):
                        tx.send(FRAME, bad)
                self.assertEqual(len(self.sent()), 3)
                tx.send(FRAME if initial == 20 else DOUBLE, initial)
                with self.assertRaises(rtsp.TalkError):
                    tx.send(FRAME if other == 20 else DOUBLE, other)
                self.assertEqual(len(self.sent()), 4)
                self.assertEqual(tx.count, 1)
                self.assertEqual(tx.duration_ms, initial)
        self.clock.sleep.assert_not_called()

    def test_hundreds_of_scheduler_jitters_do_not_accumulate(self):
        for duration, packet in ((20, FRAME), (40, DOUBLE)):
            period = duration / 1000
            arrivals = []
            self.clock.sleep.side_effect = lambda t: self.advance(
                t + (0.006 if len(arrivals) % 10 == 1 else 0.0)
            )
            with self.connect(DESCRIBE, setup_reply(), PLAY) as tx:
                for _ in range(1001):
                    tx.send(packet, duration)
                    arrivals.append(self.clock.perf_counter.return_value)
                gaps = [b - a for a, b in zip(arrivals, arrivals[1:])]
                self.assertGreaterEqual(min(gaps), 0.95 * period - 1e-8)
                self.assertLess(max(gaps), period + 0.00601)
                self.assertAlmostEqual(arrivals[-1] - arrivals[0], 1000 * period, places=5)
                self.assertEqual(tx.late_frames, 0)

    def test_reanchors_immediately_after_genuine_pause(self):
        with self.connect(DESCRIBE, setup_reply(), PLAY) as tx:
            tx.send(DOUBLE, 40)
            self.advance(0.9)
            tx.send(DOUBLE, 40)
            start = self.clock.perf_counter.return_value
            for _ in range(10):
                tx.send(DOUBLE, 40)
            self.assertAlmostEqual(self.clock.perf_counter.return_value - start, 0.4)
            self.assertEqual(tx.late_frames, 1)

    def test_backlogged_stall_recovers_gently_and_with_a_cap(self):
        with self.connect(DESCRIBE, setup_reply(), PLAY) as tx:
            tx.send(DOUBLE, 40)
            tx.buffered_ms = 560
            self.advance(0.600)
            tx.send(DOUBLE, 40)
            times = [self.clock.perf_counter.return_value]
            for _ in range(200):
                tx.send(DOUBLE, 40)
                times.append(self.clock.perf_counter.return_value)
            intervals = [b - a for a, b in zip(times, times[1:])]
            self.assertAlmostEqual(intervals[0], 0.040)
            self.assertGreaterEqual(min(intervals), 0.038 - 1e-9)
            self.assertAlmostEqual(intervals[-1], 0.040)
            self.assertAlmostEqual(times[-1] - times[0], 7.700)
            self.assertEqual(tx.late_frames, 1)

    def test_completion_gaps_and_blocked_send_do_not_trigger_catch_up(self):
        for duration, packet in ((20, FRAME), (40, DOUBLE)):
            with self.subTest(duration=duration), self.connect(DESCRIBE, setup_reply(), PLAY) as tx:
                delays = iter((0, 0.015, 0.055, 0, 0))
                completed = []

                def write(data):
                    if data[:1] == b"$":
                        self.advance(next(delays))
                        completed.append(self.clock.perf_counter.return_value)

                self.sock.sendall.side_effect = write
                tx.send(packet, duration)
                tx.send(packet, duration)  # Exactly 15 ms late does not count.
                self.assertEqual((tx.max_gap_ms, tx.late_frames), (duration + 15, 0))
                tx.send(packet, duration)
                self.assertEqual((tx.max_gap_ms, tx.late_frames), (duration + 55, 1))
                tx.send(packet, duration)
                self.assertAlmostEqual(completed[3] - completed[2], duration / 1000)
                self.advance(0.120)  # Input delay, independent of sendall.
                tx.send(packet, duration)
                self.assertEqual((tx.max_send_ms, tx.max_gap_ms, tx.late_frames), (55, 120, 2))
                for n in (tx.max_send_ms, tx.max_gap_ms, tx.late_frames):
                    self.assertIs(type(n), int)

    def test_failed_send_records_block_without_advancing_rtp(self):
        with self.connect(DESCRIBE, setup_reply(), PLAY) as tx:

            def fail(data):
                if data[:1] == b"$":
                    self.advance(0.090)
                    raise BrokenPipeError

            self.sock.sendall.side_effect = fail
            state = (tx.seq, tx.ts)
            with self.assertRaises(BrokenPipeError):
                tx.send(FRAME)
            self.assertEqual((tx.seq, tx.ts), state)
            self.assertEqual(
                (tx.count, tx.max_send_ms, tx.max_gap_ms, tx.late_frames), (0, 90, 0, 0)
            )

    def test_dynamic_payload_type_and_multiple_downstream_tracks(self):
        other = LISTEN[LISTEN.index("m=audio") :].replace("96", "97").replace("ID=0", "ID=1")
        reverse = REVERSE.replace("AVP 0", "AVP 111").replace("map:0", "map:111")
        reverse = reverse.replace("ID=1", "ID=2").replace("OPUS", "opus")
        with self.connect(
            response(1, body=LISTEN + other + reverse), setup_reply("4-5"), PLAY
        ) as tx:
            tx.send(FRAME)
        self.assertIn(b"/trackID=2 RTSP/1.0", self.sent()[1])
        self.assertEqual(self.sent()[3][1], 4)
        self.assertEqual(self.sent()[3][5], 0x80 | 111)
        self.assert_released()

    def test_no_usable_reverse_track_stops_after_describe(self):
        for suffix in (
            "",
            REVERSE.replace("sendonly", "recvonly"),
            REVERSE.replace("OPUS/48000/2", "PCMA/8000"),
            REVERSE.replace("48000", "16000"),
            REVERSE.replace("AVP 0", "AVP 8"),
            REVERSE.replace("trackID=1", "rtsp://elsewhere.invalid/track"),
            REVERSE.replace("m=audio", "m=video"),
        ):
            with self.subTest(suffix=suffix):
                with self.assertRaises(rtsp.TalkError):
                    with self.connect(response(1, body=LISTEN + suffix)) as tx:
                        tx.send(FRAME)
                self.assertEqual(len(self.sent()), 1)
                self.assertTrue(self.sent()[0].startswith(b"DESCRIBE "))
                self.assert_released()

    def test_mismatched_cseq_truncated_sdp_and_rtsp_failure(self):
        for reply in (
            response(7, body=LISTEN + REVERSE),
            DESCRIBE[:-4],
            response(1, status="404 Not Found"),
        ):
            with self.subTest(reply=reply[:40]):
                with self.assertRaises(rtsp.TalkError):
                    with self.connect(reply):
                        self.fail("Accepted invalid DESCRIBE")
                self.assertEqual(len(self.sent()), 1)
                self.assert_released()

    def test_failed_setup_or_play_never_sends_rtp(self):
        for setup, play, expected in (
            (setup_reply(session=""), PLAY, [b"DESCRIBE", b"SETUP"]),
            (setup_reply("1-2"), PLAY, [b"DESCRIBE", b"SETUP", b"TEARDOWN"]),
            (setup_reply("2-4"), PLAY, [b"DESCRIBE", b"SETUP", b"TEARDOWN"]),
            (
                setup_reply(),
                response(3, status="454 Session Not Found"),
                [b"DESCRIBE", b"SETUP", b"PLAY", b"TEARDOWN"],
            ),
        ):
            with self.subTest(setup=setup, play=play):
                with self.assertRaises(rtsp.TalkError):
                    with self.connect(DESCRIBE, setup, play) as tx:
                        tx.send(FRAME)
                self.assertEqual([p.split(b" ", 1)[0] for p in self.sent()], expected)
                self.assert_released()

    def test_bad_frame_and_broken_pipe_release_session(self):
        with self.assertRaises(BrokenPipeError):
            with self.connect(DESCRIBE, setup_reply(), PLAY) as tx:
                for packet in (b"", bytes(1276)):
                    with self.assertRaises(rtsp.TalkError):
                        tx.send(packet)
                self.assertEqual(len(self.sent()), 3)
                self.sock.sendall.side_effect = BrokenPipeError
                tx.send(FRAME)
        self.assertTrue(self.sent()[-1].startswith(b"TEARDOWN "))
        self.assert_released()


if __name__ == "__main__":
    unittest.main()
