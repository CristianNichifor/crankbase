# Native parallel PAX scan

The optional [native tool](../engine/column/parallel_tool.crk) generates one
1,500-column page at a time and returns the seven scalar checksum fields.
Run the correctness check from the repository root with the pinned compiler.

```sh
python3 benchmarks/check_parallel.py ../crank-lang/crank
```

[The kernel](../engine/column/parallel_scan.crk) partitions a read-only
page into four non-overlapping column ranges and reads live keys from
column zero in each task. It retains one selection count and combines
the four full sums and weighted sums with checked arithmetic. The
weights refer to original column positions. Fewer than four columns
take the scalar path. An invalid shape or overflow returns an error
before the tool prints results.

The tool reuses a single 3,072,000-byte page allocation. Each task has
its own fixed 256-entry selection mask and scalar accumulators. Thread
stacks and runtime resources also consume memory. The pinned compiler
runs tasks on the caller under `--memory-limit`, so this test omits that
flag. It checks the compiler's pool eligibility report and compares
`--threads 1` and `--threads 4` with an independent Python row oracle.
The thread count includes the caller. Actual overlap, speedup and peak
RSS require separate measurements. Default Column, persisted reads and
SQL execution remain unchanged.

## Grouped scans of a persisted projection

The [grouped scan tool](../engine/column/parallel_groups_tool.crk)
opens MANIFEST once and reads three columns from each listed immutable
segment. It checks the derived CCX1 index, segment header, file length,
selected stripe CRCs and zero padding before returning any result.
Each physical page keeps its own live length, including short pages in
the middle of a multi-segment snapshot. The full reader remains the
integrity check for columns outside the projection.

The [reduction](../engine/column/parallel_groups.crk) computes a count and
a checked unsigned sum of the last column for each of 16 buckets.
The bucket is column 1 modulo 16. Column 0 must be strictly below the
query threshold. Each participant processes a contiguous range of pages
and returns private counts and sums. A checked merge combines them in
partition order. Fewer than four pages use a single partition. An
overflow in a partition or merge fails the entire request.

The experimental limits are 3 to 1,500 source columns and at most
320 physical pages, including partial ones. Projected cells require a
fixed 1,966,080-byte buffer. The largest timed result buffer is 65,568
bytes. These figures exclude runtime storage, stacks, metadata and file
buffers. As in the original experiment, native pool eligibility requires
omitting the tracked heap limit.

### Reproduce correctness

On Linux with Clang and the pinned Crank compiler, run the following
command from the repository root. Without a receipt argument it runs
only correctness checks.

```sh
python3 benchmarks/parallel_groups.py ../crank-lang
```

The [driver](../benchmarks/parallel_groups.py) creates files independently
of CrankBase. It checks both participant settings against a row model,
including 1,500-column input, short segment tails, both sides of the
320-page limit, corruption and overflow. A test-only gate pauses an open
manifest descriptor across atomic replacement. That reader must return
the old result and a fresh reader must return the new one.

### Hosted measurement

The engine-tests workflow passes `--receipt` and archives
`parallel-groups.json` with its [replay proof](../benchmarks/proof.py).
The fixture has 65,537 rows in three segments of 8,193, 24,575 and 32,769
rows, 258 physical pages and 12 source columns. The benchmark alternates
one and four participants across six pairs of fresh processes. Each
process opens and validates the three-stripe projection once, then
repeats thresholds 0, 64, 256 and 1,024 for 64 cycles. The scan clock
includes task dispatch, merge and result assembly. The load clock covers
metadata, positioned reads, decoding and CRC validation. The outer wall
clock also includes process launch, allocation, output and GNU time.

Replay regenerates the source files and the result digest covering
every group in every query. It checks participant flags, task eligibility,
pair order, stage durations and RSS, then recomputes median times and
the median of paired scan-time ratios. Reported rates count logical
rows visited in memory. Neither physical disk bandwidth nor concurrent
thread execution is measured by this experiment.
