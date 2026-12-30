# Contributing

CrankBase is in early design. Please open an issue before submitting code.
External code contributions are on hold while contributor terms are prepared.

Keep shared database implementation in engine/. Keep clients, examples and
benchmark drivers independent of engine internals. Read the [licensing map](LICENSE)
before adding files. Add an SPDX-License-Identifier comment near the top of
each source file using the identifier for its directory. Preserve third-party
notices and review imported code separately.

Describe expected behaviour and provide a small reproducible test. For
performance work, include compiler revisions, inputs, host details, raw
measurements and an independent correctness check.

## Maintainer workflow

Keep one PR in CI at a time. Prepare later batches locally. After the active
PR merges, fetch the latest `origin/dev` and base the next branch on that
commit. Target `dev` for implementation work. Promote tested changes from
`dev` to `main` through a separate PR. Both branches require an up-to-date
head, the `check` and `verify` jobs and verified signatures.

Sign every commit with `git commit -S` using an identity and signing key
registered with GitHub. Verify the signature on GitHub and confirm the exact
head SHA passed CI before merging. Re-sign any rebased commits and rerun
checks when the head changes. Never bypass protection to advance a batch.
