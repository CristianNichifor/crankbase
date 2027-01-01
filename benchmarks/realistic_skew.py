# SPDX-License-Identifier: Apache-2.0
"""Deterministic 80/20 hot-key access profile for the native primary index."""

from collections import OrderedDict
import hashlib
from functools import lru_cache
from pathlib import Path
import random
import struct
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from test_key_index import row_bytes, expected_index

UPDATE_COUNT = 2000
LOOKUP_COUNT = 2000
KEY_COUNT = 1000
HOT_COUNT = 100
HOT_ACCESS_COUNT = 1600
COLD_ACCESS_COUNT = 400
UPDATE_SEED = 0xCB202701
LOOKUP_SEED = 0xCB202702
UPDATE_SHUFFLE_SEED = 0xCB202703
LOOKUP_SHUFFLE_SEED = 0xCB202704


def _stratified_accesses(seed, shuffle_seed, hot, cold, hot_count, cold_count):
    chooser = random.Random(seed)
    values = [chooser.choice(hot) for _ in range(hot_count)]
    values.extend(chooser.choice(cold) for _ in range(cold_count))
    random.Random(shuffle_seed).shuffle(values)
    return values


def _profiles():
    hot = list(range(KEY_COUNT - HOT_COUNT, KEY_COUNT))
    cold = list(range(KEY_COUNT - HOT_COUNT))
    updates = _stratified_accesses(UPDATE_SEED, UPDATE_SHUFFLE_SEED,
                                   hot, cold, HOT_ACCESS_COUNT, COLD_ACCESS_COUNT)
    lookups = _stratified_accesses(LOOKUP_SEED, LOOKUP_SHUFFLE_SEED,
                                   hot, cold, HOT_ACCESS_COUNT, COLD_ACCESS_COUNT)
    uniform_updates = list(range(KEY_COUNT)) * 2
    uniform_lookups = list(range(KEY_COUNT)) * 2
    random.Random(UPDATE_SHUFFLE_SEED).shuffle(uniform_updates)
    random.Random(LOOKUP_SHUFFLE_SEED).shuffle(uniform_lookups)
    return {
        "skewed": (updates, lookups, HOT_ACCESS_COUNT, COLD_ACCESS_COUNT),
        "uniform": (uniform_updates, uniform_lookups, KEY_COUNT, KEY_COUNT),
    }


def _query(keys, state):
    cache = OrderedDict()
    request = bytearray(b"Q")
    answer = bytearray()
    found_count = miss_count = fifo_hits = 0
    for key in keys:
        request.extend(struct.pack("<Q", key))
        found = state.get(key)
        hit = int(found is not None and key in cache)
        if found is None:
            miss_count += 1
            answer.extend(struct.pack("<4Q", 0, 0, 0, 0))
        else:
            found_count += 1
            version, ordinal, digest = found
            fifo_hits += hit
            answer.extend(struct.pack("<4Q", version, ordinal, digest, hit))
            if key not in cache:
                cache[key] = None
                if len(cache) > 64:
                    cache.popitem(last=False)
    return bytes(request), bytes(answer), found_count, miss_count, fifo_hits


@lru_cache(maxsize=2)
def _scenario(name):
    updates, lookups, _, _ = _profiles()[name]
    data = row_bytes([*range(KEY_COUNT), *updates])
    index, state = expected_index(data)
    request, answer, found, misses, fifo_hits = _query(lookups, state)
    return {
        "name": name,
        "updates": len(updates),
        "lookups": len(lookups),
        "hot_updates": sum(key >= KEY_COUNT - HOT_COUNT for key in updates),
        "cold_updates": sum(key < KEY_COUNT - HOT_COUNT for key in updates),
        "hot_lookups": sum(key >= KEY_COUNT - HOT_COUNT for key in lookups),
        "cold_lookups": sum(key < KEY_COUNT - HOT_COUNT for key in lookups),
        "indexed_keys": len(state),
        "lookup_found": found,
        "lookup_misses": misses,
        "fifo_hits": fifo_hits,
        "rows_sha256": hashlib.sha256(data).hexdigest(),
        "index_sha256": hashlib.sha256(index).hexdigest(),
        "query_sha256": hashlib.sha256(request).hexdigest(),
        "result_sha256": hashlib.sha256(answer).hexdigest(),
    }, data, index, state, request, answer


def expected() -> dict:
    """Return deterministic expected counters and hashes without a binary."""
    result = {"initial_rows": KEY_COUNT, "seed": UPDATE_SEED, "lookup_seed": LOOKUP_SEED,
              "hot_keys": [KEY_COUNT - HOT_COUNT, KEY_COUNT - 1],
              "updates": UPDATE_COUNT, "lookups": LOOKUP_COUNT,
              "hot_fraction": "80/20", "scenarios": []}
    for name in _profiles():
        report, *_ = _scenario(name)
        result["scenarios"].append(report)
    return result


def collect(binary: Path) -> tuple[dict, list]:
    """Time native processes only. Check every index byte and answer outside timing."""
    binary = Path(binary).resolve()
    verified = expected()
    samples = []
    for trial in range(4):
        order = list(_profiles())
        if trial % 2:
            order.reverse()
        for name in order:
            _, data, index, _, request, answer = _scenario(name)
            with TemporaryDirectory(prefix="cb-realistic-skew-") as directory:
                root = Path(directory)
                (root / "ROWS").write_bytes(data)
                sample = {"trial": trial, "name": name}
                for stage, payload, expected_bytes in (("build_ns", b"B", b""), ("lookup_ns", request, answer)):
                    start = perf_counter_ns()
                    actual = subprocess.check_output([binary], cwd=root, input=payload, timeout=60)
                    sample[stage] = perf_counter_ns() - start
                    if actual != expected_bytes:
                        raise ValueError(f"{name} {stage} response differs from model")
                    if stage == "build_ns" and (root / "PRIMARY").read_bytes() != index:
                        raise ValueError(f"{name} primary index differs from model")
                samples.append(sample)
    return verified, samples
