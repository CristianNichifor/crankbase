# Storage and local-first platform roadmap

This queue extends the [product roadmap](product-roadmap.md). Each gate
requires reproducible evidence on the same execution path. Combining
results from separate listeners would conceal their different limits.

## Demonstrated scope through dev 6f9b01d

| Component | Evidence and boundary |
| --- | --- |
| Page formats | [CBPE](page-envelope.md) covers dense u64 layouts. [Typed zones](catalog.md#optional-numeric-zone-maps) skip files in a separate optional manifest format. Full scrub still reads every file. |
| Parallel reads | [One and four participants](parallel-scan.md) matched the scalar model. The pinned compiler serializes tasks under a heap cap. |
| Live SQL | [Two cutovers](winner-runs.md#current-aggregates) preserved COUNT and SUM over 65,537 base keys. The listener serializes statements. |
| Browser | [Chrome](browser.md) reopened plain and sealed pages after navigation. Both Wasm emitters also passed the host model. Same-origin key persistence leaves device recovery and revocation open. |
| Local applications | Prefix lookup covers 64 slots per block. Row changes resume by sequence and checksum with up to 32 intact batches per reply. No cross-device reconciliation yet. |
| Recovery | [CBIG0002](anchored-restore.md) records commit ends. The object provider operates on a private local directory. Old grouped files lack those boundaries and are rejected. |

## Storage first

1. Exercise the [CBPE envelope](page-envelope.md) on both dense layouts.
   Check the version, identity, extent, padding and CRCs before decoding.
   Require retained fixtures, migration and rollback drills, catalog mapping
   and an independent reader before freezing any public format.
2. Exercise [numeric zone maps](catalog.md#optional-numeric-zone-maps) on typed stores. Check NULL counts and inclusive
   boundaries against full scans. Report pages actually opened and retain a
   full scrub path. Extend projection after filtering to variable columns.
   Measure encoded and plain reads with the same validation and predicates.
3. Exercise [WINNERS](winner-runs.md) through all 16 durable windows.
   Crash before and after each publication, reopen, retry and compare with
   a row model. [Separate readers](live-reader.md) and [live preparation](winner-runs.md#online-preparation-and-stopped-writer-cutover) now need qualification under sustained load.
   Include deletes, NULLs and predicates that match only stale versions.
4. Qualify [partitioned PAX reductions](parallel-scan.md) against the scalar
   oracle before adding parallel groups and sorts. Record worker overlap,
   scratch, stacks and process RSS alongside any speed comparison.
5. Converge these paths under one SQL listener. Repeat the three-stream
   [HTAP trials](scorecard.md#january-qualification) with real export,
   independent post-commit reads and scheduled latency. A 100-million-row
   generated scan cannot qualify a persisted concurrent workload.

## Offline applications

The [OPFS adapter](browser.md), [authenticated page wrapper](sealed-pages.md),
[local prefix index](local-search.md) and [Row change reader](row.md#offline-change-capture)
are independent building blocks. The next gates cover their integration.

- Give the browser host immutable page storage with retry and corruption
  checks. Exercise both Wasm backends, then real browser reopen, quota,
  interrupted writes and contention across tabs.
- Bind authenticated pages to tenant, database, key epoch and page identity.
  Before remote sync, require trusted snapshot freshness, key provisioning,
  rotation, revocation and recovery. Keep managed services outside the engine.
- Resume Row changes only at complete transaction boundaries. Require
  durable stream identity, retention gaps and snapshot handoff before
  subscriptions. Define explicit application conflict semantics and test
  convergence under duplicate, reordered and disconnected delivery.
- Keep local prefix search bounded and rebuildable from authorized records.
  Check replacement, removal, capacity failure and permission revocation
  before persisting or sharing an index.

## Hosted deployment

- [Restore grouped commits](anchored-restore.md) only at recorded ends. Exercise backup on a
  separate store and compare every restored key. Publish immutable objects
  before a conditional manifest update, verify every range on read and
  delay reclamation until all pinned readers and backups release it.
- Gate public SQL and binary sessions on authentication, encrypted transport,
  session reset and policy revalidation. Test tenant isolation through cache
  hits, prepared statements, exports, subscriptions and pooled worker reuse.
- Measure tenant admission under a shared global memory budget, including
  descriptors, queues and slow clients. Track fairness, cancellation,
  overload and backlog at fixed offered rates. The existing read-only
  tenant test does not qualify concurrent authenticated writes.
