# Realistic profile

This synthetic stress profile complements the repeating arithmetic
oracle. It uses no customer data. Frequencies are design inputs and make
no claim about the prevalence of a distribution in production.

## Run and replay

Choose **Benchmarks → Run workflow → realistic** on dev. The manual
Linux job builds native release programs with a 1 MiB tracked heap limit
per program. It archives realistic.json and displays the receipt digest,
verified counts and medians. To reproduce on a clean Linux checkout with
the pinned compiler, run

```sh
export PYTHONDONTWRITEBYTECODE=1
python3 benchmarks/column.py --compiler ../crank-lang --profile realistic > /tmp/realistic.json
python3 benchmarks/realistic.py --profile realistic --engine "$(git rev-parse HEAD)" \
  --compiler "$(git -C ../crank-lang rev-parse HEAD)" --receipt /tmp/realistic.json
```

Replay regenerates the data and access models, checks hashes and sample
structure, and recomputes summaries. It cannot authenticate historical
timings. Verify the archive digest separately. The heap limit excludes the
Python oracle, stack, process runtime and OS cache. Keep this receipt
separate from the fixed-schema scan and its heap boundary control.

## Mixed columns

The [native generator](../engine/column/realistic.crk) walks four
256-row pages, then columns, then rows within a column. It uses Crank's
xoshiro256** with seed 0x4352414e4b424153. An [independent Python model](../benchmarks/realistic_model.py)
checks every emitted byte and predicts the minimum numeric block size
from the codec candidates.

| Columns | Distribution |
| --- | --- |
| 0–99 | Monotonic seconds, eight ranked country and tenant codes weighted by inverse rank, status and boolean values |
| 100–899 | Drifting floating-point bit patterns including NaN and negative zero, alternating with slowly increasing nonnegative counters |
| 900–1499 | Per-cell draws targeting 80% NULL, 15% categorical UTF-8 codes and 5% variable strings of 16 through 128 bytes with a multibyte prefix |

All numeric fields use u64 slots. The trial verifies the raw bits after
adaptive encoding and decoding. It does not evaluate floating-point SQL.
Schema 2 uses 257 little-endian u16 offsets per UTF-8 block. Each
block starts at zero and ends at the data length. The generator bounds
the block at 256 × 128 bytes. The codec rejects offsets above 65,535.
A chunk directory can locate a block but individual strings still need
boundaries. The bitmap distinguishes NULL from empty strings.

| Component | Schema 1 | Schema 2 |
| --- | ---: | ---: |
| Offsets within metadata | 4,934,400 | 1,233,600 |
| Total metadata including bitmaps and numeric size fields | 5,155,200 | 1,454,400 |
| Verification stream with raw numeric vectors | 15,181,236 | 11,480,436 |
| Packed stream including metadata | Modeled only | 7,718,204 |

The packed program emits the actual adaptive numeric words alongside
the same UTF-8 blocks. The encoded payload alone is 6,263,804 bytes.
Both streams are checked against independent hashes. Neither includes
a persisted table directory, WAL or index. Timing includes startup,
generation, round trip, validation and output. Python comparisons run
outside the timer. Old schema 1 receipts can still be replayed.

## Hot keys and uniform control

Both inputs start with 1,000 assigned rows in insertion order, then
2,000 replacement versions. The skewed schedule puts exactly 1,600
updates and 1,600 of 2,000 point reads on the newest 100 keys. Uniform
access visits each key twice per phase. Separate fixed seeds shuffle the
updates and queries. This is a two-population workload. The Zipf-style
rank weights apply only to metadata.

The [immutable index](hybrid.md#immutable-primary-index) is rebuilt in
a fresh directory on each of four alternating trials per scenario.
Compare every index byte, lookup result and FIFO hit to independent
expectations. Query time includes full source verification on open.
The OS cache is uncontrolled. These are offline process measurements.
Live CBJ2 scheduling, sparse mutations, tombstones, SQL and compaction
interference require their own evidence.


Schema 2 separates process launch and full source validation through the
ready marker, the 2,000-query batch including pipe I/O, and process exit.
The FIFO starts empty. All requested keys exist by construction. A FIFO
miss can still resolve through the index. Compare batch times separately
from hit counts and avoid inferring individual request percentiles.

## Compact metadata experiment

Receipt schema 3 adds a third stream and replays both prior schemas.
The native compact stream emits one byte per block for all valid, all
NULL or mixed values. Only mixed blocks carry a bitmap. All-NULL blocks
have no further bytes. For sparse strings, one byte per present value
stores its length. This fits the generator's 128-byte maximum. Locating
a value requires summing earlier lengths within the 256-row block.
This sequential format trades direct offset lookup for smaller metadata.

| Compact component | Bytes |
| --- | ---: |
| Mode tags | 6,000 |
| Mixed bitmaps | 76,800 |
| Non-NULL lengths | 122,558 |
| Numeric size fields | 28,800 |
| Total metadata | 234,158 |
| Encoded values | 6,263,804 |
| Total stream | 6,497,962 |

The three output programs run in all six orders. Each additional RSS
sample uses GNU time with a separately verified native process. The
reported memory includes native output generation. It excludes Python
verification and the independent offline index workload. Elapsed time
includes process I/O. It cannot establish compressed scan speed.

## Partial dictionaries for sparse strings

Select `sparse` in the Benchmarks workflow to run a separate byte
experiment on the same 1,024 rows and 1,500 columns. The native driver
builds with a 1 MiB heap limit. Numeric blocks keep their compact
encoding. Each sparse block can replace repeated strings with references
while keeping other strings literal. The dictionary is local to at most
256 values and holds at most 32 entries. A block keeps the compact format
unless the references save bytes after charging the dictionary and tags.
The existing realistic streams remain available as controls.

The [native driver](../engine/column/realistic_sparse.crk) decodes blocks
before emitting them. The [independent model](../benchmarks/realistic_sparse.py)
regenerates the entire stream and checks exact bytes at collection.
Replay verifies the receipt against that model, including payload,
metadata, fallback counts and stream digests. For a downloaded receipt,
use the revisions shown in its run summary.

```sh
python3 benchmarks/realistic_sparse.py --receipt sparse.json \
  --engine "$ENGINE_REV" --compiler "$COMPILER_REV"
```

The ratio divides logical value bytes by all stream bytes. Unique
variable strings still use literals, and numeric compression cannot
reduce that portion. This experiment measures neither persisted segment
size nor query latency. The heap cap excludes process overhead and the
Python verifier. No external compression library is required.

## Lossless per-block choice

The `choice` workflow profile keeps the same input and compares against
the sparse dictionary stream. All codecs run in pure Crank. Native
collection uses a 1 MiB heap limit, verifies restored values and compares
the entire stream against an independent Python encoder. Replay with
`benchmarks/realistic_choice.py` and the same arguments as for sparse,
using `choice.json`. This is a byte experiment independent of the
database file format.

* A Gorilla-style XOR block compares consecutive 64-bit patterns,
  including NaN payloads and signed zeros. It emits repeat bits or
  significant XOR bits with a reused or new window. A flag in a byte
  selects raw on ties or expansion. The combined fixture can also select
  density in that byte. With row count supplied externally, a float body
  including its selector is at most `8 * rows + 1` bytes. The surrounding
  stream still carries its standard null mode and byte count.
* A front-coded block retains row order. It refers to the previous
  present value, writes prefix lengths and stores literal suffixes.
  Front coding and the partial dictionary each compete with compact
  direct storage, including all lengths, the null mode and any bitmap.
  Selector bits share the existing mode byte. A chosen string block can
  never exceed its compact direct representation.
* Each block has at most 256 rows. A present string has at most 128
  bytes. These limits bound scratch space. They do not imply a limit
  on overall process RSS or a guarantee of faster scans.

## Synthetic business profile

Run `python3 benchmarks/column.py --profile realistic-business --compiler ../crank-lang`
on clean Linux checkouts, or select `realistic-business` in Benchmarks.
The existing high-entropy fixture remains a control under
`--profile realistic_sparse`. Use the same revisions when comparing runs.

The seed drives four pages of 256 rows in column order. Each numeric
page stores 256 binary64 bit patterns or unsigned integers.

| Columns | Values | Candidate encodings |
| --- | --- | --- |
| 0–99 | 20 constants, 40 jittered timestamps and 40 Zipf-distributed ranks | Density and delta |
| 100–499 | Cents and ten-thousandths | Exact rescaling and integer packing, XOR |
| 500–899 | Drifting measurements with increments of 1/4096, reanchored per page | XOR and density |
| 900–1199 | Sixteen Zipf-distributed category labels | Four-bit dictionary and front coding |
| 1200–1499 | Approximately 70% nulls and structured API paths | Front coding and small dictionaries |

The decimal candidate uses two known scales and checks bitwise reconstruction.
It implements a subset of the techniques used by ALP. Numeric fallback
adds at most one selector byte to 2,048 raw bytes. Strings keep selector
bits in their existing mode byte. Each chosen string body is bounded by
direct encoding, including null and length metadata.

The independent model checks encoded bytes and a checksum of original
and restored values for every block. The query digest hashes those
checksums in order. The numerator counts eight bytes per numeric value
and present string bytes. The headline denominator adds two modeled
length bytes per block to all encoded bodies. Diagnostic framing in the
test stream takes 40 bytes per block including length, digests and times.
It is excluded from that model. Neither number represents a database
file with indexes and durability metadata.

Four fresh processes alternate which scan runs first. Timers surround
the plain checksum or decode plus checksum on hot blocks. The report
compares medians of the summed timers and includes the highest GNU time
RSS for the native children. Output, encoding and generation are outside
scan timing. The 1 MiB allocator cap and 2.5 MiB RSS goal are separate.
Threshold misses remain visible in valid receipts. Replay verifies the
deterministic fields and recomputes metrics from recorded trials. It
cannot independently reproduce timestamps or RSS.

```sh
python3 benchmarks/realistic_business.py --receipt realistic-business.json \
  --engine "$ENGINE_REV" --compiler "$COMPILER_REV"
```

## Paired query diagnostics

The business workflow retains the checksum control. Schema 2 adds
per-codec breakdowns for the business and noisy fixtures with alternating
scan order. The noisy fixture uses the business selector on the original
inputs, so its encoded bytes can differ from the choice stream. Compare
only like predicates and data distributions. The independent model checks
the scan answers and every emitted block before timing is summarized.
Use `--require-diagnostics` on new receipts. Replay still accepts the
earlier control format when that flag is omitted.
