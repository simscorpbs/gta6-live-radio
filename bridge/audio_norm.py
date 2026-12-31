"""Small stateful 48 kHz stereo s16le automatic gain control."""

from array import array
import math
import sys
import time


class PcmNormalizer:
    """RMS AGC with a silence gate, asymmetric gain envelope and soft limiter.

    One instance belongs to one audio stream; do not share it across streams.
    """

    def __init__(self):
        self.gain = 1.0
        self.last_rms_db = -math.inf

    def process(self, chunk: bytes, enabled: bool = True, target_db: float = -14.0) -> bytes:
        if not enabled or not chunk:
            return chunk
        if len(chunk) % 2:
            raise ValueError("s16le chunk must contain whole samples")
        samples = array('h')
        samples.frombytes(chunk)
        if sys.byteorder != 'little':
            samples.byteswap()
        power = sum(sample * sample for sample in samples) / len(samples)
        rms = math.sqrt(power) / 32768.0
        self.last_rms_db = 20.0 * math.log10(rms) if rms else -math.inf
        if self.last_rms_db < -48.0:
            return chunk
        desired = min(3.0, max(0.5, 10.0 ** ((target_db - self.last_rms_db) / 20.0)))
        duration = len(samples) / (48000.0 * 2.0)
        tau = 0.025 if desired < self.gain else 1.2
        self.gain += (desired - self.gain) * (1.0 - math.exp(-duration / tau))
        gain = self.gain
        for index, sample in enumerate(samples):
            value = sample * gain / 32768.0
            magnitude = abs(value)
            if magnitude > 0.85:
                magnitude = 0.85 + 0.15 * math.tanh((magnitude - 0.85) / 0.15)
                value = math.copysign(magnitude, value)
            samples[index] = max(-32768, min(32767, round(value * 32767.0)))
        if sys.byteorder != 'little':
            samples.byteswap()
        return samples.tobytes()


def _test():
    def sine(db):
        peak = 10 ** (db / 20.0)
        data = array('h', (round(32767 * peak * math.sin(2 * math.pi * 1000 * i / 48000))
                           for i in range(480) for _ in range(2)))
        return data.tobytes()

    def rms_db(data):
        values = array('h')
        values.frombytes(data)
        return 20 * math.log10(math.sqrt(sum(v * v for v in values) / len(values)) / 32768)

    quiet = sine(-28)
    normalizer = PcmNormalizer()
    for _ in range(400):
        boosted = normalizer.process(quiet)
    quiet_db = rms_db(boosted)
    assert -22.0 < quiet_db < -21.0, quiet_db  # 3x maximum; sine RMS is 3 dB below its peak.
    assert max(array('h', boosted)) < 32767

    loud = sine(-2)
    normalizer = PcmNormalizer()
    for _ in range(100):
        tamed = normalizer.process(loud)
    assert max(abs(v) for v in array('h', tamed)) < 32767
    assert rms_db(tamed) < -5

    silence = sine(-60)
    assert PcmNormalizer().process(silence) == silence

    normalizer = PcmNormalizer()
    start = time.perf_counter()
    for _ in range(1000):
        normalizer.process(quiet)
    latency_ms = (time.perf_counter() - start) / 1000 * 1000
    assert latency_ms < 1.0, latency_ms
    print(f"PASS: quiet {quiet_db:.2f} dBFS RMS (3x cap), loud {rms_db(tamed):.2f} dBFS RMS, silence unchanged, {latency_ms:.3f} ms/chunk")


if __name__ == '__main__':
    _test()
