# Experimental column codecs

The three standalone codecs operate on one column of 1–256 unsigned
64-bit values. The exported functions borrow disjoint input and output
slices. Encoders require at least one word more than the live count and
return the number of written words. Decoders take exactly that many words
and derive the live count from the destination length. A rejected request
leaves the destination intact. Each module has its own entry points and
header convention. No snapshot tag selects these modules.

| Module | Header word | Payload |
| --- | --- | --- |
| [RLE](../engine/column/rle.crk) | 1 for plain, 2 for runs | Plain values or alternating lengths and values |
| [Dictionary](../engine/column/dictionary.crk) | 0 for plain, otherwise distinct count | Plain values or a dictionary followed by eight byte indices per word |
| [Bit packing](../engine/column/bitpack.crk) | Minimum width from 0 to 64 | Concatenated low bits, first value in the low end of the first word |

RLE and dictionary choose plain on ties. Dictionary entries appear in
first-use order. The decoder rejects duplicates, unused entries,
out-of-order introductions, invalid indices and nonzero final padding.
For N values with D distinct keys, dictionary needs 1 + D + ceil(N/8)
words. A 256-value column needs at most 223 distinct keys for a saving
over tagged plain storage. The simple dictionary search is quadratic
in the worst case and bounded by one page.

Bit packing needs 1 + ceil(N × width / 64) words. Zeroes use the
width word alone. At width 64 the payload is a plain column. The decoder
checks minimal width, exact length and unused high bits. A narrow value
can span two words. Neither representation authenticates its contents.

## Adaptive block experiment

[Density](../engine/column/density.crk) provides separate freestanding
`cb_density_encode` and `cb_density_decode` exports for 1–256 unsigned
values. One pass counts maximal runs and finds the minimum and maximum.
The selector compares exact payload lengths in words before writing one
representation. Plain wins ties, followed by constant, runs, packed
unsigned values and packed deltas from a frame minimum. A zero constant
uses no payload. The codec has no null representation.

The first word is the live row count shifted left eight bits plus a tag.
The last word is the existing [layout word checksum](../engine/column/layout.crk)
over the header and payload. It detects accidental corruption and provides
no authentication. These two words add 16 bytes even on plain fallback.

| Tag | Payload | Payload words for N rows |
| --- | --- | ---: |
| 0 | All zero | 0 |
| 1–63 | Unsigned values at width W equal to the tag | ceil(N × W / 64) |
| 64 | Plain | N |
| 65 | One nonzero constant | 1 |
| 66 | Maximal length/value pairs | 2 × runs |
| 67–129 | Nonzero minimum and packed deltas at width W equal to tag minus 66 | 1 + ceil(N × W / 64) |

Allocate N + 2 output words before encoding. Pass exactly the returned
prefix to the decoder and supply N output words. Keep source and
destination disjoint. Both paths use scalar locals without page scratch
arrays or heap allocation. Caller buffers need at most 2,064 bytes for
the encoded block and 2,048 bytes for decoded values. This accounting
excludes stack frames, generated code and the measurement harness.

Before publishing values, the decoder validates the row count, checksum
and payload shape. Packed blocks require minimal widths and zero high
padding. A frame needs a zero delta and every reconstructed value must
fit in u64. Plain remains a valid choice for compressible input. The
decoder does not repeat the encoder's cost comparison.

The Linux engine workflow archives `density/trial.json`. Its independent
[Python model](../benchmarks/density.py) enumerates candidates, builds
exact words using arbitrary-precision integers and records SHA-256 over
little-endian input and expected output. The [native trial](../benchmarks/density.c)
checks every round's final encoded and decoded words against this model.
The two phases alternate order over eight rounds of 256 repeated calls
after warmup. Timers exclude model construction and result comparison.
Offline proof replay checks the candidate sizes, selected representation,
hashes and sample structure before reporting medians.

For example, the high-baseline fixture spans 256 values near the top of
u64. Its ten-bit deltas take 320 bytes plus an eight-byte minimum and
16 bytes of framing. The full-width random fixture uses 2,064 bytes
including framing. These are isolated blocks. No persisted segment tag,
journal or on-disk compatibility rule changes.

To reproduce the hosted adaptive trial with the pinned compiler, run
the following commands from the repository root.

```bash
set -euo pipefail
out=$(mktemp -d)
../crank-column/crank build engine/column/density.crk --profile freestanding --target native --release -o "$out"
clang -shared "$out/module.o" -o "$out/module.so"
python3 benchmarks/test_density.py "$out"
clang -std=c11 -O3 -Wall -Wextra -Werror -I"$out" benchmarks/density.c "$out/module.so" -o "$out/trial"
python3 benchmarks/density.py "$out/trial" > "$out/trial.json"
PYTHONPATH=benchmarks python3 -c 'import density,json,sys; print(density.render(json.load(sys.stdin)))' < "$out/trial.json"
```

## Reproduce the comparison

Use the [pinned compiler setup](column.md#reproduce-the-check) on Linux.
Run these commands from the repository root in Bash.

```bash
set -euo pipefail
out=$(mktemp -d)
for codec in rle dictionary bitpack; do
  ../crank-column/crank build "engine/column/$codec.crk" --profile freestanding --target native --release -o "$out/$codec"
  clang -shared "$out/$codec/module.o" -o "$out/$codec/module.so"
  python3 "benchmarks/test_$codec.py" "$out/$codec" > "$out/$codec/sizes.json"
done
clang -std=c11 -O3 -Wall -Wextra -Werror -I"$out" benchmarks/codecs.c \
  "$out"/{rle,dictionary,bitpack}/module.so -o "$out/codecs"
"$out/codecs" > "$out/codecs.csv"
```

The Python models check encoding and decoding independently. Their JSON
files describe their own test corpora. For comparison across codecs use
the single [C trial](../benchmarks/codecs.c) and its CSV. Each distribution
uses the same 256 live words across all four variants. Plain uses the
RLE decoder with its plain tag. The byte counts include headers, tables,
indices and padding. Logical raw size is 2,048 bytes.

The driver verifies a warmup, then rotates the starting position over
eight rounds. Each sample times 256 decodes including validation with a
monotonic clock and compares the final output to the source after timing.
This measures repeated in-memory decoding. Encoding, persistence, I/O
and whole-query performance require separate measurements.

## Local size check

The pinned compiler and Crank dev at `4c2ab07` produced these same
encoded lengths on the C trial. All entries are bytes for one column.

| Distribution | Tagged plain | RLE | Dictionary | Packed |
| --- | ---: | ---: | ---: | ---: |
| Zero | 2,056 | 24 | 272 | 8 |
| Clustered | 2,056 | 264 | 392 | 136 |
| Skewed | 2,056 | 520 | 400 | 2,056 |
| Alternating | 2,056 | 2,056 | 280 | 40 |
| Random 10-bit | 2,056 | 2,056 | 2,056 | 328 |
| Random 64-bit | 2,056 | 2,056 | 2,056 | 2,056 |

Rare large values forced the skewed sample to width 64. Its repeated
zeroes still allowed the dictionary to save space. All three variants
expanded the random 64-bit sample by one header word relative to raw
storage. Keep each experiment isolated until measurements include the
cost of choosing an encoding, writing, validating and reopening it.

## Exact decimal float experiment

The [decimal codec](../engine/column/decimal_float.crk) operates on
1–256 f64 bit patterns. The tool reads E or D followed by little-endian
u64 words. This is an experimental block representation with its own
magic and checksum. It makes no claim of ALP format compatibility.

For each power of ten from 0 through 6, the encoder checks whether
scaling produces an integer in the exact range and whether dividing
that integer by the same factor restores every original bit. It packs
signed values using zigzag and the adaptive integer codec. An exception
bitmap selects original words for negative zero, infinities, NaNs and
anything that failed exact reconstruction. Raw wins when the shorter
payload would fail to pay for the scale, bitmap, exceptions and other
headers. Decoding validates the canonical choice before publishing.
The independent native model checks encoded bytes and restored bits.

## Work remaining before automatic selection

1. Measure the [integer predicates](integer-scan.md) and
   [cold column control](cold-columns.md) separately from the mixed
   stream. Track total encoded bytes including offsets and validity,
   point reads, scans and peak process memory. Prefer direct filtering
   only where the measured workload benefits. Keep a plain fallback.
2. Compare shared dictionaries with page-local dictionaries on the
   same small flushes. Require immutable dictionary identities, bounded
   caches, generation pinning and recovery tests before cross-file reuse.
3. For substring predicates over symbol tables, verify matches against
   decoded values, including matches crossing symbol boundaries. Searching
   encoded bytes alone can miss matches and produce false positives.
4. Gate optional cold compression on the complete shuffle, frame, read,
   inverse and predicate cost. Keep the engine free of third-party runtime
   dependencies. Qualify any native adapter separately.

## Sharing a supplied dictionary

The [CSD1 prototype](../engine/column/shared_dictionary.crk) binds
each page to table, column, generation and dictionary checksum.
The caller supplies immutable bytes containing up to 256 unique
entries. The encoder rejects a missing value so the caller can
fall back to a page-local encoding. Each operation validates the
dictionary and builds a bounded lookup table. Equality visits codes
directly. A checksum detects accidental corruption and conveys no
authority to use another tenant's dictionary.

The native fixture alternates two 80-byte values in 256-row pages.
A shared dictionary takes 168 bytes and each page adds 110 bytes,
including identity, bitmap and checksum. A local dictionary with
bitmap takes 232 bytes per page. Sharing loses for one page and wins
for two in this fixture. A separate case with unused global entries
favors local dictionaries. These are codec bytes only. No MANIFEST
publication, dictionary file or reclamation policy is implemented.

## Substring symbols

The [symbol experiment](../engine/column/symbol_table.crk) accepts
one byte string and a caller-supplied dictionary with up to 254
distinct symbols of two through eight bytes. Longest match wins.
IDs start at zero. Code 254 is reserved and 255 escapes the next
literal byte. A value can expand to twice its original size, so a
storage decision would have to compare both the encoded length
and the amortized dictionary cost with plain bytes.

A search consumes decoded bytes incrementally with a bounded
prefix table for needles up to 256 bytes. A match can begin within
a symbol and end inside another one. The reader still checks the
remaining codes and canonical token boundaries before returning
success. Semantics are binary substring containment. SQL pattern
matching, dictionary training and FSST interchange remain open.

## Predicates on business blocks

[Business predicates](../engine/column/business_predicate.crk) evaluate
string comparisons once per dictionary entry and test packed four-bit
IDs in row order. A null has no ID. Even a negative comparison excludes
it. Front-coded values use caller scratch and a validated decode.
Scaled decimals support an exact lower bound on the represented numeric
values. Other numeric modes signal the caller to decode. The
[mask tests](../benchmarks/test_business_predicate.py) compare individual
rows including nulls, boundary values and malformed streams. These are
codec-level checks. SQL and end-to-end speed require separate evidence.
