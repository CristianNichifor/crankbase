# Extended pgwire on the read-only Column fixture

The [simple query endpoint](pgwire.md) also accepts Parse, Bind, Describe,
Execute, Close, Flush and Sync. It uses the same fixed loopback identity,
pinned snapshot, permissions, 4,096-byte input frames and 256-row response
limit. Keep this experiment on an isolated local host. The fixture has no
authentication or TLS and the identity supplies no tenant authority.

## Supported requests

Each connection holds one prepared statement and one portal. Their names
are at most 63 bytes. An unnamed statement can replace another unnamed
statement. Explicitly close named objects before allocating replacements.
Describe a statement to get its parameter OIDs and text result description,
or describe a bound portal to get its actual result format. Execute with
a row limit of zero. Use SQL LIMIT to bound the number of returned rows.
Portal suspension and repeated execution of the same portal are unsupported.

Use zero parameters or one `$1` on the right of a WHERE comparison.
The binder accepts a nonnegative PostgreSQL int2, int4 or int8 in text
or network byte order. Omitted type information defaults to int8. Bound
values enter the typed plan directly. A NULL comparison selects no rows,
so COUNT returns zero and SUM returns NULL. Results use signed BIGINT in
text or binary. Parse and execution both check the selected and predicate
columns against the session grant.

A failed extended request emits an error and skips subsequent work up to
Sync. This includes any pipelined simple Query. Sync discards the portal,
keeps the statement and signals idle. A simple Query discards the unnamed
statement. The transport drains responses as it goes, so Flush requires
no extra output. Terminate closes the connection, including during recovery.

## Driver checks

The hosted Linux suite builds a native server under a 4 MiB tracked heap
limit and loads 257 rows. The [driver fixture](../benchmarks/test_pg_extended.py)
runs psycopg 3.2.13 in autocommit mode with automatic preparation disabled
and pgx v5.7.6 with DescribeExec and an explicitly prepared statement.
It checks NULL handling, text and binary integers, post-error reuse and
a forbidden column. Raw protocol tests cover malformed frames, range
boundaries, statement descriptions and pipelined recovery. Other client
modes, ORM discovery, writes and transaction management are outside the
tested contract. Python and Go packages are test dependencies only.

For the fixture schema, use the port assigned to the loopback server and
pass the parameter as a driver value.

```python
with psycopg.connect(host="127.0.0.1", port=port, dbname="crankbase",
                     user="crankbase", sslmode="disable", autocommit=True,
                     prepare_threshold=None) as conn:
    rows = conn.execute("SELECT c1 FROM data WHERE c0 >= %s LIMIT 3", (254,)).fetchall()
    assert rows == [(1778,), (1785,), (1792,)]
```
