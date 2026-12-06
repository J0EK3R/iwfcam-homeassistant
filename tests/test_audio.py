"""ADPCM decoding and mu-law encoding (reference: the Go bridge's tests)."""

from __future__ import annotations

import math
import struct

import pytest

from custom_components.iwfcam.protocol.audio import (
    ADPCM_BLOCK_LEN,
    ADPCM_BLOCK_SAMPLES,
    ADPCMBlockError,
    adpcm_block_to_pcmu,
    decode_adpcm_block,
    pcm_to_mulaw,
)

# Standard IMA tables, needed by the reference encoder below (separate copy on purpose).
_STEPS = decode_adpcm_block.__globals__["_STEP_TABLE"]
_INDEX = decode_adpcm_block.__globals__["_INDEX_TABLE"]


def _encode(samples: list[int]) -> bytes:
    """Tiny reference IMA encoder producing a block in the camera layout."""
    block = bytearray(ADPCM_BLOCK_LEN)
    pred, index = samples[0], 0
    struct.pack_into("<hB", block, 0, samples[0], index)
    for i in range(1, len(samples)):
        step = _STEPS[index]
        diff = samples[i] - pred
        code = 0
        if diff < 0:
            code, diff = 8, -diff
        for bit, s in ((4, step), (2, step >> 1), (1, step >> 2)):
            if diff >= s:
                code |= bit
                diff -= s
        # track the decoder state
        d = step >> 3
        d += (step >> 2 if code & 1 else 0) + (step >> 1 if code & 2 else 0) + (step if code & 4 else 0)
        pred = max(-32768, min(32767, pred - d if code & 8 else pred + d))
        index = max(0, min(88, index + _INDEX[code & 7]))
        n = i - 1
        if n % 2 == 0:
            block[4 + n // 2] = code
        else:
            block[4 + n // 2] |= code << 4
    return bytes(block)


def test_roundtrip_sine_has_good_snr() -> None:
    samples = [int(8000 * math.sin(2 * math.pi * 440 * i / 8000)) for i in range(ADPCM_BLOCK_SAMPLES)]
    out = decode_adpcm_block(_encode(samples))
    assert len(out) == ADPCM_BLOCK_SAMPLES
    sig = sum(s * s for s in samples[100:])
    noise = sum((a - b) ** 2 for a, b in zip(samples[100:], out[100:], strict=True))
    assert 10 * math.log10(sig / noise) > 25


def test_header_predictor_is_first_sample_and_low_nibble_first() -> None:
    block = struct.pack("<hBB", -1234, 0, 0) + bytes([0x01]) + bytes(511)
    out = decode_adpcm_block(block)
    assert out[0] == -1234
    # code 1 first (step 7: diff = 0 + 7>>2 = 1), then code 0 (diff 0 + 7>>3 = 0)
    assert out[1] == -1234 + 1
    assert out[2] == out[1]


def test_wrong_length_rejected() -> None:
    with pytest.raises(ADPCMBlockError):
        decode_adpcm_block(bytes(515))


def test_step_index_in_header_is_clamped() -> None:
    block = struct.pack("<hBB", 0, 255, 0) + bytes(512)  # corrupt index must not raise IndexError
    assert len(decode_adpcm_block(block)) == ADPCM_BLOCK_SAMPLES


def test_samples_saturate() -> None:
    block = struct.pack("<hBB", 32000, 88, 0) + bytes([0x07] * 512)  # always add the largest step
    assert max(decode_adpcm_block(block)) == 32767


@pytest.mark.parametrize(
    ("sample", "expected"),
    [(0, 0xFF), (-1, 0x7F), (1, 0xFF), (32767, 0x80), (-32768, 0x00), (1000, 0xCE), (-1000, 0x4E)],
)
def test_mulaw_known_values(sample: int, expected: int) -> None:
    assert pcm_to_mulaw([sample]) == bytes([expected])


def test_silence_stays_ff() -> None:
    assert pcm_to_mulaw([0] * 160) == b"\xff" * 160


def test_block_to_pcmu_length() -> None:
    assert len(adpcm_block_to_pcmu(bytes(ADPCM_BLOCK_LEN))) == ADPCM_BLOCK_SAMPLES
