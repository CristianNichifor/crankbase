# Manual full-size CBJ2 rollover qualification

Run this Linux job from a registered workflow on `dev` only. It has no
push, pull request or scheduled trigger. A reusable entry point accepts
only a manually dispatched caller on the same ref. Use the existing
benchmark dispatcher so no default-branch workflow change is needed.

```sh
gh workflow run column.yml --ref dev -f profile=endurance
```

Check the run's source SHA and the final job status. A skipped job or
a disk preflight failure leaves qualification open. The workflow pins the
compiler from the tested revision and builds the unchanged online writer,
exporter and sealed reader in native release mode with an 8 MiB tracked
heap limit per program. The run allows 90 minutes overall, including up
to 75 minutes for collection and verification.

The [first full run](evidence/endurance-e1debfb.md) verified 1,114,112
acknowledged writes. Each window had 64 clients. Only the first two
generations were exported. The recovery probe excludes restart from
scheduled client latency.

## Resource requirements

The runner needs at least 20 GiB free in `RUNNER_TEMP` both before LLVM
installation and immediately before collection. Each of the 17 journals
can grow to 790,626,304 bytes with one group per write. Two additional
PAX segments can coexist with the journals before reclamation. Before
each span and export the driver checks space for remaining worst-case
journals plus 6 GiB for segment output, receipts and headroom. It refuses
an undersized runner without reducing the workload. Only JSON evidence
is uploaded. Temporary database files are discarded.

## What the receipt establishes

1. Keep the same 64 TCP connections for 17 schedules of 65,536 updates
   each, with one key per connection and 1,500 eight-byte fields per row.
   Each schedule offers one wave every 10 ms. Record every scheduled
   timestamp, send, completed submission and reply. The receipt includes
   compiler and engine revisions, CPU placement, program hashes, group
   counts and sampled writer RSS.
2. Withhold publication until span 16 is full. Require a capacity refusal
   for the next version, successful latest retries and the exact live view.
   Hold a sealed reader at 15 through the first publication and span 17.
   Check its chosen journal survives and its original contents still match.
3. At the second refusal verify all 64 retries again. Stop the writer,
   release the reader and publish generation two. On restart require a
   fresh empty journal 18, reclamation of journals one and two, a sealed
   snapshot through 17 and identical live and retry results.
4. Replay the 1,114,112 scheduled ACKs, group boundaries and journal
   payloads. Captured CBJ2 seals supply the on-disk group tags. Native
   recovery validates those tags. The independent model reconstructs the
   journal bytes from the schedule and tags and computes the two exported
   PAX segments, indexes, manifests and ring ancestry for comparison with
   observed SHA-256 values.

This is a delayed-publication correctness trial. Each span has its own
clock. The reported percentiles exclude work between windows, including
the two exports and restart. It does not measure continuous foreground
interference or qualify sustained compaction through all 128 generations.

## Replay a successful run

Use the tested source revision on Linux and Python 3.14. Download its
artifact into an empty directory. Obtain the engine SHA and attempt from
the workflow run and the receipt SHA-256 from the successful job summary.
Pass those values independently of the downloaded receipt.

```sh
export ENGINE_REV="$(git rev-parse HEAD)"
export COMPILER_REV="$(cat tools/crank-revision)"
export GITHUB_RUN_ID="<run-id>"
export GITHUB_RUN_ATTEMPT="<attempt>"
gh run download "$GITHUB_RUN_ID" --dir evidence \
  --name "hybrid-endurance-$ENGINE_REV-$COMPILER_REV-$GITHUB_RUN_ATTEMPT"
python3 benchmarks/generation_endurance.py --out evidence --verify "<receipt-sha256>"
```

The verifier checks the receipt digest before trusting its window hashes.
It reads one raw schedule at a time and requires no local database replay
or compiler build.
