# Experimental native SQL binding

[The Crank SQL module](../engine/column/sql.crk) accepts a single read
statement for the fixed, unsigned PAX schema. Its output describes which
columns and values an executor needs. Parsing has no storage or session
access and grants no permissions.

## Supported inputs

```sql
SELECT c1499 FROM data WHERE c0 >= 512 LIMIT 10;
SELECT COUNT(*) FROM data WHERE c0 <> 7;
SELECT SUM(c2) FROM data;
```

| Part | Accepted form |
| --- | --- |
| Statement | `SELECT` one expression `FROM data`, optional predicate, optional limit, optional final semicolon |
| Expression | One column, `COUNT(*)` or `SUM(column)` |
| Column | `c0` through `c1499`, below the supplied schema width. Leading zeros are rejected except in `c0`. |
| Predicate | `WHERE column operator value` with `=`, `<>`, `!=`, `<`, `<=`, `>` or `>=` |
| Limit | `LIMIT` followed by an unsigned decimal integer. Zero is valid. |
| Value | Unsigned decimal integer through 18446744073709551615, or `$1` in a prepared predicate |

Names and keywords are ASCII case insensitive. Spaces, tabs, LF and CR
separate tokens. The byte limit of 4,096 includes whitespace. The scanner
consumes whole words, checks integer overflow and requires the entire
statement to match. It rejects comments, aliases, quoted identifiers,
embedded NUL bytes, extra statements and unsupported expressions. It
advances one cursor over the input, without recursion or heap allocation.

## Call sequence

Pass the statement bytes and current schema width (1 to 1,500) to
`sql.bind` for a literal query. It returns a value of type `Plan` or a
typed error. For a prepared query use `sql.prepare` followed by
`sql.bind_values`. Each bind supplies exactly one u64 for `$1`, or zero
values if the statement has no parameter. Binding copies the plan and
leaves the template unchanged. The caller must handle SQL NULL separately.
Do not execute the placeholder in a prepared template as a literal zero.

The executor must authorize a plan against the current tenant and schema,
including the predicate column. `Count` has no projected column and
`Always` has no filter column. Ignore the corresponding unused fields.
The default limit is the largest u64. Apply a limit to output rows after
aggregation. Schema changes require preparing the statement again.

## Verification

Run the same module checks as the Column job from the repository root.

```sh
../crank-lang/crank fmt --check engine/column/sql.crk
../crank-lang/crank check engine/column/sql.crk
../crank-lang/crank test engine/column/sql.crk --backend all --steps 50000000
```

The tests cover all comparison operators, schema boundaries, overflow,
parameter arity, repeated binding, malformed statements and the exact
byte limit. Execution, wire compatibility and permissions require
separate tests.
