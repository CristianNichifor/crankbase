# Typed catalog and value validation

The [catalog tool](../engine/column/catalog_tool.crk) persists one table
schema in a dedicated fixture directory. Each invocation opens a fresh
process and consumes one request on stdin. The schema survives restarts.
The values command validates and discards blocks. The separate typed page
tool stores one immutable page tied to this exact schema. The normal PAX, Hybrid and SQL
paths still use the fixed unsigned schema. The separate multi-page store supports filtered totals. Online DDL,
migration and SQL over typed columns remain open.

## Revision and failure semantics

* Send `put` followed by a newline and a complete revision 1 to create
  CATALOG. Send `add` followed by a newline and the full next revision
  to append columns. Existing column names, IDs, order, types and
  nullability must remain unchanged, as must table identity and name.
  Gaps, wraparound, empty changes and a conflicting same revision fail.
* Send `show` followed by a newline to read the exact checked snapshot.
  The reader uses a single descriptor. The writer validates the current
  file under CATALOG.LOCK. Only a missing CATALOG permits creation.
* Publication requires directory sync support. The writer syncs a
  sibling temporary file and renames it through Crank's replace_file,
  then requires a successful directory sync before answering success.
  An error after rename leaves an uncertain outcome. Reopen and retry
  the exact command. An identical current revision forces a directory
  sync without rewriting the file. The tool has no past-revision log.
* A killed writer can leave CATALOG.LOCK behind. A supervisor must
  establish that the writer is gone before removing its marker. Readers
  may still open the last visible complete snapshot. The fault tests
  simulate that intervention. Process death tests do not simulate loss
  of device power.

## Experimental bytes

All integers are little endian. The [codec](../engine/column/catalog.crk)
stores five ASCII bytes CBCAT, a u16 version of 1, a zero reserved byte,
u64 revision, u64 table ID, table name and u8 column count. Each of the
1 through 64 columns stores a u64 ID, u8 type (1 unsigned 64-bit, 2 UTF-8,
3 bytes), u8 nullability (0 or 1) and name. Each name has a one-byte
length and 1 through 63 UTF-8 bytes with no NUL. Compare names by bytes.
Column IDs and names are unique within the table. IDs and revisions start
above zero. A trailing u64 FNV-1a checksum covers the preceding bytes.
This detects accidental changes and provides no authentication.

A `values` command followed by a newline carries four u64 words for
table ID, exact revision, column ID and row count. The column type and
nullability come from the reopened schema. The [validator](../engine/column/catalog_values.crk)
accepts a bitmap with a low bit first for the first row, one set bit per
NULL and zero unused bits. The tool accepts 1 through 256 rows.

* Unsigned values use one u64 per row with zero in a NULL slot.
* Variable values use a u64 offset array of length rows + 1 and at most
  65,535 payload bytes. Offsets start at zero, never decrease and end at
  the payload length. A NULL consumes no bytes. An empty non-NULL value
  has the same adjacent offsets and a clear bitmap bit. Validate each
  UTF-8 value separately so a scalar cannot straddle two rows.

## Reproduce the checks

On Linux with the pinned compiler and Clang, run
`python3 benchmarks/test_catalog.py ../crank-lang engine/column/catalog_tool.crk`.
The [native harness](../benchmarks/test_catalog.py) assembles its own
schema bytes, reopens them through the tool and exercises injected sync
and rename errors and process death on both sides of rename. The engine
test summary reports this group separately. Its fault cases are outside
the trace-based fault total.

## Immutable typed page

The experimental [typed page tool](../engine/column/typed_page.crk)
runs in the same fixture directory as CATALOG. It accepts one command per
process, terminated by a newline and followed by the binary request.

* `put` takes one little-endian u64 length followed by a values payload
  per column, in schema order. All columns have the same 1–256 rows.
* `get` returns the identical framed stream. `col` plus a little-endian
  u64 column ID returns that single unframed payload. Both reads check
  and decode the entire page before writing any output.

PAGE contains CBTP0001, table ID, revision, checksum of the exact CATALOG
bytes, column count and row count. The numeric fields are little-endian
u64. Each length-prefixed block retains the 32-byte identity and bitmap.
Unsigned columns use canonical [adaptive words](codecs.md). UTF-8 and
binary blocks store 16-bit offsets and the original data. A final u64
FNV-1a checksum covers the preceding bytes. The independent Python model
checks the complete encoded page.

Publication takes CATALOG.LOCK, validates the reopened schema, replaces
PAGE atomically and syncs its directory. Once PAGE exists, conflicting
puts and schema changes fail. An identical retry checks every byte and
syncs the directory again. Reads require no lock. After process death,
confirm that the writer has exited before clearing a stale marker.

The native tests use a 16 MiB tracked heap ceiling. Two bounded buffers
allow 64 binary columns of up to 65,535 bytes each plus their offsets.
This fixture has a different memory budget from the generated scan.
The publication cases inject a rename error and kill the process on
either side of rename. They do not simulate device power loss.

## Range masks over stored unsigned values

Send `range` followed by a newline and three little-endian u64 words
for column ID, inclusive lower bound and inclusive upper bound.
The 40-byte response holds a u64 match count and four u64 mask words.
Bit zero of the first word is row zero. NULL never matches. A reversed
range returns no matches after validation.

The [predicate](../engine/column/density_filter.crk) visits numeric
blocks in their encoded form. It tracks minimum, maximum and run count
to enforce the encoder's canonical choice. No full vector of decoded
integers is needed. Failure leaves the caller's mask unchanged. The
page reader still reads and checks every block, including unrequested
columns. The range command allocates the encoded page buffer and a
fixed-size request. Normal put, get and col retain their original
buffers. No latency or throughput qualification is implied.

## Optional dictionary pages

Use `dict` in place of `put` to publish CBTP0002. The original put path
still writes CBTP0001. Numeric blocks keep their encoding. Each variable
block carries a mode byte after its null bitmap. Mode zero stores direct
u16 offsets and values. Mode one stores a little-endian u16 entry count,
count + 1 little-endian u16 offsets, first-occurrence dictionary bytes
and least-significant-bit-first packed indices for non-null rows. A single
entry needs no index bits. The dictionary must save bytes including its
offset table. Ties use direct mode. Dictionaries belong to one page and
one column, with no external state required to reopen the file.

Send `eq` and a newline, the little-endian u64 column ID and the raw
needle through EOF. The result uses the same count and mask layout as
range. NULL and empty strings are distinct. Comparison is byte exact
and UTF-8 fields require valid text. Both page versions remain readable.
Dictionary matching checks the entry and scans codes without expanding
all strings. Validation still covers the full page. These bounds and
integrity checks do not establish a speedup or a compression ratio on
other workloads.

## Optional monotone delta pages

Use `pack` and a newline with the same input as `put` to publish
CBTP0003. Variable blocks use the CBTP0002 rules. Each numeric block
adds a mode byte after its null bitmap. Mode zero keeps the adaptive
integer encoding. Mode one stores the [adjacent deltas](integer-scan.md)
when all rows are present, values are nondecreasing and the complete
delta block takes strictly fewer words. Equal neighbors are legal.
A tie, any NULL or a decrease selects mode zero.

Range evaluation checks the choice while scanning. For a density
block, the reader tracks order and maximum adjacent difference.
For a delta block it tracks extrema and run count to compute the
canonical density size. A mismatched mode fails before returning any
row mask. Other operations may reconstruct a bounded column. All
versions retain whole-page verification and immutable retry semantics.
Old readers require their original page versions.

## Multiple immutable pages

The opt-in [typed store](../engine/column/typed_store.crk) serializes
append and schema changes under CATALOG.LOCK. After syncing PAGE.n it
publishes PAGES with catalog identity and revision, per-page lengths,
row counts and checksums. A failed publication can leave an unreferenced
page. Only the manifest defines the visible prefix. Once published, it
prevents changing that catalog. A reader pins the manifest in memory and
expects the referenced files to remain immutable.

The [tests](../benchmarks/test_typed_store.py) check replay of identical
appends, conflicting retries, missing indexes, projections and crashes at
manifest replacement. The 1,024-page bound includes partial pages.
The original commands validate the published prefix. Appending takes time
proportional to the stored data and projections require a second pass.
This fixture does not yet serve SQL.

## Filtered totals

The typed store accepts `sum` followed by a newline and four little-endian
u64 fields giving the predicate column ID, inclusive low and high bounds
and measure column ID. The reply contains four u64 words giving matched
rows, non-null measures, sum low and sum high. Zero non-null measures
means the SQL-style sum is NULL. The [checks](../benchmarks/test_typed_aggregate.py)
cover nulls and carry across pages. This command is a local storage
interface. It does not expose a SQL server.

## Optional numeric zone maps

Use `zwrite` with the same request as `append` to create a CBTS0002
manifest. Both commands preserve zone maps on later appends and retries.
A store started with `append` keeps its CBTS0001 manifest and rejects
`zwrite`. Page files stay byte-identical CBTP0003. The manifest publishes
the page and its statistics in the same rename.

Each CBTS0002 entry extends the 24 bytes of page length, row count and
page checksum with three little-endian u64 words per unsigned column in
catalog order. These hold the minimum and maximum across non-null values
and the NULL count. An all-null column has both bounds set to zero.
The entry ends with a u64 FNV-1a checksum over its preceding bytes,
seeded with the standard offset basis XOR the zero-based page index.
The outer manifest checksum covers all entries and their checksums.
The largest manifest buffer holds 1,605,688 bytes at 64 numeric columns
and 1,024 pages. Recomputing statistics uses one 2,112-byte numeric
block at a time. The native fixture retains its 16 MiB heap limit.

Send `agg` with the same four words as `sum`. The first four reply words
match `sum`. The next four report pages read, pages skipped, encoded page
bytes read and encoded page bytes skipped. These exclude CATALOG and
PAGES and describe file lengths, independent of OS caching. CBTS0001
falls back to reading every page.

The reader checks the manifest, entry seals, row totals, numeric types
and zone shapes. It can skip opening a page when the predicate range
is reversed, disjoint or the predicate column is all NULL. It fully
validates each candidate page and recomputes its zones before returning
any output. Gaps within a min/max range can still yield no matches.

Use `sum` or `info` to check the whole snapshot. A skipped file may be
missing or corrupt without an `agg` error. Pruning assumes a trusted
writer and immutable files. The checksums detect accidental damage.
Someone who can rewrite and reseal a plausible zone can cause false
exclusions. The [aggregate tests](../benchmarks/test_typed_aggregate.py)
check the manifest bytes, parity with Python integers, skipped files
and malformed statistics. The [publication tests](../benchmarks/test_typed_store.py)
kill the writer on either side of the manifest rename.

## Reopened typed predicate comparison

The hosted [comparison](../benchmarks/typed_predicates.py) writes a
four-column CBTP0003 page through the native publisher. An independent
Python encoder checks every persisted byte. Fresh processes reopen the
same page for four alternating pairs of direct and full-decode trials per
predicate. Each trial runs four queries 128 times on resident bytes.

| Column | Encoded form | Checks |
| --- | --- | --- |
| Account | Two-bit deltas | Four inclusive ranges over increasing values |
| Label | UTF-8 dictionary | Empty, two present and one absent string, excluding NULL |
| Score | Ten-bit unsigned words | Four inclusive ranges including zero with NULL placeholders |
| Payload | Direct bytes | A sibling column that both paths must validate |

The direct path calls the existing checked range or equality operator.
The baseline calls the full checked unpacker on all four columns and then
filters the materialized values. Each path validates the page checksum,
catalog identity, every column extent, and canonical encodings on every
query. Each returns a count and a 256-bit mask. Python checks every reply
against the original logical rows. Separate correctness cases cover a
65-row tail, truncation, damaged checksums and resealed invalid blocks.
Both paths must reject damage without output, including in another column.

The receipt in `typed-predicates.json` records process order, elapsed
nanoseconds, binary and page digests, and result digests. The summary
divides median full-decode time by median direct time for equal work.
The clock covers validation, execution and assembling replies. It excludes
process startup, allocation, file access and stdout. These numbers apply
to the four-column in-memory query after reopening. They do not measure
cold storage, a 1,500-column scan or decimal floating-point predicates.
The shared executable allocates both buffers under a 16 MiB heap limit.

For correctness alone, build `catalog_tool`, `typed_page` and
`typed_predicates` under `$out/<name>/program` as in the tests workflow
and run `python3 benchmarks/typed_predicates.py ../crank-lang "$out"`.
The workflow adds a receipt path to enable timing.

## Late materialization of UTF-8 and binary values

The typed store accepts `sel` or `zsl`, a newline and four little-endian
u64 words giving an unsigned predicate column, inclusive lower and upper
bounds, and a UTF-8 or bytes output column. A NULL predicate never matches.
`sel` reads every page. `zsl` uses the same optional zone pruning and trust
assumptions as `agg`. Both column IDs and types must be valid even when
every page can be skipped.

The reader validates every column on each touched page and builds a
256-bit selection mask. For selected rows it looks up the direct offsets
or extracts a packed dictionary code and locates the corresponding entry.
Only selected values are copied. This saves materialization work. Each
touched page still incurs a full read and validation.

The reply begins with five little-endian u64 words giving the number of
matches, pages read, pages skipped, encoded bytes read and encoded bytes
skipped. Each match carries two u64 words and the value bytes in physical
row order. The first word is the zero-based row ordinal in the pinned
snapshot, counting rows in skipped pages. The second is the byte length.
A length of `2^64 - 1` denotes NULL, while zero denotes an empty value.
Both cases consume zero value bytes.

A single 1 MiB buffer holds the complete reply including headers. Invalid
input, failed validation or exceeding the limit returns exit status 1
with no output. The reader checks the final row count and recomputes
touched zones before writing to stdout. The buffer is part of the existing
16 MiB native heap limit. The [oracle tests](../benchmarks/test_typed_projection.py)
exercise the exact cap and one byte over it, cross-page ordinals, nullable
values and damaged sibling columns after earlier matches.

## Hosted multi-page projection comparison

[The paired scan](../benchmarks/typed_projection_scan.py) compares `sel`
and `zsl` on one CBTS0002 snapshot of eight full pages and a 65-row tail.
The native publisher writes the pages. A separate Python model checks the
catalog, manifest, zone maps and every encoded page byte. Queries cover
a label range crossing pages, binary values in the tail, a nullable score
with an all-NULL page, all rows and no matching zones. The oracle walks
every original tuple even when a page should be skipped. Both modes must
return identical records in physical order, including NULL and empty values.

The hosted test artifact contains `typed-projection.json`. Its four
alternating pairs per query time fresh processes after untimed correctness
checks. The clock includes the client harness, process startup, reopening
the store, validation, projection and stdout. It excludes fixture publication
and oracle checks. No cache eviction is attempted.

Scan bytes count complete encoded page files opened by the reader. These
exclude the manifest and catalog. Value bytes count only the selected
non-null payload. Reply bytes also include the 40-byte header and 16 bytes
per matched row. The timings cover four typed columns under a 16 MiB heap
limit and a 1 MiB reply limit. They cannot establish cold disk throughput,
wide-table SQL performance or a speedup over full value decoding. Both
paths materialize selected values and differ only in page pruning.

For untimed correctness run
`python3 benchmarks/typed_projection_scan.py ../crank-lang "$out"` with
the tests workflow's native `typed_store` build.
