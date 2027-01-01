# CrankBase benchmark scorecard

## Export interference on shared Linux runners

These [matched trials](service.md#export-barrier-progress) offered
65,536 writes at 6,400/s across 64 sockets. Each instrumented writer ran
on a fresh store with the same first journal within its run. Pacing
limits PAX payload to 96 MiB/s. Columns show scheduled client p99 in ms.
A dash indicates a policy absent from that run.

| Hosted trial | Writer only | Unpaced | Paced | +1 MiB sync | +2 MiB | +4 MiB | +8 MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [17456cf](https://github.com/CristianNichifor/crankbase/actions/runs/53091934124) | 12.078 | 1,495.070 | 1,485.121 | — | — | 31.586 | 13.710 |
| [e7ffccb](https://github.com/CristianNichifor/crankbase/actions/runs/53094201761) | 5.836 | 1,494.567 | 1,522.190 | 5.196 | 5.406 | 5.946 | 6.280 |

On e7ffccb the final manifest file sync started after the final reply
in all four periodic trials. Segment syncs fell inside the scheduled
window. The observed percentiles cannot qualify the entire publication
path. The 4 MiB policy also missed both targets on 17456cf. Keep these
modes experimental. See [coverage definitions](ci.md#coverage-of-export-barriers).

## Earlier kernel measurements

The following hosted Linux observations use [CrankBase ebc1010](https://github.com/CristianNichifor/crankbase/commit/ebc10107241b6e08cedda9fe470b621a707c6708)
and [Crank 6057e13](https://github.com/CristianNichifor/crank-lang/commit/6057e1315eb661cef838f783994c6f9b3f2bf5d3).
The [CI guide](ci.md) explains how to rerun each workload.

## What fits in memory?

The generated scan reuses a single 256-row page. A 3,072,000-byte
Crank heap limit succeeds and a limit one byte smaller rejects one row.
Peak RSS includes other process memory. Throughput uses decimal GB.
[Timing definitions](streaming.md#separate-generation-and-scan-time)
explain why the original process time and instrumented stages differ.

| Run and CPU | Rows | Whole process GB/s | Generation ms | Scan ms | Scan GB/s | Peak RSS KiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [PR · EPYC 7763](https://github.com/CristianNichifor/crankbase/actions/runs/52989095698) | 65,537 | 4.358 | 64.249 | 69.993 | 11.236 | 4,524 |
| [Matrix · EPYC 9V45](https://github.com/CristianNichifor/crankbase/actions/runs/52989106436) | 65,537 | 8.714 | 49.522 | 49.836 | 15.781 | 4,588 |

The [full run](https://github.com/CristianNichifor/crankbase/actions/runs/52989102881)
processed 100,000,000 rows × 1,500 columns, or 1.2 TB of generated data,
on an EPYC 7763. The [full receipt](evidence/scorecard-ebc1010/full/evidence.json)
records 257.809 seconds for the original process (4.655 GB/s, 4,436 KiB
peak RSS). In the independent timed process, generation took 98.147
seconds and filtering and checked aggregation took 107.249 seconds
(11.189 GB/s). The timed loop took 205.409 seconds overall. The two
process durations differ, so use the paired stage times within the
instrumented process to analyze where the time went. No table file
was read in either pass.

The [PR](evidence/scorecard-ebc1010/evidence.json) and
[matrix](evidence/scorecard-ebc1010/matrix/evidence.json) receipts
have identical executable hashes for each of the two builds. The runners
differ. In six balanced whole-process rounds on the PR host, CrankBase
reached a median 4.587 GB/s, C 11.109 GB/s and Rust 7.613 GB/s. Each
program generated its own input. Comparing CrankBase scan-only rates
to peer whole-process results would omit generation on one side.

## What changes on disk?

The [persisted CLI comparison](database-comparison.md#65537-row-result) covers
the full checksum and a filtered projection in CrankBase, DuckDB and ClickHouse.

The [persisted replay](evidence/scorecard-ebc1010/mvp.json) on the PR
host loaded and synced 65,536 rows in 3.076 seconds. A new process
reopened, verified and scanned them in 489.057 ms (1.608 logical GB/s).
After a one-row append and exact retry, a new process got all seven
expected results in 487.095 ms. The manifest digest and file lengths
were unchanged by retry. The filesystem cache was uncontrolled.

| Rows appended after 256 | Payload bytes | Net file growth | Padding bytes | Growth / payload |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 12,000 | 3,072,112 | 3,060,000 | 256.009× |
| 64 | 768,000 | 3,072,112 | 2,304,000 | 4.000× |
| 256 | 3,072,000 | 3,072,112 | 0 | 1.000× |
| 257 | 3,084,000 | 6,144,112 | 3,060,000 | 1.992× |

The [48-case matrix](evidence/scorecard-ebc1010/matrix/appends.json)
also varied existing history with a single prior segment. For a one-row
append, median retry time rose from 8.050 ms at 256 prior rows to
298.963 ms at 65,536. The file set did not grow on retry. Investigate
validation cost separately from tail padding. Preserve verification of
unprojected data and previously published segments.

## What does an acknowledged write cost?

The [Row receipt](evidence/scorecard-ebc1010/row-store/latency.json)
measures 128 commits. Each operation starts a native process. The Row
store uses key/value batches. A Column row contains 1,500 values.

| Operation | p50 ms | p95 ms | p99 ms |
| --- | ---: | ---: | ---: |
| Durable Row write | 1.798 | 2.086 | 3.311 |
| Fresh read | 0.777 | 0.847 | 0.912 |
| Exact retry | 0.983 | 1.059 | 1.235 |

The same job passed [82 Column](evidence/scorecard-ebc1010/loader/recovery.txt)
and [79 Row](evidence/scorecard-ebc1010/row-store/recovery.txt) injected
fault cases. These exercises cover the modeled filesystem operations.
Power loss on physical devices remains untested.

## Regenerate the tables in the CI summaries

Run from the repository root with Python 3.14. The matrix directory
contains the generated scan and 48 append cases only.

```sh
python3 benchmarks/summary.py --ci docs/evidence/scorecard-ebc1010
python3 benchmarks/summary.py docs/evidence/scorecard-ebc1010/matrix
python3 benchmarks/summary.py --ci docs/evidence/scorecard-ebc1010/full
```

## Bounded writer baseline

[Run 53008858249](https://github.com/CristianNichifor/crankbase/actions/runs/53008858249)
on an AMD EPYC 9V74 produced the [writer receipt](evidence/writers-6420e45.json).
Four fresh Column appends read 30,721,408 regular-file bytes. One exclusive
session read 3,072,688 bytes and produced identical files. Automatic Row
grouping committed 128 pipelined requests in nine groups. Group boundaries
can vary with pipe reads. The first 1,500-column Hybrid row used 12,020
WAL bytes and a 64-byte manifest. File lengths exclude filesystem overhead.
