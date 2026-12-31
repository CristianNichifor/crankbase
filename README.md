# CrankBase

An experimental database written in [Crank](https://github.com/CristianNichifor/crank-lang).
The first question is how much work a scan can skip when only a few columns
of a wide table matter.

**Status** · Experimental Column queries, [loopback Row and Hybrid inserts](docs/service.md) and compact partial checkpoints on Linux. Load a batch, reopen a
snapshot and verify its projected sums. The file format is experimental.

[Benchmark scorecard](docs/scorecard.md) · [Indexed projections](docs/database-comparison.md#indexed-projection-trial) · [Local server](docs/storage.md#pinned-projection-server) · [Persisted benchmark](docs/mvp.md) · [Streaming receipts](docs/streaming.md) · [Storage and recovery](docs/storage.md)

## One kernel, three native profiles

| Profile | First milestone | Evidence |
| --- | --- | --- |
| Column | Read-only scans of immutable pages | Match an independent row model on full and partial pages |
| [Row](docs/row.md) | Indexed lookups and durable batches | Recover every acknowledged batch under simulated failures |
| [Hybrid](docs/hybrid.md) | Compact wide-row WAL and full-page export | Replay committed rows and retry indexed publication |

The profiles share schema, predicate and aggregate logic. Separate entry points
keep storage choices outside the scan loop. Each profile must demonstrate its
cost in generated code and measurements.

[Architecture](docs/architecture.md) · [Roadmap and exit tests](docs/roadmap.md) · [CI and platform coverage](docs/ci.md) · [Contributing](CONTRIBUTING.md)

## Licensing

The [engine](engine/LICENSE) is source-available under FSL-1.1-ALv2.
Each version gains Apache-2.0 terms after two years. Clients, drivers, SDKs,
benchmarks, examples, documentation and tools use [Apache-2.0](docs/LICENSE)
from the outset. See the [licensing map](LICENSE) for exact boundaries.
