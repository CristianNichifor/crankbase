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
