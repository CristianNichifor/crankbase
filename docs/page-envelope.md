# Experimental CBPE page envelope

[The pure Crank module](../engine/hybrid/page_envelope.crk) exercises a
candidate version 1 for dense, non-null unsigned 64-bit cells. Existing
stores keep their current formats. No writer publishes CBPE by default.
The version number selects this experiment and carries no compatibility
promise.

## Wire layout

Store every integer in little-endian order. Begin the page at a multiple
of 16 bytes within its file. The 64-byte header and padded body preserve
that alignment for consecutive pages. Callers must align the initial file
offset and any buffers used for aligned loads. Individual values have
eight-byte spacing.

| Byte offset | Width | Meaning |
| --- | --- | --- |
| 0 | 4 | ASCII `CBPE` |
| 4 | 2 | Version 1 |
| 6 | 1 | Kind 1 for row-major, 2 for column-major |
| 7 | 1 | Flags, zero |
| 8 | 4 | Header length, 64 |
| 12 | 4 | Cell bytes, exactly rows × columns × 8 |
| 16 | 8 | Nonzero table ID |
| 24 | 8 | Nonzero schema revision |
| 32 | 8 | Schema fingerprint supplied by the catalog |
| 40 | 8 | Nonzero page ID |
| 48 | 4 | Rows, 1 through 256 |
| 52 | 4 | Columns, 1 through 1,500 |
| 56 | 4 | CRC32C over the entire body including padding |
| 60 | 4 | CRC32C over header bytes 0 through 59 |

The body has no gaps between cells. Append eight zero bytes for odd cell
counts. Both CRCs use reflected Castagnoli with initial and final XOR
`0xffffffff`. They detect accidental corruption. Authentication and
encryption remain separate work.

## Reader and writer contract

Provide the expected table, revision, fingerprint and page ID from a pinned
catalog and page directory. Read 64 bytes, call `inspect`, then use
`page_size` on its result to bound the complete frame to 3,072,064 bytes.
A valid header says nothing about the integrity of the remaining bytes.
Use `validate` before consuming a body or call `decode`, which validates
the whole frame before writing any cells. Supply exactly one frame.
Both `encode` and `decode` take caller-owned, exact-length buffers and
use logical row order for cells. The long CRC path also uses an 8 KiB table.

The schema fingerprint is an opaque binding. Catalog lookup, migration,
nullable and variable-width data, compression, and durable publication are
outside this module. Readers reject unknown versions and flags. Before
adoption, exercise old and new readers with retained files, define migration
and rollback rules and test publication across crashes.

Run `crank test engine/hybrid/page_envelope.crk --backend all --steps 50000000`
to check both layouts, packed golden vectors, size bounds, truncation,
single-byte damage and malformed pages with recomputed checksums.
