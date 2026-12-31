# SPDX-License-Identifier: Apache-2.0
"""Vary scheduled write spacing and server TCP_NODELAY on persistent loopback sockets."""

from pathlib import Path
from tempfile import TemporaryDirectory

from latency import check_masks, describe
import sustained


PERIODS = (5_000_000, 10_000_000, 20_000_000)
WAVES = {"chunk": 24, "smoke": 4}
# Release emits no socket trace. Each linked diagnostic reports one getsockopt
# result per accepted peer, after leaving the default or setting TCP_NODELAY.
MARKERS = {"updates": "", "nagle": "0", "nodelay": "1"}


def schedule():
    variants = tuple(MARKERS)
    forward = [(count, period, variant) for count in sustained.CLIENTS
               for i, period in enumerate(PERIODS) for variant in variants[i:] + variants[:i]]
    return forward + forward[::-1]


def collect(work, compiler, bins, profile):
    runs = []
    for count, period, variant in schedule():
        with TemporaryDirectory(dir=work) as directory:
            root = Path(directory)
            trace = root / "socket-options"
            with trace.open("xb") as sink:
                observed = sustained.trial(root, compiler, dict(bins, updates=bins[variant]),
                                           count, WAVES[profile], period=period, stderr=sink)
            runs.append(dict(period_ns=period, variant=variant, observation=observed,
                             server_nodelay=trace.read_text(encoding="ascii")))
    return dict(profile=profile, runs=runs)


def split(runs, count):
    driver, response, scheduled, phase = [], [], [], []
    for run in runs:
        samples = run["samples"]
        driver.extend(s["send_ns"] - s["due_ns"] for s in samples)
        response.extend(s["end_ns"] - s["send_ns"] for s in samples)
        scheduled.extend(s["end_ns"] - s["due_ns"] for s in samples)
        # Compare actual sends within a connection. Exclude the last wave,
        # which has no subsequent request in the timed window.
        phase.extend(s["end_ns"] - next_send["send_ns"]
                     for s, next_send in zip(samples[:-count], samples[count:], strict=True))
    return dict(driver_p50_ns=sorted(driver)[(len(driver)-1)//2], late=sum(t >= 1_000_000 for t in driver),
                response=describe(response), scheduled=describe(scheduled), writes=len(driver),
                later=sum(t >= 0 for t in phase), near=sum(0 <= t < 1_000_000 for t in phase),
                compared=len(phase))


def render(data, profile, plan):
    if profile not in WAVES or data["profile"] != profile:
        raise ValueError("unexpected cadence profile")
    trials = {}
    for run, key in zip(data["runs"], schedule(), strict=True):
        count, period, variant = key
        observed = run["observation"]
        if (run["variant"] != variant or type(run["period_ns"]) is not int or run["period_ns"] != period
                or type(observed["clients"]) is not int or observed["clients"] != count):
            raise ValueError("unexpected cadence order")
        if "client_nodelay" not in observed or run["server_nodelay"] != MARKERS[variant] * count:
            raise ValueError("unexpected TCP_NODELAY trace")
        check_masks(observed["cpu_masks"], plan)
        if observed["metrics"] != sustained.metrics(observed, count, WAVES[profile], period=period):
            raise ValueError("cadence metrics disagree with raw replies")
        trials.setdefault(key, []).append(observed)

    lines = ["### TCP write cadence and reply timing", "",
             "| Peers | Gap ms | Server | Driver p50 ms | Driver ≥1 ms | Send to reply p50 ms | Scheduled p50 / p99 ms | After next send | Within 1 ms after |",
             "| ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for count in sustained.CLIENTS:
        for period in PERIODS:
            for variant, name in zip(MARKERS, ("Release", "Default off", "NODELAY on"), strict=True):
                result = split(trials[count, period, variant], count)
                latency = result["scheduled"]
                lines.append(f"| {count} | {period//1_000_000} | {name} | {result['driver_p50_ns']/1e6:.3f} | "
                             f"{result['late'] / result['writes']:.1%} | {result['response']['p50_ns']/1e6:.3f} | "
                             f"{latency['p50_ns']/1e6:.3f} / {latency['p99_ns']/1e6:.3f} | "
                             f"{result['later'] / result['compared']:.1%} | {result['near'] / result['compared']:.1%} |")
    lines += ["", f"Two opposite orders, {WAVES[profile]} writes per peer per run on fresh stores. "
              "The table pools both orders. All clients verified TCP_NODELAY and each trial checked CPU masks. "
              "Default off and NODELAY on read back the accepted socket setting. Release has no server trace.",
              "", "Driver lag runs from scheduled arrival to the first successful send attempt. "
              "Send to reply ends when the driver reads the full ACK. The last two columns compare that time "
              "with the next actual send on the same connection, excluding the final wave. Both percentages "
              "use all eligible requests. Changing the gap also changes load. Timing alone cannot establish "
              "when the server wrote a reply or whether the kernel delayed it."]
    return "\n".join(lines)
