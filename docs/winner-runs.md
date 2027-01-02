# Immutable winner runs

The experimental [winner index](../engine/hybrid/winner_index.crk)
builds one offline snapshot from a complete mutation stream. It keeps
4,096 distinct keys in memory during ingestion, including tombstones.
An update to a resident key replaces its row. To admit another key
when full, the builder writes the sorted winners to disk and reuses the
same buffer. Earlier runs remain immutable. The last run persists the
hot set, even when full. A snapshot holds at most 256 runs including
that last run. An empty snapshot has no runs.

## Native interface

Use a dedicated directory on a Linux filesystem supporting file and
directory sync. All integers are little-endian u64. Start the program
with one command byte on stdin.

* `B` reads records of (key, LSN, version, value, state) through EOF.
  Global LSNs and per-key versions each start at one and increase by
  one, including deletes and reinserts. Any u64 key is valid. State
  1 means a value, 2 means NULL and 3 means a tombstone. NULL and
  tombstone records require a zero value field.
* `Q` opens and validates the whole snapshot before answering u64
  keys through EOF. Each reply has the same five fields. A miss returns
  the queried key followed by four zeros. A tombstone returns its
  original version and LSN.

Both commands first emit four words on stdout giving the final LSN,
live key count, sealed run count and hot key count. NULL is live.
Tombstones occupy space but do not count as live. Discard output on
failure, including a partial query stream.

The builder exclusively creates `WINNERS.STAGED`, syncs the completed
file, renames it over `WINNERS` and syncs the directory. A sync
error after rename can leave the new snapshot visible. After a crash,
confirm the writer has stopped before removing a leftover stage.
Readers keep the original open descriptor across replacement. Do not
modify the file in place. Retain the source stream to rebuild the
snapshot. This fixture has no online append, retry or SQL interface.

## CBW1 layout

| Region | Contents in order |
| --- | --- |
| Run bodies | One 40-byte winner per key per run, strictly increasing by key. Runs follow input order. |
| Directory | One 64-byte entry per run giving byte offset, winner count, minimum and maximum keys, inclusive first and last input LSNs, schema 1 and checksum of the run bytes. |
| Footer | 72 bytes giving magic 0x31574243, schema 1, budget 4096, total run count, final LSN, live keys, directory byte offset, input stream checksum and checksum of the directory followed by the first 64 footer bytes. |

Checksums use FNV-1a 64. The raw input checksum can be compared with
a separately retained history. Folded winners cannot reconstruct the
intermediate values. Checksums detect accidental corruption and do
not authenticate a snapshot or protect against rollback.

On reopen, the reader rebuilds page fences and page checksums from
verified run bytes. It checks sorted keys, run boundaries, winner
LSNs, version changes across runs and live counts. A point lookup
searches newest first, skipping disjoint ranges. Two binary searches
select a page and then a row. Each overlapping run costs at most one
128-row page read, with a checksum check before use. Highly overlapping
key ranges increase both reopen and lookup work.

The [native oracle](../benchmarks/test_winner_runs.py) compares the
entire file and reopened results with a Python replay. Run it with
`python3 benchmarks/test_winner_runs.py /path/to/winner_index/program`.

## Overlay and reader lifetime

The [overlay](../engine/hybrid/run_overlay.crk) retains an open snapshot
descriptor across atomic replacements. A volatile tail holds at most 256
later changes. Refresh checks history continuity and displaced winners
before discarding covered mutations. The [tests](../benchmarks/test_run_overlay.py)
include divergent history with the same final winner. Untouched keys
still depend on the integrity of derived metadata. This fixture has no
durable tail, and a process restart loses unpublished changes.

## SQL reader

The pg_runs experiment opens store/WINNERS once per server process.
A replacement becomes visible on restart. The Simple Query listener
uses trusted loopback access and fixed column grants. SQL accepts
nonnegative signed BIGINT keys. Point queries and minimum-LSN fences
resolve against the pinned file with an empty overlay. Opening validates
the snapshot. Lookups read pages on demand. A metadata copy per query
remains in this fixture. See the [native checks](../benchmarks/test_pg_runs.py)
for the 65,539-key case and failures on damaged files.

## Mutable SQL overlay

Run live_runs_init once beside the dedicated store containing WINNERS,
then open pg_live_runs on the same trusted host. LIVE.BASE binds the
store to that snapshot. LIVE.WAL names the current committed prefix.
Each file holds up to 256 conditional changes. A full file remains
active until the next successful mutation. On that mutation, the writer
copies the full file to a sealed slot, syncs its name, then replaces
LIVE.WAL with the next window and syncs the directory before replying.
The old inode remains valid for readers holding its descriptor.

Value-only windows retain the original CLW1 and CLW2 layouts. Five little-endian
u64 fields give the magic, base checksum, highest LSN, live count and
window row count. Later CLW2 windows add the preceding file's checksum.
Each window then contains 40-byte winner records in commit order and an
FNV-1a 64 checksum of all preceding bytes in that file. The distance
between the active and base LSNs determines which of LIVE.S0 through
LIVE.Se must exist. Recovery verifies the links and replays all changes
in order. A crash before head publication may leave one unreferenced
copy. The next cutover can replace that copy. Clear LIVE.WRITER only
after confirming the old process has stopped.

A window containing one or more tombstones uses CLW3 in the first
slot or CLW4 in a chained slot, with the same field widths and links.
Recovery requires the tag to match both the slot and the presence of a
tombstone. Upgrade all readers and tools before issuing DELETE. Older
readers reject these windows. The CBW1 checkpoint format already
supports tombstones.

### Conditional deletion

On the trusted writer listener, `DELETE FROM data WHERE c0=7 AND c1=3`
deletes key 7 only if its visible version is 3. Both equality tests are
mandatory in that order. The same row range and three-column write grant
apply as for UPDATE. Missing keys, stale versions and already deleted
keys return 40001, subject to the retry rule below. The separate
[reader](live-reader.md) rejects DELETE with 25006.

A successful DELETE returns `DELETE 1` after publication. It consumes one
tail slot and advances the LSN and key version once. The stored winner
has state 3 and value zero. It hides every older version in point queries
and aggregates, including a previously visible NULL. The SQL writer
does not reuse deleted keys. A fresh INSERT or UPDATE cannot resurrect
a tombstone, even after checkpoint.

While the operation remains in the tail, retrying its key, expected
version, operation and value returns the original success without another
write. An UPDATE to zero and a DELETE are distinct. A matching earlier
INSERT retry acknowledges that historical insert without restoring the
row. The checkpoint retry boundary below applies equally to DELETE.

The [SQL tests](../benchmarks/test_pg_live_runs.py) check two cutovers
over 65,537 base keys, descriptor lifetime, reopen and exact retries
after supersession. The test gate kills the process before and after
both renames and injects rename errors. These checks cover process
failure. Power loss requires separate storage qualification.

This experiment keeps all 4,096 changes in memory across 16 windows.
New changes at capacity receive 53300. Exact retries remain valid.
Lookups search recent changes linearly and each write or retry
rechecks every sealed file. WINNERS stays immutable. The offline
checkpoint below can fold these changes into a fresh store. Online
compaction and PAX export remain open. The file set requires exclusive
ownership. A complete rollback to an older valid tail for the same
store is undetectable without an outside anchor.

## Current aggregates

pg_runs, pg_live_runs and pg_live_reader support COUNT(*) and SUM(c2) with one
optional comparison on c0, c1 or c2, LIMIT and a minimum LSN. For
example, after setting c2 to 502 at LSN 65,797, a reader can issue
`SELECT SUM(c2) FROM data WHERE c0=5 AT LEAST LSN 65797`. The LSN
is a lower bound. Later commits may already be visible.

[The scanner](../engine/hybrid/run_aggregate.crk) merges the sorted
runs with every later change using a priority queue ordered by key and
descending LSN. It checks column grants and the LSN before reading
pages. Only the newest version of each key reaches the row policy and
predicate. Deletes mask older rows. COUNT includes qualifying NULL
rows. SUM ignores NULLs and returns NULL when no numeric values qualify.
Results use signed BIGINT and overflow returns SQLSTATE 22003.

The scan retains one 5,120-byte verified page per open run, capped at
256 pages. The queue holds one entry per run and one per change, at
most 4,352 entries. This scan runs on the listener thread. A long scan
can delay other requests. The live SQL oracle checks sums and counts
before writes, after two cutovers and again after restart.

### Grouped current reads

The same listeners also accept a single group column and a single
aggregate over c0 (key), c1 (version) or c2 (nullable value).

```sql
SELECT c1, COUNT(*) FROM data GROUP BY c1;
SELECT c1, SUM(c2) FROM data GROUP BY c1 AT LEAST LSN 259;
SELECT c2, AVG(c0) FROM data GROUP BY c2;
```

The grouped grammar allows an optional minimum LSN. WHERE, LIMIT,
additional group keys and additional aggregates are unsupported here.
The scan checks grants for every referenced column before testing the
LSN floor or traversing WINNERS. The independent reader separately
validates its pinned overlay before dispatching SQL. The same merge
selects winners for scalar and grouped queries, so an updated key can
change groups without leaving a contribution in the previous group.

The listener returns ascending keys with one NULL group last if present.
COUNT(*) includes NULL rows. SUM and AVG ignore NULL values and return
NULL for an all-NULL group. AVG returns NUMERIC rounded half up to 16
decimal places. Splitting each value into quotient and remainder before
accumulation lets AVG succeed even when a BIGINT sum would overflow.
A referenced value or key beyond signed BIGINT, or a sum above that bound,
returns 22003. The 128-group limit includes the NULL group. A 129th group
returns 54000. Both errors abort the statement before any result rows.

The [grouped oracle](../benchmarks/test_pg_run_groups.py) compares
pgwire fields, rows and command tags with Python replay and decimal
arithmetic. The [live writer suite](../benchmarks/test_pg_live_runs.py)
also checks groups across 65,537 initial keys, two tail cutovers and
restart. These fixtures still serialize statements inside each process.

## Offline live checkpoint

Stop the writer, keep the source directory under exclusive control
and run [live_runs_compact](../engine/hybrid/live_runs_compact.crk)
from the same working directory as pg_live_runs. The tool takes the
source LIVE.WRITER marker, verifies store/WINNERS and recovers the
committed tail. It requires a fresh sibling directory named rebased
and creates that directory itself. A pre-existing output blocks the
operation.

The checkpoint copies earlier sealed runs and resumes ingestion from
the final sorted run. It preserves the latest row version and LSN,
including tombstones and NULLs, and extends the input digest with every
mutation in order. The 256-run ceiling still applies. Plan space for
another full snapshot. The tool uses a 4,096-row work buffer and a
matching 163,840-byte encoding buffer. CI builds the tool with a 1 MiB
tracked heap cap. Stack and process memory are additional.

The tool stages the new store in rebased/pending, syncs its files,
reopens the snapshot and verifies every run and the empty tail.
It renames pending to store and syncs rebased before returning success.
After success, start pg_live_runs from rebased. Keep the original root
offline to avoid two separate write histories. No source data files
are replaced. After a failure, retain the original store, check that
the process has stopped before clearing a stale LIVE.WRITER marker
and inspect any output separately. A failure after rename can leave a
complete destination visible.

**Retry boundary.** The new store receives a fresh identity. Reconcile
uncertain writes against the source before switching. The checkpoint
retains versions but expires all retry identities through the checkpoint
LSN. Repeating an earlier committed conditional write on the fresh
store returns SQLSTATE 40001. New changes start at the next LSN with
4,096 available slots and preserve exact retries through restart.

The native checks compare the complete output bytes with an independent
replay, exercise changes 4,097 and 4,098 and a second checkpoint, then
verify that missing or damaged history fails closed. Separate fault
cases inject rename errors and process kills around publication.

## Online preparation and stopped-writer cutover

[Prepare](../engine/hybrid/live_runs_prepare.crk) runs alongside a
single pg_live_runs writer. [Finalize](../engine/hybrid/live_runs_finalize.crk)
requires a stopped writer. Both tools run from the source working
directory with no arguments. Use an exclusively managed root on a
filesystem with file and directory sync and atomic rename.

1. Run `live_runs_prepare` once with no existing online directory. It
   opens WINNERS and one immutable LIVE.WAL inode, checks the referenced
   sealed windows, and folds the pinned prefix into online/pending.
   The writer can continue to replace LIVE.WAL. The checked
   online/PREPARED record binds both store identities, the pinned LSN,
   live count and input digest. A successful prepare leaves the source
   serving and the stage private.
2. Reconcile uncertain requests through the pinned LSN. Stop the writer
   and run `live_runs_finalize`. Exit 2 means the writer lock was
   unavailable. Under the lock, finalize reopens both snapshots,
   checks the prepared prefix against source history, then publishes
   every later acknowledged change into the new tail. It checks the
   entire suffix in order, including superseded values. Staged records
   from an earlier attempt must agree exactly with that suffix.
3. Finalize writes and syncs LIVE.CUTOVER in the original working
   directory before renaming online/pending to online/store and syncing
   online. The source data files stay intact. The original pg_live_runs
   refuses to start with exit 4 when either the marker or the published
   successor is present. Start the new writer from online after a
   successful finalize. Changes through the prepared LSN lose their
   retry identities. Later changes retain exact retries across cutover.

Keep the root layout and marker intact. Removing the guard files,
relocating a copy of the old store or running an older writer can
create divergent histories. Never serve pending. A stopped process
can leave a LIVE.WRITER marker. Clear it only after confirming that
no owner remains. If preparation was interrupted before PREPARED
was published, keep the original store active and set the abandoned
online directory aside only after checking that no tool is running
and neither a retirement marker nor a successor exists.

After an interrupted finalize, rerun it from the original directory.
If LIVE.CUTOVER exists the source remains retired. A retry can finish
the rename or verify a published successor and sync its parent. Even
if the successor has advanced, verification reads its pinned prefix
without rewriting its files. Divergent history, damaged markers and
ambiguous output paths require investigation. Preserve both roots.

The 4,096-change cap applies during preparation and the caught-up
suffix consumes slots in the new tail. Finalization still validates
both complete immutable snapshots. No upper bound on the write
pause has been measured. The [native tests](../benchmarks/test_pg_live_runs.py)
hold preparation at a deterministic publication gate while SQL writes
cross a window boundary, then exercise retries, damaged ancestry,
process kills, failed renames and failed final directory sync. These
tests exercise process recovery on Linux. Power loss and storage
rollback remain separate qualification tasks.
