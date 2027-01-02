# Independent live SQL reader

The experimental [pg_live_reader](../engine/hybrid/pg_live_reader.crk)
runs on a separate trusted loopback listener beside `pg_live_runs`. Start
both processes with the same working directory containing `store/WINNERS`,
`store/LIVE.BASE` and `store/LIVE.WAL`. Each listener needs its own
Crank server grant. The reader opens the store through a read-only
directory capability. It never acquires `LIVE.WRITER`, syncs the directory,
repairs a tail or accepts mutations. INSERT, UPDATE and DELETE return
SQLSTATE 25006.

## What a query sees

At startup the reader validates and pins the immutable WINNERS descriptor.
Every statement opens one LIVE.WAL descriptor, obtains both its size and
bytes from that descriptor, then checks the linked sealed windows and
replays the bounded tail. A simultaneous WAL rename cannot switch a read
between two heads. Every refreshed prefix must extend the previous one
seen by this process, even across peers. A missing, malformed, rewound or
divergent prefix returns 58030. Restarting clears the in-memory history
check. Recovery and prevention of trusted-file rollback belong to the
writer and operator.

The listener checks for source retirement at startup and after pinning
each statement. A LIVE.CUTOVER marker or published online/store stops
startup with exit status 4. A running reader returns 58030 on subsequent
reads. A statement that passed the check before retirement can finish
on its pinned image. Start a new reader at the destination to follow
new writes there.

The supported queries share the writer's read implementation and fixed
three-column grant. A key contributes its latest visible version before
filtering. For example, after a write acknowledgement, obtain a watermark
from the **writer** with the first statement and use it as the minimum
LSN on a reader.

```sql
SELECT crank_lsn();
SELECT COUNT(*) FROM data WHERE c1>1 AT LEAST LSN 259;
SELECT SUM(c2) FROM data AT LEAST LSN 259;
SELECT c0,c1,c2 FROM data WHERE c0=1 AT LEAST LSN 259;
```

A future minimum returns 40001. Older minima may see newer updates.
Statements on a connection can see different prefixes.

**Visibility can precede durability.** The writer publishes a new WAL
by rename before its final directory sync and before sending the ACK.
A reader can report the new LSN during that interval. Treat an LSN from
this listener as a visibility watermark only. A successful read alone
cannot establish that a write survived a power failure.

## Evidence and bounds

The [native checks](../benchmarks/test_pg_live_reader.py) use
[Linux test gates](../benchmarks/live_reader_gate.c) to pause one reader
with the old head open, then pause the writer just after the change-257
rename. A second reader sees the new head before directory sync. The
first reader returns its old sum and sees the new head on the next
statement. The checks also cover invalid tail bytes, sealed corruption,
rollback, a resealed fork, write refusal and source retirement.

The listener uses the same bounded 4,096-change history as the writer.
Revalidating and replaying that history on each query costs work and I/O.
The native CI build uses an 8 MiB tracked heap cap. Neither resident memory
nor latency follows from that cap. Sessions within one listener still
share one event loop. This fixture has no login, TLS or transaction-wide
snapshot.

## Comparing listener placement

The [overlap probe](../benchmarks/live_runs_overlap.py) runs four fresh
stores in shared, separate, separate, shared order. Both readers use the
same listener within a trial. In shared mode the writer serves those
connections too. In separate mode a second process serves both readers.
The test records one update, SUM and COUNT per race, then checks SUM and
the watermark after acknowledgement. It checks every changed key after
restarting the writer. Replay recomputes overlap and checks whether both
answers admit one common publication instant.

The reported times include loopback and client scheduling. Overlap means
that both requests were outstanding at the client. A separate reader
pays for a fresh tail check on every statement. The two processes can
also consume more memory than the shared listener. This probe cannot
establish actual parallel execution or a service latency guarantee.

The [handoff test](../benchmarks/test_live_handoff.py) leaves the source
reader connected while the writer stops and a successor is published.
After a successor write, an unqualified read on the old connection must
fail with SQLSTATE 58030. Reconnect using the successor root. The
[cutover procedure](winner-runs.md#online-preparation-and-stopped-writer-cutover)
defines how to reconcile retries.
