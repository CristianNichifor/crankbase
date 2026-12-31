# CrankBase CI

[CrankBase CI](../.github/workflows/column.yml) identifies each run by
PR number and title, integration branch, scheduled compiler check or
manual benchmark profile. The run name also distinguishes the pinned
compiler from upstream Crank. The summary records both exact revisions.

## What each platform checks

| Platform | When | Coverage |
| --- | --- | --- |
| Linux x64 | PR, integration, daily and manual | Required PR jobs `check` and `verify`. The chunk run checks four backends, sanitizers, persisted snapshots, WAL recovery, allocation failures and benchmarks. |
| macOS | Daily and manual with `platforms` | Native Column scan, Row replay, file-backed append, exact retry and historical reads after reopening. |
| Windows | Daily and manual with `platforms` | Native Column scan and Row replay. A valid write must fail without an acknowledgement or published files. |

PRs share one concurrency group. Only the PR jobs use the protected
check names. Pushes and manual runs have descriptive job names so
their results cannot satisfy a PR check by accident. macOS and Windows queue
independently so a runner delay on one platform leaves the other free
to finish. A platform failure fails its run. Neither platform is a
required PR check.

The [native smoke](../benchmarks/platform_smoke.py) builds with the same
engine and compiler revisions as Linux. It sends raw bytes through pipes,
including CR, LF and Ctrl-Z as data. It compares all seven scan fields,
checks a rejected request, verifies historical reads and deletions, and
rejects a damaged log frame. Each platform records its actual machine
architecture in a JSON artifact.

The [pinned runtime](https://github.com/CristianNichifor/crank-lang/blob/6057e1315eb661cef838f783994c6f9b3f2bf5d3/runtime/c/c_files_runtime.h)
cannot sync a directory on Windows. The Row writer requires that operation
before publication. Revisit the refusal test when the runtime changes.
Successful macOS reopen checks alone cannot establish power-loss safety.
Require filesystem-specific fault tests before claiming either platform
supports durable deployments.

## Run and read a benchmark

Use the Actions menu or dispatch from a branch containing this workflow.

```bash
gh workflow run column.yml --ref dev -f profile=chunk -f platforms=true
gh workflow run column.yml --ref dev -f profile=chunk -f append_matrix=true
gh workflow run column.yml --ref dev -f profile=full
```

The daily run resolves both development branches once. A manual run
uses the pinned compiler unless `upstream=true`. The scheduled trigger
takes effect when this workflow reaches the default branch.

Read the run summary for [generated scan throughput](streaming.md),
peer medians, persisted append costs and [Row latency](row.md#latency-receipt). Keep the raw
Linux artifact for reproduction. Compare repeated observations on
matched machines, compiler revisions and data. A change in the timing
on a shared runner alone does not fail CI. The RSS threshold is reported
separately from the one-page heap control.

To validate and regenerate the summary after downloading and extracting
one Linux artifact, run `python3 benchmarks/summary.py DIRECTORY` on
the directory containing `evidence.json`. The two scale profiles omit
peer rounds and persisted Row measurements. The optional append matrix
requires the chunk profile. Artifacts expire after 14 days.
