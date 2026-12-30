# Benchmark the Column MVP

Use a Linux x86-64 host with Git, Python 3.14, Clang 22, GNU time and a
local filesystem supporting file and directory sync. The benchmark builds
the Crank engine and creates a temporary store. Keep the report outside the
checkout so the revision check can identify a clean tree.

```sh
git clone https://github.com/CristianNichifor/crank-lang.git ../crank-column
git -C ../crank-column checkout --detach 6057e1315eb661cef838f783994c6f9b3f2bf5d3
python3 benchmarks/mvp.py --compiler ../crank-column --profile smoke > /tmp/column-smoke.json
```

The smoke profile loads 256 rows then appends one. Hosted CI runs the same
command with `--profile chunk` for 65,536 plus one. The chunk trial needs
about 1.6 GB of temporary space for input and segments, plus build products.
Use a scratch directory with sufficient free space via `TMPDIR`. Keep the
100-million-row generated experiment separate.

## What the command verifies

1. Generate two deterministic batches of 1,500 u64 columns. Load the first
   into an empty directory with the [bulk writer](storage.md#bulk-append).
2. Open fresh readers for the checksum and selected sums of columns 0, 1
   and 1499. Check exact stdout against independent Python calculations.
3. Start another reader. A Linux test link pauses its first file read after
   the manifest opens. Publish batch two and discard the acknowledgement.
   Resume the paused reader and require the complete first generation.
4. Reopen and verify the combined snapshot before retrying the identical
   batch. Require generation 2 and the same manifest inode and bytes. Check
   the combined snapshot again in four fresh processes.
5. Check columns 0, 1 and 1499 on a separate page where all keys equal 256
   and other cells hold the maximum u64. Any disagreement fails the run.

| Profile | Final rows | Chunks | Pages | Matches | Total | Weighted sum |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Smoke | 257 | 1 | 2 | 75 | 197,141,674 | 43,043,029,542 |
| Chunk | 65,537 | 2 | 257 | 16,385 | 50,283,259,050 | 9,403,402,473,070 |

## Reading the evidence

The JSON contains host and compiler details, flags, input formula, manifest
digests, physical sizes, exact answers and raw elapsed nanoseconds. The
loader has an 8 MiB live heap cap and the reader 4 MiB. Peak RSS includes
the rest of each process. GNU time reports filesystem inputs and outputs
from the operating system. They do not measure device bytes. Snapshot size
includes headers, the manifest and padded tails.

Each interval includes process startup and exit. Load times include sync.
The current loader validates all existing segments before append and retry.
Read times include opening and validating all files, even for projections.
The paused reader is a correctness probe outside the reader timings.
Cache state is uncontrolled. These are single-run observations. Consult
the [separate stage samples](column.md#prebuilt-page-runner) for warm
in-memory scans. Do not infer a storage speedup from logical skips.

CI also runs the [recovery sweep](storage.md#bulk-append). It tests process
interruption and injected failures on Linux. It does not qualify hardware
power-loss behavior. The format is experimental and the store assumes
exclusive control of its directory. No network service is involved.

[The M3 recovery run](https://github.com/CristianNichifor/crankbase/actions/runs/52772115649)
at engine `018f56c` and compiler `6057e13` passed 41 injected cases for
first publication and 41 for append. The writer also preserved the previous
snapshot when its two page buffers exceeded a 4 MiB heap cap. The workflow
repeats these checks on the same revision as the end-to-end report.
