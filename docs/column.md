# CrankBase-Col scalar scan

[Experimental paged sparse directory](sparse.md)

The hosted [entry point](../engine/column/main.crk) generates a deterministic
table one page at a time. It takes one decimal count from 1 through 100000000
followed by LF and EOF, or the exact preset `scale-sim` followed by LF and EOF.
It rejects leading zeros, signs and extra bytes before
allocating the page. Errors return status 1 with empty stdout.

See [authorized SQL execution](sql-execution.md) for the read-only indexed snapshot fixture.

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
tests on the interpreter, native, Clang Wasm and Direct Wasm. See [generated receipts](streaming.md) for
manual hosted scale profiles and paired C and Rust observations.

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

[cb_scan and cb_project](../engine/column/freestanding.crk) borrow five disjoint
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
samples. These whole-process samples do not measure instruction counts, isolated
kernel time or storage throughput. Logical bytes describe the generated table.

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
The read-only object excludes the page builder.
The builder has no file access or publication protocol.

## Scalar baseline

[Hosted run 52766382831](https://github.com/CristianNichifor/crankbase/actions/runs/52766382831)
checked engine `09884d1` with compiler `6057e13`. The [raw report](evidence/column-09884d1.json)
records 257 pages in two chunks, 16,385 matches, total 50,283,259,050 and
weighted sum 9,403,402,473,070 for 65,537 rows. The process reached
4,612 KiB RSS on that runner. This check covered generated data and preceded
the separate page builder.

## Verified zone maps

[The filtered projection](../engine/column/zones.crk) sums one column on
matching rows only. Its `cb_filtered` export returns four u64 values in order,
the match count, unweighted sum, logical key reads and logical value reads.
The caller selects scalar or verified mode. The checksum operations still
process all live values in the requested columns.

Crank callers can verify once with `verify_page` and reuse the resulting
borrow with `query` for several columns. The minimum and maximum come from
the live keys. The compiler rejects changes to the private fields and mutation
of borrowed storage before the final query. Foreign callers get fresh bounds
on each verified call and must keep the input immutable throughout the call.

For R rows, M matches and Q projections over a shared borrow, the loops
perform the following logical reads, including verification.

| Strategy | Key reads | Value reads | Value reads skipped |
| --- | ---: | ---: | ---: |
| Scalar | Q × R | Q × M | Q × (R − M) |
| Minimum ≥ 256 | R | 0 | Q × R |
| Maximum < 256 | R | Q × R | 0 |
| Mixed bounds | R + Q × R | Q × M | Q × (R − M) |

These counts track roles even when projecting the key. A mixed page costs
one extra key pass and a single projection never reduces key reads compared
with scalar filtering. No timing advantage has been established.
The [native tests](../benchmarks/test_pages.py) check both modes against
the row model, including stale padding and overflow.

## Artifact evidence

The [scalar build](https://github.com/CristianNichifor/crankbase/actions/runs/52766382831)
and [tiled build](https://github.com/CristianNichifor/crankbase/actions/runs/52766787470)
reported the following raw sizes in bytes at the same compiler pin.

| Entry | Native object | Clang Wasm | Direct Wasm |
| --- | ---: | ---: | ---: |
| Reader at 09884d1 | 2712 | 5006 | 3069 |
| Reader at df4f778 | 2712 | 5006 | 3069 |
| Builder at df4f778 | 2168 | 3428 | 978 |

These measurements precede the filtered export. Equal sizes alone do not
establish identical machine code.

## Two-lane trial

[The isolated trial](../engine/column/vector.crk) exports a scalar comparator
and an explicit two-lane u64 filter. Its mask skips the contribution of
unselected cells. Both projected cells are loaded for each full pair.
Unsigned lane wrap, horizontal reduction and the odd tail each have a separate
overflow check. The production reader imports neither trial export.

Run `bash benchmarks/vector.sh ../crank-column /tmp/column-trial` with a
fresh output path on Linux. The pinned compiler keeps scalar lowering for
freestanding targets. The script tests that object and the hosted native
SIMD build against Python before timing only the hosted build. Inspect
`disassembly.txt` for packed operations in the actual loop.

[The driver](../benchmarks/vector.c) builds a two-column page outside
the timed region. It uses 255 and 256 live rows and five cutoffs on a
deterministic permutation of the lane indices. Each variant warms up for
100 calls. Six pairs alternate the starting variant. Each CSV sample covers
10,000 calls including the C boundary, validation and output stores. The
page stays warm. The report includes host and build information. Runner
contention and CPU frequency are uncontrolled. Elapsed time is descriptive,
with no pass threshold. Instruction counts remain unmeasured.

## Run-length trial

The [single-column codec](../engine/column/rle.crk) operates on 1–256 live
u64 cells with separate caller-owned input and output buffers. This is a
temporary in-memory experiment. Encoded lengths count words including a
leading tag. Tag 1 carries plain values. Tag 2 carries maximal pairs of run
length and value. The encoder uses tag 2 only if twice the number of runs
is strictly less than the row count. The required output capacity is the
input length plus one word, at most 2,056 bytes.

The decoder takes the live count from the destination length. It accepts
plain input even for repeated values. For runs it validates the complete
shape, rejects zero or excessive counts, checks that adjacent values differ
and requires an exact total before writing. Unknown tags fail. Padding is
outside the slices. No code path accepts external files.

CI checks the native exports against [a Python model](../benchmarks/test_rle.py)
and records sizes including the tag. A separate [warm decode trial](../benchmarks/rle.c)
compares tagged plain input with the encoder's choice for constant, clustered,
skewed, alternating and pseudorandom columns. Each sample covers 10,000 calls
after a 100-call warmup. Six pairs alternate order. The driver validates every
sample's final output outside the timed interval. Encoding and page generation
are excluded. When the encoder chooses plain, both sides exercise the same
layout. No codec is enabled in the reader.

## Trial decision at a811332

Keep the scalar filter. On [hosted run 52767707981](https://github.com/CristianNichifor/crankbase/actions/runs/52767707981)
the two-lane loop contained an x86 `paddq` and took longer in all 60 pairs.
The table reports the median of six paired vector/scalar elapsed-time ratios
per condition, computed from the [120 raw samples](evidence/vector-a811332.csv).
A ratio above one means the vector variant took longer.

| Live rows | Cutoff 0 | 64 | 128 | 192 | 256 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 255 | 5.053 | 3.453 | 3.357 | 2.604 | 2.751 |
| 256 | 5.089 | 3.424 | 3.373 | 2.655 | 2.767 |

The runner reported an Intel Xeon 6975P-C, Linux 7.0.0-1018-aws x86_64,
Clang 22.1.8 and compiler `6057e1315eb661cef838f783994c6f9b3f2bf5d3`.
Both functions came from the same shared object built with
`--target native --release --native-simd --native-artifact shared`.
The two-column input used 4,096 bytes. The sample range across all pairs
was 2.579–5.456. This single hosted experiment does not isolate the cost of
mask extraction, checked arithmetic or extra loads. It gives no reason to
expand vector width or change the reader.

[Run 52769539874](https://github.com/CristianNichifor/crankbase/actions/runs/52769539874)
at engine `287b7a5` and compiler `6057e13` recorded [encoded sizes](evidence/rle-287b7a5.json)
and [raw paired decode times](evidence/decode-287b7a5.csv). With 256 rows,
a constant column took 24 bytes and runs of eight took 520 bytes. Runs of
two tied at 2,056 bytes including the tag and used plain encoding. These
fixtures establish the fallback rule. Real column distributions and sustained
decode costs still need evaluation.

## Prebuilt page runner

[The hosted runner](../engine/column/prebuilt.crk) reads a single experimental
binary request from stdin. The 12-byte header contains ASCII `CBQ1`, a
little-endian u32 row count (1–100,000,000), a u16 width (1–1,500) and a
u16 projection. All multibyte fields and cells are little-endian. Supply
exactly ceil(rows / 256) pages of width × 256 u64 cells, with complete
strides even on a short final page. The runner decodes 4 KiB blocks into a
single reusable page. Truncation, trailing bytes, malformed dimensions or
aggregate overflow return status 1 without a partial result.

Projection 65535 returns the seven checksum fields described above. For a
zero-based column index, the six decimal lines give rows, matches, the checked
sum of matching values, key reads, value reads and distinct skipped live cells.
Projecting column zero counts selected keys again as values. Logical skips
apply to the scan only. The runner still reads and decodes the whole stream.

```sh
out=$(mktemp -d)
../crank-column/crank build engine/column/prebuilt.crk --target native --release --memory-limit 3072000 -o "$out/query"
python3 benchmarks/test_query.py "$out/query/program"
```

The [stage driver](../benchmarks/stages.c) uses preallocated buffers and
records six rounds after one warmup for each of 255 and 256 rows. CI saves
`query/stages.csv`. Generation, tiled transpose and checksum each run once
per sample. Divide the projected sum interval by its filter call count.
Logical reads and skips are per query. Row verification and physical layout
checks run outside the timed intervals. No disk reads enter these timings.

[Run 52770860895](https://github.com/CristianNichifor/crankbase/actions/runs/52770860895)
recorded [the separate stage samples](evidence/stages-8455dbf.csv) for
`8455dbf` at compiler `6057e13`. For 256 rows the last-column filter made
331 logical reads and skipped 383,669 live cells. The checksum made 384,256
reads including its predicate pass. The two queries return different results.
