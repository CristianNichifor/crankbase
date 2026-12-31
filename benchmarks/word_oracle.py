# SPDX-License-Identifier: Apache-2.0
"""Independent seed-zero XXH64 reference for storage checksum trials."""

import struct


MASK = (1 << 64) - 1
P1 = 11400714785074694791
P2 = 14029467366897019727
P3 = 1609587929392839161
P4 = 9650029242287828579
P5 = 2870177450012600261


def _rot(value, bits):
    value &= MASK
    return ((value << bits) | (value >> (64 - bits))) & MASK


def _mix(acc, word):
    return (_rot(acc + word * P2, 31) * P1) & MASK


def xxh64(data: bytes) -> int:
    """Return the unsigned 64-bit checksum over the supplied bytes."""
    size = len(data)
    end = size - size % 32
    if end:
        lanes = [(P1 + P2) & MASK, P2, 0, (-P1) & MASK]
        for stripe in struct.iter_unpack("<4Q", memoryview(data)[:end]):
            for i, word in enumerate(stripe):
                lanes[i] = _mix(lanes[i], word)
        value = sum(_rot(lane, n) for lane, n in zip(lanes, (1, 7, 12, 18), strict=True))
        for lane in lanes:
            value = ((value ^ _mix(0, lane)) * P1 + P4) & MASK
    else:
        value = P5

    value = (value + size) & MASK
    while size - end >= 8:
        word, = struct.unpack_from("<Q", data, end)
        value = (_rot(value ^ _mix(0, word), 27) * P1 + P4) & MASK
        end += 8
    if size - end >= 4:
        word, = struct.unpack_from("<I", data, end)
        value = (_rot(value ^ (word * P1), 23) * P2 + P3) & MASK
        end += 4
    for byte in data[end:]:
        value = (_rot(value ^ (byte * P5), 11) * P1) & MASK

    value = ((value ^ (value >> 33)) * P2) & MASK
    value = ((value ^ (value >> 29)) * P3) & MASK
    return value ^ (value >> 32)
