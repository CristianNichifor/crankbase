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
