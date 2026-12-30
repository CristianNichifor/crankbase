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
Column run for three rounds of all 16 cases. The order rotates within each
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

Today `loader.current` parses the manifest, then calls `read_snapshot` with
projection zero. That call parses the manifest again and computes a query
whose result the loader discards. This creates a measurable opportunity
without changing the persisted layout.

1. Keep the writer lock and one validated descriptor list. Separate the
   traversal of that list from opening the manifest. Scope the list to
   the invocation. Never reuse it across independent writer processes.
2. Share a bounded page decoder between query and validation paths.
   Validation checks the same identities, dimensions, EOF, padding and
   checksums as a query. It can omit predicate and sum computation.
   Choose the operation outside the cell loop. Inspect generated code
   before claiming any dispatch or instruction savings.
3. Preserve validation of **every** referenced segment on append and retry.
   Keep the exact retry comparison, post-rename uncertainty handling and
   acknowledgement order. A valid checksum alone cannot establish equal input.

Compare identical snapshots with A. Check that committed data, accepted
and rejected requests, error atomicity and memory budgets agree. Corrupt
a nonprojected value in the oldest segment and retry a later batch. Both
retry and a new append must fail with no manifest change. Keep the scalar
reference if there is no justified improvement.

## Experiment C · Compact only the final physical tail

Start as an isolated codec experiment. A proposed tail writes only live
lanes for each column. Full pages keep their existing order. For R rows
and W columns the payload becomes exactly R × W × 8 bytes. In memory,
decode into the same reusable PAX page and zero unused lanes. Full-page
bytes and the kernel stride stay unchanged.

- Derive the last page length from validated rows and width. A multiple
  of 256 has a full final page. Check products, offsets, exact EOF and
  checksum coverage before using any decoded result.
- First compare byte-for-byte reconstruction with an independent model.
  Exercise 1, 2, 255, 256, 257, 511 and 512 rows, widths 1, 2 and 1,500,
  stale padding, maximal values, truncation and trailing data.
- Keep this experiment outside the writer. Persisting a new encoding
  requires a separate proposal for an explicit layout tag, integrity
  coverage, old-reader rejection, mixed generations and retry identity.
  Never silently reinterpret existing tag 1 files. Do not rewrite old
  segments while readers may hold them.

Promote a candidate only after measuring encode and decode work as well as
space, comparing identical logical data and replaying the full fault corpus.
If the cost model points elsewhere, record the result and defer the format.

## Execution backends and future profiles

Keep [SIMD qualification](roadmap.md#crank-alignment-and-wider-simd)
independent from storage comparisons. A compiler change invalidates a
paired engine comparison unless both variants are rebuilt with it. Keep
the scalar default while testing checked loads, masks and tails. A logical
vector width alone says nothing about emitted instructions.

Keep Column read-only operations independent of the future Row index and
log. When Row starts, extract shared schema, predicate, checked aggregate
and error semantics only where both profiles use them. Row owns primary
keys, a bounded arena, WAL, checkpoints and replay. Verify acknowledged
atomic batches against a seeded model before starting Hybrid.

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
