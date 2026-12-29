"""Offline libopus regression tests. No files, subprocesses or network needed."""

import ctypes as C
import math
import statistics
import time
import unittest
import warnings
from array import array
from unittest.mock import patch

import fast_codec as codec


class TestG711(unittest.TestCase):
    def test_all_codes(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            try:
                import audioop
            except ImportError:
                self.skipTest("audioop reference only available through Python 3.12")
        samples = bytes(range(256))
        for name, reference in (("PCMU", audioop.ulaw2lin), ("PCMA", audioop.alaw2lin)):
            self.assertEqual(codec.TABLES[name], tuple(array("h", reference(samples, 2))))

    def test_reference_values(self):
        self.assertEqual(
            [codec.TABLES["PCMU"][i] for i in (0, 127, 128, 255)], [-32124, 0, 32124, 0]
        )
        self.assertEqual(
            [codec.TABLES["PCMA"][i] for i in (42, 85, 170, 213)], [-32256, -8, 32256, 8]
        )

    def test_fallback(self):
        with patch.object(codec, "_LIB", None), patch("voice_codec.encode_opus") as fallback:
            fallback.return_value = iter([b"sample"])
            data = [bytes(160)]
            self.assertEqual(list(codec.encode_opus(data, "pcma")), [b"sample"])
            fallback.assert_called_once_with(data, "PCMA")
        with self.assertRaises(ValueError):
            list(codec.encode_opus([], "not-G711"))

    def test_error_cleanup(self):
        for stage in ("ctl", "encode", "input"):
            with self.subTest(stage=stage), patch.object(codec, "_LIB") as mock:
                mock.opus_encoder_create.return_value = 1234
                mock.opus_encoder_ctl.return_value = -5 if stage == "ctl" else 0
                mock.opus_encode.return_value = -1 if stage == "encode" else 20
                chunks = [None] if stage == "input" else [bytes(160)]
                with self.assertRaises(TypeError if stage == "input" else RuntimeError):
                    list(codec.encode_opus(chunks))
                mock.opus_encoder_destroy.assert_called_once_with(1234)
                if stage == "ctl":
                    mock.opus_encode.assert_not_called()

    def test_silence_padding(self):
        for name, silence, value in (("PCMU", 0xFF, 0), ("PCMA", 0xD5, 8)):
            with self.subTest(codec=name):
                frames = codec._pcm_frames([bytes([silence]) * 161], codec.TABLES[name])
                self.assertEqual(list(next(frames)), [value] * 160)
                self.assertEqual(list(next(frames)), [value] + [0] * 159)


@unittest.skipUnless(codec._LIB is not None, "set LIBOPUS_PATH to a local libopus library")
class TestStreaming(unittest.TestCase):
    def test_voip_bitrate_and_hangup(self):
        # Read the active encoder's actual configuration before early hangup.
        lib = codec._LIB
        for name, silence in (("PCMA", 0xD5), ("PCMU", 0xFF)):
            with self.subTest(codec=name), patch.object(codec, "_LIB", wraps=lib) as probe:
                session = codec.encode_opus([bytes([silence]) * 1120], name)
                try:
                    self.assertTrue(next(session))
                    ptr = probe.opus_encoder_ctl.call_args.args[0]
                    for request, expected in ((4001, 2048), (4003, 24000), (4029, 8000)):
                        result = C.c_int32()
                        self.assertEqual(lib.opus_encoder_ctl(ptr, request, C.byref(result)), 0)
                        self.assertEqual(result.value, expected)
                    self.assertEqual(probe.opus_encoder_create.call_args.args[:3], (8000, 1, 2048))
                finally:
                    session.close()
                probe.opus_encoder_destroy.assert_called_once_with(ptr)

    def test_synology_packet_duration(self):
        for name, silence in (("PCMA", 0xD5), ("PCMU", 0xFF)):
            with self.subTest(codec=name):
                data = bytes([silence]) * 1120
                packets = list(codec.encode_opus([data] * 73 + [data[:800]], name))
                self.assertEqual(len(packets), 516)
                self.assertTrue(all(0 < len(p) <= 1275 for p in packets))

    def test_no_read_ahead(self):
        for name, silence in (("PCMA", 0xD5), ("PCMU", 0xFF)):
            with self.subTest(codec=name):
                frames_read = []

                def feed():
                    for i in range(15):
                        frames_read.append(i)
                        yield bytes([silence]) * 160
                    raise RuntimeError("EOF has not arrived")

                packets = codec.encode_opus(feed(), name)
                times = []
                try:
                    for i in range(15):
                        start = time.perf_counter()
                        packet = next(packets)
                        times.append(1000 * (time.perf_counter() - start))
                        self.assertGreater(len(packet), 2)
                        self.assertEqual(len(frames_read), i + 1)
                finally:
                    packets.close()
                print(
                    f"{name}: 15/15 before EOF, first {times[0]:.3f} ms, "
                    f"median {statistics.median(times):.3f} ms"
                )

    def test_ragged_input(self):
        for n in (0, 1, 159, 160, 161, 320, 2399, 2400, 2401):
            chunks = (memoryview(bytes(min(n - i, 97))) for i in range(0, n, 97))
            self.assertEqual(len(list(codec.encode_opus(chunks))), (n + 159) // 160)
        with self.assertRaises(TypeError):
            list(codec.encode_opus([None]))

    def test_decode_tone(self):
        lib = codec._LIB
        lib.opus_decoder_create.argtypes = [C.c_int32, C.c_int, C.POINTER(C.c_int)]
        lib.opus_decoder_create.restype = C.c_void_p
        lib.opus_decode.argtypes = [
            C.c_void_p,
            C.c_char_p,
            C.c_int32,
            C.POINTER(C.c_int16),
            C.c_int,
            C.c_int,
        ]
        lib.opus_decode.restype = C.c_int
        lib.opus_decoder_destroy.argtypes = [C.c_void_p]
        lib.opus_decoder_destroy.restype = None
        for name, table in codec.TABLES.items():
            with self.subTest(codec=name):
                period = [12000 * math.sin(i * 2 * math.pi * 440 / 8000) for i in range(200)]
                data = bytes(min(range(256), key=lambda j: abs(table[j] - x)) for x in period) * 40
                decoder = lib.opus_decoder_create(48000, 1, None)
                self.assertTrue(decoder)
                output = (C.c_int16 * 960)()
                samples = []
                try:
                    for packet in codec.encode_opus([data], name):
                        count = lib.opus_decode(decoder, packet, len(packet), output, 960, 0)
                        self.assertEqual(count, 960)
                        samples.extend(output)
                finally:
                    lib.opus_decoder_destroy(decoder)
                self.assertEqual(len(samples), 48000)
                s = samples[4800:-4800]
                frequency = 48000 * sum(a < 0 <= b for a, b in zip(s, s[1:])) / len(s)
                self.assertAlmostEqual(frequency, 440, delta=4)
                print(f"{name}: 50 frames, {len(samples) / 48:.0f} ms, {frequency:.1f} Hz")


if __name__ == "__main__":
    print("backend:", codec.BACKEND)
    unittest.main(verbosity=2)
