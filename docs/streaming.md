# Generated Column benchmark receipts

Use [the pinned compiler setup](column.md#reproduce-the-check) and GNU time.
The small smoke check is suitable for local development.

```sh
python3 benchmarks/column.py --compiler ../crank-column --timed --profile smoke > /tmp/column-smoke.json
```

Engine tests verify `chunk` on PRs. Benchmarks report timings on dev pushes. Select `full` or `scale-sim`
through manual dispatch. Each CI profile runs the original scan and a separate instrumented scan. The two large profiles
skip the persisted snapshot tests. The generated engine reads a short request
from stdin and prints seven decimal lines. It never writes the table to disk.
Build products, logs and JSON receipts still use storage.

| Profile | Rows | Logical chunks | Last chunk rows | Pages | Logical bytes |
| --- | ---: | ---: | ---: | ---: | ---: |
| smoke | 257 | 1 | 257 | 2 | 3,084,000 |
| chunk | 65,537 | 2 | 1 | 257 | 786,444,000 |
| full | 100,000,000 | 1,526 | 57,600 | 390,625 | 1,200,000,000,000 |
| scale-sim | 100,007,936 | 1,526 | 65,536 | 390,656 | 1,200,095,232,000 |

A logical chunk represents 786,432,000 bytes. Allocate a single 256-row
page of 3,072,000 bytes, refill it with values derived from the global row
and column indices and consume it before reuse. The input formula repeats
every 1,024 rows. Repeating the work preserves the CrankScope reference
distribution. It does not simulate independent random telemetry.

## Input formula and implementation

Both entry points use [the masked generator](../engine/column/masked.crk).
The wrapping operations are limited to the low ten bits of the synthetic
formula. Each stored value is identical to the original remainder.
[Controlled trials](kernel-trials.md) retain the original checked
generator as a comparison. The scalar scan, heap controls and persisted
reader are independent of this choice.

## Separate generation and scan time

CI passes `--timed`. The original executable still prints seven results
and contains no benchmark clock calls. A second native executable uses
the same parser, generator, page size, query and build flags. Both must
agree with the independent oracle. The extra pass doubles the generated
work. Each throughput figure uses one pass as its denominator in time
and one dataset as its numerator in bytes.

The optional `timing` object records integer nanoseconds. On each page,
three monotonic timestamps bracket generation and the call to `consume`.
`generation_ns` and `scan_only_ns` sum the respective intervals.
`total_ns` covers the loop, including timing and bookkeeping. It must
contain both stages and fit inside `process_wall_ns`. The latter also
covers allocation, input, launch and output. Never subtract times taken
from different processes. The ratio `logical_bytes / scan_only_ns` is
effective decimal GB/s for filtering and checked aggregation on freshly
written pages. Cache reuse and timer overhead affect it. Compare peers
using the original whole-process measurements.

## Reading evidence.json

All pre-existing receipt fields remain available. The additions under
`builds.engine` describe one output-verified invocation. `elapsed_ns` uses
a monotonic clock around GNU time and the executable. `elapsed_ms` divides
that value by 1,000,000. The effective decimal rates are calculated as

```text
logical_bytes = rows × 1500 × 8
effective_gb_s = logical_bytes / elapsed_ns
effective_mb_s = effective_gb_s × 1000
```

The interval includes launch, allocation, generation, predicate evaluation,
checked aggregation and output. It does not isolate scan latency, count
instructions or measure memory bus or disk bandwidth. For separate timed
stages see [the prebuilt-page benchmark](column.md#prebuilt-page-runner).
For persistence use [the restart and retry replay](mvp.md).

`peak_rss_kib` is the child's maximum resident set from GNU time.
`rss_below_5_mib` compares the observation against 5,120 KiB. The
`--memory-limit 3072000` flag constrains live Crank heap allocations.
The same source built with 3,071,999 bytes must reject a valid one-row
request with status 1 and empty stdout. The control binary digest and
outcome appear under `heap_control`. Process RSS includes code, stack
and other resident pages. An RSS miss remains visible in the report.

## Equal-work references

For smoke or chunk, pass `--peers PATH` pointing to a Crank checkout
containing the [C and Rust sources](https://github.com/CristianNichifor/crank-lang/tree/4c2ab07d8df92d5a29aba873db8167ba6960bb0c/benchmarks/crankdb).
CI checks those sources out separately from the pinned compiler. The
three executables receive the same decimal request. The driver checks
stdout against the independent row model before recording six rounds,
using every possible order once. Peer compiler versions, flags, source digests,
binary hashes and raw process observations are in `peers`.

Use those rounds for like-for-like workload observations. Only the engine
uses Crank heap accounting. The programs have different safety checks.
Six rounds on a shared host do not establish a repeatable advantage.
The scale profiles run the engine alone. The extra whole-chunk preset is
outside the C and Rust reference input range.

## First hosted scale observations

The two manual runs used the same 28,856-byte native executable built
from `2be70c0` with Crank `6057e13`. Both runs reported AMD EPYC 9V74
processors. Each verified all seven output fields and rejected the
one-byte-under heap control. The saved JSON includes the binary hashes,
build flags, verification cases and unrounded measurements.

| Profile and receipt | Hosted run | Rows | Logical bytes | Elapsed (s) | Effective GB/s | Peak RSS (KiB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| [full](evidence/full-2be70c0.json) | [52858576440](https://github.com/CristianNichifor/crankbase/actions/runs/52858576440) | 100,000,000 | 1,200,000,000,000 | 225.182 | 5.329 | 4,524 |
| [scale-sim](evidence/scale-sim-2be70c0.json) | [52858580093](https://github.com/CristianNichifor/crankbase/actions/runs/52858580093) | 100,007,936 | 1,200,095,232,000 | 175.660 | 6.832 | 4,588 |

These are single observations from separate jobs. The measurements do
not establish a performance advantage from filling the last chunk.
They cover generated data and checked aggregation in memory. A persisted
scan needs its own physical byte counts, cache conditions and I/O timing.
