# CrankBase architecture and next Column experiments

**Decision.** Keep one engine in Crank, a plain-u64 reader that works on
every supported host, and a separate writer. The next design question is
how to make small appends cheaper while preserving snapshot validation and
exact retry. Measure two costs independently. The final page of each
segment reserves 256 rows, and the loader rereads the existing snapshot
before publication.

This document distinguishes the [working MVP](mvp.md) from proposed work.
The [storage contract](storage.md) describes the bytes currently accepted.
The [roadmap](roadmap.md) gives the order for Column, Row and Hybrid.

The [experimental query context](query-context.md) defines the grant checks
for new execution paths. Existing storage tools retain direct access.

## What exists

```text
row stream → loader → encode → transpose → new immutable segment
               │                                │
               │                         file and name sync
               └─ publication ←─────────────────┘
                        │
               atomic MANIFEST replacement → directory sync → acknowledgement

read-only directory → reader → store → layout checks → page buffer
                                                       │
generated pages ────────────────────────────────────────┤
prebuilt stream ────────────────────────────────────────┤
                                                       ↓
                                                query accumulator
                                                  /           \
                                    pax checksum              selected sum
                                                  \           /
                                                checked result
```

| Boundary | Responsibility | Invariant |
| --- | --- | --- |
| [PAX](../engine/column/pax.crk), [transpose](../engine/column/transpose.crk), [zones](../engine/column/zones.crk) | Borrow slices, validate dimensions, compute predicates and aggregates | No file access or page allocation. A short page keeps stride 256. |
| [Query](../engine/column/query.crk) | Accumulate pages, chunks, counts, sums and logical cell visits | Commit the next state only on success. A short segment tail ends a physical page. Logical chunks span segments. |
| [Layout](../engine/column/layout.crk), [store](../engine/column/store.crk) | Decode one bounded manifest, check every referenced header, length, cell, padding lane and checksum | A query opens one generation and never repairs files. Even corruption outside the projection fails the query. |
| [Loader](../engine/column/loader.crk), [encode](../engine/column/encode.crk), [publication](../engine/column/publication.crk) | Serialize writers, validate the prior generation, stream fresh data, publish and retry | Names are exclusive. Previously published bytes stay immutable. A retry must match the original batch byte for byte. |
| [Benchmark](../benchmarks/mvp.py) and [fixture model](../benchmarks/test_store.py) | Build separate processes, regenerate expected answers and test rejection | Python and C stay in development tooling. The engine has no third-party runtime dependency. |

### Cost model

Let W be column count, N the segment count and Rᵢ each segment's live rows.
For the current layout, all sizes below are bytes.

```text
page payload      = 256 × W × 8
pages             = sum(ceil(Rᵢ / 256))
logical payload   = sum(Rᵢ) × W × 8
reserved padding  = pages × page payload − logical payload
snapshot size     = 72 + 32 × N + 80 × N + pages × page payload
```

At 1,500 columns a new one-row segment stores 12,000 live bytes and
3,060,000 padding bytes. Its 80-byte header and the 32-byte manifest entry
bring the net snapshot increase to 3,072,112 bytes. Those are file lengths.
Filesystem allocation, cache hits, writeback and sync latency need separate
measurements.

Keep the reader within its 4 MiB heap cap and the loader within 8 MiB.
One decoded page is 3,072,000 bytes at maximum width. Two page buffers
occupy 6,144,000 bytes. Keep the 4 KiB I/O blocks bounded and track stack
and RSS independently. A logical 65,536-row chunk must never become one
allocation. Keep the existing 256-segment and 512-name-search limits.

## Experiment A · Find the dominant cost

[The append driver](../benchmarks/appends.py) uses the loader and reader with a fresh
temporary directory per sample. Construct the prior snapshot outside the
timed interval, pin the same input bytes across variants and track the total
number of live rows separately from physical page count.

| Question | Hold fixed | Vary | Expected observation |
| --- | --- | --- | --- |
| How much does padding cost? | 1,500 columns and one prior 256-row segment | Append 1, 8, 64, 255, 256, 257 rows | The first five appends add one full page each. The last adds two. |
| How much does opening segments cost? | 4,096 live rows, 1,500 columns, 16 full physical pages and a one-row append | Split prior data into 1, 2, 4, 8, 16 equal segments | Payload bytes stay constant. Attribute changes to per-segment work only after checking other counters. |
| How does revalidation scale? | One prior segment, 1,500 columns and a one-row append | Prior rows 256, 1,024, 4,096, 16,384, 65,536 | Bytes examined should grow with the old snapshot. Run large cases on hosted infrastructure. |

Run `python3 benchmarks/appends.py --compiler ../crank-column` for the
four smoke cases. Select `chunk` and enable `append_matrix` on a manual
Benchmarks run for three rounds of all 16 cases. The order rotates within each
axis. Each case records individual preparation processes, append, exact
retry and a fresh reader after each operation. Each reader time combines
reopening and querying because the public reader performs both in one call.
File hashing warms the cache before measurement. GNU time reports peak
RSS in KiB and filesystem input/output counts, which are distinct from
file lengths. The harness writes a temporary input stream on disk.

The driver checks manifest generation, file lengths, row-model answers
and unchanged prior files before accepting a sample. Page counts and
padding are calculated from the layout. Net growth uses measured file
lengths. Each temporary store is removed before the next case.

## Experiment B · Validate once per writer operation

The loader holds the writer lock and parses the prior manifest once.
It passes the same descriptors to validation and to retry or publication.
Both reader and writer use the same traversal, page decoder, length checks,
header and checksum verification, zero padding checks and exact EOF.
The compile-time `PageSink` implementation selects a checked aggregate
for queries and an empty consumer for validation. The writer no longer
computes a discarded projection. A retry still compares the original
batch byte for byte. No validated state survives a writer invocation.

The corruption regression flips a live value in a non-key column on a
rejected row in the oldest segment. A later exact retry and a new append
must both fail without changing any published file or admitting a new one.

### Instruction counts

Build the original loader from `2be70c0` and the candidate from this tree
in separate directories with Crank `6057e13`, Clang 22.1.8 and
`--target native --release --memory-limit 8MiB`. Run
`python3 benchmarks/writer_cost.py BASE/program CANDIDATE/program`
on Linux with Valgrind 3.22.0. The [local x86-64 results](evidence/writer-validation.json)
include both executable hashes and per-file SHA-256 values. Each fresh
store gets one prior segment, a one-row append and an exact retry.

| Prior rows × columns | Operation | Baseline instructions | Candidate instructions |
| --- | --- | ---: | ---: |
| 4,096 × 2 | Append | 690,210 | 632,518 |
| 4,096 × 2 | Retry | 696,024 | 637,477 |
| 256 × 1,500 | Append | 27,922,306 | 24,449,458 |
| 256 × 1,500 | Retry | 45,750,611 | 41,893,451 |

Each cell represents one Cachegrind process observation including startup.
The output files matched across both implementations. The loader executable
changed from 113,104 to 104,048 bytes. These counts give no estimate of
sync latency or storage throughput. Keep physical measurements separate.

## Experiment C · Compact only the final physical tail

The isolated [tail codec](../engine/column/tail.crk) packs only live
lanes for each column. Full pages keep their existing order. For R rows
and W columns the payload becomes exactly R × W × 8 bytes. In memory,
unpacking restores a reusable PAX page and clears unused lanes. Full-page
bytes and the kernel stride stay unchanged.

The caller provides two disjoint word slices and a live count from 1 to
256. The physical page length determines width. The compact length must
equal width times live rows. Packing checks every unused lane before
writing. Both functions return 1 on invalid input and preserve the
destination. For one live row of 1,500 columns the compact buffer uses
12,000 bytes. Both buffers together use at most 6,144,000 bytes. A reader
with a 4 MiB heap would need a streaming decoder for large tails.

The [independent model](../benchmarks/test_tail.py) exercises 1, 2, 255,
256, 257, 511 and 512 rows at widths 1, 2 and 1,500. It verifies
reconstruction with reused destinations, maximal words and rejection of
incorrect lengths and stale padding. CI saves the size model in
`tail/lengths.json`. The [native trial](../benchmarks/tail.c) warms each
direction and records six rounds of eight calls per direction for each
width-1,500 shape in `tail/conversions.csv`. It checks outputs between
samples. Timings cover memory conversion only.

Neither the loader nor reader imports this experiment. A persisted
encoding would require an explicit tag, integrity coverage, exact byte
length and EOF checks, mixed-generation and retry rules and rejection by
old readers. Keep tag 1 unchanged.

Promote a candidate only after measuring encode and decode work as well as
space, comparing identical logical data and replaying the full fault corpus.
If the cost model points elsewhere, record the result and defer the format.

## Execution backends and future profiles

Keep [SIMD qualification](roadmap.md#crank-alignment-and-wider-simd)
independent from storage comparisons. A compiler change invalidates a
paired engine comparison unless both variants are rebuilt with it. Keep
the scalar default while testing checked loads, masks and tails. A logical
vector width alone says nothing about emitted instructions.

The [Column session](storage.md#persistent-column-writer) owns validated
immutable descriptors while it holds the writer marker. The [Row writer](row.md#automatic-group-commit)
owns a bounded version index and publishes complete groups. The
[Hybrid tail](hybrid.md) keeps full-width rows in a separate compact log
and hands off one full page through the indexed Column request format.

Hybrid will pin a Column generation and Row sequence together. Resolve
versions and tombstones before filtering, including when a newer row
fails the predicate. Bound retained snapshots and compaction space. Test
readers spanning publication and compaction before permitting reclamation.
No background deletion, new protocol, distributed execution or stable
compatibility promise follows from these experiments.

## Interfaces beyond the MVP

Build adapters at explicit boundaries. Start each with an independent
round-trip test and retain a way to build the reader without the adapter.

| Profile | Proposed boundary | Evidence before enabling |
| --- | --- | --- |
| Column | Map a supported Arrow record batch to borrowed columns. Decode bounded Parquet row groups into the same validated page builder. Keep HTTP request handling outside the kernel. Expose a fixed-memory Wasm query over caller-provided slices. | Reject unsupported schemas, null representations and codecs before publishing. Cross-read fixtures with an independent implementation. Bound HTTP input, response size, cancellation and memory. Inspect Wasm imports and both emitters. |
| Row | Keep a bounded hot arena behind an index. Assign one monotonically increasing sequence to each atomic batch. Sync the write-ahead log before acknowledgement. | Recover the acknowledged prefix after torn writes and failed syncs. Record durable point-write p50, p95 and p99 separately from batched writes. Treat sub-millisecond latency as a target. |
| Hybrid | Pin a cold generation and hot sequence together. Use 65,536 live rows as a target flush boundary. Stream to 256-row pages and publish a complete generation before retiring versions. | Test 65,535, 65,536 and 65,537 rows. Flush earlier or apply backpressure on byte limits. Record reader age, compaction space and commit p99 while scanning. |

A 65,536-row hot set of full-width records needs 750 MiB of payload
before indexing. Size the arena by bytes and account for variable record
width. A row-count trigger cannot override a memory cap.

### What scale tests can establish

The [generated receipt](streaming.md) measures a formula-driven stream.
Add a separate, explicitly seeded random or clustered workload for zone-map
and compression trials. Record value distribution, selectivity and the cost
of generation. The all-cell checksum cannot skip pages.

Sparse fixtures can test large offsets, holes, exact reads and truncation.
Record logical file length and allocated blocks. Holes do not exercise
sustained physical reads. Before a large persisted trial, measure actual
encoded sizes, workspace, retained generations, WAL and recovery headroom
on representative inputs. Keep paid infrastructure outside routine CI.
