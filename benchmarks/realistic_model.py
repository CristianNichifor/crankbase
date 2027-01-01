# SPDX-License-Identifier: Apache-2.0
"""Independent byte model for the deterministic realistic column benchmark."""

from functools import lru_cache
from hashlib import sha256
import struct

try:
    from .density import candidates
except ImportError:
    from density import candidates

MASK = (1 << 64) - 1
SEED = 0x4352414E4B424153
PAGES = 4
ROWS_PER_PAGE = 256
COLUMNS = 1500
METADATA_COLUMNS = 100
NUMERIC_COLUMNS = 900
SPARSE_COLUMNS = COLUMNS - NUMERIC_COLUMNS


class Xoshiro256StarStar:
    """Crank core.random's splitmix-seeded xoshiro256** and Lemire below()."""

    def __init__(self, seed=SEED):
        state = seed & MASK
        words = []
        for _ in range(4):
            state = (state + 0x9E3779B97F4A7C15) & MASK
            value = state
            value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & MASK
            value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & MASK
            words.append(value ^ (value >> 31))
        self.s0, self.s1, self.s2, self.s3 = words

    @staticmethod
    def _rotl(value, amount):
        return ((value << amount) | (value >> (64 - amount))) & MASK

    def next_u64(self):
        result = self._rotl((self.s1 * 5) & MASK, 7) * 9 & MASK
        t = (self.s1 << 17) & MASK
        self.s2 ^= self.s0
        self.s3 ^= self.s1
        self.s1 ^= self.s2
        self.s0 ^= self.s3
        self.s2 ^= t
        self.s3 = self._rotl(self.s3, 45)
        return result

    def below(self, bound):
        if bound <= 0 or bound > MASK:
            raise ValueError("bound must be in 1..2^64-1")
        product = self.next_u64() * bound
        low = product & MASK
        if low < bound:
            threshold = ((-bound) & MASK) % bound
            while low < threshold:
                product = self.next_u64() * bound
                low = product & MASK
        return product >> 64


def _f64_bits(value):
    return struct.unpack("<Q", struct.pack("<d", value))[0]


def _zipf_code(rank):
    cumulative = 0
    for category, weight in enumerate((840, 420, 280, 210, 168, 140, 120, 105)):
        cumulative += weight
        if rank < cumulative:
            return category
    raise AssertionError("Zipf rank exceeded its 2,283 slots")


def _metadata(column, global_row):
    kind = column % 5
    if kind == 0:
        return 1_700_000_000 + global_row * 60 + column
    if kind == 1:
        return _zipf_code((global_row * 37 + column) % 2283)
    if kind == 2:
        return _zipf_code((global_row * 37 + 8 * column) % 2283)
    if kind == 3:
        return (global_row + column // 5) % 5
    return (global_row + column) % 2


def _numeric(column, global_row, random_word):
    if column < METADATA_COLUMNS:
        return _metadata(column, global_row)
    if column & 1:
        return global_row // 4 + column + random_word % 3
    if random_word % 257 == 0:
        return 0x7FF8000000000042
    if random_word % 263 == 0:
        return 0x8000000000000000
    value = (global_row * 0.125 + (column - 100) * 0.01
             + (random_word >> 11) * (2.0 ** -53))
    return _f64_bits(value)


def _null_mode(nulls, rows):
    null_count = sum(byte.bit_count() for byte in nulls)
    if null_count == 0:
        return b"\x00", 0
    if null_count == rows:
        return b"\x01", 0
    return b"\x02" + bytes(nulls), len(nulls)


def _numeric_block(column, global_row_start, rng):
    values = []
    for row in range(ROWS_PER_PAGE):
        global_row = global_row_start + row
        if column >= METADATA_COLUMNS:
            random_word = rng.next_u64()
        else:
            random_word = 0
        values.append(_numeric(column, global_row, random_word))
    raw = struct.pack("<256Q", *values)
    # min() keeps the first candidate on ties, matching density.crk's strict
    # less-than candidate replacement order.
    words = min(candidates(values), key=lambda candidate: len(candidate[1]))[1]
    encoded_size = len(words) * 8
    bitmap = bytes(32)
    raw_block = bitmap + raw + struct.pack("<Q", encoded_size)
    encoded_words = struct.pack(f"<{len(words)}Q", *words)
    packed_block = bitmap + struct.pack("<Q", encoded_size) + encoded_words
    # Mode 0 means no nulls, so omit the known-zero bitmap.
    mode, _ = _null_mode(bytes(32), ROWS_PER_PAGE)
    compact_block = mode + struct.pack("<Q", encoded_size) + encoded_words
    return raw_block, packed_block, compact_block, encoded_size


def _sparse_block(rng, counts):
    nulls = bytearray(32)
    offsets = [0]
    data = bytearray()
    values = []
    alphabet = b"abcdefghijklmnopqrstuvwxyz0123456789"
    for row in range(ROWS_PER_PAGE):
        choice = rng.below(100)
        value = b""
        if choice < 80:
            nulls[row // 8] |= 1 << (row % 8)
            counts["null"] += 1
        elif choice < 95:
            category = rng.below(16)
            value = f"cat{category:02d}".encode("ascii")
            counts["categorical"] += 1
        else:
            length = 16 + rng.below(113)
            value = bytearray(alphabet[rng.below(36)] for _ in range(length))
            value[0:2] = b"\xc3\xa9"
            value = bytes(value)
            counts["variable"] += 1
        values.append(None if choice < 80 else value)
        data.extend(value)
        offsets.append(len(data))
    bitmap = bytes(nulls)
    compact = bitmap + struct.pack("<257H", *offsets) + bytes(data)
    previous = bitmap + struct.pack("<257Q", *offsets) + bytes(data)
    null_count = sum(byte.bit_count() for byte in nulls)
    mode, bitmap_bytes = _null_mode(bitmap, ROWS_PER_PAGE)
    if null_count == ROWS_PER_PAGE:
        compact_mode = mode
        length_bytes = 0
    else:
        length_table = bytes(len(value) for value in values if value is not None)
        compact_mode = mode + length_table + bytes(data)
        length_bytes = len(length_table)
    return compact, previous, compact_mode, len(data), null_count, length_bytes


@lru_cache(maxsize=1)
def _model():
    rng = Xoshiro256StarStar(SEED)
    counts = {"null": 0, "categorical": 0, "variable": 0}
    raw_blocks = []
    packed_blocks = []
    compact_blocks = []
    previous_digest = sha256()
    density_bytes = 0
    numeric_raw_bytes = 0
    sparse_value_bytes = 0
    compact_bitmap_bytes = 0
    compact_length_bytes = 0
    for page in range(PAGES):
        global_row_start = page * ROWS_PER_PAGE
        for column in range(COLUMNS):
            if column < NUMERIC_COLUMNS:
                raw, packed, compact, density_size = _numeric_block(column, global_row_start, rng)
                previous_digest.update(raw)
                density_bytes += density_size
                numeric_raw_bytes += ROWS_PER_PAGE * 8
            else:
                raw, previous, compact, value_bytes, null_count, length_bytes = _sparse_block(rng, counts)
                packed = raw
                previous_digest.update(previous)
                sparse_value_bytes += value_bytes
                if 0 < null_count < ROWS_PER_PAGE:
                    compact_bitmap_bytes += 32
                compact_length_bytes += length_bytes
            raw_blocks.append(raw)
            packed_blocks.append(packed)
            compact_blocks.append(compact)
    raw_digest = sha256()
    packed_digest = sha256()
    compact_digest = sha256()
    for raw, packed, compact in zip(raw_blocks, packed_blocks, compact_blocks, strict=True):
        raw_digest.update(raw)
        packed_digest.update(packed)
        compact_digest.update(compact)
    return (raw_blocks, packed_blocks, compact_blocks, counts, density_bytes, numeric_raw_bytes,
            sparse_value_bytes, compact_bitmap_bytes, compact_length_bytes,
            raw_digest.hexdigest(), packed_digest.hexdigest(), previous_digest.hexdigest(),
            compact_digest.hexdigest())


def blocks(packed=False, compact=False):
    """Yield expected page/column bytes in raw, packed or mode-aware compact form."""
    if packed and compact:
        raise ValueError("choose packed or compact block format")
    yield from _model()[2 if compact else 1 if packed else 0]


def summary():
    """Return deterministic counts, byte accounting and stream SHA-256 values."""
    (raw_blocks, packed_blocks, compact_blocks, counts, density_bytes, numeric_raw_bytes,
     sparse_value_bytes, compact_bitmap_bytes, compact_length_bytes, raw_digest, packed_digest,
     previous_digest, compact_digest) = _model()
    bitmap_bytes = PAGES * COLUMNS * 32
    offset_bytes = PAGES * SPARSE_COLUMNS * 257 * 2
    previous_offset_bytes = PAGES * SPARSE_COLUMNS * 257 * 8
    size_word_bytes = PAGES * NUMERIC_COLUMNS * 8
    logical_bytes = numeric_raw_bytes + sparse_value_bytes
    encoded_payload_bytes = density_bytes + sparse_value_bytes
    metadata_bytes = bitmap_bytes + offset_bytes + size_word_bytes
    wire_bytes = sum(map(len, raw_blocks))
    packed_bytes = sum(map(len, packed_blocks))
    previous_wire_bytes = wire_bytes + previous_offset_bytes - offset_bytes
    compact_bytes = sum(map(len, compact_blocks))
    compact_mode_bytes = PAGES * COLUMNS
    compact_size_word_bytes = PAGES * NUMERIC_COLUMNS * 8
    compact_metadata_bytes = (compact_mode_bytes + compact_bitmap_bytes + compact_length_bytes
                              + compact_size_word_bytes)
    return {
        "seed": SEED,
        "pages": PAGES,
        "rows_per_page": ROWS_PER_PAGE,
        "rows": PAGES * ROWS_PER_PAGE,
        "columns": COLUMNS,
        "metadata_columns": METADATA_COLUMNS,
        "numeric_columns": NUMERIC_COLUMNS,
        "sparse_columns": SPARSE_COLUMNS,
        "counts": {
            "numeric": PAGES * NUMERIC_COLUMNS * ROWS_PER_PAGE,
            "null": counts["null"],
            "categorical": counts["categorical"],
            "variable": counts["variable"],
        },
        "logical_bytes": logical_bytes,
        "encoded_payload_bytes": encoded_payload_bytes,
        "wire_bytes": wire_bytes,
        "packed_bytes": packed_bytes,
        "metadata_bytes": metadata_bytes,
        "bitmap_bytes": bitmap_bytes,
        "offset_bytes": offset_bytes,
        "previous_offset_bytes": previous_offset_bytes,
        "size_word_bytes": size_word_bytes,
        "density_bytes": density_bytes,
        "numeric_raw_bytes": numeric_raw_bytes,
        "sparse_value_bytes": sparse_value_bytes,
        "previous_wire_bytes": previous_wire_bytes,
        "sha256": raw_digest,
        "packed_sha256": packed_digest,
        "previous_sha256": previous_digest,
        "compact_bytes": compact_bytes,
        "compact_sha256": compact_digest,
        "compact_metadata_bytes": compact_metadata_bytes,
        "compact_bitmap_bytes": compact_bitmap_bytes,
        "compact_mode_bytes": compact_mode_bytes,
        "compact_length_bytes": compact_length_bytes,
    }
