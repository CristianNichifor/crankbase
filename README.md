# CrankBase

An experimental database written in [Crank](https://github.com/CristianNichifor/crank-lang).
The first question is how much work a scan can skip when only a few columns
of a wide table matter.

**Status** · Experimental Linux database with [indexed Column scans](docs/column.md),
[bounded Row transactions](docs/row.md) and [Hybrid journal recovery](docs/hybrid.md).
The [full-size rollover trial](docs/evidence/endurance-e1debfb.md) verified
1,114,112 writes and two journal slot reuses. The file formats remain experimental.

The [native SQL subset](docs/sql.md) supports a single projection, COUNT or SUM.
Try [psql](docs/pgwire.md#reproduce-the-client-check) or
[psycopg and pgx](docs/pg-extended.md) on an isolated test host. The fixtures
use fixed loopback grants without authentication or TLS. SQL sees a pinned
Column snapshot or [published Hybrid history](docs/hybrid-sql.md).

[Benchmark scorecard](docs/scorecard.md) · [Indexed projections](docs/database-comparison.md#indexed-projection-trial) · [Local server](docs/storage.md#pinned-projection-server) · [Persisted benchmark](docs/mvp.md) · [Streaming receipts](docs/streaming.md) · [Storage and recovery](docs/storage.md)

New [bounded Hybrid update stores](docs/hybrid.md#bounded-versioned-updates)
use CBJ2 with one offline rotation. Existing CVM1 stores use the explicit
`cvm1_updates`, `cvm1_current` and `cvm1_archive` commands. The formats are
experimental and there is no automatic migration.

## One kernel, three native profiles

| Profile | First milestone | Evidence |
| --- | --- | --- |
| Column | Read-only scans of immutable pages | Match an independent row model on full and partial pages |
| [Row](docs/row.md) | Indexed lookups and durable batches | Recover every acknowledged batch under simulated failures |
| [Hybrid](docs/hybrid.md) | Compact wide-row WAL and full-page export | Replay committed rows and retry indexed publication |

The profiles share schema, predicate and aggregate logic. Separate entry points
keep storage choices outside the scan loop. Each profile must demonstrate its
cost in generated code and measurements.

[Architecture](docs/architecture.md) · [Roadmap and exit tests](docs/roadmap.md) · [Product milestones](docs/product-roadmap.md) · [CI and platform coverage](docs/ci.md) · [Realistic benchmark](docs/realistic.md) · [Contributing](CONTRIBUTING.md)

## Licensing

The [engine](engine/LICENSE) is source-available under FSL-1.1-ALv2.
Each version gains Apache-2.0 terms after two years. Clients, drivers, SDKs,
benchmarks, examples, documentation and tools use [Apache-2.0](docs/LICENSE)
from the outset. See the [licensing map](LICENSE) for exact boundaries.
