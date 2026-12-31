# Persisted CLI comparisons

Use the optional manual Linux job for a fresh-process comparison of
CrankBase, [DuckDB](https://duckdb.org/docs/stable/clients/cli/overview)
and [ClickHouse local](https://clickhouse.com/docs/operations/utilities/clickhouse-local).
The other databases run as independent tools. They are never linked into
CrankBase. The [download script](../benchmarks/database_tools.sh) verifies
the SHA-256 of both release archives before extracting the two executables.

```sh
gh workflow run column.yml --ref dev -f profile=chunk -f databases=true
```

## What is measured?

Each engine materializes its own native table before timing reads. There
are 65,537 rows and 1,500 unsigned 64-bit columns. Cell (r, c) equals
`(17*r + 31*c + 7) % 1024` using zero-based indices. The input repeats
every 1,024 rows, making it compressible. DuckDB creates a persistent
table from range. ClickHouse creates a MergeTree ordered by an empty
tuple. CrankBase loads two batches of 65,536 and one row. Loading and
data generation are excluded from read medians.

| Query | Independent result checks |
| --- | --- |
| Checksum | Row count, rows where column zero is below 256, sum of all cells, and sum of qualifying cells weighted by one-based column number. |
| Projection | Count of qualifying rows and sum of column 1,499 for those rows. |

The wide SQL query adds balanced expressions and uses conditional
aggregation. At this scale even a conservative upper bound on the weighted
sum fits a signed 64-bit integer. The harness checks every returned field
against the Python model, including CrankBase-specific page accounting.
The same tables serve both queries. SQL text, versions, binary hashes,
CPU affinity, file sizes and raw measurements are in `databases.json`.

After one warm-up per query, six checksum rounds cover every order once.
Eight projection rounds rotate and reverse the four paths, including
[selective verification](storage.md#indexed-projections). Each path occupies
each position twice. Index construction is timed separately. Separate
instrumented CrankBase builds count regular-file bytes returned by read
and pread, including metadata. These counts cannot establish physical disk
traffic or page cache misses. Each read is a new process confined to the same logical
CPU with taskset. SQL query parallelism is set to one. The OS page cache
is uncontrolled. GNU time reports peak process RSS in KiB. No cross-engine
memory cap is imposed. CrankBase retains its 4 MiB reader heap limit.

## Interpretation

Wall time includes starting a process, opening a table, SQL parsing and
planning where applicable, verification, output and exit. CrankBase uses
fixed operations and validates its snapshot. The SQL engines can exploit
different compression, pruning and projection strategies. The checksum
rate divides logical uncompressed bytes by median wall time. Physical
device bandwidth and per-kernel execution time are outside this test.
The projection reports latency only. Full-table logical throughput would
inflate the apparent rate when most columns can be skipped.

Use the results for this specific CLI use case. Server throughput,
prepared statements, cold storage, concurrency, broader datasets and
production memory requirements need separate measurements.

## 65,537-row result

[Run 52994665569](https://github.com/CristianNichifor/crankbase/actions/runs/52994665569)
used an AMD EPYC 9V74, one allowed logical CPU, CrankBase `72d7497`,
Crank `6057e13`, DuckDB 2.0.1 and ClickHouse local 26.8.82.12.
The [original JSON](evidence/databases-72d7497.json) includes the SQL,
host, binary hashes and observations. Each query matched the oracle in
its warm-up and all six measured rounds.

| Engine | Full checksum ms | Full peak RSS KiB | Projection ms | Projection peak RSS KiB | Files after load (bytes) |
| --- | ---: | ---: | ---: | ---: | ---: |
| CrankBase | 521.218 | 4,536 | 464.068 | 4,484 | 789,504,296 |
| DuckDB | 804.221 | 280,544 | 52.190 | 45,886 | 131,608,576 |
| ClickHouse local | 2,594.649 | 605,356 | 508.372 | 257,600 | 100,188,174 |

RSS columns are medians of process peaks. File totals include metadata.
The full checksum favored CrankBase. DuckDB completed the projection
about 8.9 times faster than CrankBase and stored the table in about one
sixth of the space. The [CrankBase reader](storage.md) validates all
segment bytes even on a projection. Investigate how much time goes to
validation, decoding and aggregation before changing the layout. Any
alternative must keep corruption detection and retry guarantees intact.

This comparison covers two operations and one runner. The 1.509 GB/s
CrankBase checksum result includes reading the persisted snapshot.
The generated-page rates in the [scorecard](scorecard.md) cannot be
substituted into this table.

## Indexed projection trial

[Run 53000270116](https://github.com/CristianNichifor/crankbase/actions/runs/53000270116)
compared the two CrankBase paths on the same files using one logical CPU
on an AMD EPYC 9V74. The [receipt](evidence/databases-ea0ac0a.json)
records CrankBase `ea0ac0a`, Crank `6057e13`, DuckDB 2.0.1 and ClickHouse
local 26.8.82.12. All warm-ups and timed answers matched the independent
model. The table shows median latency and median process peak RSS.

| Path | Checksum ms | Projection ms | Projection RSS KiB |
| --- | ---: | ---: | ---: |
| CrankBase strict | 565.779 | 439.014 | 4,522 |
| CrankBase selective | — | 9.840 | 1,902 |
| DuckDB | 809.114 | 53.132 | 45,908 |
| ClickHouse local | 2,685.176 | 498.712 | 256,652 |

**The tradeoff is verification coverage.** The strict reader checked
all payload bytes. The selective reader verified only the key and last
column along with their metadata. It could miss unrelated damage.
Regular-file reads fell from 789,504,296 bytes in 192,756 calls to
1,065,104 bytes in 520 calls, including both indexes. This measures
bytes returned to the process. Physical disk traffic remains unknown.

The two indexes added 12,136 bytes. Preparing them took 4,669.904 ms,
including a full validation pass. Dividing by the median saving of
429.174 ms gives an estimated break-even point of 11 queries against
the same snapshot. The standalone indexer rebuilds every segment when invoked.
[Indexed ingestion](storage.md#index-during-ingestion) moves the CRC work
for new segments into the load and avoids that separate pass. For occasional queries, the strict reader avoids preparation.
This estimate assumes the observed cache and timing conditions persist.
