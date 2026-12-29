"""Offline tests. Use synthetic tones only, with no cameras or network."""

import math
import os
import struct
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

from voice_codec import encode_opus


def run_ffmpeg(args, payload):
    result = subprocess.run(
        [
            os.environ.get("FFMPEG_BIN", "ffmpeg"),
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            *args,
            "pipe:1",
        ],
        input=payload,
        capture_output=True,
        timeout=5,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.stdout


def tone(codec, frequency=440):
    pcm = struct.pack(
        "<8000h",
        *(round(10000 * math.sin(2 * math.pi * frequency * i / 8000)) for i in range(8000)),
    )
    return run_ffmpeg(
        [
            "-f",
            "s16le",
            "-ar",
            "8000",
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-f",
            {"PCMU": "mulaw", "PCMA": "alaw"}[codec],
        ],
        pcm,
    )


def ogg_page(seq, flags, granule, packet):
    # Independently wrap the raw RTP payloads for FFmpeg's Opus decoder.
    segments = b"\xff" * (len(packet) // 255) + bytes([len(packet) % 255])
    header = struct.pack("<4sBBQIIIB", b"OggS", 0, flags, granule, 1, seq, 0, len(segments))
    page = header + segments + packet
    crc = 0
    for b in page:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xFFFFFFFF
    return page[:22] + struct.pack("<I", crc) + page[26:]


def decoded_samples(packets):
    pages = [
        ogg_page(0, 2, 0, b"OpusHead" + struct.pack("<BBHIhB", 1, 1, 0, 8000, 0, 0)),
        ogg_page(1, 0, 0, b"OpusTags" + struct.pack("<II", 0, 0)),
    ]
    for i, packet in enumerate(packets, 1):
        pages.append(ogg_page(i + 1, 4 if i == len(packets) else 0, 960 * i, packet))
    pcm = run_ffmpeg(
        ["-f", "ogg", "-i", "pipe:0", "-ar", "48000", "-ac", "1", "-f", "s16le"], b"".join(pages)
    )
    return struct.unpack(f"<{len(pcm) // 2}h", pcm)


class CodecTest(unittest.TestCase):
    def test_roundtrip(self):
        for codec in ("PCMU", "PCMA"):
            with self.subTest(codec=codec):
                payload = tone(codec)
                self.assertEqual(len(payload), 8000)
                packets = list(
                    encode_opus((payload[i : i + 137] for i in range(0, len(payload), 137)), codec)
                )
                self.assertEqual(len(packets), 50)
                self.assertTrue(all(p and not p.startswith((b"OggS", b"Opus")) for p in packets))
                samples = decoded_samples(packets)
                self.assertEqual(len(samples), 48000)
                steady = samples[4800:-4800]
                crossings = sum(a < 0 <= b for a, b in zip(steady, steady[1:]))
                frequency = crossings * 48000 / len(steady)
                self.assertAlmostEqual(frequency, 440, delta=4)
                # Check that a correctly pitched output also resembles a sine.
                # Measure energy in the fundamental over 20 ms windows.
                scores = []
                for pos in range(0, len(steady), 960):
                    frame = steady[pos : pos + 960]
                    power = sum(x * x for x in frame)
                    c = sum(
                        x * math.cos(2 * math.pi * 440 * i / 48000) for i, x in enumerate(frame)
                    )
                    s = sum(
                        x * math.sin(2 * math.pi * 440 * i / 48000) for i, x in enumerate(frame)
                    )
                    scores.append(2 * (c * c + s * s) / (len(frame) * max(power, 1)))
                score = sum(scores) / len(scores)
                self.assertGreater(score, 0.85)
                print(
                    f"{codec}: {len(packets)} frames, {len(samples) / 48:.0f} ms, "
                    f"{frequency:.1f} Hz, fundamental energy {score:.1%}"
                )

    def test_realtime_and_hangup(self):
        for codec in ("PCMU", "PCMA"):
            with self.subTest(codec=codec):
                payload = tone(codec)
                done = threading.Event()
                processes = []
                original = subprocess.Popen

                def spawn(*args, **kwargs):
                    processes.append(original(*args, **kwargs))
                    return processes[-1]

                def live_audio():
                    start = time.monotonic()
                    for i in range(50):
                        if done.wait(max(0, start + i * 0.02 - time.monotonic())):
                            return
                        yield payload[i * 160 : (i + 1) * 160]

                with patch("voice_codec.subprocess.Popen", side_effect=spawn):
                    packets = encode_opus(live_audio(), codec)
                    try:
                        start = time.monotonic()
                        self.assertTrue(next(packets))
                        latency = time.monotonic() - start
                        self.assertLess(latency, 0.35)
                        self.assertIsNone(processes[0].poll())
                    finally:
                        start = time.monotonic()
                        packets.close()
                        done.set()
                    hangup = time.monotonic() - start
                    self.assertIsNotNone(processes[0].poll())
                    self.assertLess(hangup, 0.35)
                    print(
                        f"{codec}: first packet {latency * 1000:.1f} ms, "
                        f"hangup {hangup * 1000:.1f} ms"
                    )

    def test_lengths_and_failures(self):
        for n in (0, 1, 159, 160, 161, 319, 320, 321):
            self.assertEqual(len(list(encode_opus([b"", b"\xff" * n]))), (n + 159) // 160)
        with self.assertRaises(ValueError):
            list(encode_opus([], "AAC"))
        with self.assertRaises(TypeError):
            list(encode_opus([None]))

        def broken():
            yield b"\xff" * 320
            raise ValueError("Disconnected upstream")

        with self.assertRaisesRegex(ValueError, "Disconnected upstream"):
            list(encode_opus(broken()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
