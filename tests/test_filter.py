"""Deterministic DSP invariants, no files or numerical packages needed."""

import itertools
import math
import random
import unittest
from unittest.mock import patch

import fast_codec
import speaker_codec
import speech_filter as dsp


def flattened(blocks):
    return list(itertools.chain.from_iterable(blocks))


class FilterTests(unittest.TestCase):
    def test_forward_transform_and_exact_unity_reconstruction(self):
        rng = random.Random(512)
        x = [rng.randint(-32768, 32767) for _ in range(dsp.N)]
        z = dsp._fft(dsp._fft(x))
        self.assertLess(max(abs(z[-i] / dsp.N - a) for i, a in enumerate(x)), 1.0e-8)
        for size in (0, 1, 2, 47):
            seq = [[rng.randint(-32768, 32767) for _ in range(160)] for _ in range(size)]
            with patch.object(dsp.SpeechFilter, "_gains", return_value=[1.0] * len(dsp.BANDS)):
                self.assertEqual(list(dsp.filter_pcm(iter(seq))), seq)

    def test_no_gate_on_silence_quiet_harmonics_or_impulses(self):
        for val in (0, 8, -8):
            self.assertEqual(flattened(dsp.filter_pcm([[val] * 160] * 70)), [val] * (70 * 160))
        for freq in (220, 1000, 3200):
            x = [round(76 * math.sin(math.tau * freq * i / 8000)) for i in range(160 * 85)]
            stream = (x[i : i + 160] for i in range(0, len(x), 160))
            self.assertEqual(flattened(dsp.filter_pcm(stream)), x)
        x = [0] * 800
        x[0], x[79], x[80], x[159], x[-1] = 32767, -32768, 818, 12345, -1212
        z = flattened(dsp.filter_pcm([x[i : i + 160] for i in range(0, 800, 160)]))
        self.assertEqual(len(z), len(x))
        self.assertEqual(max(abs(a - b) for a, b in zip(x, z)), 0)

    def test_stationary_hiss_reduction_without_gating(self):
        rng = random.Random(778)
        x = [[rng.randint(-1200, 1200) for _ in range(160)] for _ in range(140)]
        z = list(dsp.filter_pcm(x))

        def power(blocks):
            return sum(v * v for v in flattened(blocks[80:]))

        attenuation = 10 * math.log10(power(x) / power(z))
        self.assertGreater(attenuation, 4.0)
        self.assertLess(attenuation, 12.0)
        self.assertEqual(z, list(dsp.filter_pcm(x)))

    def test_steady_noise_immediately_followed_by_speech(self):
        rng = random.Random(28)
        x = [rng.randint(-330, 330) for _ in range(160 * 130)]
        pure = [round(11200 * math.sin(math.tau * 400 * i / 8000)) for i in range(160)]
        for i, y in enumerate(pure):
            x[160 * 100 + i] += y
        z = flattened(dsp.filter_pcm([x[i : i + 160] for i in range(0, len(x), 160)]))
        self.assertEqual(len(z), len(x))
        for n in (40, 80, 160):
            gain = sum(a * b for a, b in zip(pure[:n], z[160 * 100 :])) / sum(
                a * a for a in pure[:n]
            )
            self.assertGreater(gain, 0.84)
            self.assertLess(gain, 1.02)

    def test_limited_read_ahead_and_mutable_input_buffers(self):
        reads = []

        def source():
            for i in range(6):
                reads.append(i)
                yield bytes([80 + i]) * 160

        frames = dsp.filter_pcm(fast_codec._pcm_frames(source(), fast_codec.TABLES["PCMA"]))
        next(frames)
        self.assertEqual(reads, [0, 1])
        self.assertEqual(len(list(frames)), 5)
        self.assertEqual(reads, list(range(6)))
        for size in (0, 1, 153, 160, 161, 319, 320, 321, 800, 1120):
            data = bytes([0x7E]) * size
            actual = list(speaker_codec.encode_speaker([data], "PCMU", "clean40"))
            self.assertEqual(len(actual), (size + 319) // 320)

    def test_interpolator_levels_and_overshoot_limiter(self):
        for ratio, channels in ((2, 1), (6, 2)):
            for code in [0, 15, 47, 90, 127, 128, 205, 255]:
                table = fast_codec.TABLES["PCMU"]
                blocks = speaker_codec._upsample([bytes([code]) * 640], table, ratio, channels)
                data = flattened(blocks)[32 * ratio * channels :]
                self.assertLessEqual(max(map(abs, data)), 30720)
                if abs(table[code]) <= 24576:
                    self.assertEqual(set(data), {table[code]})


if __name__ == "__main__":
    unittest.main()
