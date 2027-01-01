<!-- SPDX-License-Identifier: Apache-2.0 -->
# Column codec measurements

The following Linux jobs use the pinned Crank compiler
`6057e1315eb661cef838f783994c6f9b3f2bf5d3`. Reproduce each experiment
at its linked workflow revision. Compare controls within a run. Their
inputs and timing boundaries differ across experiments.

## Mixed synthetic stream

The [realistic receipt](https://github.com/CristianNichifor/crankbase/actions/runs/53146432179)
covers 1,024 rows, 1,500 columns and 6,000 blocks. The logical input
was 10,026,036 bytes. The two streams below contain the same 6,263,804
payload bytes. Metadata includes offsets or lengths.

| Stream | Metadata B | Total B | Median output ms | Peak RSS KiB |
| --- | ---: | ---: | ---: | ---: |
| Packed | 1,454,400 | 7,718,204 | 45.733 | 1,780 |
| Compact | 234,158 | 6,497,962 | 52.061 | 1,816 |

The compact stream saved 1,220,242 bytes and took longer to produce.
The ratio of logical to compact bytes was 1.543×. The 1 MiB allocation
limit applies to each Crank program. RSS comes from an extra verified
execution. Six output trials include generation, verification, codec
round trips and process I/O. WAL, indexes and other persistent storage
are excluded.

## Resident integer predicates

The first [integer receipt](https://github.com/CristianNichifor/crankbase/actions/runs/53155570210)
checked 84 samples. Each time is a median in nanoseconds per 256-row
block, with 8,192 ranges per trial. Plain scans do no checksum work.
Both encoded paths check their input. This predates the paired driver.

| Input | Plain ns | Adaptive ns | Delta ns |
| --- | ---: | ---: | ---: |
| Constant | 329.79 | 1,033.02 | 207.11 |
| Timestamp | 243.58 | 1,521.20 | 862.10 |
| Clustered | 256.53 | 1,390.99 | 839.85 |
| Counter | 250.50 | 1,423.32 | 873.95 |

The four blocks used 1,024 plain words, 158 adaptive words and 92
delta words. Plain won on three inputs. Keep selection by byte size
separate from any policy for lower latency.

## Offline cold control

The [cold receipt](https://github.com/CristianNichifor/crankbase/actions/runs/53158043038)
used Zstd 1.5.5 and 524,288 bytes per synthetic column. Level 1
compressed the timestamp bytes to 114,698 bytes in original order
and 4,915 bytes after shuffling. High-entropy data grew to 524,309
bytes at both levels in both layouts. The library estimates for the
encoder were 582,648 bytes at level 1 and 1,303,544 bytes at level 3.
Both exceeded the 256 and 512 KiB context probes. Timed runs allowed
4 MiB for contexts and excluded transformation and I/O costs.
The engine has no runtime dependency on this control.

## Paired interval masks

The [paired measurement](https://github.com/CristianNichifor/crankbase/actions/runs/53170476008)
compared `2f8f3a84` with `8b6c43d0` on one runner. The driver
rotated modes within each process and ran parent, candidate,
candidate, parent. Each cell below represents 14 samples of
8,192 calls. Times use the medians of the complete samples in ms.

| Input | Mode | Parent ms | Candidate ms | Parent / candidate |
| --- | --- | ---: | ---: | ---: |
| Constant | Plain | 3.0414 | 3.2891 | 0.92× |
| Constant | Adaptive | 5.7767 | 0.2588 | 22.32× |
| Constant | Delta | 2.0433 | 0.1577 | 12.96× |
| Clustered | Plain | 2.4820 | 2.3498 | 1.06× |
| Clustered | Delta | 6.8245 | 6.4785 | 1.05× |
| Timestamp | Plain | 2.2009 | 2.2128 | 0.99× |
| Timestamp | Delta | 6.5576 | 6.5384 | 1.00× |
| Counter | Plain | 2.3824 | 2.2278 | 1.07× |
| Counter | Delta | 7.3290 | 6.6937 | 1.09× |

Against the candidate's plain constant scan, adaptive and delta were
12.71× and 20.86× faster respectively. The unchanged plain path
also moved between builds. Small differences warrant more trials.
These receipts contain no hardware instruction counts. They cannot
establish which vector instructions the hosted compiler emitted.

### Bit width choices

For 256 values, the delta format uses three fixed words plus
ceil(255 × width / 64) packed words. Clustered differences are
already one bit wide. Row-based counters peak at 510 (9 bits) and
timestamp steps at 1,000 (10 bits). Rounding those to 16 bits would
increase counter blocks from 39 to 67 words and timestamp blocks
from 43 to 67. A reader requiring minimal widths would reject those
wider encodings. Compare any such proposal as a separate format with
an explicit size cost. The one-bit case can use set-bit counts to
locate both endpoints directly in the existing stream.

## Independent generated workload

In the [Xeon 6975P-C chunk run](https://github.com/CristianNichifor/crankbase/actions/runs/53167747644)
the engine finished ahead of Rust in four of six rounds. Whole-process
medians for Crank, Rust and C were 103.524, 104.527 and 70.269 ms.
A separate Crank-only instrumented pass scanned 786,444,000 logical
bytes in 57,926,119 ns (13.58 GB/s). The two timing scopes measure
different work and should stay separate in comparisons.
