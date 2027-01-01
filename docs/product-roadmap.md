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
Apply the [adapter policy](adapters.md) to optional libraries. Column,
Row and Hybrid share a catalog, types, transaction identity, authorization,
recovery, budgets and replication contract. Select storage per table.
All local profiles should eventually participate in one transaction.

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

[Three-stream workload and limitations](htap.md)

| Step | Evidence gate |
| --- | --- |
| P0.1 | Route Simple Query reads and writes through the bounded hot index and recover all 4,096 keys |
| P0.2 | Reject reads ahead of the published LSN and verify acknowledged values from a second connection |
| P0.3 | Check grouped SUM, COUNT and exact rounded AVG with overflow and capacity cases |
| P0.4 | Verify conditional c2 deltas, retries, sync errors and restart in the isolated log |
| P0.5 | Verify overlapping writes, grouped queries and independent post-acknowledgement reads |
| P0.6 | Replay the same schedule against PostgreSQL and ClickHouse with explicit storage differences |

The bounded gates precede full qualification. Repeat on the integrated
CBJ2 and PAX path at 100 million rows, with 32 to 64 writers, background
export and independent correctness checks before claiming full scale.

## Implementation queue

Each row is a cohesive PR candidate. The numbers identify the 24 work
items in the initial queue. Land dependencies first, keep experiments
isolated and require a runnable vertical slice with independent evidence.
Parallel workers prepare later batches locally. Integrate one signed PR
at a time on current dev and verify the exact head before merging.

| Batch | Work items | Acceptance evidence |
| --- | --- | --- |
| A · Current state | 01 unify active and sealed version selection, 02 build a visibility oracle, 03 execute SQL against current Hybrid data | Compare point and SQL answers during publication, export, reclamation, restart and retry. A predicate matching only an old version must return no current row. Separate current-state reads from physical history. |
| B · Catalog | 04 persist schema identities and revisions, 05 nullable and variable-width columns | Reopen typed schemas, distinguish NULL from empty, reject malformed offsets and recover interrupted schema changes. Track catalog support separately from physical value support. |
| C · Access | 06 integrate the bounded hot index, 07 add a persistent primary index | Compare cold and warm lookup, eviction, rebuild and crash recovery to a map. Demonstrate datasets larger than the hot budget. |
| D · Mutations | 08 SQL INSERT, 09 UPDATE and DELETE, 10 BEGIN, COMMIT and ROLLBACK | Exercise real drivers, visibility, rollback, disconnect and duplicate retry. Failed transactions expose no partial effects. |
| E · Relational integrity | 11 multi-table atomic commit, 12 unique and foreign keys | Check concurrent histories, constraint races, orphan prevention and cross-profile recovery. |
| F · Storage lifecycle | 13 integrate sparse mutations, 14 schedule checkpoints automatically, 15 retire generations continuously | Measure write amplification and backlog through repeated full-size rotations, slow readers and storage failures. Remove dependence on a fixed lifetime generation count. |
| G · Density | 16 persist adaptive encoding, 17 filter compressed data directly | Match scalar results on clustered, random, skewed and incompressible inputs. Include metadata, WAL, scratch and decode costs. |
| H · Access control | 18 authenticate sessions, 19 enforce tenant and policy boundaries | Test revocation during prepared execution, cache reuse, scans, writes, subscriptions and export. Require authenticated encrypted transport before public network use. |
| I · Recoverability | 20 online backup and restore, 21 point-in-time recovery | Restore an independent machine to a selected commit, verify transaction and catalog state and measure recovery time. |
| J · Live applications | 22 ordered changefeed, 23 reactive SELECT subscriptions | Match an initial snapshot plus deltas to fresh reads after reconnect, compaction, overlapping subscriptions and policy changes. |
| K · Comparison | 24 cross-database benchmark suite | Publish repeatable matched controls with verified results, failures, tail distributions and resource costs. |

The [current Hybrid fixture](hybrid-sql.md#conditional-mutations-on-the-current-query-server)
covers a subset of 08 and 09 through native single-row INSERT and
version-conditional UPDATE. Driver interoperability, DELETE and explicit
transactions remain open. The [checkpoint index](hybrid.md#checkpoint-index-and-journal-replay)
adds a bounded base and verified suffix to the opt-in live server.
Scaling past 64 live keys and avoiding full prefix verification at open
remain work for batch C.

## Milestones and remaining scope

1. **Continuous storage.** Separate bounded intake from blocking storage
   execution. Stream results with cancellation. Qualify checkpoint fairness,
   integrity scrubbing and retention under sustained load.
2. **Data model.** Stable table and column IDs, transactional DDL, defaults,
   renames, generated columns and online index builds. Support signed and
   unsigned integers, floating point, decimal, boolean, time, UTF-8, bytes,
   UUID, JSON and nested values. Specify NULL, casts, comparison and ordering.
   Test sparse schemas at 10, 1,500 and 100,000 logical columns. Add hash,
   ordered and composite indexes, zone maps and Bloom filters before bitmap,
   text, spatial and vector indexes. Rebuild and validate every index.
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
   tools. Add a Crank SDK, embedded C ABI, Arrow, Parquet, browser Wasm and
   container packaging. Test ownership and lifetimes at every boundary.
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
