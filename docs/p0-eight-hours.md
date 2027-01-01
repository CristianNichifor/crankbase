# CrankBase P0 · Eight-hour implementation plan

Target at least **two substantial PRs per hour**, 16 across eight hours.
Aim to merge each pair in its hour. Track prepared, submitted, verified
and merged counts separately. Each change needs working code, independent
checks and evidence appropriate to its scope. Start native SQL, transaction
semantics and authorization in parallel with storage work. Keep experimental
features isolated until their dependencies and correctness gates pass.

## Delivery record

All 16 planned batches merged into dev. The [sixteenth test run](https://github.com/CristianNichifor/crankbase/actions/runs/53090017528)
accounted for 471 methods. Follow-ups 17–19 added matched controls,
smaller sync intervals and [full-size rollover evidence](evidence/endurance-e1debfb.md).
The [nineteenth test run](https://github.com/CristianNichifor/crankbase/actions/runs/53096426174)
accounted for 477 methods and 612 fixed fault cases. Other injections
inside individual methods have separate scopes. The
[roadmap](roadmap.md#access-paths) describes which features work together.

| Batch | PR | Merge | Topic |
| ---: | --- | --- | --- |
| 01 | [#45](https://github.com/CristianNichifor/crankbase/pull/45) | [52cb5bd](https://github.com/CristianNichifor/crankbase/commit/52cb5bd66611c250c24ed5d8d48fa56674bf315c) | export evidence |
| 02 | [#46](https://github.com/CristianNichifor/crankbase/pull/46) | [c00bbac](https://github.com/CristianNichifor/crankbase/commit/c00bbaccef1ddbe278e2a8c85a7856078dd9bd27) | periodic export |
| 03 | [#47](https://github.com/CristianNichifor/crankbase/pull/47) | [981dd5e](https://github.com/CristianNichifor/crankbase/commit/981dd5efbb0d676b8ea4da029f9f1edcced034ac) | online intake |
| 04 | [#48](https://github.com/CristianNichifor/crankbase/pull/48) | [92c8de0](https://github.com/CristianNichifor/crankbase/commit/92c8de019b8869fe328690e72c802849cf9454f4) | retry evidence |
| 05 | [#49](https://github.com/CristianNichifor/crankbase/pull/49) | [a4208b0](https://github.com/CristianNichifor/crankbase/commit/a4208b0b9d77b1217aa442b2c331f8726a5aa1da) | reader churn |
| 06 | [#50](https://github.com/CristianNichifor/crankbase/pull/50) | [6f10253](https://github.com/CristianNichifor/crankbase/commit/6f10253d10daa4728f39e269add895057f458923) | hot index |
| 07 | [#51](https://github.com/CristianNichifor/crankbase/pull/51) | [8563242](https://github.com/CristianNichifor/crankbase/commit/8563242ed5ddf7a2d824e0cd6c9f5933073ce676) | sparse directory |
| 08 | [#52](https://github.com/CristianNichifor/crankbase/pull/52) | [d1c34f3](https://github.com/CristianNichifor/crankbase/commit/d1c34f3fcd6a7d5602e5d1b1ad9af6921a64d5c1) | sparse deltas |
| 09 | [#53](https://github.com/CristianNichifor/crankbase/pull/53) | [28d66c9](https://github.com/CristianNichifor/crankbase/commit/28d66c9c8412297c177581b6a26f654f5a2663c3) | row transactions |
| 10 | [#54](https://github.com/CristianNichifor/crankbase/pull/54) | [f159935](https://github.com/CristianNichifor/crankbase/commit/f15993537a4cef74283451cf03cbe10f1d0ee841) | query grants |
| 11 | [#55](https://github.com/CristianNichifor/crankbase/pull/55) | [836323d](https://github.com/CristianNichifor/crankbase/commit/836323dc8b8d1c761021d08bd3baf39fccd0225a) | sql bind |
| 12 | [#56](https://github.com/CristianNichifor/crankbase/pull/56) | [4defb66](https://github.com/CristianNichifor/crankbase/commit/4defb664f7b8785af1a32c3dad164e12f65666d8) | sql execute |
| 13 | [#57](https://github.com/CristianNichifor/crankbase/pull/57) | [df02ec8](https://github.com/CristianNichifor/crankbase/commit/df02ec8353f156b9433e760f5e62595e042df7e7) | pg simple |
| 14 | [#58](https://github.com/CristianNichifor/crankbase/pull/58) | [1f989e9](https://github.com/CristianNichifor/crankbase/commit/1f989e9854ecab6db9115dc9514f18072e035202) | pg extended |
| 15 | [#59](https://github.com/CristianNichifor/crankbase/pull/59) | [d605ee5](https://github.com/CristianNichifor/crankbase/commit/d605ee5e5533718d56553cd55f50da138151cd9c) | adaptive density |
| 16 | [#60](https://github.com/CristianNichifor/crankbase/pull/60) | [97e45dd](https://github.com/CristianNichifor/crankbase/commit/97e45ddb3a3e8ed5c47a7c595ab161f555da2f9f) | mixed qualification |
| 17 | [#61](https://github.com/CristianNichifor/crankbase/pull/61) | [bc0f89b](https://github.com/CristianNichifor/crankbase/commit/bc0f89b8642e354d1ee937dce018449095fa3010) | export control |
| 18 | [#62](https://github.com/CristianNichifor/crankbase/pull/62) | [8b51d3c](https://github.com/CristianNichifor/crankbase/commit/8b51d3cdf57216cc641237ede3ed7d9919a2804d) | short syncs |
| 19 | [#63](https://github.com/CristianNichifor/crankbase/pull/63) | [e1debfb](https://github.com/CristianNichifor/crankbase/commit/e1debfb3611254e582b4cc80a1de5f14ff48c821) | generation endurance |

## Baseline and decision

Use [merged dev f59b888](https://github.com/CristianNichifor/crankbase/commit/f59b88890209cba2910e748860624ca3286555ad)
and the compiler in `tools/crank-revision` as the comparison point.
[Linux tests](https://github.com/CristianNichifor/crankbase/actions/runs/53057526514)
accounted for 401 methods, 612 fixed fault cases and 17 separate generation
faults. The generation faults use eight-row spans.

| 64 clients, 6,400 scheduled writes/s | Unpaced | 96 MiB/s |
| --- | ---: | ---: |
| [PR](https://github.com/CristianNichifor/crankbase/actions/runs/53055610669) client p50 / p99, ms | 10.730 / 1,875.830 | 1.626 / 1,640.329 |
| [Merged dev](https://github.com/CristianNichifor/crankbase/actions/runs/53057526523) client p50 / p99, ms | 10.937 / 2,972.100 | 1.918 / 3,643.615 |
| Merged dev exporter lifetime, s | 6.218 | 13.879 |
| Merged dev longest exporter file sync, s | 3.195 | 3.795 |
| Merged dev peak scheduled requests awaiting replies | 19,328 | 7,615 |

Both runners exposed two physical cores according to their topology.
The driver and exporter shared a core. During the longest paced file sync
on merged dev, 768 replies arrived and due requests awaiting replies grew
from zero to 7,104. This count includes work outside the server. Recompute
it at each reply as arrivals due before the timestamp minus earlier replies.
The overlap warrants an experiment. It cannot identify device queue depth,
dirty bytes or physical media. Keep pacing opt-in.

## Eight-hour delivery queue

Each numbered item is a proposed independently testable PR. Hours specify
delivery targets. Begin later work early on disjoint files and fixtures.
The first two hours are detailed in the storage and admission sections.

| Hour | First PR | Second PR |
| --- | --- | --- |
| 1 | **01 · Storage evidence.** Replay per-file sync intervals, scheduled and submitted backlog, ACK progress and recovery hashes. Reject tampered traces. | **02 · Incremental sync.** Implement 4 and 8 MiB controls, crash gates and matched foreground benchmarks against 01. |
| 2 | **03 · Bounded intake.** Add online request and byte reservations, unambiguous Busy and deterministic stall tests. | **04 · Retry under load.** Exercise 03 with timed retries, lost replies, disconnects and independent durable-state reconciliation. Report goodput and rejected work. |
| 3 | **05 · Rotation pressure.** Exercise staggered reader churn, delayed export, ring reuse, restart and refusal through generation 128. | **06 · Hot index.** Prototype a capped key-to-version index with reusable slots and collision tests. Compare 64, 1,024 and 4,096 keys against a reference map. Refuse exhaustion safely. |
| 4 | **07 · Sparse directory.** Build a paged column directory reader and writer, validate ordering, lengths and checksums, and measure 10 to 100,000 logical columns. | **08 · Sparse updates.** Add an isolated delta journal encoder and replayer with base-version checks, exact retry, torn-tail and reconstruction tests. Keep CBJ2 unchanged. |
| 5 | **09 · Transaction visibility.** Implement an experimental atomic multi-key batch with conflict checks, pinned reads and crash replay against serial histories. | **10 · Authorization.** Require a deny-by-default query context in the new execution path. Test tenant binding, projection, row filtering and write checks across snapshots and retries. |
| 6 | **11 · Native SQL.** Build a bounded Crank tokenizer, parser and binder for a typed SELECT subset. Reject unsupported commands and ambiguous identifiers. | **12 · Execute SQL.** Route authorized filters, projection, COUNT, SUM and LIMIT to existing scans. Compare results and errors to an independent oracle. Verify restricted columns stay unread. |
| 7 | **13 · PostgreSQL wire.** Exercise startup, simple query, typed rows, errors, recovery and disconnects through the authorized executor using psql on isolated loopback. | **14 · Driver integration.** Implement bounded Parse, Bind, Describe, Execute and Sync for supported statements. Run parameterized Python and Go client tests including NULLs and error recovery. |
| 8 | **15 · Storage density.** Compare plain, constant, RLE and packed integer blocks with adaptive fallback, exact decode and malformed-input tests. Count metadata and scratch memory. | **16 · Integrated qualification.** Add a hosted mixed workload with concurrent SQL reads, authorized writes, rotation, restart and retries. Verify read versions, permissions and durable results independently. |

### How to sustain the cadence

- Start independent Codex workers for storage, I/O evidence, recovery,
  admission, load generation, index and format experiments, transaction
  histories, permissions, SQL, protocol and client fixtures. Give each a
  file boundary, interface, test command and completion condition. Add
  reviewers where shared formats or durability boundaries change. Prefer
  Codex workers. Use Astra only if a concrete capability gap requires it.
- Review progress every 15 minutes. A worker repeating the same failure
  without new evidence should report its reproducer immediately. Preserve
  useful changes, stop redundant work and restart with a narrower scope
  or reassign the blocker. Leave active builds and CI waits undisturbed.
- Keep two locally checked candidates ahead. Sequence 01 → 02, 03 → 04,
  09 + 10 + 11 → 12 → 13 → 14, then 16 against verified dependencies.
  Start client fixtures against expected transcripts before 13 lands.
  Move independent items forward if a dependency slips. Never count a
  skeleton, documentation edit or split test as a completed feature PR.
- One active PR in hosted CI. Refresh from latest dev, rebase locally,
  sign every commit with the crank-lang identity and verify signatures.
  Run required tests and relevant benchmarks concurrently on the exact
  head. Replay receipts and merge passing heads into dev only. Confirm
  post-merge results and stop promotion on a regression. With one PR slot,
  two merges per hour require an average cycle of at most 30 minutes
  including queues, fixes and review. Report any shortfall explicitly.
- Keep the default runtime dependency-free. SQL runs inside CrankBase.
  External clients are CI fixtures. Expose no unauthenticated public
  listener. A permission bypass, ambiguous commit, incorrect result or
  broken recovery blocks merge. Keep failed performance experiments
  opt-in and document the result. Preserve the FSL and Apache boundaries.

### Shared runners and host policy

Hosted Linux CI is the primary performance environment. Keep the 64-client
6,400/s workload even on two-core runners and add 16 and 32 client load
points. Compare against same-run controls. Record core sharing, scheduler
delay, sync intervals, memory and offered versus completed load. Report
every miss, including noisy runs. Track the sub-millisecond p99 objective
here as well as on isolated hardware. Never substitute a quieter host for
a failing CI result.

Keep local checks focused. Allow at most one optional host benchmark
during this window, only after observing sustained idle CPU and disk,
ample free memory and disk, and no competing user work. Skip it on
uncertainty. Stop if host activity resumes. Label any result separately
with its revision, configuration and affinity. Do not provision paid
infrastructure.

## PRs 01–02 · Isolate storage interference

- **Storage worker** owns `engine/hybrid/journal_pax.crk` and exporter
  entry points. Keep unpaced and 96 MiB/s controls. At the same pacing,
  add opt-in 4 and 8 MiB payload intervals using the pinned
  `core:fs.sync` on the open segment. Count actual emitted bytes, track
  overshoot at slice boundaries and record the last partial interval.
  The pin exposes a blocking sync. This tests periodic barriers. It does
  not implement asynchronous range writeback. If needed, prepare a
  separate Crank API proposal for range hints and their failure semantics.
- **Recovery worker** owns the generation fault gate and native fixtures.
  The existing exporter already syncs the completed segment once and the
  index separately. Retain the final segment, index, manifest and directory
  barriers. Fail the first, interior and final sync, kill around publication,
  restart twice and compare every acknowledged version with the independent
  model. Retain the source journal until durable publication and pin release.
  Verify the no-extra-sync path on spans below one interval.
- **Evidence worker** owns `benchmarks/generation_io.*` and
  `benchmarks/export_load.py`. Distinguish intermediate segment syncs
  from file completion in the trace verifier. Verify byte offsets, barrier
  order, final hashes, cutover and recovery. Reject missing or reordered
  events. Report backlog at sync entry and exit, longest reply gap and
  foreground WAL sync times. Preserve raw timestamps and trace hashes.

Use the same sealed 65,536 × 1,500 input and scheduled second window in
fresh stores. Include a writer-only control. Rotate mode order across
three hosted repetitions when runner capacity permits. Report each run,
including exporter completion after the last scheduled wave. Extend the
load through export completion in a separate endurance trial. A fixed
window can move a stall outside the observation period. Never pool machine
types or use a shorter final sync as the sole success criterion.

## PRs 03–05 · Bound admission and test sustained rollover

- **Admission worker** owns `transport.crk` and `online.crk`. Trace the
  existing pooled admission experiment before adapting it. Its budgeted
  path currently requires more than 64 peer slots, while the online live
  buffer requires exactly 64. Keep the two behaviors separate. Count
  reserved requests and bytes before staging. Test caps of 16, 32 and 64
  with a 10 ms age budget for unsubmitted work. Release reservations on
  completion, disconnect, malformed input or rejection. Keep the current
  exact retry and storage-capacity responses distinct from transient Busy.
  Preserve framing and never reject an admitted durable mutation as Busy.
- **Load worker** owns the client schedule and result verifier. Inject
  5, 50 and 500 ms storage stalls. Record attempted sends, Busy responses,
  retries, timeouts, duplicate ACKs, unique durable mutations and unresolved
  outcomes. Use bounded jittered retries with the original identity and
  scheduled timestamp. Include rejected work in the offered-load summary.
  A synchronous writer cannot send Busy during a blocked sync. If the
  response deadline fails, measure that failure and design a separate
  bounded intake loop before promising a wall-clock limit.
- **Scale worker** owns a separate rollover fixture. Rotate readers across
  generations 15–19 and 127–128 with a delayed exporter, corrupt pin,
  interrupted switch, stale reader and restart. Verify exact retries,
  selective reclamation, capacity refusal and no deletion of pinned data.
  Run the 17-generation full-size case only on a provisioned hosted runner
  after checking space for retained segments, journals and temporary files.
  Keep reduced fixtures and full-size evidence separate.

## Decision at hour eight

Record the 16 planned PRs by status, SHA, evidence links, unresolved
risks and next action. Continue queued work in order without skipping gates.

1. **Correctness first.** Any lost acknowledged write, duplicate effect,
   broken snapshot, missing barrier or silent capacity overflow blocks
   adoption. Match final state and retry results against the oracle.
2. **Measure service quality.** Record scheduled client p50/p95/p99/p99.9,
   maximum, server commit distribution, goodput, outstanding bytes, Busy
   rate, recovery time, tracked heap, RSS and export backlog. Compare
   16/32/64 clients. Require export-window p99 below 15 ms and report the
   separate relative interference target below 15% against matched
   foreground-only p99. Require the exporter to keep up across rotations.
   Reject apparent wins achieved by shedding or postponing work.
3. **Qualify separately.** Target durable write p99 below 1 ms and selective
   read p99 below 2 ms on a documented NVMe host with three verified
   physical cores for writer, exporter and driver. Check affinity and
   sibling masks before and after each trial. Record offered rate and
   durability mode. Mark this gate unmeasured on shared two-core runners.
   No rental, stable release or default change is implied by this plan.

## Longer-term acceptance beyond the prototypes

| Phase | First deliverable | Proof before expanding scope |
| --- | --- | --- |
| P0 scale and transactions | Model a bounded hot key index with spill, paged sparse column directories and generation retirement. Define atomic multi-row commits, snapshot conflict handling and retention. | Compare 10, 1,500 and 100,000 logical columns at varied density. A 24-byte entry costs 2.4 MB for 100,000 populated columns before data. Test pagination, exhaustion, restart and concurrent histories against an independent model. |
| P1 density and permissions | Plain fallback, constant/null, RLE and frame-of-reference trials, versioned sparse WAL deltas and mandatory query context on every access path. | Measure total stored bytes including metadata and WAL, decode CPU and read latency. Treat 6–10× as a workload target. Verify deny-by-default behavior, policy changes, row filtering and column restrictions across reads, writes and exports. |
| Interfaces | Start with one documented SQL subset, pgwire client tests and a versioned experimental C ABI. Add Arrow, Parquet and Wasm incrementally. | Publish a driver and feature matrix. Test transaction semantics, unsupported statements, buffer lifetimes and memory accounting. A parser alone provides no execution compatibility. |
| Tenancy and recovery | Authenticate tenant routing, enforce quotas, archive the journal and restore a tenant to a chosen LSN before adding remote immutable segments. | Verify cross-tenant separation, backup consistency, restore drills, interrupted uploads and writer fencing. Require separate evidence for failover and distributed transactions. |

Follow the [adapter policy](adapters.md) for any optional native library.
Keep the default engine in Crank with zero third-party runtime dependencies.
These phases are ordered by dependencies and carry no release dates.
