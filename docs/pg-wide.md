# Sparse SQL changes on a live PAX page

[pg_wide](../engine/hybrid/pg_wide.crk) is an opt-in loopback fixture.
It uses the [current pgwire service](hybrid-sql.md#live-simple-query-over-pgwire)
protocol and the same exclusive online CBJ2 writer lock. Use an isolated
test host. All eight peer slots share one grant without authentication
or TLS. The startup user and database are both `crankbase`.

Send one statement per Simple Query message.

```sql
INSERT INTO data (c0,c1,c890,c1420) VALUES (0,1,7,10)
UPDATE data SET c1420=11,c1499=9 WHERE c0=0 AND c1=1
SELECT crank_lsn()
SELECT c890,SUM(c1420) FROM data GROUP BY c890 AT LEAST LSN 2
```

Starting empty, these return LSN 2 and the pair (7, 11). The fixture
exposes keys 0 through 3. The key is c0 and c1 is the version, initially
1. Every UPDATE requires both predicates in that order and increments
the version once. Each mutation supplies one or more distinct unsigned
integer assignments to c2, c890, c1420 or c1499. Omitted payload fields
start at zero on INSERT and retain their prior values on UPDATE. Both
identity fields and the entire assignment list undergo authorization
before consulting the winner, including on retries.

Reads support one projection, SUM or COUNT(*) with an optional predicate
and LIMIT. Grouped queries support one group column and SUM, COUNT(*)
or AVG. AVG uses NUMERIC text with 16 fractional places. Other result
fields are BIGINT and reject out-of-range results. A minimum LSN above
the published watermark returns 40001. Statements serialize through
sync, so a slow write can stall other peers.

The writer materializes a full 1,500-cell CBU1 row for the existing
generation and checkpoint machinery. Each new single-row CBJ2 group
costs 12,064 bytes including framing. Only the live PAX changes are
sparse. After durable publication the server updates the assigned
cells and identity fields in the key's lane. Reads scan this in-memory
page. Restart transposes recovered winners back into the page.

A retry succeeds without appending if its resulting full row equals the
latest version for that key. The journal stores no SQL text or assignment
mask. A different assignment list that yields the same image is thus
indistinguishable from an exact retry. Conflicts return 40001 and a
full writer returns 53300. A storage failure stops service. If completion
is lost, retry the same mutation after recovery.

[SQL tests](../benchmarks/test_wide_sql.py) compare durable bytes against
independently encoded rows. [Rotation tests](../benchmarks/test_wide_rotation.py)
use shortened generations to exercise pins, export and restart.

## SQL interference during export

Select wide-sql in Benchmarks. This trial runs the wide service on
four keys through repeated eight-row cutovers. A second connection
checks every acknowledged change. The writer control includes this
verification. The mixed schedule adds independent grouped readers,
then repeats with an exporter. A trace measures the window from the
first PAX write through manifest sync. A request can overlap that window
without coinciding with a particular syscall. Use the independent
[replay](../benchmarks/wide_interference.py) to check observed values,
timing boundaries and overlap. Short cutovers exercise publication
often and do not estimate the cost of a full 65,536-row generation.
