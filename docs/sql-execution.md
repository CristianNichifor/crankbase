# Experimental authorized SQL execution

The [native executor](../engine/column/sql_execute.crk) evaluates one
[bound SELECT](sql.md) over an indexed Column snapshot. It returns unsigned
64-bit values. The test host is local and read-only. It provides no login,
network service or mutable transaction view.

## Execution contract

1. The host chooses the tenant directory and opens the manifest and CCX1
   sidecars with `projection.open_snapshot`. Keep that directory, descriptor
   array and CRC cache together for the entire query. The host must bind
   them to the authenticated tenant. The manifest itself carries no tenant ID.
2. Issue a [query context](../engine/column/query_context.crk) with the
   current subject, tenant, policy epoch, snapshot and schema width. In this
   append-only catalog the snapshot number is the manifest entry count.
   Replacing a store requires a fresh context and a new identity or epoch.
3. Call `sql.bind` or `sql.bind_values`, then `sql_execute.execute`. A host
   may use `authorize` at prepare time. Execution checks the current binding
   and all referenced columns again, including predicates and LIMIT 0.
4. The executor reads each distinct referenced stripe once per page and
   checks padding and CRC across the full selected segment, including
   values past the output limit. A count without a filter validates headers
   and sizes and reads no payload. An authorized LIMIT 0 skips the scan.
   Integrity of unrelated stripes requires the full reader.
5. The row grant uses global zero-based ordinals across segment boundaries.
   It applies before evaluating predicates or aggregating. An authorized
   column's stripe still contains all its lanes. The row grant controls
   execution and output, while column grants control payload I/O.

Read only the first `result.rows` output values after success. A projection
can return at most the smaller of 1,024 rows and the supplied slice length.
Exceeding that capacity or overflowing a sum fails the query without
publishing a prefix. A projection with no matches returns no rows.
COUNT(*) returns zero on no matches, and SUM returns one row with
`is_null` set. LIMIT applies to output rows after aggregation.

## Reproduce the fixture

Run these commands from the repository root with the pinned compiler and
Clang on Linux. The [fixture](../engine/column/sql_fixture.crk) grants
columns c0 and c1 and row ordinals 1 through 2,048 inclusive. It needs a
store of width at least two. The independent Python tests generate their
own indexed stores, including a 1,500-column example.

```sh
out=$(mktemp -d)
../crank-lang/crank build engine/column/sql_fixture.crk --target native --release --memory-limit 4MiB -o "$out"
clang -std=gnu11 -O2 "$out/module.c" benchmarks/read_trace.c \
  -Wl,--wrap=read,--wrap=pread,--wrap=pread64 -lm -o "$out/trace"
python3 benchmarks/test_sql_execute.py "$out/program" "$out/trace"
```

With a compatible indexed snapshot under `store`, try a single statement
on stdin. The fixture prints one value per line, or `NULL` for an empty sum.

```sh
printf '%s\n' 'SELECT SUM(c1) FROM data WHERE c0 >= 10' | (cd store && "$out/program")
```

The Linux trace checks regular-file read bytes separately from the release
program. It includes manifest and sidecar bytes even on denial. File reads
do not establish physical disk traffic or timing isolation.
