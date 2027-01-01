# SPDX-License-Identifier: Apache-2.0
"""Deterministic 80/20 hot-key access profile for the native primary index."""

from collections import OrderedDict
import hashlib
from functools import lru_cache
from pathlib import Path
import random
import os
import selectors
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


def _read_exact(process, size, timeout, request=None):
    """Read a bounded amount from native stdout without an unbounded pipe wait."""
    result = bytearray()
    deadline = perf_counter_ns() + timeout * 1_000_000_000
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        if request is not None:
            # Pipes can be smaller than either batch. Drain replies concurrently.
            selector.register(process.stdin, selectors.EVENT_WRITE)
        while len(result) < size:
            remaining = (deadline - perf_counter_ns()) / 1_000_000_000
            events = selector.select(max(0, remaining))
            if remaining <= 0 or not events:
                raise TimeoutError("native key_index exchange timed out")
            for key, _ in events:
                if key.fileobj is process.stdin:
                    sent = os.write(key.fd, request[:4096])
                    request = request[sent:]
                    if not request:
                        selector.unregister(process.stdin)
                        process.stdin.close()
                else:
                    chunk = os.read(key.fd, size - len(result))
                    if not chunk:
                        raise ValueError("native key_index closed stdout before the expected response")
                    result.extend(chunk)
        if request:
            raise ValueError("native key_index replied before consuming the batch")
    return bytes(result)


def _warm_query(binary, root, request, answer):
    """Return verified readiness, warm answer and exit timings for one W process."""
    started = perf_counter_ns()
    process = subprocess.Popen([binary], cwd=root, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    try:
        process.stdin.write(b"W")
        process.stdin.flush()
        ready = _read_exact(process, 1, 60)
        ready_at = perf_counter_ns()
        open_ns = ready_at - started
        if ready != b"R":
            raise ValueError("native key_index returned an invalid warm readiness byte")

        actual = _read_exact(process, len(answer), 60, request[1:])
        answer_at = perf_counter_ns()
        warm_lookup_ns = answer_at - ready_at

        return_code = process.wait(timeout=60)
        exit_ns = perf_counter_ns() - answer_at
        trailing = process.stdout.read()
        stderr = process.stderr.read()
        if return_code != 0:
            raise ValueError(f"native warm query failed: {stderr[:240]!r}")
        if trailing:
            raise ValueError("native key_index emitted extra bytes after its warm answer")
        if actual != answer:
            raise ValueError("native key_index warm lookup response differs from model")
        return actual, open_ns, warm_lookup_ns, exit_ns
    except BaseException:
        if process.poll() is None:
            process.kill()
            process.wait()
        raise
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()


def _verify_hits(actual, lookups, state):
    """Check every returned value and FIFO hit bit against an independent replay."""
    cache = OrderedDict()
    hits = 0
    for i, key in enumerate(lookups):
        version, ordinal, digest, hit = struct.unpack_from("<4Q", actual, i * 32)
        found = state.get(key)
        if found is None:
            expected = (0, 0, 0, 0)
        else:
            expected = (*found, int(key in cache))
            hits += expected[3]
            if key not in cache:
                cache[key] = None
                if len(cache) > 64:
                    cache.popitem(last=False)
        if (version, ordinal, digest, hit) != expected:
            raise ValueError(f"native key_index result or FIFO hit differs at lookup {i}")
    return hits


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
                start = perf_counter_ns()
                built = subprocess.check_output([binary], cwd=root, input=b"B", timeout=60)
                sample["build_ns"] = perf_counter_ns() - start
                if built:
                    raise ValueError(f"{name} build response differs from model")
                if (root / "PRIMARY").read_bytes() != index:
                    raise ValueError(f"{name} primary index differs from model")
                actual, open_ns, warm_lookup_ns, exit_ns = _warm_query(binary, root, request, answer)
                fifo_hits = _verify_hits(actual, _profiles()[name][1], _scenario(name)[3])
                if fifo_hits != _scenario(name)[0]["fifo_hits"]:
                    raise ValueError(f"{name} FIFO hit counter differs from model")
                sample["open_ns"] = open_ns
                sample["warm_lookup_ns"] = warm_lookup_ns
                sample["exit_ns"] = exit_ns
                sample["lookup_ns"] = open_ns + warm_lookup_ns + exit_ns
                samples.append(sample)
    return verified, samples
