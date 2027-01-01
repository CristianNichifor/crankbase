# SPDX-License-Identifier: Apache-2.0
"""Compare immediate publication caps in isolated copies of the CBU1 loopback server."""

from pathlib import Path
import shutil
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory

from mvp import ROOT
import sustained
from trials import replace_once

LIMITS = {"updates": 64, "cap8": 8, "cap16": 16, "deferred": 64}
WAVES = {"smoke": 4, "chunk": 32}


def split_turn(path, cap):
    """Keep the original event loop, including error handling and socket writes."""
    if cap not in (8, 16):
        raise ValueError("unexpected cap")
    # Keep one high watermark per subgroup. An error in any later group
    # still terminates the whole server without sending uncertain replies.
    marker = "        mut replies = [CLIENTS]Reply { repeat rejected }"
    replace_once(path, marker, marker + """
        mut subgroup = [CLIENTS]usize { repeat 0 }
        mut highs = [CLIENTS]u64 { repeat 0 }
        mut part: usize = 0
        mut pending: usize = 0""")
    replace_once(path, "if replies[at].accepted { continue }", """if replies[at].accepted {
                    subgroup[at] = part
                    pending += 1
                    if pending == %d {
                        highs[part] = try Writer.publish(mut writer, ref folder)
                        part += 1
                        pending = 0
                    }
                    continue
                }""" % cap)
    replace_once(path, "let high = try Writer.publish(mut writer, ref folder)",
                 "if pending > 0 { highs[part] = try Writer.publish(mut writer, ref folder) }")
    # Bind the watermark once per accepted reply. All consumers, including
    # generic writer methods, must type-check in this isolated build.
    accepted = "if !replies[at].accepted { continue }"
    replace_once(path, accepted, accepted + "\n                let high = highs[subgroup[at]]")


def build(compiler, work, *, check_only=False):
    result = {}
    for variant in ("cap8", "cap16", "deferred"):
        src = work / f"{variant}-src"
        src.mkdir()
        for path in (ROOT / "engine/hybrid").glob("*.crk"):
            shutil.copyfile(path, src / path.name)
        if variant == "deferred":
            replace_once(src / "transport.crk", "const EAGER: bool = true", "const EAGER: bool = false")
        else:
            split_turn(src / "transport.crk", LIMITS[variant])
        if check_only:
            subprocess.run([sys.executable, compiler / "crank", "check", src / "cvm1_updates.crk"],
                           check=True, timeout=60)
            continue
        out = work / variant
        subprocess.run([sys.executable, compiler / "crank", "build", src / "cvm1_updates.crk",
                        "--target", "native", "--release", "--memory-limit", "8MiB", "-o", out],
                       check=True, stdout=sys.stderr, timeout=180)
        result[variant] = out / "program"
    return result


def plan():
    variants = tuple(LIMITS)
    for i in range(len(variants)):
        for count in sustained.CLIENTS:
            yield count, variants[i:] + variants[:i]


def collect(work, compiler, bins, profile):
    runs = []
    for count, order in plan():
        for variant in order:
            with TemporaryDirectory(dir=work) as directory:
                observation = sustained.trial(Path(directory), compiler, dict(bins, updates=bins[variant]),
                                              count, WAVES[profile])
            runs.append(dict(variant=variant, observation=observation))
    return dict(profile=profile, period_ns=sustained.PERIOD, runs=runs)


def render(data, profile):
    if profile not in WAVES or data["profile"] != profile or data["period_ns"] != sustained.PERIOD:
        raise ValueError("unexpected publication cap workload")
    schedule = [(count, name) for count, order in plan() for name in order]
    results = {(count, name): [] for count, name in schedule}
    for run, (count, name) in zip(data["runs"], schedule, strict=True):
        if run["variant"] != name:
            raise ValueError("unexpected cap trial order")
        observed = run["observation"]
        result = sustained.metrics(observed, count, WAVES[profile])
        if max(result["group_sizes"]) > LIMITS[name]:
            raise ValueError("durable group exceeds cap")
        if result != observed["metrics"]:
            raise ValueError("cap metrics differ from observed samples")
        results[count, name].append(result)

    lines = ["### Hybrid publication limits and reply scheduling", "",
             "| Peers | Reply | Limit | Writes/commit | Largest group | p50 ms | p99 ms | Both lower than default |",
             "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for count in sustained.CLIENTS:
        baseline = results[count, "updates"]
        for name, limit in LIMITS.items():
            trials = results[count, name]
            groups = [size for trial in trials for size in trial["group_sizes"]]
            keys = ("p50_ns", "p99_ns")
            times = " | ".join(f"{median(r['latency'][k] for r in trials)/1e6:.3f}" for k in keys)
            wins = sum(all(a["latency"][k] < b["latency"][k] for k in keys)
                       for a, b in zip(trials, baseline, strict=True))
            paired = "—" if name == "updates" else f"{wins}/{len(trials)}"
            reply = "Deferred" if name == "deferred" else "Immediate"
            lines.append(f"| {count} | {reply} | {limit} | {sum(groups)/len(groups):.2f} | {max(groups)} | "
                         f"{times} | {paired} |")
    lines += ["", f"Four rotated orders, {WAVES[profile]} scheduled writes per peer per trial, "
              "one every 10 ms. Times are medians of the four arrival-to-reply percentiles. "
              "Group sizes pool all four trials. The default publishes once per ready set. "
              "Smaller caps publish immediately at the limit and again for any remainder. "
              "After publication, immediate builds try one nonblocking write per peer. Deferred waits for writable events. "
              "These short comparisons are descriptive."]
    return "\n".join(lines)
