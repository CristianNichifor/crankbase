# SPDX-License-Identifier: Apache-2.0
"""Regenerate business blocks and check every native encoding and scan result."""

from bisect import bisect_right
from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
from itertools import accumulate, chain
import struct

import realistic_model as model
from realistic_sparse import cells
from density import candidates
from realistic_model import COLUMNS, PAGES, ROWS_PER_PAGE, SEED, Xoshiro256StarStar
from test_decimal_float import bits_of, encode_words, float_of, write_words
from test_delta_pack import checksum, pack_deltas
import test_front_strings as strings
from test_xor_float import encode as xor


FRAME = struct.Struct("<5Q")
WORD = struct.Struct("<Q")
ZIPF8 = list(accumulate(840 // i for i in range(1, 9)))
ZIPF16 = list(accumulate(720720 // i for i in range(1, 17)))


def _values(rng, page, column):
    rows = range(page * ROWS_PER_PAGE, (page + 1) * ROWS_PER_PAGE)
    if column < 20:
        return "constant", [page * 100 + column] * ROWS_PER_PAGE
    if column < 60:
        return "timestamp", [1_700_000_000_000 + 1000 * r + 10 * column + rng.below(10)
                             for r in rows]
    if column < 100:
        return "zipf", [bisect_right(ZIPF8, rng.below(ZIPF8[-1])) for _ in rows]
    if column < 500:
        factor = 100 if column % 2 == 0 else 10000
        return "decimal", [bits_of((rng.next_u64() % 100000) / factor) for _ in rows]
    if column < 900:
        ticks = column * 4096 + page * ROWS_PER_PAGE
        result = []
        for _ in rows:
            ticks += rng.below(5) - 1
            result.append(bits_of(ticks / 4096))
        return "drift", result
    if column < 1200:
        return "category", [b"category-%02d" % bisect_right(ZIPF16, rng.below(ZIPF16[-1]))
                            for _ in rows]
    return "path", [None if rng.below(100) < 70 else
                    b"https://api.crankbase.io/v1/tenants/eu-central/%04d/events/%04d" % (column, r)
                    for r in rows]


def _density(values):
    return write_words(min(candidates(values), key=lambda pair: len(pair[1]))[1])


def _decimal(bits):
    for scale in (2, 4):
        factor = 10 ** scale
        integers = []
        for word in bits:
            scaled = float_of(word) * factor
            if not 0 <= scaled <= 99999.5:
                break
            value = int(scaled + 0.5)
            if bits_of(value / factor) != word:
                break
            integers.append(value)
        else:
            return bytes((4, scale)) + _density(integers)
    return b"\x05" + write_words(encode_words(bits))


def _numeric(column, values):
    raw = write_words(values)
    options = [b"\x00" + raw]
    if column < 100:
        options.append(b"\x02" + _density(values))
        if all(a <= b for a, b in zip(values, values[1:])):
            options.append(b"\x03" + pack_deltas(values))
    else:
        options.append(xor(values))
        options.append(_decimal(values) if column < 500 else b"\x02" + _density(values))
    block = min(options, key=len)
    codec = ("raw", "xor", "density", "delta", "scaled_decimal", "decimal_exceptions")[block[0]]
    return raw, block, codec, checksum(values), len(raw)


def _strings(values):
    direct = strings.raw(values)
    block = strings.encode(values)
    present = [v for v in values if v is not None]
    table = dict.fromkeys(present)
    if 1 <= len(table) <= 16:
        codes = {value: index for index, value in enumerate(table)}
        head = 33 if direct[0] == 2 else 1
        dictionary = bytes([direct[0] | 128]) + direct[1:head] + bytes([len(table)])
        dictionary += b"".join(bytes([len(v)]) + v for v in table)
        packed = sum(codes[value] << (4 * i) for i, value in enumerate(present))
        dictionary += packed.to_bytes((len(present) + 1) // 2, "little")
        block = min(block, dictionary, key=len)
    codec = {0: "direct", 64: "front", 128: "dictionary4"}[block[0] & 192]
    offsets = accumulate((len(v or b"") for v in values), initial=0)
    data = b"".join(present)
    digest = checksum(chain(strings.bitmap(values), offsets, data))
    return direct, block, codec, digest, len(data)


def _count(dest, key, before, after):
    row = dest.setdefault(key, dict(blocks=0, raw_bytes=0, encoded_bytes=0, savings_bytes=0))
    row["blocks"] += 1
    row["raw_bytes"] += before
    row["encoded_bytes"] += after
    row["savings_bytes"] += before - after


DIAGNOSTIC = struct.Struct("<3Q32s6Q32s6Q")
RESULT = struct.Struct("<32s3Q")
STAGES = ("decode_ns", "plain_filter_ns", "plain_aggregate_ns", "plain_validate_ns",
          "decoded_filter_ns", "decoded_aggregate_ns", "decoded_validate_ns")


def _query(page, column, values, digest, noisy):
    if column >= 900:
        if noisy or column < 1200:
            category = b"cat00" if noisy else b"category-00"
            hits = [v == category for v in values]
        else:
            hits = [v is not None and v.endswith(b"0") for v in values]
    elif column < 100 or (noisy and column % 2):
        hits = [v % 2 == 0 for v in values]
    else:
        cutoff = 64 if noisy else 700 if column >= 500 else 5 if column % 2 else 500
        hits = [float_of(v) >= cutoff for v in values]
    rows = [i for i, hit in enumerate(hits) if hit]
    mask = sum(1 << i for i in rows).to_bytes(32, "little")
    return mask, len(rows), sum(page * ROWS_PER_PAGE + i for i in rows), digest


@lru_cache(maxsize=2)
def _fixture(fixture):
    if fixture not in ("business", "noisy"):
        raise ValueError("unknown fixture")
    noisy = fixture == "noisy"
    raw_blocks = iter(model.blocks()) if noisy else None
    scans, selected = [], sha256()
    rng = Xoshiro256StarStar()
    expected = []
    raw_hash, encoded_hash, query = sha256(), sha256(), sha256()
    nulls = logical_bytes = raw_bytes = encoded_bytes = 0
    codecs, families = {}, {}
    for page in range(PAGES):
        for column in range(COLUMNS):
            kind = column
            if noisy:
                block = next(raw_blocks)
                if column < 900:
                    values = list(struct.unpack_from("<256Q", block, 32))
                    kind = 500 if column >= 100 and column % 2 == 0 else 0
                    family = "float" if kind else "integer"
                else:
                    family, values = "sparse", cells(block)
            else:
                family, values = _values(rng, page, column)
            if column < 900:
                raw, body, codec, digest, logical = _numeric(kind, values)
            else:
                nulls += values.count(None)
                raw, body, codec, digest, logical = _strings(values)
            if len(body) > len(raw) + int(column < 900):
                raise ValueError("raw fallback bound exceeded")
            raw_hash.update(raw)
            encoded_hash.update(body)
            query.update(WORD.pack(digest))
            expected.append((body, digest))
            result = _query(page, column, values, digest, noisy)
            selected.update(RESULT.pack(*result))
            scans.append((codec, result))
            logical_bytes += logical
            raw_bytes += len(raw)
            encoded_bytes += len(body)
            _count(codecs, codec, len(raw), len(body))
            _count(families, family, len(raw), len(body))

    stats = dict(seed=SEED, pages=PAGES, rows=PAGES * ROWS_PER_PAGE,
                 rows_per_page=ROWS_PER_PAGE, columns=COLUMNS, blocks=len(expected),
                 nulls=nulls, logical_bytes=logical_bytes, raw_bytes=raw_bytes,
                 encoded_bytes=encoded_bytes, savings_bytes=raw_bytes - encoded_bytes,
                 codecs=codecs, families=families, input_sha256=raw_hash.hexdigest(),
                 encoded_sha256=encoded_hash.hexdigest(), query_sha256=query.hexdigest())
    return expected, stats, scans, selected.hexdigest()


def _oracle():
    return _fixture("business")[:2]


def summary():
    """Exclude the measurement transport header from the encoded block sizes."""
    return deepcopy(_oracle()[1])


def verify_stream(raw, timed=True):
    """Check all bodies, scans and timing mode before returning measured totals."""
    expected, stats = _oracle()
    cursor = plain_ns = decoded_ns = 0
    for i, (body, digest) in enumerate(expected):
        if len(raw) - cursor < FRAME.size:
            raise ValueError(f"short header at block {i}")
        length, plain, decoded, first, second = FRAME.unpack_from(raw, cursor)
        cursor += FRAME.size
        if length != len(body) or raw[cursor:cursor + length] != body:
            raise ValueError(f"wrong encoding at block {i} (column {i % COLUMNS})")
        if plain != digest or decoded != digest:
            raise ValueError(f"wrong scan digest at block {i}")
        if not timed and (first or second):
            raise ValueError(f"unexpected timing at block {i}")
        plain_ns += first
        decoded_ns += second
        cursor += length
    if cursor != len(raw):
        raise ValueError("unexpected trailing data")
    if timed and not (plain_ns and decoded_ns):
        raise ValueError("missing scan timings")
    return dict(blocks=len(expected), plain_ns=plain_ns, decoded_ns=decoded_ns,
                query_sha256=stats["query_sha256"])


def diagnostic_summary(fixture):
    _, stats, scans, selected = _fixture(fixture)
    return dict(blocks=len(scans), input_sha256=stats["input_sha256"],
                encoded_sha256=stats["encoded_sha256"], query_sha256=selected,
                matches=sum(result[1] for _, result in scans),
                row_id_sum=sum(result[2] for _, result in scans),
                codecs={codec: row["blocks"] for codec, row in stats["codecs"].items()})


def stage_totals(fixture, samples, timed=True):
    """Reconstruct all codec assignments and sums from page-major durations."""
    _, stats, scans, _ = _fixture(fixture)
    totals = {codec: dict.fromkeys(STAGES, 0) for codec in stats["codecs"]}
    if not isinstance(samples, list) or len(samples) != len(scans):
        raise ValueError("bad diagnostic sample count")
    for (codec, _), row in zip(scans, samples, strict=True):
        if (not isinstance(row, list) or len(row) != len(STAGES) or
                any(type(n) is not int or not 0 <= n < 2**64 for n in row)):
            raise ValueError("bad diagnostic stage durations")
        group = totals[codec]
        for stage, ns in zip(STAGES, row, strict=True):
            group[stage] += ns
    for group in totals.values():
        if (timed and not all(group.values())) or (not timed and any(group.values())):
            raise ValueError("wrong diagnostic timing mode")
        group["plain_query_ns"] = group["plain_filter_ns"] + group["plain_aggregate_ns"]
        group["decoded_query_ns"] = (group["decode_ns"] + group["decoded_filter_ns"]
                                     + group["decoded_aggregate_ns"])
    totals["all"] = {k: sum(row[k] for row in totals.values()) for k in next(iter(totals.values()))}
    return totals


def verify_diagnostic(raw, fixture, order):
    """Check exact encoded bytes, lane order, masks, aggregates and full digests."""
    if type(order) is not int or order not in (0, 1, 2):
        raise ValueError("unknown scan order")
    expected, _, scans, selected = _fixture(fixture)
    cursor, samples = 0, []
    for i, ((body, _), (_, result)) in enumerate(zip(expected, scans, strict=True)):
        if len(raw) - cursor < DIAGNOSTIC.size:
            raise ValueError(f"short diagnostic at block {i}")
        fields = DIAGNOSTIC.unpack_from(raw, cursor)
        cursor += DIAGNOSTIC.size
        size, first, decode = fields[:3]
        if first != (i // COLUMNS + i % COLUMNS + order // 2) % 2:
            raise ValueError(f"wrong lane order at block {i}")
        if size != len(body) or raw[cursor:cursor + size] != body:
            raise ValueError(f"wrong diagnostic body at block {i}")
        cursor += size
        if fields[3:7] != result or fields[10:14] != result:
            raise ValueError(f"wrong diagnostic query at block {i}")
        samples.append([decode, *fields[7:10], *fields[14:17]])
    if cursor != len(raw):
        raise ValueError("unexpected trailing data")
    totals = stage_totals(fixture, samples, timed=order != 0)
    return dict(order=order, query_sha256=selected, samples=samples, totals=totals)
