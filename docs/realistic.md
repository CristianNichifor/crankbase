# Realistic profile

This synthetic stress profile complements the repeating arithmetic
oracle. It uses no customer data. Frequencies are design inputs and make
no claim about the prevalence of a distribution in production.

## Run and replay

Choose **Benchmarks → Run workflow → realistic** on dev. The manual
Linux job builds native release programs with a 1 MiB tracked heap limit
per program. It archives realistic.json and displays the receipt digest,
verified counts and medians. To reproduce on a clean Linux checkout with
the pinned compiler, run

```sh
export PYTHONDONTWRITEBYTECODE=1
python3 benchmarks/column.py --compiler ../crank-lang --profile realistic > /tmp/realistic.json
python3 benchmarks/realistic.py --profile realistic --engine "$(git rev-parse HEAD)" \
  --compiler "$(git -C ../crank-lang rev-parse HEAD)" --receipt /tmp/realistic.json
```

Replay regenerates the data and access models, checks hashes and sample
structure, and recomputes summaries. It cannot authenticate historical
timings. Verify the archive digest separately. The heap limit excludes the
Python oracle, stack, process runtime and OS cache. Keep this receipt
separate from the fixed-schema scan and its heap boundary control.

## Mixed columns

The [native generator](../engine/column/realistic.crk) walks four
256-row pages, then columns, then rows within a column. It uses Crank's
xoshiro256** with seed 0x4352414e4b424153. An [independent Python model](../benchmarks/realistic_model.py)
checks every emitted byte and predicts the minimum numeric block size
from the codec candidates.

| Columns | Distribution |
| --- | --- |
| 0–99 | Monotonic seconds, eight ranked country and tenant codes weighted by inverse rank, status and boolean values |
| 100–899 | Drifting floating-point bit patterns including NaN and negative zero, alternating with slowly increasing nonnegative counters |
| 900–1499 | Per-cell draws targeting 80% NULL, 15% categorical UTF-8 codes and 5% variable strings of 16 through 128 bytes with a multibyte prefix |

All numeric fields use u64 slots. The trial verifies the raw bits after
adaptive encoding and decoding. It does not evaluate floating-point SQL.
The UTF-8 blocks use a bitmap and 257 u64 offsets per page and column.
Strings are validated without compression. Count numeric size words,
offsets and bitmaps separately from payload. The model substitutes the
measured codec size for each raw numeric vector in the verification
stream. This gives a block size estimate, with no persisted table,
dictionary, page directory, WAL or index. Timing includes process startup,
generation, round trip, validation and raw output. Python model comparisons
are outside the timer.

## Hot keys and uniform control

Both inputs start with 1,000 assigned rows in insertion order, then
2,000 replacement versions. The skewed schedule puts exactly 1,600
updates and 1,600 of 2,000 point reads on the newest 100 keys. Uniform
access visits each key twice per phase. Separate fixed seeds shuffle the
updates and queries. This is a two-population workload. The Zipf-style
rank weights apply only to metadata.

The [immutable index](hybrid.md#immutable-primary-index) is rebuilt in
a fresh directory on each of four alternating trials per scenario.
Compare every index byte, lookup result and FIFO hit to independent
expectations. Query time includes full source verification on open.
The OS cache is uncontrolled. These are offline process measurements.
Live CBJ2 scheduling, sparse mutations, tombstones, SQL and compaction
interference require their own evidence.
