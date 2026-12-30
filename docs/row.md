# Row replay kernel

The first Row executable answers a point query over a supplied range
of committed frames. It has no write or acknowledgement operation. The
caller supplies the range. File publication, durable recovery and
checkpoints remain separate gates. The format is experimental.

## Bounded state

Each batch contains 1–16 distinct unsigned 64-bit keys. An update carries
a u64 value. A deletion carries zero and appends a tombstone even if the
key was absent. All changes in a batch share one sequence. Sequences
start at 1 and advance without gaps. Batch identifiers are nonzero and
strictly increasing, with gaps allowed.

A sorted primary index maps at most 128 distinct keys to their newest
versions. A fixed array holds at most 256 versions, including deletions.
Reject an operation that would exceed either capacity before changing
state. Each version links to the previous version of that key. Lookups
at sequence S skip newer versions. A visible deletion ends the search.
Snapshot zero is empty. A future sequence is an error. Replaying into
private state keeps a later corrupt frame from exposing earlier results.

## Request and reply

All input words are little-endian u64. The request starts with key,
snapshot sequence and committed byte length. Exactly that many frame
bytes must follow, then EOF. The maximum length is 20,480 bytes for
256 single-change batches. The reader needs one frame of at most 440
bytes at a time.

| Word | Meaning |
| --- | --- |
| 0 | Magic 0x31574243 |
| 1 | Version 1 |
| 2 | Total frame bytes including checksum, 56 + 24 × count |
| 3 | Batch identifier |
| 4 | Sequence |
| 5 | Change count |
| 6 onward | One triple of key, value and delete flag (0 or 1) per change |
| Last | FNV-1a 64 over all earlier bytes of this frame |

The checksum detects accidental damage. It provides no authentication.
A successful request prints four decimal lines ending in LF. They give
the final sequence, total version count, found flag and value. A miss
prints zero for both flag and value. A present zero prints flag one.
Any invalid request exits with status 1 and empty stdout.

## Run locally

Use the [pinned compiler setup](column.md#reproduce-the-check).

```bash
out=$(mktemp -d)
../crank-column/crank build engine/row/main.crk --target native --release --memory-limit 1MiB -o "$out"
python3 benchmarks/test_row.py "$out/program"
```

The heap limit excludes stack and executable memory. The primary index,
version array, batch and frame scratch are bounded independently.
The [reference model](../benchmarks/test_row.py) builds requests in Python
and checks the complete process reply.

## Durability gate

Before acknowledging a write, stage all index changes, sync the complete
log frame, publish a checksummed manifest with the committed range and
checkpoint identity, then sync the parent directory. On uncertainty after
replacement, stop writes and reopen to reconcile the batch identity.
Recovery must reject damaged committed data and discard unpublished
suffixes before extending the log. Retain prior generations until readers
can no longer use them. Compare simulated failures and real process
interruptions at each publication step against the same ordered model.
