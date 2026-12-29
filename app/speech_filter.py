"""Optional streamed speech denoising at 8 kHz. Per-call state, no external I/O."""

from collections import deque
from math import cos, exp, log, pi, sin, sqrt

HOP = 80  # 10ms
N = 256
WIN = tuple(sin(pi * (i + 0.5) / (2 * HOP)) for i in range(2 * HOP))
PERM = tuple(int(f"{i:08b}"[::-1], 2) for i in range(N))
BANDS = tuple(range(0, N // 2 + 1, 5))


def _coeffs():
    for b in range(8):
        step = 1 << b
        twiddles = [complex(cos(pi * i / step), -sin(pi * i / step)) for i in range(step)]
        for j in range(0, N, 2 * step):
            for i, w in enumerate(twiddles):
                yield i + j, i + j + step, w


_OPS = tuple(_coeffs())


def _fft(values):
    z = [values[i] for i in PERM]
    for i, j, w in _OPS:
        a, b = z[i], z[j] * w
        z[i] = a + b
        z[j] = a - b
    return z


class SpeechFilter:
    """Track short-time band minima and reduce only steady noise.

    A constant overlap/add window covers every sample twice. Analyze in coarse
    bands, smooth across adjacent bands and never fully gate a quiet sound.
    """

    def __init__(self):
        self.prev = [0] * HOP
        self.tail = [0.0] * HOP
        self.bands = [1.0] * len(BANDS)
        self.history = deque(maxlen=6)
        self.avg = None
        self.counter = 0
        self.peak = 0.0
        self.scale = 0.0

    def _gains(self, z):
        energy = [a.real * a.real + a.imag * a.imag for a in z[: N // 2 + 1]]
        energy[0] *= 0.5
        energy[-1] *= 0.5
        p = [sum(energy[i : i + 5]) for i in BANDS]
        if self.counter < 2:
            self.avg = p
        else:
            self.avg = [0.65 * a + 0.35 * b for a, b in zip(self.avg, p)]
        if self.counter == 1:
            # Don't retain the initial, half-padded window as real room tone.
            self.history.clear()
        if self.counter == 1 or self.counter % 20 == 0:
            self.history.append(self.avg.copy())
        else:
            row = self.history[-1]
            for i, v in enumerate(self.avg):
                if v < row[i]:
                    row[i] = v
        self.counter += 1
        floor = [min(values) * 1.6 for values in zip(*self.history)]
        # A held vowel can raise the band minima without being noise. Check
        # both spectral flatness and level relative to the talker's recent
        # peak. Narrow, quiet harmonics should not drive the suppressor.
        norm = N * HOP / 2
        count = len(floor)
        self.peak = max(sqrt(sum(self.avg) / norm), 0.998 * self.peak)
        robust = sqrt(sum(sorted(floor)[3:20]) / 17 * count / norm)
        rms = min(sqrt(sum(floor) / norm), robust * 1.4)
        flat = exp(sum(log(x + 0.001) for x in floor) / count) / max(0.001, sum(floor) / count)
        confidence = (robust / max(1.0, self.peak) - 0.014) * 65 + 2.5 * (flat - 0.2)
        # Collect 120 ms of evidence before attenuating. Even a broad, loud
        # plosive at the very first sample must not define the noise floor.
        warmup = max(0.0, (self.counter - 12) / 14)
        effect = min(1.0, max(0.0, (rms - 15) / 28), warmup) * max(0.0, min(1.0, confidence))
        # Allow a slow, broad rise in noise without following a single vowel.
        ratios = sorted(x / (minimum + 1.0e-5) for x, minimum in zip(self.avg, floor))
        scale = min(5.0, max(1.0, sum(ratios[4:9]) / 5 * 1.14))
        self.scale = 0.75 * self.scale + 0.25 * scale
        factor = 1.30 * max(1.0, self.scale)
        target = []
        for noise, instant, smooth in zip(floor, p, self.avg):
            power = 0.65 * instant + 0.35 * smooth
            value = sqrt(max(0.28**2, 1 - factor * noise / (power + 1.0e-5)))
            target.append(1.0 - (1.0 - value) * effect)
        target = [target[0]] + target + [target[-1]]
        for i, old in enumerate(self.bands):
            goal = 0.15 * target[i] + 0.70 * target[i + 1] + 0.15 * target[i + 2]
            # Protect word onsets, release slowly during a pause.
            self.bands[i] = old + (goal - old) * (0.85 if goal > old else 0.35)
        return self.bands

    def step(self, block):
        v = self.prev + list(block)
        self.prev = v[HOP:]
        z = _fft([w * x for w, x in zip(WIN, v)] + [0.0] * (N - 2 * HOP))
        gains = self._gains(z)
        if min(gains) >= 1.0 - 1.0e-12:
            y = [x * w * w for x, w in zip(v, WIN)]
        else:
            z[0] *= gains[0]
            for i in range(1, N // 2 + 1):
                g = gains[i // 5]
                z[i] *= g
                z[-i] = z[i].conjugate()
            # Inverse for conjugate-symmetric spectra, via time reversal.
            t = _fft(z)
            y = [t[-i].real * w / N for i, w in enumerate(WIN)]
        out = [max(-32768, min(32767, round(a + b))) for a, b in zip(y, self.tail)]
        self.tail = y[HOP:]
        return out


def filter_pcm(frames):
    """Consume 20ms blocks, flush the final half-window exactly once."""
    f = SpeechFilter()
    last = None
    for frame in frames:
        left = f.step(frame[:HOP])
        if last is not None:
            yield last + left
        last = f.step(frame[HOP:])
    if last is not None:
        yield last + f.step([0] * HOP)
