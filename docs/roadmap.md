# CrankBase implementation plan

## 1. Column

The [scalar scan](column.md) operates on caller-owned data. Store each column together
within a page (PAX). A page holds up to 256 rows of 1,500 unsigned 64-bit
values in 3,072,000 bytes. Reuse the page across a 65,536-row logical chunk.
Keep the kernel independent of file I/O and the host runtime.

Verify counts and weighted sums against an independent row model. Include
empty slices, invalid dimensions, partial pages and chunk boundaries. Test
projected scans separately from the all-column checksum workload.
Measure before adopting SIMD or compression. Compare each change
against the scalar result and report the cells read and skipped.

The [CrankScope reference workload](https://github.com/CristianNichifor/crank-lang/tree/70307d3ef73463b34a3bc5c2e7c5908d40a5b1da/benchmarks/crankdb)
includes page generation. Its elapsed time cannot establish database throughput.
Report kernel timings and storage I/O separately.

[The page builder](column.md#building-pages) transposes bounded tiles and
preserves unused lanes. [Verified zone maps](column.md#verified-zone-maps) restrict skipping to
queries where an excluded page cannot contribute to any requested result.
The all-cell checksum always needs every live cell. Compare [the isolated 128-bit trial](column.md#two-lane-trial)
with scalar scans. Measure [run-length encoding](column.md#run-length-trial),
dictionary codes and bit packing independently before selecting any codec. Bulk ingest
belongs in a separate writer. Sync immutable segments and their directory
entries before atomic manifest replacement, sync the directory again before
acknowledgement and test crash recovery at every boundary.

## 2. Row

Build a bounded arena, primary index, write-ahead log and checkpoints.
Use deterministic failure schedules for partial writes, failed syncs,
allocation failures and crashes. Check replay against a simple model.
Verify that all acknowledged batches survive before claiming durability.

## 3. Hybrid

Pin a snapshot, merge row versions with column segments and resolve deletes
before filtering. Compare each query with the model at its snapshot while
compaction runs. Measure memory use, commit latency and scan throughput together.
