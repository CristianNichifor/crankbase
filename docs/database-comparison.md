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

Each engine gets one warm-up per query followed by six rounds covering
every order once. Each read is a new process confined to the same logical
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
