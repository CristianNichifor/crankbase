# Read-only pgwire experiment

For durable writes and grouped reads of current Hybrid versions, see the
[separate live fixture](hybrid-sql.md#live-simple-query-over-pgwire).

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

## Try a temporary database on Linux

Run this from the CrankBase root with Python 3.14 in the compiler's build
environment, LLVM 22 and `psql` 16 on PATH. The launcher checks the sibling
`../crank-lang` checkout against [the pinned revision](../tools/crank-revision).
Use `--compiler PATH` for another clean checkout at that revision. It never
switches branches or downloads tools.

```sh
python3 tools/pg_demo.py
```

At the prompt, try the following queries. Exit with `\q` or Ctrl-D.

```sql
SELECT COUNT(*) FROM data;
SELECT c1 FROM data WHERE c0 >= 254;
SELECT SUM(c1) FROM data WHERE c0 >= 255;
```

Expect 257 rows, values 1,778, 1,785 and 1,792, and a sum of 3,577.
Column `c0` runs from 0 to 256, `c1` is seven times `c0`, and `c2` is
8,192 minus `c0`. Access to `c3` is denied. Use LIMIT for projections
over 256 rows. Avoid catalog commands such as `\dt`. This is a real
`psql` session, so only enter trusted local commands.

For scripts, pass a single SELECT. The command prints just the result
rows to stdout and returns a nonzero exit code on query failure.

```sh
python3 tools/pg_demo.py --query 'SELECT COUNT(*) FROM data;'
```

Each run builds a native loader and server, creates a temporary indexed
store and starts one listener on an OS-selected 127.0.0.1 port with one
client slot. It starts `psql -X -n` without startup files or history.
Exiting the client stops the server and removes the store and builds.
The 30-second idle timeout applies even at the prompt. Start the command
again for a fresh fixture. The [Linux CLI check](../tools/check_pg_demo.py)
runs both modes against real `psql` on pinned builds.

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
