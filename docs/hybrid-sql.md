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
