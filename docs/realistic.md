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
