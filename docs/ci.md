# CrankBase CI

| Workflow | When it runs | What to look for |
| --- | --- | --- |
| [Engine tests](../.github/workflows/tests.yml) | PRs targeting dev and pushes to dev | Failed checks appear first. Completed recovery sweeps report fault counts. Download `engine-checks-*` for traces and codec trials. |
| [Benchmarks](../.github/workflows/column.yml) | Pushes to dev and manual runs | Compare scan rates, RSS, indexed ingestion and write latency. Expand any measurement for scope and controls. Download `crankbase-linux-*` for raw samples. |
| [Native platforms](../.github/workflows/native.yml) | Called by scheduled compatibility or manual platform runs | Check OS, architecture, column boundaries and storage behavior. |

Both Linux workflows use [the same compiler pin](../tools/crank-revision).
A failed benchmark is visible separately from the required PR checks.
The benchmark workflow retains its existing filename for manual dispatch.

## What each platform checks

| Platform | When | Coverage |
| --- | --- | --- |
| Linux x64 | PR, integration, daily and manual | Required PR jobs `check` and `verify`. Engine tests check four backends, sanitizers, persisted snapshots, WAL recovery and allocation failures. |
| macOS | Daily and manual with `platforms` | Native Column scan, Row replay, file-backed append, exact retry and historical reads after reopening. |
| Windows | Daily and manual with `platforms` | Native Column scan and Row replay. A valid write must fail without an acknowledgement or published files. |

PRs share one concurrency group. Only the PR jobs use the protected
check names. Pushes and manual runs have descriptive job names so
their results cannot satisfy a PR check by accident. macOS and Windows queue
independently so a runner delay on one platform leaves the other free
to finish. A platform failure fails its run. Neither platform is a
required PR check.

The [native smoke](../benchmarks/platform_smoke.py) builds with the same
engine and compiler revisions as Linux. It sends raw bytes through pipes,
including CR, LF and Ctrl-Z as data. It compares all seven scan fields,
checks a rejected request, verifies historical reads and deletions, and
rejects a damaged log frame. Each platform records its actual machine
architecture in a JSON artifact.

The [pinned runtime](https://github.com/CristianNichifor/crank-lang/blob/6b6dd4bdf7bfad05a5481f17894423b95dfa96cf/runtime/c/c_files_runtime.h)
cannot sync a directory on Windows. The Row writer requires that operation
before publication. Revisit the refusal test when the runtime changes.
Successful macOS reopen checks alone cannot establish power-loss safety.
Require filesystem-specific fault tests before claiming either platform
supports durable deployments.

## Run and read a benchmark

Use the Actions menu or dispatch from a branch containing this workflow.

```bash
gh workflow run column.yml --ref dev -f profile=chunk -f platforms=true
gh workflow run column.yml --ref dev -f profile=chunk -f append_matrix=true
gh workflow run column.yml --ref dev -f profile=full
gh workflow run column.yml --ref dev -f profile=macos-intel
```

When Apple Silicon runners have no capacity, `macos-intel` runs only
the native smoke checks on a [GitHub-hosted Intel Mac](https://github.com/actions/runner-images).
This manual profile still resolves both revisions and checks licenses.
It skips Linux and Windows, so it cannot produce a benchmark receipt or
qualify an ARM64 build. The usual daily and PR checks are unchanged.

The scheduled engine test resolves both development branches once. A manual run
uses the pinned compiler unless `upstream=true`. GitHub uses the default branch for schedules and the workflow picker. While changes stay on dev, dispatch `column.yml` with `--ref dev` for the split benchmark workflow. The default branch keeps its existing schedule.

Read the run summary for [generated scan throughput](streaming.md),
peer medians, persisted append costs and [Row latency](row.md#latency-receipt). Keep the raw
Linux artifact for reproduction. Compare repeated observations on
matched machines, compiler revisions and data. A change in the timing
on a shared runner alone does not fail CI. The RSS threshold is reported
separately from the one-page heap control.

## Verify a Linux run

Use the exact commit and attempt shown in Actions. Check the latest attempt
and the final job conclusion first. A failed, cancelled or queued run supplies
no passing evidence. A failed job may upload partial files for diagnosis.
Compare the downloaded ZIP's SHA-256 with the digest in the job summary
before extracting it to an empty directory. Keep the two jobs separate.
Artifacts expire after 14 days.

From a checkout of the measured engine revision, run the verifier for each
extracted artifact. Supply the actual run ID and attempt for that job.

```bash
python3 benchmarks/proof.py verify DIRECTORY --run-id RUN_ID --attempt ATTEMPT \
  --engine "$(git rev-parse HEAD)" --compiler "$(cat tools/crank-revision)" --profile chunk
```

For upstream runs use the resolved compiler SHA from the job. The generated
profiles use `full` or `scale-sim`. They cover generated CPU work alone.
The optional database comparison, kernel trials and append matrix require
`chunk`. Check the selected options in `proof.json` against the dispatch.
The file inventory detects missing, added or changed receipts. It is unsigned.
A matching inventory alone cannot authenticate its producer or establish
that a recorded binary ran. Older benchmark artifacts can still be inspected
with `python3 benchmarks/summary.py DIRECTORY` under their original contract.

| Record | What it establishes |
| --- | --- |
| `units.json` | Python discovery records method IDs and skip reasons. A skipped method contributes no pass at this stage. |
| `native.jsonl` | Each deferred ID must subsequently pass against a native build. Both vector builds run. Repeated methods count once. |
| `checks.json` | Required Linux step outcomes and fault totals checked against the event sequences. Fault cases, Python methods and job steps are different units. |
| `proof.json` | Selected profile and options, revisions, run attempt, byte sizes and SHA-256 for the expected files. |
| `service.json` | [4,096-peer admission, 1,024-tenant routing, retained storage, TCP cadence, syscall overlap during reply gaps, paired CVM1 and CBJ2 writers, sustained CBJ2 writes and offline checkpoint recovery, journal barriers, checksum costs, commit stage timings, batch caps, paced history export, checkpoint interference and process recovery](service.md). |
| `resident.json` | Projection reply hashes, native SQL transcripts, client and server CPU masks and raw pgwire timings. Row writes use pipes. A four-request send measures time to its final durable reply. Hybrid appends include process startup. |

When comparing latency, first hold the checksum implementation fixed.
The loopback control changes process lifetime, metadata handling, transport
and encoding together. It cannot isolate process startup. With 36 samples
the nearest-rank p99 is the slowest sample. Neither the Row pipe nor the
fresh Hybrid process measures wide inserts over a network.

## Scorecard and regression baseline

See [generated scan experiments](kernel-trials.md) for controlled generator and SIMD comparisons.
See [persisted CLI comparisons](database-comparison.md) for DuckDB and ClickHouse.

Use the chunk run to compare the paths below. The scale profiles exercise
only the generated scan and its timed counterpart.

| Question | Measurement | Correctness check |
| --- | --- | --- |
| Where does CPU work go? | Whole-process GB/s, generation ms and scan-only GB/s | Both executables match seven oracle fields. |
| How much memory is needed? | Peak RSS and explicit heap limit | The one-byte-under control must fail. |
| What does persistence cost? | Load, reopen and checksum after append and retry | The second manifest and file lengths stay unchanged on retry. |
| How much does projection read? | Manual database comparison, strict and selective file bytes and calls | Includes metadata. Index build time and size are separate from latency. |
| How much does one row cost? | Net file growth per payload byte, padding and filesystem output counters | Check segment lengths and reopen results against the model. |
| How long do writes take? | Row write, read and exact retry p50/p95/p99 | Compare with [session](row.md#persistent-single-writer-sessions) group p50/p95/max and verify identical WAL and manifest hashes. |
| What survived faults? | Count of injected Column and Row recovery cases | The fault harness must pass before publication of the summary. |

The [unaltered smoke receipt](evidence/appends-3cedf98.json) from
[run 52986228459](https://github.com/CristianNichifor/crankbase/actions/runs/52986228459)
is the fixed-page baseline. Adding one 12,000-byte row grew the file set
by 3,072,112 bytes (256.009×), including 3,060,000 padding bytes. That
run recorded 6,016 filesystem output units for append and zero for retry.
OS counters depend on the host. File growth excludes temporary writes
and metadata I/O. Reads use fresh processes after file verification has
warmed the cache. Avoid interpreting them as cold-device latency.

Run `python3 benchmarks/summary.py --ci DIRECTORY` to require the current
receipt set. Historical runs without separate timings still render with
the default command.

### Legacy scheduled compatibility

[Run 53141788988](https://github.com/CristianNichifor/crankbase/actions/runs/53141788988)
used the [older combined workflow](https://github.com/CristianNichifor/crankbase/blob/2cd4c3b953d68c20e440028f3d9d8910dd5ecc7a/.github/workflows/column.yml)
to check out dev. That workflow runs the CLI summary before uploading its
files. It never produces the newer session receipt, so the Linux summary
failed and no Linux archive was uploaded.

The CLI recognizes only that exact scheduled workflow revision, repository,
workflow ref and chunk profile using [GitHub runner variables](https://docs.github.com/en/actions/reference/workflows-and-actions/variables).
[Run 53292002863](https://github.com/CristianNichifor/crankbase/actions/runs/53292002863)
showed that archived CLI replays inherit the same workflow variables
during unittest discovery. The 100-million-row full scan failed because
the chunk report required a Row latency file. Only a CLI invocation
targeting the absolute `RUNNER_TEMP` directory itself now selects the
legacy report. Archived and nested paths retain their own profile checks.

The partial report validates the scan and peer builds, fresh Row sample,
snapshot, append smoke receipt and both recovery traces. It checks the
other 12 attachments for presence and nonzero size. The legacy job cannot
seal dev proof or qualify current performance. The split dev workflows
use `proof.py` directly and always require their full inventories.
Remove the CLI exception when the combined schedule is retired.

## Native smoke observations

The [Intel Mac run](https://github.com/CristianNichifor/crankbase/actions/runs/52990297038)
[verified](evidence/native-macos-2961a4d.json) append, exact retry and
reopen on x86-64. The [Windows job](https://github.com/CristianNichifor/crankbase/actions/runs/52988047637/job/164063468400)
[verified](evidence/native-windows-24101bd.json) safe refusal before
publication on AMD64. Both ran the boundary scans and in-memory replay.
The JSON files preserve the fields with consistent indentation and LF
endings. GitHub canceled the ARM64 Mac jobs before assigning a runner.
The two successful x86-64 jobs provide no Apple Silicon result.

## Indexed snapshot preparation

The Linux chunk job archives [ingest.json](../benchmarks/ingest.py) and
[widths.json](../benchmarks/widths.py). The three methods run in forward and reverse order. Each starts with an empty store and the same
65,536-row batch followed by a one-row append. Plain loads run one
standalone rebuild after both batches. Indexed loads include CRC work
and index publication in each acknowledgement. A temporary reference
build substitutes the original four-bit CRC in the same loader. The current
loader processes eight bytes per update using a table initialized once per
indexed request. Both use the same release flags and 8 MiB heap limit.
Compare total preparation
time, the cost of each load and the first selective projection separately.
The first query has no query warm-up, but writes can warm the OS cache.
The strict query and SHA-256 file comparisons run afterward.
Both readers must match the independent model.

The width smoke uses a separate 257-row store for each of 1, 256, 1,024
and 1,500 columns and checks rejection at 1,501. This is the current
CrankBase bound. The sweep measures one process per stage and provides
no evidence of another database's column limit.

### Initial indexed write measurement

[Run 53003977938](https://github.com/CristianNichifor/crankbase/actions/runs/53003977938)
used an Intel Xeon 6975P-C. Before the slicing-by-eight trial, the
[ingest receipt](evidence/ingest-f04478a.json) recorded 6,605.778 ms
median preparation with CRCs during load and 6,941.977 ms with a separate
rebuild. The first selective projection after indexed load took 8.187 ms
at the median. Two trials per method establish a baseline. The index
work still consumed CPU during writes. The [width receipt](evidence/widths-f04478a.json)
records file sizes and full process memory on the same runner.

[Run 53005361043](https://github.com/CristianNichifor/crankbase/actions/runs/53005361043)
compared all three methods on one AMD EPYC 9V45 logical CPU.
The [six observations](evidence/ingest-54e70ef.json) include both batch
acknowledgements, any rebuild and a separate first projection.
Median preparation was 5,695.527 ms with slicing by eight, 9,556.127 ms
with the original CRC during load and 9,101.005 ms with the standalone
rebuild. All file hashes matched. The first projections after slicing
by eight took 7.426 and 7.331 ms. Timing varied across this shared runner,
including a 117.048 ms projection in the original CRC trial. Compare
methods within a run and keep the raw observations.

## Writer comparisons

The chunk benchmark records [writers.json](../benchmarks/writers.py).
It compares four individual Column appends against an exclusive session
using separate regular-file read traces. It sends 128 single-frame Row
requests through both writers and reconstructs commit groups from the
acknowledged sequences. The Hybrid measurement checks WAL and manifest
sizes at 1, 17, 255 and 256 committed rows and compares the sealed payload
with the inputs. Each timed path runs once. File lengths and process reads
cannot establish physical disk traffic.

## Resident measurements

[resident.py](../benchmarks/resident.py) compares a fresh selective
process, a pinned loopback server using the same four-bit CRC and a
pinned server using the eight-byte CRC. The Linux benchmark uses the
pinned compiler's loopback grant helper to run prebuilt release executables
with 4 MiB Crank heap limits. The functional test uses the source launcher.
One CPU runs the client and the servers. The query checks the last column
against the first, using the same two immutable segments for every path.
After one warm-up per path, six repetitions of all six orders give
36 samples per path. Every answer is checked against the row model.
Launch through the first TCP answer is reported separately. An elapsed
difference includes startup, metadata access, transport and encoding.
It cannot isolate the cost of file opening.

### Native SQL latency

The [pgwire trial](../benchmarks/pg_latency.py) reuses both indexed
segments after the binary projection trial. The native release executable
uses a 4 MiB Crank heap limit. Its fixed read grant covers only c0 and c1499
of the 1,500-column fixture. The [regular pgwire server](pgwire.md) keeps
its separate first-three-column grant. Both are isolated loopback fixtures.

The chunk trial runs `SELECT SUM(c1499) FROM data WHERE c0 < 256` over
65,537 rows. The simple request carries SQL text. The prepared path sends
a binary BIGINT parameter to a named statement and executes an unnamed
portal. Both return a text BIGINT. The driver prebuilds the requests and
times one send through receipt of idle ReadyForQuery. One connection
alternates simple then prepared and prepared then simple for 200 samples
per path. Startup, a denied c1 projection, Parse and Describe, a separate
128 bound check and one warm-up per path are outside those samples.

The receipt includes raw nanoseconds, nearest-rank p50, p95, p99 and max,
binary SHA-256, and hashes of setup and timed requests and replies through
the final ReadyForQuery. Replay reconstructs the exact frames from the
independent row model. The driver and server use separate reported cores
when available. The receipt checks their thread masks before and after the
timed requests. The client and listener use TCP_NODELAY. CPU placement,
socket options, validation and response formats differ from the projection
controls above. Differences between those results cannot isolate parser
cost. These are warm single-client round trips with no writes, encryption
or driver-library work.

### Resident writes

The same receipt reports fresh Hybrid single-row appends and warm Row
pipe acknowledgements. Measure from sending one or four independent
requests through receiving the last durable reply. Each writer starts
empty and the first send is excluded from warm percentiles. The two
Row stores must have identical WAL and manifest digests. A Row frame
changes one key/value pair. A Hybrid append writes 1,500 values, starts
a new process and replays its growing tail. Neither measures TCP writes.
The benchmark reports nearest-rank p50, p95 and p99 with sample counts.


### CBJ2 checkpoint evidence

The Hybrid collection imports Column encoders through a local lock.
After a Column source change or compiler pin update, run
`../crank-lang/crank lock engine/hybrid` and review the resulting diff.
Pinned CI checks the lock. The rotation test records the complete operation
order and emits a selected trace in `hybrid/rotation.txt`. It injects
faults at every traced publication operation and samples the first, middle
and last of 750 repeated page writes. Each selected operation gets a kill
before and after plus an I/O failure. Writes also get short and torn cases.

### Writer identities in service receipts

The `journal_server` and `journal_current` binary keys identify the new
default `updates.crk` and `current.crk` builds. The historical `updates`,
`current` and `archive` receipt keys still identify CVM1 control binaries
built from the corresponding `cvm1_` sources. Compare only measurements
with the same workload, storage format and durability rules.

### Online generation checks

The Linux suite builds a temporary eight-row generation fixture with
the same 1,500-column records. It covers interrupted publication, partial
output, live snapshots, selective reclamation, metadata reuse and
restart. The 59 selected generation faults are
part of native test methods and counted separately from the 612 cases
in the fixed trace sweeps. The chunk service receipt uses unmodified
65,536-row generations. It includes the [socket latency pairs and online
switch measurements](service.md#paired-client-and-server-latency).

The eight-row fixture injects 42 of these faults at segment syncs. At
each barrier it tests a sync error and termination before and after the
call. One padded page reaches three barriers at 1 MiB and two at 2 MiB,
including the final sync. In fault builds, the fixture scales
the 4 and 8 MiB intervals to 512 KiB and 1 MiB, yielding six and three
barriers. Separate runs verify that both longer production intervals
need only the final sync on this page. All modes check checkpoint bytes
against the unpaced baseline. Chunk replay verifies production offsets.

The separate churn fixture reuses the eight-row binaries for 1,024
updates through generation 128. It delays export, holds overlapping
readers across slot reuse, kills a reader, damages its stale pin and
kills the writer before the final switch. Each process is reaped before
removing its stale marker. The fixture checks journal bytes, live values,
sealed views, latest retries, terminal capacity refusal and cleanup down
to one active journal after 127 exports. These are reduced recovery checks,
counted as one additional native method. They provide no timing or
full-size rollover qualification.

### Coverage of export barriers

The report compares monotonic client timestamps with the exporter trace.
An export file sync is covered only when it starts no earlier than the
first scheduled wave and returns by the last scheduled wave. The table
identifies the final segment, index and manifest sync separately. The
drain interval starts at the last scheduled arrival and ends when the
driver receives the last ACK. The exporter can continue beyond both.

A p99 target can be met over the offered schedule despite incomplete
coverage. Require the coverage table alongside the latency table when
judging interference. Full file coverage alone does not establish that
the worker keeps up with a sustained stream of new generations.

## Short write and predicate trials

Engine tests seal two additional receipts for diagnosis. Replay the
archive with the same engine revision as the workflow.

- `cbj2-rates.json` contains 64-peer CBJ2 trials at 1,600, 3,200,
  6,400 and 12,800 scheduled writes per second, then repeats the rates
  in reverse. Each trial starts empty and submits eight waves. Check
  driver lag, send-to-reply time and outstanding requests together.
  A short burst cannot establish steady-state capacity. This measure
  includes every scheduled write through drain and verifies restart
  and exact retries. CPU placement comes from the runner's topology.
  The same schema 3 receipt includes a burst versus staggered control
  and a [paired journal sync trial](service.md#persistent-cbj2-writer)
  with one request in flight. Its raw timings cover 512 singleton
  commits per run. Replay checks all four journals against one expected
  digest and verifies retries through the opposite writer.
- `typed-predicates.json` compares direct predicates and full unpack
  on the same persisted [typed page](catalog.md). Timing excludes
  opening the file. The result hashes cover every count and selection
  mask. Interpret each predicate independently.

## Compiler and accepted sockets

The full engine pin advances to Crank `6b6dd4bdf` for the
[accepted-socket API](https://github.com/CristianNichifor/crank-lang/blob/6b6dd4bdf7bfad05a5481f17894423b95dfa96cf/core/server.crk).
The original `6057e131` baseline still runs Column row boundaries and
Row replay, persistence and retry checks on Linux. Use the compiler
commit in each receipt for historical replay. Earlier timing results
span different compiler revisions.

The Column and Hybrid pgwire loops request TCP_NODELAY and SO_KEEPALIVE
at accept, including the Row transaction fixture using the Hybrid loop.
The operating system chooses keepalive probe intervals. A transient option
failure drops that peer before protocol startup. The Linux transaction
test injects each failure, then checks the third peer's flags at recv
with a single slot available. Binary CBJ2 controls retain their socket
settings. There is no measured pgwire latency claim from enabling flags.

The CBJ2 schedule comparison adds four 4,096-write runs at 6,400/s.
Burst mode releases all 64 peers together every 10 ms. Staggered mode
spaces the peers 156,250 ns apart within each period. Both schedules
retain the original due times through backlog. The fixed order is
burst, staggered, staggered, burst. Compare lag and group size before
attributing any observed latency difference to storage.
