#!/usr/bin/env python3
"""abi.py - keccak, selectors and event topics, so nothing is transcribed by hand.

The app's selectors were checked against this hash once and the value is in
baserpc.py; this module is how a *new* signature gets a selector without a
dependency, and how a topic gets derived rather than copied.

Keccak-256, not SHA3-256: the padding differs, and a selector computed with
hashlib.sha3_256 is wrong in a way that looks right.
"""

from __future__ import annotations

_M = (1 << 64) - 1
_RC = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808a, 0x8000000080008000,
    0x000000000000808b, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008a, 0x0000000000000088, 0x0000000080008009, 0x000000008000000a,
    0x000000008000808b, 0x800000000000008b, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800a, 0x800000008000000a,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008]
_ROT = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61],
        [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]]


def _rol(value: int, shift: int) -> int:
    shift %= 64
    return value if not shift else ((value << shift) | (value >> (64 - shift))) & _M


def _keccak_f(state: list) -> list:
    for rnd in range(24):
        c = [state[x][0] ^ state[x][1] ^ state[x][2] ^ state[x][3] ^ state[x][4]
             for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rol(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(5):
                state[x][y] ^= d[x]
        b = [[0] * 5 for _ in range(5)]
        for x in range(5):
            for y in range(5):
                b[y][(2 * x + 3 * y) % 5] = _rol(state[x][y], _ROT[x][y])
        for x in range(5):
            for y in range(5):
                state[x][y] = b[x][y] ^ ((~b[(x + 1) % 5][y]) & b[(x + 2) % 5][y])
        state[0][0] ^= _RC[rnd]
    return state


def keccak256(data: bytes) -> bytes:
    rate = 136
    state = [[0] * 5 for _ in range(5)]
    body = bytearray(data)
    pad = rate - (len(body) % rate)
    body += b"\x81" if pad == 1 else b"\x01" + b"\x00" * (pad - 2) + b"\x80"
    for start in range(0, len(body), rate):
        block = body[start:start + rate]
        for lane in range(rate // 8):
            state[lane % 5][lane // 5] ^= int.from_bytes(block[lane * 8:lane * 8 + 8], "little")
        _keccak_f(state)
    out = bytearray()
    for lane in range(4):
        out += state[lane % 5][lane // 5].to_bytes(8, "little")
    return bytes(out)


def selector(signature: str) -> str:
    """First four bytes of the hash, as calldata's leading hex."""
    return "0x" + keccak256(signature.encode()).hex()[:8]


def topic(signature: str) -> str:
    """A full 32 byte event topic, derived rather than copied."""
    return "0x" + keccak256(signature.encode()).hex()
