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
    try:
        return path.read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def choose(available, topology):
    # The Linux affinity mask can include only part of a sibling group.
    # A missing sysfs entry cannot establish a separate physical core.
    cores = {}
    for cpu in available:
        siblings = topology[str(cpu)]
        if siblings != "unknown":
            cores.setdefault(siblings, []).append(cpu)
    if len(cores) >= 3:
        server, client, worker = list(cores.values())[:3]
        return server[0], client[0], worker[0]
    if len(cores) == 2:
        server, client = cores.values()
        # Prefer to keep the foreground server free of other pinned work.
        if len(client) == 1 and len(server) > 1:
            server, client = client, server
        if len(client) > 1:
            return server[0], client[0], client[1]
        server, client = server[0], client[0]
    elif cores:
        server = next(iter(cores.values()))[0]
        client = next((v for v in available if topology[str(v)] == "unknown"), available[-1])
    else:
        server, client = available[0], available[-1]
    worker = next((v for v in available if v not in (client, server)), client)
    return server, client, worker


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
    if "unknown" in core_ids:
        detail = "Sibling topology is incomplete. Physical core isolation is unverified."
    elif len(set(core_ids)) == 3:
        detail = "Three distinct reported cores."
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


def check_masks(masks, plan):
    if not isinstance(masks, dict):
        raise ValueError("invalid CPU mask record")
    for role in ("server", "client"):
        threads = masks.get(role)
        if (not isinstance(threads, list) or not threads
                or any(mask != [plan[role]] or type(mask[0]) is not int for mask in threads)):
            raise ValueError(f"{role} thread CPU mask differs from placement")


def writer_masks(pid):
    # Inspect the running executable after connecting and before starting
    # the timed workload. The driver multiplexes all peer sockets.
    def masks(process):
        tasks = Path(f"/proc/{process}/task")
        return [sorted(os.sched_getaffinity(int(t.name))) for t in sorted(tasks.iterdir())]

    observed = dict(server=masks(pid), client=masks("self"))
    if _active is not None:
        check_masks(observed, _active)
    return observed


def worker_command(executable):
    if _active is None:
        return [executable]
    return ["taskset", "-c", str(_active["worker"]), executable]
