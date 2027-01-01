# Single-shard execution and optional adapters

This is a design sequence. Current measurements apply to the particular
executables and workloads in their receipts. Budget memory separately for
the scanner, a live writer, pinned generations, client buffers, foreign
allocations and each additional shard. Measure binary size, peak RSS and
tracked heap for each configuration. No launch or compatibility promise
follows from the scanner footprint.

## Local correctness first

1. Preserve one ordered writer per shard. Record transaction identity,
   generation and commit sequence. Publish grouped mutations atomically
   after the selected durability barrier. Resolve lost replies by identity
   and verify exact retry contents. The [journal trial](service.md#tcp-cadence-and-journal-trials)
   isolates a candidate barrier and leaves the live protocol unchanged.
2. Pin an immutable manifest generation, committed high sequence and
   retained version set as one snapshot. Select the newest visible version
   per key and resolve tombstones before filtering. Require conflict checks
   for overlapping writes, atomic multi-row replay and bounded retention
   with explicit backpressure. Borrow lifetimes alone cannot enforce MVCC.
   Test concurrent histories against an independent model.
3. Seal pages under a bounded background budget. Publish a checkpoint
   through a durable generation switch. Keep old data until readers,
   recovery and retry windows release it. Exercise crashes before and
   after each switch and replay interrupted retries.

## Native boundary

Keep the default engine dependency-free. Any third-party integration
requires a separate opt-in target, pinned source and license review,
bounded input and output, allocation accounting, cancellation and a
fallback build. The [pinned Crank ABI](https://github.com/CristianNichifor/crank-lang/blob/6057e1315eb661cef838f783994c6f9b3f2bf5d3/SPEC.md)
passes byte slices as pointer and length. Foreign code cannot retain
their pointers or assume a trailing NUL. Keep unsafe calls in small
wrappers and test failure cleanup. Isolate components with unbounded
foreign allocations in a separate process.

| Candidate | First experiment | Acceptance gate |
| --- | --- | --- |
| SQL and pgwire | Map the [native typed subset](sql.md) to the same execution API as local calls. Optionally compare [libpg_query](https://github.com/pganalyze/libpg_query) parse trees. | Reject unsupported syntax and embedded NUL. Bound parser resources. Verify binding, types, nulls, errors, transactions and [protocol state](https://www.postgresql.org/docs/current/protocol-flow.html) against named drivers. |
| Linux async I/O | Compare synchronous writes with explicitly ordered write and [fsync completions](https://man7.org/linux/man-pages/man3/io_uring_prep_fsync.3.html). | Handle short writes, completion errors and cancellation. Keep buffers alive until completion and replay every crash boundary. |
| zstd and Arrow | Encode independently readable blocks and expose scoped result buffers. | Verify decoded size limits, corrupt inputs, ownership and fallback decoding. Measure projection bytes, CPU, RSS and density. |
| Object storage | Upload immutable segments under unique keys, verify length and contents, then publish a versioned catalog using [conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html). | Pin an object version for every range, validate the index and fetched blocks, exercise stale writers, ambiguous replies and missing objects. Evict only after recovery dependencies are durable. |

## Distribution after local replay

Separate a stable virtual partition identifier from its placement map.
Choose the number from load and memory measurements. Route related keys
together, test skew and fence migrations by epoch. Initially reject
cross-shard transactions. A later coordinator needs a consistent read
frontier, bounded fan-out, cancellation and a tested merge for partial
aggregates.

A replicated design needs durable log ordering, leader election, fencing,
quorum commitment, membership changes and recovery of lagging replicas.
A shared-storage design also needs durable WAL visibility and prevention
of writes from a stale owner. A lease without enforced fencing cannot
provide that guarantee. Test partitions, stale read paths and failover
before assigning recovery objectives. Single-process SIGKILL timings
exclude failure detection, election, transfer and client reconnection.

## Session and tenant limits

The [native pgwire experiment](pgwire.md) supports simple and
[extended queries](pg-extended.md) on IPv4 loopback. It serves a pinned
Column fixture or [published Hybrid history](hybrid-sql.md). Its fixed
grants are for isolated client tests only.

The [admission experiment](service.md#bounded-peer-admission) leases
one frame buffer at a time. A connection carries one ordered stream.
Future pgwire transaction pooling needs a separate state machine. Pin
the execution context through transaction end, abort or disconnect.
Account for prepared statements, portals, session settings, cancellation
and temporary objects before reusing a context. Limit per-tenant and
global work separately. Reserve SQLSTATE 53300 for connection exhaustion
in a future pgwire adapter. The current binary Busy reply has no SQL state.

Test database-per-tenant routing with an authenticated identity bound to
a server-owned directory capability. Never select a directory from a raw
client path. Include tenant and generation in cache and retry keys.
Retain capabilities and pinned files until all requests drain. Scrub
worker scratch and session state before reassignment. Verify wrong-tenant
denials, resource quotas, backup consistency and deletion across caches,
WAL history, checkpoints and remote copies. A shared WAL would also
require explicit tenant identity, replay and independent retention rules.

The current sizing trial uses separate directories and fresh processes.
It checks actual retained files and restored row identities. It cannot
establish the memory cost of idle tenants, isolation inside a shared
daemon or a safe tenant count. Directory entries and file blocks are
filesystem-specific. A 16 KiB buffer per 10,000 idle peers alone would
consume 156.25 MiB, before any worker arenas or kernel socket buffers.

The [CBT1 routing trial](service.md#tenant-routing-and-idle-memory)
measures a single read-only daemon separately from the directory sizing
trial. It pins a fixture manifest for each validated ID and reuses a
shared scratch buffer. It cannot authorize clients, route writes or
replace isolation tests for a production deployment.
