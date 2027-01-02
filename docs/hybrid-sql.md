# SQL over published Hybrid history

Two experimental loopback fixtures use a single Hybrid store. A writer
accepts wide row updates while a separate PostgreSQL wire server queries
the immutable history that the exporter has published. They require a
trusted, isolated test host. The fixtures have fixed identities and no
client authentication. Existing tools keep their original capabilities.

## What each endpoint can see

| Endpoint | Scope | Visibility |
| --- | --- | --- |
| `scoped_updates.crk` | Full 1,500-column CBU1 writes on keys 0 through 3 | Checks the entire write grant before staging or answering a retry. Other keys and CBL1 close that peer without a reply. |
| `sql_history.crk` | SELECT on `data` through the Column pgwire server | Key in `c0`, version in `c1`. The row grant excludes the first and last version of the captured prefix. |

The writer uses keys as ordinals in a fixed key namespace. The SQL
grant uses global row ordinals in one history snapshot. The SQL host
opens `store` read-only and validates one `ACTIVE` and the contiguous
prefix of published generation manifests and CRC sidecars. At least
one checkpoint is required. Each selected segment has the full journal
history of its generation, including superseded values. SQL checks the
header and requested stripes when reading. A selected-stripe error
discards the entire response, even with LIMIT.

The snapshot belongs to the reader process. New connections to that
process see the same history. Start another reader after publication to
see a longer prefix. Unpublished sealed journals and the active journal
stay outside SQL. The independent online writer can still retrieve their
latest values. This design relies on the current permanent retention of
published PAX files. A future segment collector must respect these readers
before it may remove or reuse segment names.

## Hosted correctness check

The Linux suite builds both fixtures in the generation test tree with
eight-row cutovers and the original 1,500-column frames. Run
`python3 benchmarks/test_mixed.py ../crank-lang "$out/generations"`
after `test_generations.py` has built the binaries. The mixed test uses
the same directory and files throughout each case. No synthetic Column
manifest or copied database intervenes.

The main schedule writes 25 versions across three cutovers. A paused
exporter and a paused journal sync let the harness check exactly which
work can progress at each boundary. Independent Python expectations cover
SQL rows, aggregates, filters, prepared statements, disallowed columns,
denied retries, acknowledged versions after reopening and the
live value of each key. The suite also rejects corrupt catalog metadata
and checks that a damaged later segment cannot leak partial results.
Each native method appears in the test receipt. This reduced-size check
measures correctness only. It provides no sustained-load latency result.

## Current state queries

The separate [query server](../engine/hybrid/query_server.crk) accepts
CBU1 writes, SQL mutations and [bounded SELECT](sql.md) on the same trusted loopback
endpoint. Use it only with an isolated fixture directory. The fixed
identity can write full rows on keys 0 through 3 and read those keys
through c0, c1, c2 and c1499. It cannot request the unrestricted CBL1
image. The returned high watermark covers the whole store, including
activity outside this grant. This fixture provides no tenant isolation.

Each query evaluates after the writer publishes the readiness batch.
The reply includes the durable high watermark. A query may see writes
processed in the same turn. The writer has already selected one winner
per key in its 64-slot cache. Recovery reconstructs that image from
sealed generations and the active journal. Predicates see only those
winners. Projection follows ascending key order. LIMIT counts output
rows. There is no client-selected historical snapshot,
transaction-local state or tombstone support here. The pgwire history
reader above keeps its existing visibility rules.

With the query fixture listening on a granted port, run the standard
library client from the repository root.

```sh
python3 clients/current_sql.py "$PORT" 'SELECT c1 FROM data WHERE c0 = 1'
```

CQL1 uses the same fixed 12,020-byte frame length as CBU1. Pack the
20-byte little-endian header as `<4sHHIQ` with magic CQL1, width 1500,
zero flags, SQL byte length and zero sequence. Append the SQL bytes
(up to 4,096 for the binder) and zero-fill the remaining body. Replies
begin with three little-endian u64 words for value count, high watermark
and status, followed by that many u64 values. Status 0 means success,
1 means NULL for an empty SUM, 2 means invalid SQL, 3 means access
denied and 4 means arithmetic overflow. Only status 0 carries values.
The client renders a NULL result as `[null]` and an empty result as `[]`.

The [seeded oracle](../benchmarks/test_current_oracle.py) tracks the
last version and original acknowledgement for every key in a Python
map. It compares current results after every update, after each export
and on restart with the corresponding journal removed. One key remains
unchanged across all three eight-row generations. These shortened
cutovers test visibility and retry semantics. They provide no timing
or full-size endurance evidence.

## Conditional mutations on the current query server

The native CQM1 envelope uses the CQL1 layout with different magic.
Only the opt-in loopback query server accepts these two statement shapes.
The PostgreSQL wire history server remains read-only.

```sh
python3 clients/current_sql.py --mutate "$PORT" 'INSERT INTO data (c0,c1,c2) VALUES (0,1,7)'
python3 clients/current_sql.py --mutate "$PORT" 'UPDATE data SET c2=8 WHERE c0=0 AND c1=1'
```

All literals are unsigned 64-bit integers. INSERT starts at version one
and fills the remaining columns with zero. UPDATE requires a positive
version that can be incremented. It preserves c3 through c1499, checks
the full write grant before accessing the previous image and stages one
full CBU1 row. Both paths share the normal version and publication checks.
A request that reproduces the latest version and entire row receives the
original sequence, even across CBU1 and CQM1. This identifies a resulting
row, not the originating client. A different result at the same version
conflicts. The server closes that peer on conflict, invalid SQL, malformed
padding or denied writes.

Replies contain two little-endian u64 words, the assigned sequence and
current high watermark. Zero sequence indicates capacity refusal.
The all-ones sequence is transient backpressure. Neither acknowledges
a write. There are no multi-statement transactions or deletes.

The [mutation suite](../benchmarks/test_sql_mutations.py) checks withheld
replies at the sync gate, competing updates, recovery after SIGKILL,
retries after export and a full 16-slot ring with eight-row generations.
The harness reaps the killed writer before removing its stale
`VERSIONS.WRITER` marker. Automatic stale-lock recovery remains open.

## Grouped current reads

Run the following against the trusted query server. The first column
must match the GROUP BY column. Both columns must be readable. The
parser accepts one group column and one SUM or COUNT(*) per query.

```sh
python3 clients/current_sql.py --grouped "$PORT" 'SELECT c2, SUM(c1499) FROM data GROUP BY c2'
python3 clients/current_sql.py --grouped "$PORT" 'SELECT c2, COUNT(*) FROM data GROUP BY c2'
```

CGQ1 uses the CQL1 request layout and the same response header of
three little-endian u64 words for group count, durable high watermark
and status. On success, zero through four pairs of u64 words follow,
each containing a group key and its aggregate. Keys increase strictly.
The CLI returns `high` and `groups`. A group disappears when its last
visible winner moves away. COUNT(*) accumulates no value column.
Overflow rejects the entire SUM result. The bounded reply pool reserves
88 bytes for each of 64 peers. Existing CQL1 responses retain their
wire layout. These commands do not enable GROUP BY on history readers.

### Concurrent correctness checks

The test server shortens each journal generation to eight writes while
retaining all 1,500 columns. Two mutation clients and a separate SUM
client start each round at a barrier. The verifier reconstructs each
published prefix in assigned sequence order before comparing sums.
A second schedule stops the exporter before the first PAX header,
moves winners between groups, checks an independent client immediately
after each acknowledgement and retry, then releases the exporter.
It checks both reclaimed journals and reopens with a later active
update. This exercises the writer's four visible keys. The barriers
coordinate clients and cannot establish simultaneous device I/O,
transaction isolation or sustained latency at scale.

## Live Simple Query over pgwire

The opt-in [pg_current](../engine/hybrid/pg_current.crk) owns the writer
and serves its current winners to one through eight loopback peers.
Use only on an isolated test host. Every peer gets the same grant for
keys 0 through 3. Startup user and database are both `crankbase`.
There is no authentication or TLS. This listener acquires
`VERSIONS.WRITER` exclusively. After a crash confirm the writer has
exited before clearing a stale lock.

Use v3 Simple Query with one statement per message, autocommit and
text BIGINT results. For example, send these as three separate queries.

```sql
INSERT INTO data (c0,c1,c2) VALUES (0,1,7)
UPDATE data SET c2=8 WHERE c0=0 AND c1=1
SELECT c2, SUM(c1) FROM data GROUP BY c2
```

The last response contains the pair (8, 2). The same current-state
grant and version checks apply as above. Each mutation submits a full
wide row. An exact retry of the latest version can succeed without
another append. Capacity returns SQLSTATE 53300 and conflicting versions
return 40001. A storage failure stops the service. Missing completion
leaves the outcome uncertain, so retry the same version after recovery.

The [publication checks](../benchmarks/test_pg_publication.py) hold a
sync, inject a sync error, fill the shortened generation ring, export
and restart. Driver checks use psql and psycopg with preparation disabled.
This fixture serializes statements, including sync. It has no extended
protocol, explicit transactions, general SQL planner or large-scale
HTAP latency qualification.

## Indexed current SQL

Use [pg_indexed](../engine/hybrid/pg_indexed.crk) only on an isolated
loopback host with a fresh, dedicated `store` directory. It shares the
Simple Query protocol loop with pg_current. It owns a different log and
cannot read or advance CBJ2. Eight peer slots share one synchronous
writer. No password, TLS or tenant authentication is provided.

Each of up to 4,096 distinct keys in [0, 1000000) maps through hot_index
to a compact 44-byte winner. Only c0 (key), c1 (version) and c2 (value)
are stored. The other 1,497 columns are implicitly zero, and only c1499
of those is readable. SUM and COUNT return BIGINT. AVG uses integer
quotients and remainders and rounds half up to 16 fractional places as
NUMERIC text. Queries may return up to 128 groups. Too many groups
reject the entire query. Send one statement per message.

```sql
INSERT INTO data (c0,c1,c2) VALUES (800001,1,7)
UPDATE data SET c2=9 WHERE c0=800001 AND c1=1
SELECT crank_lsn()
SELECT c2 FROM data WHERE c0=800001 AT LEAST LSN 2
SELECT c2, AVG(c1) FROM data GROUP BY c2 AT LEAST LSN 2
```

The example assumes an empty log. The watermark is the latest published
sequence when that SELECT runs. Other writers can advance it after an
acknowledgement. A minimum LSN checks freshness and returns SQLSTATE
40001 if ahead of publication. A successful read can see later commits.
The fence does not select a historical snapshot.

Each accepted change appends 40 bytes to INDEXED.WAL. Four little-endian
u64 words hold the sequence, key, version and c2, followed by XXH64 of
the preceding bytes. The writer syncs before publishing the winner and
answering. A failed operation may have reached disk. Retry the identical
latest mutation to converge. Capacity returns 53300. After 65,536 records
this fixture has no further write capacity or rotation path.

Startup syncs the file and directory, verifies record integrity and
replays contiguous sequences and versions. A partial tail or damaged
record prevents startup. Deletion or truncation exactly at a record
boundary cannot be detected without a separate durable anchor. A killed
writer may leave VERSIONS.WRITER. Confirm it has exited before removing
that lock. The [native tests](../benchmarks/test_pg_indexed.py) exercise
failed sync, process death, restart, retry and concurrent visibility.
They do not simulate device power loss.

## Indexed SQL with a durable commit boundary

Use a fresh dedicated store directory. Run init_anchored once, then
start pg_anchored with the same trusted loopback grant as pg_indexed.
Initialization refuses a nonempty directory. Opening the service never
creates missing history. These fixtures have separate formats.

Each mutation syncs ANCHORED.WAL before replacing ANCHORED.HEAD and
syncing the directory. The head records the random store identifier,
epoch, committed LSN, exact length and chained checksum. Recovery verifies
the entire prefix including per-key versions before replacing a WAL
that has at most one extra uncommitted record. A missing reply leaves
the outcome uncertain. Only an exact retry of the latest version can
succeed without another append.

The [fault suite](../benchmarks/test_pg_anchored.py) checks two restarts
after interrupted commit and repair. It covers process death and I/O
errors. It cannot establish power-loss safety on a particular device.
Exclusive directory ownership is required. Coordinated rollback of both
files, or restoration of a valid head one record behind, requires an
external trusted generation to detect. Keep this option isolated from
CBJ2. Its extra publication barrier requires separate latency evidence.

## Explicit grouped publication

Run `init_anchored` once in a fresh store, then run `pg_grouped` with
the same loopback grant as `pg_anchored`. Opening an existing anchored
store with `pg_grouped` **permanently upgrades it**, even before the
first write. Stop the ordinary writer first. The grouped service checks
the existing history and repairs at most one outstanding record before
atomically changing the checksummed ANCHORED.HEAD magic from CBIH0001
to CBIG0002. It syncs the directory before serving clients. Every
existing single-record commit receives its own boundary.

The first 48 bytes retain the ordinary header fields. A bitmap follows
with one bit per committed record and zero padding in the final byte.
Bit `(LSN - 1) % 8`, starting at the least significant bit of byte
`(LSN - 1) / 8`, marks the final record of a committed statement.
The final eight bytes contain XXH64 over the preceding header and
bitmap. Each publication rewrites the whole HEAD, from 56 bytes when
empty to 8,248 bytes at 65,536 records. The WAL layout stays unchanged.

Grouped recovery can discard up to 32 unpublished records (1,280 bytes)
beyond the committed prefix. It verifies the final commit bit, bitmap
length and padding, batch sizes and distinct keys in every batch.
[Offline restore](anchored-restore.md) preserves grouped mode and rejects
targets inside batches. The ordinary service refuses grouped stores.
The historical CBIG0001 format has no commit bitmap. The current grouped
service and both backup tools reject that format.

Send one statement per simple query. Each tuple supplies the key,
expected version and new c2 value. On an empty store these statements
insert two rows, then update both and return a published LSN of 4.

```sql
BATCH (17,0,7), (29,0,9);
BATCH (17,1,8), (29,1,10);
SELECT crank_lsn();
```

A batch contains 1 to 32 distinct keys. Expected version zero requests
an insert. The server checks grants, versions, free slots and WAL
capacity before appending anything. Exact retries of current values
and resulting versions count towards the command tag but consume no
new LSN. A conflict rejects the whole statement. New records get
consecutive LSNs in tuple order and share one WAL sync and one durable
HEAD publication. A lost reply leaves the result uncertain. Retry the
same statement before issuing later writes to those keys.

The endpoint also accepts ordinary indexed SQL. Each statement runs
to completion before dispatching another client. The
[native tests](../benchmarks/test_pg_grouped.py) cover explicit batches,
capacity, interrupted publication and restart. Requests from separate
connections remain independent.
