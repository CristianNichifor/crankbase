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
checks the bounded tail against its previous pin. A simultaneous WAL rename cannot switch a read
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
SELECT c1, AVG(c2) FROM data GROUP BY c1 AT LEAST LSN 259;
SELECT c0,c1,c2 FROM data WHERE c0=1 AT LEAST LSN 259;
```

See [grouped current reads](winner-runs.md#grouped-current-reads) for
NULL semantics, fixed group capacity and numeric results.
A future minimum returns 40001. Older minima may see newer updates.
Statements on a connection can see different prefixes.

**Visibility can precede durability.** The writer publishes a new WAL
by rename before its final directory sync and before sending the ACK.
A reader can report the new LSN during that interval. Treat an LSN from
this listener as a visibility watermark only. A successful read alone
cannot establish that a write survived a power failure.

## Revalidating a growing tail

The default reader replays the full tail at startup. For each statement
it checks the base binding and rereads the active and sealed WAL bytes.
It checks each seal, link, header, extent, LSN and live count. Every
previously accepted row must still match in all five fields. Only a
version-one insert increases the live count. Each conditional DELETE
reduces it by one. A cached tombstone still depends on the verified
page containing the previous live row. SQL cannot reuse a deleted key.
New rows go through the full key and version checks. A failed refresh
leaves the previous pin intact.

The reader records which immutable pages each replay actually probed
in one 32-bit mask per run, 1,024 bytes at the 256-run limit. It includes
misses in newer runs that required searching an older run. A refresh
reads and verifies each distinct page in that set once before reusing
the prefix. New tail rows may probe the same pages again. Aggregate scans
and point projections retain their own read checks. There is no cache of
decoded base pages.

The [full replay control](../engine/hybrid/pg_live_reader_full.crk)
performs all lookups again for each statement. A [Linux read trace](../benchmarks/live_read_trace.c)
counts full 5,120-byte positioned reads for a watermark query over
64 distinct updates on one page. The native test requires 64 reads
for full replay and one for the incremental reader. After one update on
a second page it requires 65 and two respectively. These counts describe
the controlled fixture. They do not measure physical disk access or time.

## Evidence and bounds

The [native checks](../benchmarks/test_pg_live_reader.py) use
[Linux test gates](../benchmarks/live_reader_gate.c) to pause one reader
with the old head open, then pause the writer just after the change-257
rename. A second reader sees the new head before directory sync. The
first reader returns its old sum and sees the new head on the next
statement. The checks also cover invalid tail bytes, sealed corruption,
rollback, a resealed fork, write refusal and source retirement.

The listener uses the same bounded 4,096-change history as the writer.
Reading and checking that history on each query costs work and I/O.
The native CI build uses an 8 MiB tracked heap cap. Neither resident memory
nor latency follows from that cap. Sessions within one listener still
share one event loop. This fixture has no login, TLS or transaction-wide
snapshot.

## Comparing listener placement

The [overlap probe](../benchmarks/live_runs_overlap.py) runs eight fresh
stores in forward and reverse order across four modes. Both readers use the
same listener within a trial. In shared mode the writer serves those
connections too. In every other mode a second process serves both readers.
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

## Optional durability watermark

For a separate reader that must wait for the WAL directory sync, start
[pg_durable_runs](../engine/hybrid/pg_durable_runs.crk) first. Then
start [pg_durable_reader](../engine/hybrid/pg_durable_reader.crk) in the
same working directory. Both use the same trusted loopback grant model,
SQL subset, 4,096-change limit and source retirement checks as the
ordinary fixtures. Both are experimental.

The durable writer acquires the usual exclusive lock, verifies the WAL
and syncs the directory during recovery. At first use it creates
store/LIVE.DURABLE from this recovered history. If a valid marker
already exists, recovery verifies that it covers a prefix of that
history before advancing it. A damaged or divergent marker prevents
startup. After each new commit completes WAL file and directory sync,
the writer atomically replaces the marker and syncs its name before
sending the ACK. A publication error stops the writer. Retry the
original conditional request after recovery.

The durable reader opens the marker **before** pinning the WAL. It
verifies the entire marker against the corresponding prefix and clips
both query input and crank_lsn() to that boundary. A newer visible
WAL alone cannot advance it. The reader needs no write or sync
authority. A missing marker blocks startup. A missing or invalid
marker on a running reader returns 58030. A minimum LSN beyond the
verified boundary returns 40001. The ordinary pg_live_runs writer
does not maintain the marker. Restart the durable writer at the new
root after checkpoint cutover before opening a durable reader there.

[The 56-byte marker](../engine/hybrid/live_barrier.crk) stores seven
little-endian u64 fields. They hold magic 0x31444c43, the LIVE.BASE
checksum, highest LSN, live key count, change count, ordered input
digest through that change and checksum over the first 48 bytes.
The ordered digest extends the immutable input checksum with each
40-byte mutation, including superseded values. FNV-1a checksums
detect accidental damage. They provide no cryptographic authentication
or protection against a coordinated rollback on an untrusted filesystem.

A durable read can still precede a client ACK. The writer may die after
the WAL barrier and before returning a response. An old marker can lag
until the writer recovers. Each statement revalidates the full bounded
tail, and each new durable commit pays for an additional atomic file
replacement. Latency and power-loss behavior remain unqualified.

[Native checks](../benchmarks/test_pg_durable.py) pause change 257
immediately after the WAL rename. While the ordinary reader can see
the new row, running and newly opened durable readers still see the
previous LSN. The [Linux gate](../benchmarks/durable_gate.c) also
injects directory sync failures, a marker rename failure and process
kills before and after the marker becomes visible. Recovery checks
cover UPDATE and DELETE failures, exact retries, superseded changes
and foreign store bindings. A durable reader keeps seeing the prior
row until the marker includes its tombstone.

The hosted overlap receipt runs shared, full replay, incremental and
durable-watermark listeners in forward and reverse order on fresh stores.
Full and incremental use the same writer. The durable pair changes both
processes and includes watermark publication in write latency. Each race
must admit one publication order, followed by exact post-ACK SUM and LSN
checks and restart verification. These short samples measure client
intervals. They cannot establish sustained throughput or a p99 bound.
