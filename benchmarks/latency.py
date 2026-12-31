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


def choose(available, topology):
    # Prefer three physical cores. With two, keep the worker off the
    # foreground server core and use a spare driver sibling if possible.
    server = available[0]
    client = next((v for v in available if topology[str(v)] != topology[str(server)]), available[-1])
    other = [v for v in available if v not in (client, server)]
    for excluded in ((server, client), (server,), ()):
        used = {topology[str(v)] for v in excluded}
        for v in other:
            if topology[str(v)] not in used:
                return server, client, v
    return server, client, client


def placement():
    available = sorted(os.sched_getaffinity(0))
    siblings = {str(cpu): core(cpu) for cpu in available}
    server, client, worker = choose(available, siblings)
    return dict(client=client, server=server, worker=worker, available=available, siblings=siblings)


def describe_placement(plan):
    available = plan["available"]
    topology = plan["siblings"]
    if (not available or any(type(cpu) is not int or cpu < 0 for cpu in available)
            or sorted(set(available)) != available or set(topology) != set(map(str, available))
            or any(not isinstance(value, str) or not value for value in topology.values())):
        raise ValueError("invalid CPU topology")
    server, client, worker = choose(available, topology)
    if any(type(plan[k]) is not int or plan[k] != cpu for k, cpu in
           (("server", server), ("client", client), ("worker", worker))):
        raise ValueError("unexpected worker placement")
    core_ids = [topology[str(v)] for v in (server, client, worker)]
    if len(set(core_ids)) == 3:
        detail = "Three distinct reported cores."
    elif core_ids[0] == core_ids[2] and core_ids[0] != core_ids[1]:
        detail = "The worker shares the server's reported core."
    elif core_ids[0] == core_ids[1]:
        detail = "The driver and server share a reported core. CPU isolation is unavailable."
    else:
        detail = "The worker shares the driver's reported core. Scheduled latency includes driver delay."
    return (f"Linux CPU {server} serves TCP, {client} drives requests and {worker} runs background work "
            f"unless marked shared with the server. {detail}")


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
