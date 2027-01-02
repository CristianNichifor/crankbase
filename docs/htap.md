# Concurrent current-state SQL

Select `htap` in Benchmarks on Linux. Each engine runs once, separately,
on the same runner. The [harness](../benchmarks/htap.py) seeds 4,096
keys and 32 groups, then starts three clients at a barrier. Each client
has one outstanding operation. A fourth connection reads on behalf of
the verifier. Setup and the final audit are outside timed intervals.

| Stream | Work | Independent check |
| --- | --- | --- |
| Writer | 128 conditional updates, scheduled 5 ms apart | Only groups 0 through 15 change |
| Analytics | 64 grouped sums, scheduled 10 ms apart | Each half must match a valid committed prefix at a common possible instant |
| Verifier | 128 updates to key 4095, scheduled 5 ms apart | On each acknowledgement another connection reads grouped sums and then the key's version and value |

Each successful mutation adds one to the total of its half. The oracle
reconstructs both histories, checks every group's sum and verifies the
complete final state. The verifier's own half must contain exactly the
just-acknowledged prefix. Every measured operation retains its schedule,
dispatch and completion timestamps. The overlap check intersects actual
client intervals. That cannot prove concurrent CPU execution inside the
server. A slow adapter can run behind schedule and accumulate substantial
delay. The report shows both scheduled and dispatch latency.

## Limits of the comparison

* [CrankBase](hybrid-sql.md#indexed-current-sql) uses Simple Query over
  loopback, an 8 MiB heap cap, 1,497 implicit zeros and a local synced
  sparse log. It serializes requests and scans current winners in memory.
* PostgreSQL uses psycopg, synchronous commits and an indexed table with
  three BIGINT columns and 1,497 zero-valued INTEGER columns to fit its
  heap tuple size. The conditional UPDATE returns the changed fields.
* ClickHouse uses HTTP and MergeTree with 1,500 UInt64 columns. One
  writer owns each mutated key. The adapter serializes both writers,
  including queue time in each sample. Reads remain concurrent.
  [An earlier trial](https://github.com/CristianNichifor/crankbase/actions/runs/53250795981)
  returned version 62 when 63 was required after simultaneous mutation
  submission. The cause remains open. Precheck, synchronous local ALTER UPDATE
  and postcheck are included in each write. Completion does not imply
  the same durability as a synced WAL.

No engine receives 100 million resident rows or 32 concurrent writers.
There is no background export in this run. Scaling requires a persistent
index beyond 4,096 hot keys, unified CBJ2 and PAX recovery, broader
column support and concurrent sessions beyond the eight-slot listener.
Treat the results as visibility and queueing evidence for this workload.

## Indexed scale sweep

Select sql-scale in Benchmarks. Each of 8, 16, 32 and 64 total sessions
uses half as writers. The mixed schedule adds one verifier and fills the
remaining slots with grouped readers. The verifier checks each writer-zero
acknowledgement on another session. The baseline uses just the same writers.
Each run starts with a fresh indexed store. The workload keeps one Python
driver CPU separate from the server where supported, reports the actual
placement and retains all scheduled, dispatch and completion times.

The indexed server allocates buffers for its granted slots, up to 64.
This is the single-writer compact fixture. The trial does not run online
export. Differences include server contention and client scheduling.
The last percentile can equal the maximum at small sample counts.
