# CrankBase benchmark scorecard

## Storage and browser baseline

At dev `6f9b01d` with Crank `6057e13`, the [test receipt](https://github.com/CristianNichifor/crankbase/actions/runs/53287988850)
accounts for 284 discovery passes and 477 native passes. Its separate
fault counter covers 612 cases. The Chrome step checks OPFS reload and
a sealed projection. These Python counts exclude the browser and Crank tests.

The [Linux chunk receipt](https://github.com/CristianNichifor/crankbase/actions/runs/53287989113)
ran on a shared EPYC 9V74 host. Each row measures a separate path.

| Workload | Result |
| --- | --- |
| Generate and scan 65,537 × 1,500 u64 cells | 83.953 ms, 9.368 GB/s, 4.46 MiB process peak RSS |
| Instrumented scan of freshly generated pages | 44.059 ms, 17.850 GB/s |
| Fresh persisted scan after retry with full verification | 416.379 ms |
| Sustained bounded CBJ2 writer, 64 peers, 65,536 writes | 6,281/s, scheduled p50 11.314 ms and p99 213.038 ms |
| Offline CBJ2 rotation | 6.549 s, 751.35 MiB of journal reclaimed, resumed at LSN 65,537 |

At 6,400 offered writes/s there were five reply gaps above 100 ms and
1,600 outstanding requests at peak. Both latency targets were missed.
The receipt does not isolate a cause. Repeat with a rate sweep and
separate driver CPUs. The CBJ2 figures do not measure the WINNERS
checkpoint or SQL aggregates.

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

## January qualification

These hosted Linux trials use Crank revision `6057e131`. Each link
identifies a separate run. The profiles exercise different endpoints.
The [Row transaction listener](row.md) has its own recovery tests.
None of the performance numbers below measures a Row transaction.

### Visibility under concurrent SQL

In the [three-engine trial](https://github.com/CristianNichifor/crankbase/actions/runs/53251104024),
two writers each issued 128 updates against 4,096 keys. A separate
connection checked the verifier's acknowledged changes, and another
ran 64 grouped sums. All three engines passed 128 visibility checks
each. Times below include waiting from the scheduled arrival.

| Engine | Write p99 ms | Grouped sum p99 ms | Client overlap ms |
| --- | ---: | ---: | ---: |
| CrankBase | 2.162 | 3.360 | 42.556 |
| PostgreSQL | 8.791 | 13.286 | 74.649 |
| ClickHouse | 61,981.453 | 34.398 | 357.743 |

The ClickHouse adapter serialized synchronous ALTER mutations including
precheck and postcheck. Its write p99 from adapter entry was 1,135.555 ms.
The scheduled result includes accumulated backlog. An earlier
[concurrent submission](https://github.com/CristianNichifor/crankbase/actions/runs/53250795981)
returned version 62 when 63 was required. The cause remains unresolved.
See [workload differences](htap.md) before comparing. CrankBase uses
implicit zeros for 1,497 columns. Storage, protocols, durability and
process accounting differ. Each engine ran once.

### Where latency targets failed

* [Indexed SQL](https://github.com/CristianNichifor/crankbase/actions/runs/53244588404)
  at 32 writers delivered 3,914.5 writes/s alone and 2,157.2 writes/s
  with 64 total sessions. Scheduled write p99 rose from 539.438 to
  1,457.818 ms. Mixed p99 from adapter entry was 29.068 ms. The Python
  driver shared one logical CPU across clients. There was no export.
  Repeat at lower offered rates and with multiple driver cores before
  attributing the backlog to storage. Preserve both clocks and count
  rejected writes separately.
* [Wide CBJ2](https://github.com/CristianNichifor/crankbase/actions/runs/53247607757)
  used four keys and 1,500 columns. With export, scheduled write p99
  rose from 2.193 to 15.965 ms and analytical p99 from 2.233 to
  11.188 ms. This missed the 15% interference goal. Each mode had
  96 writes, so write p99 was the maximum. Both streams intersected
  the PAX write through manifest sync interval on five of twelve
  eight-row exports. Repeat at full generation size.

### Compression and next integration gates

The [business fixture](https://github.com/CristianNichifor/crankbase/actions/runs/53213505243)
encoded 16,574,082 logical bytes into 2,227,386 bytes including modeled
block lengths. This gives 7.441× at 1.902 MiB peak RSS with a 1 MiB
heap limit. Query results matched. Decode plus filter and aggregate
achieved 0.278× plain speed on business data and 0.223× on noisy
data. Measure the newer packed predicates on reopened pages with
identical validation and result checks before claiming speed parity.

The next correctness gate is a single SQL endpoint that can update
65,537 live keys, checkpoint, reopen and reproduce point and aggregate
results at the acknowledged LSN. The [winner runs](winner-runs.md)
now support a 4,096-change durable tail across 16 windows. The live SQL
fixture checks point reads, COUNT and SUM against replay after two
cutovers and a restart. Rebuilding the immutable base online and
reclaiming the old windows remain open. The separate [anchored restore](anchored-restore.md)
fixture supports marked batch ends in CBIG0002. It rejects ambiguous
CBIG0001 histories. A 100-million-row concurrent SQL trial is still outstanding.

## Short write bursts and checked predicates

[PR #119 on 350c931](https://github.com/CristianNichifor/crankbase/actions/runs/53300142332)
exercised the pinned compiler on Linux. The writer and driver had
distinct reported cores. Each of eight fresh stores received eight
waves of 64 writes. Every journal matched the oracle through restart
and retry. At 12,800 offered writes/s both runs completed 512 replies
by their 40 ms deadlines. Scheduled p99 was 2.300 and 2.083 ms.
These bursts cannot establish sustained throughput. Retain the longer
65,536-write controls and report misses alongside successful trials.

The same job compared direct predicates against full decoding on a
2,136-byte CBTP0003 page containing four columns and 256 rows. Four
alternating pairs each checked 512 queries per process. Direct queries
ran 2.803× as fast for a delta range, 2.150× for dictionary equality
and 2.796× for a nullable packed range. Both paths validated the page
and constructed masks. Full decode materialized all four columns.
Opening and reading the file were outside both timings. Measure the
same predicates over multiple persisted pages before drawing conclusions
about end-to-end SQL performance.
