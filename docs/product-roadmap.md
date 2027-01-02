# CrankBase product roadmap

Build one database for durable transactions, analytics and reactive
applications. A tenant should be able to update several tables, read the
commit through SQL, receive an authorized change and analyze history
without exporting to a second system. This is a design goal. See the
[current access paths](roadmap.md#access-paths) and [scorecard](scorecard.md)
for implemented scope. No date, stable format or compatibility promise is
attached to a milestone.

## One engine and one visibility rule

Keep the default runtime in Crank with zero third-party dependencies.
Apply the [adapter policy](adapters.md) to optional libraries. The design
calls for Column, Row and Hybrid to share a catalog, types, transaction
identity, authorization, recovery, budgets and replication contract. Today
the fixtures have separate logs, limits and grants. Storage selection per
table and a transaction spanning profiles remain goals.

At snapshot S, choose the newest committed version at or before S per key
across sealed files and active state. Remove visible tombstones before
applying user predicates. Respect transaction-local writes, then enforce
the caller's permissions before evaluating expressions. Point reads, SQL,
indexes, views and subscriptions must agree. Moving a row into an immutable
segment must preserve this result. Retain the old snapshot until readers,
retry windows, backups and recovery no longer reference it. Count memory
for active rows, metadata, queues, background work and foreign allocations
separately. Bound every queue and define its overload behavior.

## Concurrent SQL qualification

The [three-stream trial](htap.md) checked a bounded SQL workload. Its
[hosted results](scorecard.md#january-qualification) distinguish visibility
from throughput and latency. Each row below names the tested path.

| Step | Evidence through [PR #116](https://github.com/CristianNichifor/crankbase/pull/116) |
| --- | --- |
| P0.1 | [Indexed SQL tests](../benchmarks/test_pg_indexed.py) fill and recover 4,096 keys. Only three of the 1,500 fields occupy the sparse log. |
| P0.2 | [LSN checks](hybrid-sql.md#indexed-current-sql) reject a future minimum. The [verifier](../benchmarks/htap.py) checks acknowledged changes from a separate connection. A later commit may already be visible. |
| P0.3 | [Grouped indexed queries](hybrid-sql.md#indexed-current-sql) support SUM, COUNT and AVG rounded to 16 fractional places. The limit is 128 groups. |
| P0.4 | [Conditional c2 updates](../benchmarks/test_pg_indexed.py) cover retries, sync failures and process death. This writer uses its own log. |
| P0.5 | [Concurrent clients](scorecard.md#visibility-under-concurrent-sql) ran two update streams and grouped reads. All 128 visibility checks passed on CrankBase. Client overlap alone cannot establish parallel server execution. |
| P0.6 | [PostgreSQL and ClickHouse](htap.md#limits-of-the-comparison) passed the same visibility checks. ClickHouse mutations were serialized in the adapter. Protocols, physical layouts and durability differ. |

**Next qualification.** Bring full-width values, scalable winner selection
and export onto one SQL listener. Compare writer-only and mixed runs on
the same keys, pin old readers across cutovers, restart and verify every
acknowledged version against an independent history. Record scheduled and
dispatch latency, rejects, observed export overlap and memory. Repeat at
32 to 64 writers before attempting 100 million persisted rows. The
[64-session and four-key trials](scorecard.md#where-latency-targets-failed)
missed their latency goals on separate paths.

## Implementation queue

The 24 original item numbers below track product scope. Each row separates
what can be reproduced today from the next test needed for integration.
Use the [platform roadmap](platform.md) for storage, browser and hosted
deployment details. Prepare independent changes in parallel and verify
one signed PR at a time against the latest dev commit.

| Batch and items | Current evidence | Next acceptance test |
| --- | --- | --- |
| A · Current state · 01–03 | [Current Hybrid queries](hybrid-sql.md#current-state-queries) and [persistent run aggregates](winner-runs.md#current-aggregates) use different stores. The [merge scan](../engine/hybrid/run_aggregate.crk) selects the newest version before filtering. | Compare point reads, filtered counts, grouped totals and SQL against the same history through compaction and restart. Include tombstones, NULLs and predicates matching only superseded rows. |
| B · Catalog · 04–05 | [Typed storage](catalog.md#multiple-immutable-pages) publishes up to 1,024 immutable pages under a pinned catalog revision. Publication blocks later catalog changes. [CBPE](page-envelope.md) is a separate dense page experiment. | Reopen mixed schema revisions under SQL, preserve column identity and distinguish NULL from empty bytes. Exercise interrupted DDL, migration and rollback before freezing a format. |
| C · Access · 06–07 | [Live runs](winner-runs.md#mutable-sql-overlay) passed [two cutovers over 65,537 base keys](../benchmarks/test_pg_live_runs.py). A separate constructed 16-window history checks capacity and corruption. The overlay holds 4,096 changes. [Preparation](winner-runs.md#online-preparation-and-stopped-writer-cutover) can overlap writes and [readers](live-reader.md) can run separately. | Exercise the [offline checkpoint](winner-runs.md#offline-live-checkpoint) with all 16 windows populated by live writes. Remove the final writer pause and preserve a documented retry window across replacement. Verify reader retirement under fault injection. Measure recovery and lookup costs. |
| D · Mutations · 08–10 | [Wide SQL](pg-wide.md) supports INSERT and conditional UPDATE on four keys. [Row transactions](row.md#explicit-sql-transactions-on-the-row-engine) handle BEGIN, COMMIT and ROLLBACK for up to 16 distinct keys. [Tests](../benchmarks/test_pg_txn.py) cover conflicts and disconnect. | Add SQL DELETE, exercise explicit transactions on the same Hybrid path as wide mutations and repeat rollback, retry and partial-write tests with real drivers. |
| E · Relational integrity · 11–12 | [Row commit](../engine/transactions/pg_txn.crk) validates one write set against a snapshot. Disjoint writes can exhibit write skew. Multi-table commit and declarative constraints remain open. | Race unique inserts, parent deletion and child creation across transactions. Verify all participating tables and indexes after failed publication and recovery. |
| F · Storage lifecycle · 13–15 | [Online CBJ2](hybrid.md#opting-into-generation-129) has an opt-in ceiling of 256 generations. [Wide SQL](pg-wide.md) still journals a full row for a sparse assignment. | Persist sparse mutations, schedule checkpoints under load and retire generations beyond that ceiling. Track pinned bytes, physical write amplification, backlog and foreground p99 through full-size exports. |
| G · Density · 16–17 | [Typed pages](catalog.md#optional-numeric-zone-maps) support numeric pruning and filtered totals. Skipped files require a separate scrub. [Parallel PAX](parallel-scan.md) checks four partitions against a scalar oracle. | Compare packed and plain predicates over reopened pages with equal validation. Measure skipped bytes, worker overlap, stacks and RSS. Defer variable-value reads until after filtering and verify late projection against full scans. |
| H · Access control · 18–19 | [Query grants](query-context.md), [read-only tenant routing](service.md#tenant-routing-and-idle-memory) and [browser page protection](sealed-pages.md) cover separate boundaries. Network fixtures still require trusted hosts. | Authenticate sessions, encrypt transport, enforce tenant budgets and revoke access across prepared queries, caches, exports and subscriptions. Test key rotation and rollback detection before remote sync. |
| I · Recoverability · 20–21 | [Offline restore](anchored-restore.md) accepts ordinary commits and marked grouped ends. Legacy grouped histories are rejected. The [local object adapter](../tools/anchored_objects.py) verifies a trusted manifest digest and stages native recovery. | Capture an online backup of catalog, immutable segments and WAL at one commit. Restore independently under concurrent writes and fault injection. Measure recovery time and prove that retention protects every referenced object. |
| J · Live applications · 22–23 | [Row change capture](row.md#offline-change-capture) exports up to 32 whole batches per reply with a resumable cursor. [OPFS](browser.md) and [local prefix search](local-search.md) are independent page and document tools. | Bind cursors to durable store identity. Match an authorized snapshot plus deltas to fresh SELECT results through disconnect, duplicate delivery, retention gaps and revocation. Test offline conflict convergence separately. |
| K · Comparison · 24 | [Persisted CLI scans](database-comparison.md) and [concurrent SQL](htap.md) use distinct workloads. The [business codec result](scorecard.md#compression-and-next-integration-gates) covers modeled block sizes and reports a decode slowdown. | Repeat matched trials across offered rates and driver CPU counts. Preserve failures, queueing and durability differences. Measure full-store bytes and recovery alongside query latency before ranking engines. |

## Milestones and remaining scope

1. **Continuous storage.** Separate bounded intake from blocking storage
   execution. Stream results with cancellation. Qualify checkpoint fairness,
   integrity scrubbing and retention under sustained load.
2. **Data model.** Stable table and column IDs, transactional DDL, defaults,
   renames, generated columns and online index builds. Support signed and
   unsigned integers, floating point, decimal, boolean, time, UTF-8, bytes,
   UUID, JSON and nested values. Specify NULL, casts, comparison and ordering.
   Test sparse schemas at 10, 1,500 and 100,000 logical columns. Integrate
   hash and ordered indexes, zone maps and local text search with typed SQL.
   Add composite, Bloom, bitmap, spatial and vector access paths. Rebuild
   and validate every index.
3. **Transactions.** Specify read committed, snapshot isolation, serializable
   execution, savepoints and historical reads. Check lost updates, dirty reads,
   phantoms, write skew, constraints and recovery against independent histories
   appropriate to each level. Include multi-row and multi-table changes.
4. **SQL and execution.** Expand predicates and NULL logic, grouping, ordering,
   joins, subqueries, CTEs, set operations, windows, views, UPSERT, RETURNING,
   COPY and catalog introspection. Implement vectorized operators, pushdown,
   pruning, late materialization, hash and merge joins, parallel aggregation,
   cost-based planning and bounded spill. EXPLAIN ANALYZE should expose
   estimates, rows, skipped pages, bytes, memory, CPU and spill per operator.
5. **Storage economics.** Select plain, constant, null, dictionary, RLE,
   packed, delta, frame-of-reference and floating-point XOR representations
   per block. Preserve scalar decoding and benchmark SIMD on the pinned
   compiler. Track Crank support for wider lanes, masked loads, bounds
   elimination, scatter/gather I/O, checksums and asynchronous writeback.
6. **Security and tenancy.** Deny by default. Bind tenant, subject, schema,
   snapshot and policy epoch to each operation. Combine roles, attributes,
   relationships and explicit policies with row and column grants and masking.
   Include audit, key rotation, encryption at rest, administrative separation
   and protected backups. Budget memory, storage, connections, CPU and fair
   scheduling per tenant. Test lazy activation, eviction, cloning and migration.
7. **Operations.** Provide init, start, shell, status, inspect, verify, backup,
   restore and upgrade tooling. Expose structured logs, query and lock stats,
   slow queries, deadlines, memory, disk, admission, compaction, replication
   and health metrics. Exercise disk full, short writes, failed syncs,
   corruption, termination, interrupted restore, upgrades and rollback.
8. **Reactive applications.** Run atomic Crank functions with capability,
   memory and execution limits. Evaluate Wasm isolation for untrusted code.
   Maintain incremental views and subscription membership. Define ordered
   commit batches, durable resume cursors, bounded retention, slow-client
   resync, offline conflict handling and authorization-aware invalidation.
9. **Ecosystem.** Maintain a versioned driver matrix for psql, psycopg, pgx,
   Node, JDBC, Npgsql and PDO. Qualify migrations, ORM introspection and BI
   tools. Add a Crank SDK, embedded C ABI, Arrow, Parquet and container
   packaging. Extend browser Wasm from immutable pages to transactional
   stores. Test ownership and lifetimes at every boundary.
10. **High availability.** Start with one replicated shard. Define local,
    asynchronous, synchronous and quorum ACK semantics, durable consensus,
    fencing, snapshot installation, catch-up, failover and read consistency.
    Test partitions and stale leaders before advertising availability.
11. **Distribution.** Co-locate related tables by tenant or shard key. Move
    virtual shards safely. Add distributed planning and transaction protocols
    under separate correctness gates. Keep active WAL local in the initial
    design. Tier immutable segments to object storage with verified ranges,
    bounded caching, atomic publication and safe garbage collection.
12. **Qualification.** Repeat mixed workloads for days across upgrades,
    recovery, policy changes, saturation and churn. Record machine and
    compiler revisions. Gate releases on verified behavior and operational
    readiness rather than PR counts.

## Proposed performance gates

These are workload-specific targets. Separate embedded, shared hosted,
dedicated NVMe and distributed results. Always state the concurrency,
offered load, row width, durability and isolation level.

| Workload | Target |
| --- | --- |
| Embedded point read | p50 below 5 µs and p99 below 25 µs |
| Resident SQL point lookup and wide selective SQL | p99 below 250 µs and 2 ms respectively |
| Durable local writes | p50 below 500 µs and p99 below 1 ms |
| Foreground writes during export | p99 below 15 ms and increase below 15% with all file barriers covered |
| Narrow writes and wide ingestion | 100,000 durable writes/s/core and 1 GB/s of 12 KB rows on qualified storage |
| Scan and density | 20 GB/s/core on qualified hardware and 6–10× whole-store compression on declared suitable datasets |
| Tenant density | 100,000 registered, 10,000 open, under 64 KiB idle RAM per tenant, p99 activation below 5 ms |
| Connections and reactivity | Under 256 B idle engine metadata per peer, p99 commit-to-client below 5 ms at stated fan-out |
| Recovery | Below 2 s for a specified replay bound and zero acknowledged loss within the declared failure model |

## Competitive evidence and release gates

Build a CrankScope Database suite. Compare PostgreSQL and MySQL on
transactions, SQLite and DuckDB on embedding, DuckDB and ClickHouse on
analytics, Redis and RocksDB on key access, libSQL on tenant density,
SpacetimeDB on transactional functions and reactive fan-out, and CockroachDB
on distributed failover. Use declared TPC-inspired, YCSB and ClickBench
workloads alongside ledgers, telemetry, SaaS, collaboration and multiplayer
state. Label derived workloads accurately. Never generalize from one query.

Match logical data, result semantics, isolation, durability, CPU allocation,
cache state and competing background work. Publish versions, flags, hashes,
raw samples, retries, timeouts, goodput, CPU topology, RSS, tracked memory,
persistent and temporary bytes, amplification and repeated trials.
Report successful durable work per core, per GiB and per infrastructure cost.
Include clients, indexes, startup, conversion and recovery costs separately.

Before a stable single-node release require typed schemas, documented ACID
and SQL mutation semantics, unified Hybrid visibility, persisted compression,
continuous maintenance, authenticated encrypted access and mandatory policy
checks. Require verified online restore and PITR, resource isolation, multi-day
soak and randomized fault evidence, upgrade and rollback tools, an ecosystem
matrix, independent comparisons and external security and correctness review.
Resolve every critical durability issue. Qualify replication, distribution
and application synchronization separately before promising those features.
