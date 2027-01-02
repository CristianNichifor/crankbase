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
