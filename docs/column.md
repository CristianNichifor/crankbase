# CrankBase-Col scalar scan

The hosted [entry point](../engine/column/main.crk) generates a deterministic
table one page at a time. It takes one decimal count from 1 through 100000000
followed by LF and EOF. It rejects leading zeros, signs and extra bytes before
allocating the page. Errors return status 1 with empty stdout.

## Reproduce the check

Use Linux with Git, Python 3.14, Clang 22 on PATH and GNU time. From the
CrankBase root, use a separate checkout for the compiler.

```sh
git clone https://github.com/CristianNichifor/crank-lang.git ../crank-column
git -C ../crank-column checkout --detach 6057e1315eb661cef838f783994c6f9b3f2bf5d3
python3 -m unittest discover -s benchmarks
python3 benchmarks/column.py --compiler ../crank-column --profile smoke
```

Smoke compares the release executable with an [independent row model](../benchmarks/oracle.py)
on 1, 255, 256 and 257 rows. Hosted CI adds 65,537 rows and runs inline
tests on the interpreter, native, Clang Wasm and Direct Wasm. Reserve the
100-million-row profile for manual hosted dispatch.

## Data and results

Cell (r, c) is (17r + 31c + 7) modulo 1024, starting at zero. Select a row
when column zero is below 256. The seven decimal output lines give rows,
columns, logical chunks, pages, selected rows, the sum of all cells and
the sum of selected cells multiplied by their one-based column numbers.
For 257 rows the expected values are 257, 1500, 1, 2, 75, 197141674 and
43043029542. Even with every row selected and every cell at 1023 the
maximum requested count gives a weighted sum below 2^64.

[The kernel](../engine/column/pax.crk) borrows a slice. Cell (lane, column)
is at column × 256 + lane. A nonempty page has 1–1500 complete strides and
1–256 live rows. Empty input requires both lengths to be zero. The harness
requires all 1500 columns and reuses a single 384000-cell page across
65,536-row chunk boundaries. Dead lanes can contain old values. The heap
limit covers exactly 3,072,000 bytes of page data. The selection mask and
scalar state are local to the call. Peak process RSS is recorded separately.

[Freestanding exports](../engine/column/freestanding.crk) borrow five disjoint
output slots for rows, columns aggregated, matches, total and weighted sum.
A projection reads the predicate and one requested column, retaining its
original weight. On invalid dimensions, invalid projection, wrong output
length or overflow the output stays untouched. These are experimental
in-memory interfaces. There is no disk format.

## Measurement boundaries

The JSON report records build revisions, flags, binary size and digest,
host details, raw output fields and peak RSS. Supply a second CrankBase
checkout with `--baseline PATH` to alternate verified whole-process timings
after correctness checks. Each sample includes startup, generation, filtering,
aggregation and output. Record cache state and machine load when comparing
samples. Instruction counts, isolated kernel timing and storage throughput
remain unmeasured. Logical bytes describe the generated table.

## Building pages

The separate [page builder](../engine/column/pack.crk) accepts a packed row-major
slice and a disjoint mutable PAX destination. Both slices must have their exact
lengths, rows × columns and 256 × columns. An empty call requires zero dimensions
and empty slices. The implementation checks dimensions before multiplying and
leaves the destination untouched on failure. At maximum size the two caller
buffers occupy 6,144,000 bytes together. The experimental 8 × 8 tile needs
no additional page. The generator in the hosted harness still writes PAX directly.

CI links the native objects individually and loads their compiler-generated
Python bindings. [The seeded test](../benchmarks/test_pages.py) checks every
coordinate and unused lane before asking the reader for a checksum or projection.
This catches matching layout errors that could cancel in a round trip.
The read-only object exports only the two scan operations and error metadata.
The builder has no file access or publication protocol.

## Scalar baseline

[Hosted run 52766382831](https://github.com/CristianNichifor/crankbase/actions/runs/52766382831)
checked engine `09884d1` with compiler `6057e13`. The [raw report](evidence/column-09884d1.json)
records 257 pages in two chunks, 16,385 matches, total 50,283,259,050 and
weighted sum 9,403,402,473,070 for 65,537 rows. The process reached
4,612 KiB RSS on that runner. This check covered generated data and preceded
the separate page builder.
