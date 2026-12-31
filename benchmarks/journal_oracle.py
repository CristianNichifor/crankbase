# SPDX-License-Identifier: Apache-2.0
"""Reconstruct the first indexed CBJ2 checkpoint from the 64-peer schedule."""

from hashlib import sha256
import struct
from zlib import crc32

from test_store import checksum, pack


SEGMENT = "s0000000000000001"
INDEX = "c0000000000000001"
WIDTH = 1500
STRIDE = 256
PEERS = 64


def pax(samples, *, base=0, generation=1):
    """Return file hashes and the segment word checksum for manifest replay."""
    count = len(samples)
    if not 0 < count <= 65536 or base < 0 or base % PEERS or generation < 1:
        raise ValueError("invalid checkpoint size")
    # Arrival slot determines the row. The acknowledgement gives its location
    # in the checkpoint, including versions subsequently overwritten.
    slots = [None] * count
    for slot, sample in enumerate(samples):
        seq = sample["sequence"]
        if type(seq) is int:
            seq -= base
        if type(seq) is not int or not 1 <= seq <= count or slots[seq - 1] is not None:
            raise ValueError("invalid checkpoint sequence")
        slots[seq - 1] = slot

    header = (0x31534243, 1, 1, 1, 1, 0, WIDTH, base + count, generation, count)
    digest = sha256(pack(header))
    state = checksum(header)
    checks = [0] * WIDTH
    versions = [base // PEERS] * PEERS
    pages = (count + STRIDE - 1) // STRIDE
    for offset in range(0, count, STRIDE):
        keys = []
        values = []
        for slot in slots[offset:offset + STRIDE]:
            key = slot % PEERS
            versions[key] += 1
            if versions[key] != (base + slot) // PEERS + 1:
                raise ValueError("invalid checkpoint version order")
            keys.append(key)
            values.append(versions[key])
        # Advance both the physical word checksum and per-column CRC through
        # canonical tail padding. Materialize only a single stripe at a time.
        live = len(keys)
        padding = [0] * (STRIDE - live)
        for column in range(WIDTH):
            stripe = (keys, values)[column] if column < 2 else [column] * live
            words = stripe + padding
            data = pack(words)
            digest.update(data)
            state = checksum(words, state)
            checks[column] = crc32(data, checks[column])

    body = pack((0x31584343, 1, WIDTH, base + count, generation, count, state, pages))
    body += struct.pack(f"<{WIDTH}I", *checks)
    index = body + struct.pack("<I", crc32(body))
    return {f"s{generation:016x}": digest.hexdigest(), f"c{generation:016x}": sha256(index).hexdigest()}, state


def expected(samples):
    return pax(samples)[0]
