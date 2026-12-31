# SPDX-License-Identifier: Apache-2.0
"""Shared Linux service trial placement and nearest-rank distributions."""

from contextlib import contextmanager
import os
from pathlib import Path


def describe(samples):
    if not samples or any(type(n) is not int or n <= 0 for n in samples):
        raise ValueError("expected positive integer latency samples")
    values = sorted(samples)
    result = {f"p{p}_ns": values[(len(values) * p - 1) // (1000 if p == 999 else 100)]
              for p in (50, 95, 99, 999)}
    buckets = {}
    i = 0
    for limit in (100_000, 250_000, 500_000, 1_000_000, 1_500_000, 2_000_000,
                  4_000_000, 6_000_000, 10_000_000, 25_000_000, 100_000_000):
        start = i
        while i < len(values) and values[i] <= limit:
            i += 1
        buckets[str(limit)] = i - start
    buckets["overflow"] = len(values) - i
    return dict(result, max_ns=values[-1], buckets=buckets)


def core(cpu):
    path = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list")
    return path.read_text().strip() if path.exists() else str(cpu)


def placement():
    available = sorted(os.sched_getaffinity(0))
    server = available[0]
    client = next((cpu for cpu in available if core(cpu) != core(server)), available[-1])
    worker = next((cpu for cpu in available if core(cpu) not in (core(client), core(server))), server)
    return dict(client=client, server=server, worker=worker, available=available,
                siblings={str(cpu): core(cpu) for cpu in {client, server, worker}})


# Threads inherit the driver's affinity. New server processes inherit their own
# mask at exec, before the first request. No preexec_fn in threaded clients.
_active = None


@contextmanager
def pinned(plan):
    global _active
    prior = os.sched_getaffinity(0)
    _active = plan
    try:
        os.sched_setaffinity(0, {plan["client"]})
        yield
    finally:
        _active = None
        os.sched_setaffinity(0, prior)


@contextmanager
def launching():
    if _active is None:
        yield
        return
    prior = os.sched_getaffinity(0)
    try:
        os.sched_setaffinity(0, {_active["server"]})
        yield
    finally:
        os.sched_setaffinity(0, prior)


def worker_command(executable):
    if _active is None:
        return [executable]
    return ["taskset", "-c", str(_active["worker"]), executable]
