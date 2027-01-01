# Sparse Column directory experiment

The isolated [CSD1 codec](../engine/column/sparse.crk) represents columns
present in a single contiguous payload. Its stream reader reuses one
4,096-byte page and carries a fixed-size cursor between calls. It checks
all directory bytes even when looking up just one column. Lookup time
therefore grows with the number of present columns. An absent result
leaves NULL and default semantics to the caller.

Existing CBS1 segments, CCX1 indexes and the 1,500-column query path keep
their current formats and limits. This experiment provides metadata
encoding and validation. Integrating a variable-width payload, publishing
the directory root durably, and implementing query execution against it
remain separate work.

## Wire layout

All integers are little-endian. The caller supplies the expected width,
number of present columns, payload extent and final page checksum from
trusted metadata. Width is positive and fits in a u32. Column identifiers
are zero-based.

| Page offset | Bytes | Contents |
| ---: | ---: | --- |
| 0 | 4 | ASCII `CSD1` |
| 4 | 4 | Logical column count |
| 8 | 4 | Total present column count |
| 12 | 4 | Number of descriptors preceding this page |
| 16 | 8 | Total payload bytes |
| 24 | 8 | Previous page checksum, initially zero |
| 32 | 24 per entry | Column ID (u32), length (u32), offset (u64), payload CRC (u64) |
| End minus 8 | 8 | CRC-64/ECMA-182 over this page excluding the trailer |

Both CRC fields use the same polynomial with zero initial and final XOR.
They detect accidental corruption. A trusted publication boundary is
required to guard against replacement of a complete directory and root.

Use 169 entries per page except for the final remainder. An empty
directory has one 40-byte page. For `n` present columns the total directory
size is `24*n + 40*max(1, ceil(n/169))` bytes. A 100,000-column schema
therefore requires 24,240 bytes with 1,000 populated columns and
2,423,680 bytes with every column populated. These are serialized lengths.
The compiler's heap limit excludes stack buffers, runtime and process RSS.

IDs increase strictly across page boundaries. Each block starts exactly
where the preceding block ended, beginning at payload offset zero. Empty
blocks, overlaps, gaps and bytes after the final block are invalid. The
decoder checks lengths against the remaining extent before advancing.

## Validation

1. Call `begin` with expected dimensions and the desired ID. Use
   `page_size` to obtain the exact next page length.
2. Stage descriptors using `put_block` between the 32-byte header and
   eight-byte trailer. Call `seal_page` and retain the returned cursor.
   Publish only after all pages succeed. Discard partial output on error.
3. For reading, pass each page to `read_page`. Verify exact stream
   exhaustion and call `finish` with the expected final root. Ignore any
   provisional match on the cursor. A zero-length result means absent.
4. Read the selected payload range and call `verify_block` before using
   its contents. Other payload ranges remain unchecked during selection.

The [native fixture](../engine/column/sparse_stream.crk) takes a 32-byte
request containing mode, width, count, target (four u32 values), extent
and root (two u64 values). Mode 0 converts packed descriptors to pages.
Mode 1 consumes pages and returns the selected descriptor or 24 zero
bytes. Mode 2 additionally validates a supplied selected block of at most
4,096 bytes, reusing the page buffer. Consume stdout only on exit zero.

The [independent Python model](../benchmarks/test_sparse.py) checks exact
bytes, resealed malformed entries, reordered pages, missing columns, short
streams, offsets above 4 GiB and corrupt selected payloads. Hosted Linux
tests record directory sizes and SHA-256 values for 10, 1,500 and 100,000
logical columns with strides 100, 10 and 1. Each read starts a fresh
process. This is a correctness and size matrix, with no latency claim.
