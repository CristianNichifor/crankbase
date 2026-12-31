# Experimental column codecs

These freestanding modules operate on one column of 1–256 unsigned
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
