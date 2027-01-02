# CrankBase implementation roadmap

[Storage and local-first platform roadmap](platform.md)

[January qualification results and remaining gates](scorecard.md#january-qualification)
[Product roadmap · next 24 work items, competitive evidence and v1 gates](product-roadmap.md)

## Engineering status · 2 January 2027

Three signed batches landed on dev. The [platform tracker](platform.md)
lists the evidence and remaining limits for each path.

| Merged batch | What the tests cover |
| --- | --- |
| [#114](https://github.com/CristianNichifor/crankbase/pull/114) | Experimental aligned Row and Column pages with CRC32C and native PAX partition parity |
| [#115](https://github.com/CristianNichifor/crankbase/pull/115) | Direct Wasm in Chrome, authenticated OPFS pages across reload, bounded prefix search and offline Row change capture |
| [#116](https://github.com/CristianNichifor/crankbase/pull/116) | Typed page skipping, live aggregates across durable cutovers, grouped restore and local immutable objects |

The [merged measurements](scorecard.md#storage-and-browser-baseline)
keep write tail latency open. [PR #117](https://github.com/CristianNichifor/crankbase/pull/117)
added the offline checkpoint and a three-client visibility test.
[PR #118](https://github.com/CristianNichifor/crankbase/pull/118)
isolated the legacy scheduled summary from archived full-scan replays.

[Checkpoint preparation](winner-runs.md#online-preparation-and-stopped-writer-cutover)
can now run with the writer active. Final catch-up and publication still
require an exclusive writer lock. [Separate read-only SQL](live-reader.md)
can serve aggregates during preparation. Visibility may precede the
writer's durability acknowledgement. Next measure the cutover pause,
preserve a bounded cross-checkpoint retry window and provide an explicit
durable read watermark.

## Original MVP scope

**First MVP — CrankBase-Col on one Linux machine.** A user can load a
bounded stream of rows, close the writer, restart a read-only process and
query the published snapshot. A separate benchmark compares the results
with an independent row model and reports where the time and memory went.
The scalar implementation must pass on its own. Planned wider SIMD can
proceed in parallel without delaying this milestone.

[Architecture, cost model and next experiments](architecture.md)

[Eight-hour plan · 16 PRs for storage, scale, permissions and native SQL](p0-eight-hours.md)

[Single-shard execution and optional adapters](adapters.md)

[Bounded request admission and socket capacity](service.md#bounded-peer-admission)

[Read-only tenant routing and idle memory](service.md#tenant-routing-and-idle-memory)

[Sustained stall diagnostics](service.md#sustained-write-stalls) and
[experimental CBJ2 TCP recovery](service.md#persistent-cbj2-writer)
now include a full 65,536-update schedule, [one offline rotation](hybrid.md#cbj2-checkpoint-and-rotation)
and a restart after LSN 65,537. CBJ2 is the default for new bounded
versioned stores. CVM1 remains available for existing stores and matched
controls. The experimental [online writer](hybrid.md#online-cbj2-generations)
passed [17 full spans](evidence/endurance-e1debfb.md) with two slot reuses
and recovery into journal 18. The 128-generation test uses eight-row
spans. P0 remains open for storage stalls, sustained export throughput,
reader pressure across many full-size rotations and continuous retention
beyond the experimental [256-generation limit](hybrid.md). Keep the online writer and sync policies opt-in.

### Access paths

| Entry point | Verified scope | Remaining boundary |
| --- | --- | --- |
| [Column SQL](sql-execution.md) | One projection, COUNT or SUM with a bounded predicate and LIMIT | Fixed unsigned schema, maximum 1,024 projected values |
| [PostgreSQL wire](pg-extended.md) | Loopback psql, psycopg and pgx over a pinned indexed snapshot | Fixed grants, no login or TLS, one statement and portal, 256 output values |
| [Hybrid history](hybrid-sql.md) | SQL over a published prefix while the same store accepts authorized writes | Active journal updates require the separate live reader |
| [Hybrid current SQL](hybrid-sql.md#current-state-queries) | SELECT, grouped SUM and COUNT, INSERT and version-conditional UPDATE | Trusted CQL1/CGQ1/CQM1 and [Simple Query pgwire](hybrid-sql.md#live-simple-query-over-pgwire) fixtures, four visible keys |
| [Indexed current SQL](hybrid-sql.md#indexed-current-sql) | Sparse c2 mutations, key lookups, LSN floor and grouped SUM, COUNT, AVG | 4,096 live keys, 128 groups, independent log with 65,536 changes |
| [Immutable primary index](hybrid.md#immutable-primary-index) | Lookup over 4,096 keys with 64 FIFO slots | Full validation on open, separate from online updates |
| [Checkpoint index](hybrid.md#checkpoint-index-and-journal-replay) | Opt-in current SQL recovery from a checked winner image plus later sealed and active records | Offline rebuild, full prefix validation, 64 live keys |
| [Winner runs](winner-runs.md) | 65,537 base keys, point queries, COUNT and SUM across two durable cutovers and restart | 4,096 changes per tail, serialized scans per listener, stopped-writer cutover |
| [Row transactions](row.md#explicit-sql-transactions-on-the-row-engine) | Bounded mutation batches, conflicts, pinned reads and trusted pgwire transactions | Separate from Hybrid writes |
| [Anchored recovery](anchored-restore.md) | Offline backup and restore to committed ends of single and grouped statements | Local immutable objects only, excludes legacy grouped files and CBJ2 |

The [typed catalog](catalog.md) persists additive schema revisions and
supports up to 1,024 immutable adaptive pages per typed store.
[Numeric zone maps](catalog.md#optional-numeric-zone-maps) can skip
page opens for filtered aggregates. SQL integration remains open.

The [sparse directory](sparse.md), [adaptive blocks](codecs.md) and
[sparse delta journal](hybrid.md#sparse-update-trial) are isolated
experiments. They do not change the default 1,500-column storage path.

## What runs today

The [Column guide](column.md) explains how to run the generated scan and
reproduce the experiments. The scalar PAX reader, tiled page builder and
verified min/max queries work in memory. The [65,537-row result](evidence/column-09884d1.json)
covers a partial second chunk. The [128-bit trial](column.md#trial-decision-at-a811332)
lost all 60 timing pairs on one hosted x86-64 runner. Keep scalar as the
reference and default. Run-length encoding remains an isolated experiment.
The [prebuilt page runner](column.md#prebuilt-page-runner) shares its aggregate
logic with the generated workload. The [snapshot reader](storage.md) reopens
immutable segments. The opt-in [indexed projection](storage.md#indexed-projections)
checks the predicate and requested column. The default still checks every column.
A [single-writer loader](storage.md#bulk-append) publishes batches.

With a separate checkout at the compiler pin below, run the current smoke
check from the repository root on Linux with Python 3.14, Clang 22 and GNU time.

```sh
python3 -m unittest discover -s benchmarks
python3 benchmarks/mvp.py --compiler ../crank-column --profile smoke > /tmp/column-smoke.json
```

See the [end-to-end benchmark](mvp.md) for results and measurement scope.
The [read-only loopback experiment](storage.md#pinned-projection-server)
serves a pinned generation. SQL, network writes, concurrent writes, general
schemas and stable file compatibility are outside this MVP.

## Delivery sequence

The [persisted replay](mvp.md#initial-persisted-result) passed the initial
Linux MVP gate. The four batches merged through [M1](https://github.com/CristianNichifor/crankbase/pull/7),
[M2](https://github.com/CristianNichifor/crankbase/pull/8),
[M3](https://github.com/CristianNichifor/crankbase/pull/9) and
[M4](https://github.com/CristianNichifor/crankbase/pull/10).
The [append matrix](scorecard.md) varies tail size and segment count.
The [indexed projection trial](database-comparison.md#indexed-projection-trial)
measures the cost of checking only the columns used by a query.
[Indexed ingestion](storage.md#index-during-ingestion) prepares each new
segment before manifest publication. CI compares it with a standalone
rebuild and checks interrupted publication across both renames. The indexed
loader compares a portable slicing-by-eight CRC against the original
four-bit loop in the same benchmark. The standalone reader retains an
independent implementation. The [persistent writer](storage.md#persistent-column-writer)
validates prior segments once per exclusive session. CI counts file bytes
read over four appends and checks the final files against the single-request loader. The width sweep covers 1 through 1,500 columns.
Larger widths need a bounded transpose and a reviewed file format limit.

Each row is an independently testable PR batch. Work can be prepared
in parallel. Integrate in order, one CI PR at a time.

| Batch | Deliverable | Evidence required to advance |
| --- | --- | --- |
| M1 · Queries | Extract a hosted runner for prebuilt pages. Keep the existing seven-line workload. Add a selected-only count and checked sum for a requested column. | Both query paths match row-by-row answers. Time generation, transpose and scan separately. Report live, read and skipped cells. |
| M2 · Segments | Define an experimental plain-u64 segment and bounded manifest. Add a read-only opener, streaming page reader and deterministic fixture writer for tests. | Reopen fixtures in a fresh process. Reject unknown versions, wrong schema or layout, bad lengths, corrupt checksums, truncation and stale metadata before serving results. |
| M3 · Publication | Implement a separate single-writer loader with unique batch IDs, fresh immutable segment names and atomic manifest publication. Give the reader only read access. | Append two batches, reopen and retry the last ID without duplicating rows. An existing reader retains its original generation. Enforce the crash contract below. |
| M4 · Benchmarkable MVP | Ship one documented command to generate, load, close, reopen, query and verify, plus a replayable seed and machine-readable report. | A clean checkout reproduces boundary and chunk results. Replay fault schedules under the declared host assumptions. Publish raw timings, counts or explicit gaps, memory and artifact sizes. |

**MVP exit test.** Load 65,536 deterministic rows and append one more. A
reader opened before publication sees 65,536 rows. A fresh reader sees
65,537 rows, 1,500 columns, two chunks, 257 pages, 16,385 matches, total
50,283,259,050 and weighted sum 9,403,402,473,070. Repeat with a lost
acknowledgement and an identical retry. Independently check projections of
columns 0, 1 and 1499, including mixed and entirely excluded pages. Save
the input seed, manifest generation and result bytes for replay.

### Storage and failure contract

- Start with 1,500 u64 columns, fixed 256-row physical stride and 65,536-row
  logical chunks. The page payload is 3,072,000 bytes. A row input page plus
  its PAX destination needs 6,144,000 bytes. A 750 MiB chunk cannot be one
  allocation under Crank's [64 MiB ceiling](https://github.com/CristianNichifor/crank-lang/blob/6057e1315eb661cef838f783994c6f9b3f2bf5d3/SPEC.md#memory-limit).
  Bound metadata, input, output and scratch separately. Test the declared
  heap budget and one allocation below it. Record stack and peak RSS separately.
- Specify byte order, version, table and schema IDs, layout tag, required
  features, generation, batch identity, live rows, offsets, lengths and
  checksums. Never persist pointers, uninitialized padding or borrowed IDs.
  Validate all arithmetic before slicing. Treat zone maps as untrusted until
  recomputed from validated data. The all-cell checksum always visits live cells.
- Sync each segment with `fs.sync`, then sync its directory entries. Publish
  the complete next manifest with `dir.replace_file` and confirm directory
  sync before acknowledging. Refuse durable mode when directory sync is
  unsupported. After an uncertain rename or sync, stop writes and reopen,
  resolving the batch ID before retry. Retain all referenced generations.
- Inject short writes, failed syncs, allocation failure and process death at
  each publication boundary. Reopen twice. Recovery must yield the entire
  old or new generation, preserve every acknowledged batch and ignore
  unpublished files. Reject the same batch ID with different contents.
  Record filesystem and device assumptions. Process kills alone cannot
  establish power-loss safety.

## Benchmark and test matrix

The manual [realistic profile](realistic.md) adds mixed columns and skewed
lookups alongside the repeating arithmetic oracle.


| Run | Inputs | Decision |
| --- | --- | --- |
| Local smoke | Empty kernel, 1, 255, 256, 257 rows, malformed inputs and focused tests | Fast feedback on a changed module |
| Hosted correctness | 65,535, 65,536 and 65,537 rows, seeded widths and tails, invalid dimensions, overflow, exhausted buffers, corrupt segments and fault schedules | Require exact results and unchanged output on rejection. Run portable tests on all four backends and native sanitizer checks. |
| Kernel comparison | Prebuilt pages, 0/25/50/75/100% selectivity, clustered and shuffled keys, narrow and wide projections | Compare scalar, verified bounds and each supported vector variant. Separate map construction from reuse. |
| Storage comparison | Identical persisted snapshots with warm and cold cache conditions recorded separately | Report load, sync, reopen, first query and repeated query times, actual I/O, rows/s and logical bytes/s. Record syscall and device measurements separately if available. |
| Manual scale | [Full or scale-sim](streaming.md), about 1.2 TB logical payload | Hosted dispatch only. A streaming generation run gives no disk-throughput result. Budget disk space separately before a persisted trial. |

Use the [CrankScope workload](https://github.com/CristianNichifor/crank-lang/tree/70307d3ef73463b34a3bc5c2e7c5908d40a5b1da/benchmarks/crankdb)
for equal-work generated comparisons with C and Rust. A kernel or storage
comparison needs peers doing the same work and checks. Follow Crank's
[application performance rules](https://github.com/CristianNichifor/crank-lang/blob/a32a05e834ef83b2b9887477b8a5840905c6c753/ROADMAP.md#application-performance).
Track the target of at most 1.0× C for instructions and elapsed time per
workload separately from MVP correctness.

Record engine and compiler SHAs, seed, flags, CPU features, OS, cache state,
threads, build time, binary size and memory. Verify outputs before timing.
Alternate paired runs, keep raw observations and report ratios with uncertainty.
Claim a win only when the interval is below 1.0 and it repeats on a quiet host.
Measure native instructions and executed Wasm costs separately for each
emitter. Label unavailable counts unmeasured. Include regressions and keep
safety checks enabled.

## Crank alignment and wider SIMD

CI pins [6057e13](https://github.com/CristianNichifor/crank-lang/tree/6057e1315eb661cef838f783994c6f9b3f2bf5d3).
That pin admits two u64 lanes. Crank dev at
[4c2ab07](https://github.com/CristianNichifor/crank-lang/tree/4c2ab07d8df92d5a29aba873db8167ba6960bb0c)
also implements [portable 256-bit vectors](https://github.com/CristianNichifor/crank-lang/blob/4c2ab07d8df92d5a29aba873db8167ba6960bb0c/SPEC.md#explicit-simd)
and [checked slice transfers](https://github.com/CristianNichifor/crank-lang/blob/4c2ab07d8df92d5a29aba873db8167ba6960bb0c/docs/reference/simd-slice.md).
Both vector widths have 16-byte alignment. The wider value may lower to
two 128-bit blocks or scalar lanes. The [wider SIMD design](https://github.com/CristianNichifor/crank-lang/blob/4c2ab07d8df92d5a29aba873db8167ba6960bb0c/docs/design/wider-simd.md)
leaves 512 bits and dedicated AVX2 and AVX-512 paths open.

Update the compiler pin in
a dedicated qualification PR after a new revision passes the unchanged
scalar corpus. Never depend on a moving compiler branch.

| Variant | u64 lanes | Qualification |
| --- | ---: | --- |
| Scalar | 1 | Always available. Keep a direct scalar call and checked arithmetic. |
| 128-bit | 2 | Retain the isolated comparison. The current freestanding profile lowers vectors to scalar operations. Inspect hosted native code separately. |
| Portable 256-bit candidate | 4 | On a qualified pin, compare with scalar, one 128-bit block and two grouped 128-bit blocks on the same host. Test 3/4/5-row tails and every live length. |
| Planned 512-bit | 8 | Qualify independently against scalar, 128 and 256 on capable hardware. Test 7/8/9-row tails, frequency effects and sustained bandwidth. |

Keep vector types internal and the slice ABI unchanged. Choose the supported
kernel before entering the scan loop. Until safe CPU and OS feature detection
is available, use explicitly targeted trial binaries only on matching runners.
Use scalar or smaller legal shapes elsewhere. Verify generated operations,
misaligned starts relative to vector width, unsigned thresholds, inactive lanes,
horizontal overflow and odd tails. Compare checked results on the interpreter,
native, Clang Wasm and Direct Wasm. Document scalarization or exclusions
explicitly. Never assume a native width maps to one Wasm instruction.
Check unused-module elimination, imports and artifact sizes. Send minimal
compiler reproducers to crank-lang and keep compiler fixes there.

## After the Column MVP

See [proposed profile interfaces and scale tests](architecture.md#interfaces-beyond-the-mvp) for the adapter, WAL and flush boundaries.

1. **Column extensions.** Measure [dictionary, RLE and bit packing](codecs.md) separately
   on clustered, random, skewed and incompressible data. Include metadata,
   validation and decode cost. Retain plain fallback and reject malformed
   encodings. Require evidence before adding a layout to persisted segments.
   Compare [packed range scans](integer-scan.md), [lossless decimal blocks](codecs.md#exact-decimal-float-experiment)
   and the [offline cold control](cold-columns.md). Track the [mixed stream](realistic.md)
   separately from [schema-bound pages](catalog.md).
2. **Row.** [Bounded WAL replay](row.md) now supports atomic batches,
   historical point reads and exact retries. Test the acknowledgement
   boundary with seeded schedules, torn writes, OOM and failed syncs.
   The [persistent writer](row.md#persistent-single-writer-sessions)
   replays once and publishes up to 16 caller-grouped frames per sync
   cycle. The [scorecard](ci.md#scorecard-and-regression-baseline)
   compares session acknowledgements with fresh-process writes.
   [Automatic grouping](row.md#automatic-group-commit) coalesces buffered
   requests on one stream. [Loopback inserts](service.md) coalesce ready peers and verify durable replies through controlled process crashes. [Diagnostic trials](service.md) measure staging, digest, WAL write, sync and manifest replacement.
   Compare immediate and deferred replies at the same cap. Keep the WAL
   digest and publication ordering intact when evaluating faster paths. P0 still needs a sustained workload beyond the fixed history limit.
   Keep the arena bounded, reject overflow before publication and never
   acknowledge a batch before its sync succeeds. Define checkpoint
   retention and replay after a generation switch.
   Preserve every acknowledged batch within the documented history model.
3. **Hybrid.** The [bounded tail](hybrid.md) stores up to 256 wide rows,
   replays a pinned committed prefix and exports a full indexed batch.
   The [versioned writer](hybrid.md#bounded-versioned-updates) replays up to 65,536 updates and exports historical rows to Column. Next, pin a Column snapshot and merge
   row versions and tombstones before filtering. Bound compaction and verify
   concurrent queries against their original snapshot while measuring scan
   throughput, commit latency and compaction backlog together.
   CI measures the WAL footprint at 1, 17, 255 and 256 rows. Seal full 256-row pages within the
   65,536-row chunk. The [compact checkpoint](hybrid.md#compact-partial-checkpoints) covers 1,
   17, 255 and 256 rows. It retains the full WAL. Next, implement atomic rotation. Verify recovery across each switch, including pinned
   readers and retries, before adopting any new disk format. Today's
   key/value WAL cannot represent a 1,500-column row.

Keep one modular engine in Crank with explicit imports and no third-party
runtime dependencies. Follow Crank's [layering and count rules](https://github.com/CristianNichifor/crank-lang/blob/a32a05e834ef83b2b9887477b8a5840905c6c753/ROADMAP.md#standing-rules).
Defer protocol adapters, compatibility promises, a stable release and
self-hosted compiler qualification until separate evidence supports them.

## Following Crank development

The [engine tests](ci.md) define a daily upstream compatibility check at
04:23 UTC. The schedule uses the workflow on the default branch. Manual
benchmarks can select the upstream compiler with `upstream=true`. The scheduled job
resolves the CrankBase and crank-lang `dev` branches to immutable commits
before building. It runs the chunk checks, four-backend tests, fault sweep
and persisted MVP replay. Each run records the two revisions. Pushes and
PRs continue to use the qualified compiler pin.

On divergence, rerun with the pinned compiler on the same engine commit.
Reduce a compiler-specific failure to a small Crank reproducer with the
failing target and flags. Compare output bytes, diagnostics, memory,
artifact sizes and generated operations. Report regressions upstream.
When a candidate passes, propose a signed pin-only PR from the latest
CrankBase `dev` and rerun checks before building features that depend on
it. A scheduled run cannot change the pin, open a PR or merge code.
