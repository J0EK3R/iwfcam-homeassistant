"""Audio conversion: the camera's IMA-ADPCM blocks to G.711 mu-law (PCMU).

The camera sends 516-byte blocks: a 4-byte header (int16 LE predictor, u8 step
index, one reserved byte) followed by 512 bytes with two 4-bit codes each (low
nibble first). Every block is self-contained and decodes to 1025 samples at
8 kHz (the header predictor is the first sample). RTSP clients get the samples
as PCMU (RTP payload type 0). Python 3.13 has no ``audioop``, so the mu-law
encoder is a small table based implementation of its own.

This is a port of the Go bridge (``internal/media/adpcm.go`` and ``g711.go``).
"""

from __future__ import annotations

import struct

ADPCM_BLOCK_LEN = 516
ADPCM_BLOCK_SAMPLES = 1025  # header predictor + 2 samples for each of the 512 data bytes
AUDIO_SAMPLE_RATE = 8000

# Standard IMA ADPCM step size table and index adjustment table.
_STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
    11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
    32767,
)  # fmt: skip
_INDEX_TABLE = (-1, -1, -1, -1, 2, 4, 6, 8)

_MU_LAW_BIAS = 0x84  # standard G.711 bias
_MU_LAW_CLIP = 32635  # largest magnitude before the bias is added


class ADPCMBlockError(ValueError):
    """An audio block does not have the size of an ADPCM block."""


def decode_adpcm_block(block: bytes) -> list[int]:
    """Decode one 516-byte block to 1025 signed 16-bit samples."""
    if len(block) != ADPCM_BLOCK_LEN:
        raise ADPCMBlockError(f"adpcm block must be {ADPCM_BLOCK_LEN} bytes, got {len(block)}")
    (pred,) = struct.unpack_from("<h", block, 0)
    index = min(block[2], 88)  # a corrupt header must not index out of range
    out = [pred]
    for byte in block[4:]:
        for code in (byte & 0x0F, byte >> 4):  # low nibble first
            step = _STEP_TABLE[index]
            diff = step >> 3
            if code & 1:
                diff += step >> 2
            if code & 2:
                diff += step >> 1
            if code & 4:
                diff += step
            pred = max(-32768, min(32767, pred - diff if code & 8 else pred + diff))
            index = max(0, min(88, index + _INDEX_TABLE[code & 7]))
            out.append(pred)
    return out


def _linear_to_mulaw(sample: int) -> int:
    """Encode one sample with the standard G.711 mu-law algorithm."""
    sign = 0
    if sample < 0:
        sample = -sample
        sign = 0x80
    value = min(sample, _MU_LAW_CLIP) + _MU_LAW_BIAS
    exponent = 7
    mask = 0x4000
    while not value & mask and exponent > 0:  # position of the highest set bit above bit 7
        exponent -= 1
        mask >>= 1
    mantissa = (value >> (exponent + 3)) & 0x0F
    return ~(sign | exponent << 4 | mantissa) & 0xFF  # mu-law bytes are transmitted inverted


# One output byte for every possible 16-bit sample, indexed by ``sample + 32768``.
_MU_LAW_TABLE = bytes(_linear_to_mulaw(s) for s in range(-32768, 32768))


def pcm_to_mulaw(samples: list[int]) -> bytes:
    """Encode signed 16-bit samples as G.711 mu-law (PCMU) bytes."""
    table = _MU_LAW_TABLE
    return bytes(table[s + 32768] for s in samples)


def adpcm_block_to_pcmu(block: bytes) -> bytes:
    """Convert one camera audio block directly to 1025 PCMU bytes."""
    return pcm_to_mulaw(decode_adpcm_block(block))
