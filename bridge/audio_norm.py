"""Small stateful 48 kHz stereo s16le automatic gain control."""
from array import array
import math
import sys
import time


class PcmNormalizer:
    """Per-stream RMS AGC with silence gate, asymmetric envelope and soft limiter."""

    def __init__(self, target_db=-16.0):
        self.target_db = float(target_db)
        self.gain = 1.0
        self.last_rms_db = -math.inf

    def process(self, chunk: bytes, enabled: bool = True, target_db=None) -> bytes:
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
        if self.last_rms_db < -50.0:
            return chunk
        desired = min(6.0, max(0.22, 10.0 ** (((self.target_db if target_db is None else target_db) - self.last_rms_db) / 20.0)))
        duration = len(samples) / 96000.0
        tau = 0.020 if desired < self.gain else 0.55
        self.gain += (desired - self.gain) * (1.0 - math.exp(-duration / tau))
        gain = self.gain
        for index, sample in enumerate(samples):
            value = sample * gain / 32768.0
            magnitude = abs(value)
            if magnitude > 0.84:
                value = math.copysign(0.84 + 0.14 * math.tanh((magnitude - 0.84) / 0.14), value)
            samples[index] = max(-32768, min(32767, round(value * 32767.0)))
        if sys.byteorder != 'little':
            samples.byteswap()
        return samples.tobytes()


def _test():
    def sine(db):
        peak = 10 ** (db / 20.0)
        return array('h', (round(32767 * peak * math.sin(2 * math.pi * 1000 * i / 48000))
                           for i in range(480) for _ in range(2))).tobytes()

    def rms_db(data):
        values = array('h', data)
        return 20 * math.log10(math.sqrt(sum(v * v for v in values) / len(values)) / 32768)

    quiet = sine(-28)
    normalizer = PcmNormalizer()
    for _ in range(400):
        boosted = normalizer.process(quiet)
    quiet_db = rms_db(boosted)
    assert -16.5 < quiet_db < -15.5, quiet_db
    loud = sine(-2)
    normalizer = PcmNormalizer()
    for _ in range(100):
        tamed = normalizer.process(loud)
    assert -16.8 < rms_db(tamed) < -15.2
    assert max(abs(v) for v in array('h', tamed)) < 0.99 * 32768
    silence = sine(-60)
    assert PcmNormalizer().process(silence) == silence
    normalizer = PcmNormalizer()
    start = time.perf_counter()
    for _ in range(1000):
        normalizer.process(quiet)
    latency_ms = time.perf_counter() - start
    assert latency_ms < 1.0, latency_ms
    print(f"PASS: quiet {quiet_db:.2f} dBFS RMS, loud {rms_db(tamed):.2f} dBFS RMS, {latency_ms:.3f} ms/chunk")


if __name__ == '__main__':
    _test()
