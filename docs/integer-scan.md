<!-- SPDX-License-Identifier: Apache-2.0 -->
# Integer range controls

Dispatch the Benchmarks workflow with profile `integer`. It builds the
Crank shared module from both the tested revision and its first
parent. Both use the tested revision's C driver and the same compiler
on one Linux runner. The parent must expose the same scanner ABI.
The four executions run parent, tested, tested, parent. Each mode visits
the same resident 256-row block with the same 8,192 inclusive ranges
per trial. One in eight ranges is reversed. The order rotates across
seven trials. Each call writes a count and four u64 mask words. Timings
include ABI and result writes. Both compressed modes validate their
blocks on every call. Plain has no checksum. The driver prepares values
and queries before timing and compares every answer afterwards.

The monotone candidate packs adjacent nonnegative deltas after the
first value. It stores a row count and width word, first value, packed
differences and checksum. Equal values are allowed. The scanner checks
width, padding and cumulative overflow before exposing results.
The candidate is experimental and separate from the page format.

Download integer.json from the workflow and run the following at its
tested revision with the compiler and run identities from the workflow.

```sh
GITHUB_RUN_ID="$RUN_ID" GITHUB_RUN_ATTEMPT="$ATTEMPT" \
  python3 benchmarks/integer_pair.py --receipt integer.json --baseline "$(git rev-parse HEAD^1)" \
  --engine "$(git rev-parse HEAD)" --compiler "$COMPILER_REV"
```

Replay checks the schedule, encoded sizes, result digests and serialized
CSV hash. The four synthetic blocks have no NULLs. These measurements
cannot predict disk, SQL, network or mixed-workload performance.


The earlier single-revision receipts still replay with
`benchmarks/integer_receipt.py` and the same options except
`--baseline`. A separate [measurement log](codec-evidence.md) records
the scope and results of the initial experiments.
