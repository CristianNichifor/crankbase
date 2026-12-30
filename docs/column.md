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
