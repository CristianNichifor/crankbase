# Experimental query authorization

[QueryContext](../engine/column/query_context.crk) provides a preflight
check for the new Column execution path. It operates on one pinned table
with up to 1,500 columns. Existing storage tools and earlier TCP services
still have direct access. Keep those entry points private.

## Authority and lifetime

A trusted host resolves an authenticated subject, tenant, policy epoch,
snapshot and schema width. Every identifier must be nonzero. Assign a
distinct snapshot ID to each table and row ordering within a tenant,
including an empty snapshot. A tenant ID alone cannot establish identity.
Use the store capability selected by the authenticated host.

The host calls `issue` with that binding, distinct lists of readable
and writable zero-based columns and one half-open range of global row
ordinals. An empty list grants no access of that kind. The two lists
may overlap. The constructor rejects duplicates within a list and
copies the grants into private masks. They occupy 24 u64 words each.
The masks no longer borrow the original lists.

Never accept binding fields or grant lists from a client. Any trusted
module can call the issuer. Private fields prevent accidental edits by
consumers. Authentication, policy resolution and isolation of untrusted
code remain responsibilities of the host.

## Use on each request

1. Obtain the current binding independently from the authenticated session
   and pinned store. Increment the policy epoch whenever a grant changes.
   Reject stale contexts on reuse, including retries. Revoke or cancel
   in-flight requests separately if immediate revocation is required.
2. Before reading column payloads call `check_read` on all projected,
   predicate and aggregate input columns together. A denied predicate
   rejects the whole query. Even bare `COUNT(*)` requires a read grant.
3. Apply `visible` to each global row ordinal before user predicates,
   aggregation or limiting. Keep numbering across page and segment
   boundaries. An empty range exposes zero rows. Treat the range as a
   restriction on this exact ordering and reissue after compaction.
4. Before mutation or a cached retry result call `check_write` with
   every changed column and the target ordinal. Check all rows in a
   batch before staging any change. Authorize read dependencies
   separately. A write grant gives no read permission. Empty changes
   are denied. Deletes, row movement and inserts lacking a fixed
   authorized ordinal need their own policy before enabling them.

The only policy failure is `PolicyError.Denied`. The current model
has no relationship graph, expression evaluation or general row
security. A trusted policy resolver can supply a precomputed range.
Do not widen a disjoint set of permitted rows into one covering range.

## Checks

Run the following with the compiler pinned in `tools/crank-revision`.

```sh
../crank-lang/crank test engine/column/query_context.crk --backend all
python3 tools/check_context_access.py ../crank-lang/crank
```

The tests cover all 1,500 column positions, out-of-range requests,
mixed grants, retry binding changes, empty access and row boundaries.
The external caller test compiles a valid preflight and checks that the
compiler rejects assignment to each private field.
