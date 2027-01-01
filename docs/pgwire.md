# Read-only pgwire experiment

The native `engine/column/pg_server.crk` executable runs the
[Crank SQL subset](sql.md) over an indexed Column snapshot pinned at
startup. The [Linux fixture](../benchmarks/test_pgwire.py) exercises a
PostgreSQL 16 `psql` client and checks the
[protocol frames](https://www.postgresql.org/docs/16/protocol-message-formats.html)
independently. The engine has no PostgreSQL runtime dependency.

Use only synthetic data on an isolated test host. Every local process
that can reach this IPv4 loopback listener can request the same fixture
access. This executable has no password verification, TLS, tenant login
or network isolation beyond the loopback grant and peer address check.
It declines SSL and GSS encryption requests. Database and user must both
resolve to `crankbase`. These startup strings cannot choose a directory,
change the snapshot or widen access. The server opens `store` read-only
and grants reads of the first three columns and all rows. It grants no
writes. Later appends require a new process to become visible.

See [extended queries and driver checks](pg-extended.md) for parameters,
statement lifetime, Sync recovery and client configuration.

## Reproduce the client check

Use the pinned Crank compiler in a sibling checkout, Python in its build
environment, and `psql` 16 on PATH. From the repository root, run

```sh
out=$(mktemp -d)
../crank-lang/crank build engine/column/loader.crk --target native --release --memory-limit 8MiB -o "$out/loader"
../crank-lang/crank build engine/column/pg_server.crk --target native --release --memory-limit 4MiB -o "$out/pg_server"
python3 benchmarks/test_pgwire.py ../crank-lang "$out/loader/program" "$out/pg_server/program"
```

Each test loads an independent indexed store under a temporary directory.
The launcher grants an ephemeral loopback port. A single `psql` session
runs these commands in separate simple-query messages.

```sql
SELECT SUM(c1) FROM data WHERE c0 >= 255;
SELECT c2 FROM data WHERE c0 >= 255;
SELECT COUNT(*) FROM data;
```

Expect 3,577 for the sum, 7,937 and 7,936 for the projection, and 257 for
the count. The fourth fixture column is denied in projections and filters.

## Wire contract and limits

- Protocol 3.0 startup, simple query and termination. Each query accepts
  one supported statement. The result is a single BIGINT column. Empty
  SUM returns SQL NULL. Values above signed 64-bit range return SQLSTATE
  `22003` before any rows. Unsupported commands return `0A000`. Access
  denial returns `42501`. Simple query errors end with an idle ReadyForQuery.
- Up to eight clients. Each has a 4,096-byte receive buffer (header
  included), an 8,192-byte reply buffer and a 30-second I/O deadline.
  Pipelined messages wait in the socket until the prior reply drains.
  Invalid framing closes the affected connection.
- A projection exceeding 256 rows fails with `54000`. Results are staged
  before sending so a checksum failure cannot expose partial values.
  The event loop executes each scan synchronously. An I/O deadline
  cannot preempt a scan.
- No transaction commands, cancellation, PostgreSQL system catalogs or
  general client compatibility are promised by this fixture.
