"""Offline speaker tests. Loopback and synthetic inputs only."""

import ctypes as C
import socket
import struct
import tempfile
import time
import unittest
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import bridge
import fast_codec
import speaker_codec as sc
import voice
from test_talk_rtsp import DESCRIBE, PLAY, setup_reply
from test_voice import pkt


class Formats(unittest.TestCase):
    def test_per_session_profile_and_silence(self):
        with tempfile.TemporaryDirectory() as root, patch.object(bridge, "ROOT", Path(root)):
            self.assertEqual(bridge.speaker_profile(), "clean40")
            self.assertTrue(bridge.speaker_info()["noise_reduction"])
            path = Path(root) / "speaker-profile.txt"
            before = voice.Voice("unused", True, bridge.speaker_profile())
            for name in (*sc.PROFILES, "other"):
                path.write_text(name)
                self.assertEqual(
                    bridge.speaker_profile(), name if name in sc.PROFILES else "legacy20"
                )
                self.assertTrue(bridge.silent_only())
            self.assertEqual((before.profile, before.duration), ("clean40", 40))
            path.write_bytes(b"\x80broken")
            self.assertEqual(bridge.speaker_profile(), "legacy20")
            self.assertFalse(bridge.speaker_info()["noise_reduction"])
            (Path(root) / "mode.txt").write_bytes(b"\xffcorrupted")
            self.assertTrue(bridge.silent_only())
        with self.assertRaises(ValueError):
            voice.Voice("unused", False, "dynamic-code")

    def test_actual_decode_toc_duration_and_chunk_independence(self):
        lib = fast_codec._LIB
        create, decode, destroy = [
            lib[n] for n in ("opus_decoder_create", "opus_decode", "opus_decoder_destroy")
        ]
        create.argtypes = [C.c_int32, C.c_int, C.POINTER(C.c_int)]
        create.restype = C.c_void_p
        decode.argtypes = [C.c_void_p, C.c_char_p, C.c_int, C.POINTER(C.c_int16), C.c_int, C.c_int]
        decode.restype = C.c_int
        destroy.argtypes, destroy.restype = [C.c_void_p], None
        for name, size, toc in (
            ("native40", 399, 185),
            ("compact40", 319, 185),
            ("clean40", 399, 185),
            ("mono20", 200, 184),
            ("stereo20", 160, 252),
        ):
            for codec in ("PCMA", "PCMU"):
                _, channels, ms, _ = sc.PROFILES[name]
                data = bytes(range(256)) * 35 + b"tail"
                packets = list(sc.encode_speaker([data], codec, name))
                ragged = [data[i : i + 97] for i in range(0, len(data), 97)]
                self.assertEqual(packets, list(sc.encode_speaker(ragged, codec, name)))
                self.assertEqual(len(packets), (len(data) + ms * 8 - 1) // (ms * 8))
                d = create(48000, channels, None)
                self.assertTrue(d)
                try:
                    pcm = (C.c_int16 * (ms * 48 * channels))()
                    for packet in packets:
                        self.assertEqual((packet[0], len(packet)), (toc, size))
                        self.assertEqual(decode(d, packet, size, pcm, ms * 48, 0), ms * 48)
                finally:
                    destroy(d)
                d = create(48000, channels, None)
                self.assertTrue(d)
                try:
                    blank = sc.silent_packet(name)
                    self.assertEqual((len(blank), blank[0]), (size, toc))
                    for _ in range(5):
                        self.assertEqual(decode(d, blank, size, pcm, ms * 48, 0), ms * 48)
                        self.assertEqual(max(map(abs, pcm)), 0)
                finally:
                    destroy(d)

    def test_no_unnecessary_read_ahead(self):
        for name in ("native40", "compact40", "mono20", "stereo20"):

            def feed():
                yield bytes(8 * sc.PROFILES[name][2])
                raise AssertionError("read ahead")

            packets = sc.encode_speaker(feed(), "PCMU", name)
            self.assertTrue(next(packets))
            packets.close()

    def test_tails_empty_unknown_and_hangup(self):
        for n in (0, 1, 159, 160, 161, 319, 320, 321, 1120, 1440):
            self.assertEqual(len(list(sc.encode_speaker([bytes(n)], "PCMA"))), (n + 319) // 320)
        with self.assertRaises(ValueError):
            next(sc.encode_speaker([b"x"], "PCMA", "other"))
        with patch.object(fast_codec, "_LIB", None), self.assertRaises(RuntimeError):
            next(sc.encode_speaker([b"x"], "PCMA"))
        for codec in ("PCMA", "PCMU"):
            self.assertEqual(
                list(sc.encode_speaker([bytes(800)], codec, "legacy20")),
                list(fast_codec.encode_opus([bytes(800)], codec)),
            )

    def test_reorder_across_wrap_and_duplicate(self):
        with (
            patch.object(voice, "SPEAKER"),
            patch.object(voice.threading, "Thread"),
            patch.object(voice.threading, "Timer"),
        ):
            v = voice.Voice("unused", False, "native40")
            for seq, order in ((65534, 0), (0, 2), (0, 2), (65535, 1), (1, 3)):
                v.feed(pkt(seq, body=bytes([order + 1]) * 1120, ts=1120 * order))
            v.close()
            self.assertEqual([p[0] for p in v.chunks()], [1, 2, 3, 4])
            self.assertEqual(
                (v.stats.reordered, v.stats.missing, v.stats.rejected, v.stats.padded), (1, 0, 1, 0)
            )

    def test_lost_packet_close_flushes_exactly_once(self):
        for first_consumed in (False, True):
            with patch.object(voice, "SPEAKER"), patch.object(voice.threading, "Thread"):
                v = voice.Voice("unused", False, "native40")
                v.feed(pkt(1))
                v.feed(pkt(3))
                v.first_at -= 1
                source = v.chunks()
                data = [next(source)] if first_consumed else []
                v.close()
                v.close()
                data.extend(source)
                self.assertEqual((v.stats.missing, v.stats.reordered, len(data)), (1, 0, 2))
                self.assertEqual(len(data[-1]), 320)
                self.assertEqual(data[-1][16:144], b"\xff" * 128)
                self.assertEqual(data[-1][160:], b"\x11" * 160)

    def test_silent_profile_cannot_forward_source_audio(self):
        with (
            patch.object(voice, "SPEAKER"),
            patch.object(voice.threading, "Thread"),
            patch.object(voice, "Uplink") as endpoint,
            self.assertLogs("voice") as logs,
        ):
            v = voice.Voice("private-address", True, "native40")
            v.feed(pkt(1, body=b"\x00" * 1120))
            v.close()
            v._run()
            sends = endpoint.return_value.__enter__.return_value.send.call_args_list
            self.assertEqual([s.args for s in sends], [(sc.silent_packet("native40"), 40)] * 4)
            self.assertIn("peak=0 hot_samples=0 quiet_ms=140", logs.output[-1])
            self.assertNotIn("private-address", str(logs.output))

    def test_peak_and_quiet_counters(self):
        s = voice._Stats()
        for b in [255, 255, 0, 255]:
            s.levels(bytes([b]) * 160, fast_codec.TABLES["PCMU"])
        self.assertEqual((s.longest_quiet, s.quiet_samples, s.peak, s.hot), (320, 480, 32124, 160))

    def test_local_rtsp_end_to_end(self):
        # go2rtc emulator accepts an actual DESCRIBE, SETUP, PLAY and TEARDOWN.
        # Only the RTP counter, timestamp, size and TOC survive each read.
        seen, errors, lines = [], [], []
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            server.settimeout(5)

            def accept():
                try:
                    with server.accept()[0] as sock, sock.makefile("rb") as src:
                        sock.settimeout(4)
                        for reply in (DESCRIBE, setup_reply(), PLAY):
                            lines.append(src.readline().split()[0])
                            while src.readline() not in (b"", b"\r\n"):
                                pass
                            sock.sendall(reply)
                        while True:
                            first = src.read(1)
                            if first != b"$":
                                lines.append((first + src.readline()).split()[0])
                                break
                            ch, n = struct.unpack("!BH", src.read(3))
                            data = src.read(n)
                            seq, ts = struct.unpack_from("!HI", data, 2)
                            seen.append((ch, seq, ts, len(data) - 12, data[12]))
                except Exception as exc:
                    errors.append(exc)

            thread = Thread(target=accept, daemon=True)
            thread.start()
            v = voice.Voice("rtsp://127.0.0.1:%d/test" % server.getsockname()[1], False, "native40")
            for i in (0, 2, 1, 3, 4, 5):
                v.feed(pkt(i, ts=1120 * i, body=bytes([62 + i]) * (800 if i == 5 else 1120)))
            v.close()
            thread.join(6)
            deadline = time.monotonic() + 1
            while v.active and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertFalse(v.active)
        self.assertFalse(errors)
        self.assertEqual(lines, [b"DESCRIBE", b"SETUP", b"PLAY", b"TEARDOWN"])
        self.assertEqual(len(seen), 20)
        for i, (ch, seq, ts, n, toc) in enumerate(seen):
            self.assertEqual((ch, n, toc), (2, 399, 185))
            self.assertEqual((seq - seen[0][1]) & 65535, i)
            self.assertEqual((ts - seen[0][2]) & 0xFFFFFFFF, i * 1920)
