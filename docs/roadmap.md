# CrankBase implementation plan

## 1. Column

Start with a scalar scan of caller-owned data. Store each column together
within a page (PAX). A page holds up to 256 rows of 1,500 unsigned 64-bit
values in 3,072,000 bytes. Reuse the page across a 65,536-row logical chunk.
Keep the kernel independent of file I/O and the host runtime.

Verify counts and weighted sums against an independent row model. Include
empty slices, invalid dimensions, partial pages and chunk boundaries. Test
projected scans separately from the all-column checksum workload.
Measure before adding zone maps, SIMD or compression. Compare each change
against the scalar result and report the cells read and skipped.

The [CrankScope reference workload](https://github.com/CristianNichifor/crank-lang/tree/70307d3ef73463b34a3bc5c2e7c5908d40a5b1da/benchmarks/crankdb)
includes page generation. Its elapsed time cannot establish database throughput.
Report kernel timings and storage I/O separately.

## 2. Row

Build a bounded arena, primary index, write-ahead log and checkpoints.
Use deterministic failure schedules for partial writes, failed syncs,
allocation failures and crashes. Check replay against a simple model.
Verify that all acknowledged batches survive before claiming durability.

## 3. Hybrid

Pin a snapshot, merge row versions with column segments and resolve deletes
before filtering. Compare each query with the model at its snapshot while
compaction runs. Measure memory use, commit latency and scan throughput together.
