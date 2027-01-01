# First full-size CBJ2 ring reuse

[Hosted run 53098115781, attempt 1](https://github.com/CristianNichifor/crankbase/actions/runs/53098115781)
ran on Linux x86-64, AMD EPYC 9V45. The job exposed four logical CPUs
on two reported cores. Each native executable used an 8 MiB tracked
heap limit. Peak writer RSS is a process measurement.

The table below is the verifier output from the downloaded archive.
[Replay instructions](../generation-endurance.md#replay-a-successful-run)
require the full artifact while it remains available. This summary retains
the checksums and measured results, without the 17 raw schedule files.

Archive SHA-256 `f7741f30e2ace41ba5cfa19b5eb68628706a075bcccc7c82ca8756baabe600f8`

## CBJ2 full-size rollover

Engine `e1debfb3611254e582b4cc80a1de5f14ff48c821` · compiler `6057e1315eb661cef838f783994c6f9b3f2bf5d3`

Verified 1,114,112 writes across 17 independently scheduled 64-client windows. Both capacity probes refused the next version. The reader pinned at 15 survived publication. Restart advanced to generation 18 and all latest retries and the final sealed view matched.

Linux CPU 0 serves TCP, 2 drives requests and 3 runs background work unless marked shared with the server. The worker shares the driver's reported core. Scheduled latency includes driver delay.

| Span | High LSN | Commits | Client p50 ms | Client p99 ms | Peak writer MiB |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 65,536 | 2,136 | 10.985 | 4228.248 | 4.90 |
| 2 | 131,072 | 2,700 | 10.901 | 227.610 | 4.90 |
| 3 | 196,608 | 3,029 | 10.865 | 37.396 | 4.90 |
| 4 | 262,144 | 2,996 | 1.420 | 48.674 | 4.90 |
| 5 | 327,680 | 2,920 | 10.895 | 146.870 | 4.90 |
| 6 | 393,216 | 2,910 | 10.895 | 66.038 | 4.90 |
| 7 | 458,752 | 2,691 | 10.904 | 113.675 | 4.90 |
| 8 | 524,288 | 2,836 | 10.901 | 87.034 | 4.90 |
| 9 | 589,824 | 3,056 | 10.907 | 11.118 | 4.90 |
| 10 | 655,360 | 3,059 | 10.895 | 11.238 | 4.90 |
| 11 | 720,896 | 3,059 | 10.881 | 12.155 | 4.90 |
| 12 | 786,432 | 2,222 | 10.943 | 657.018 | 4.90 |
| 13 | 851,968 | 1,652 | 137.400 | 892.786 | 4.90 |
| 14 | 917,504 | 3,050 | 1.385 | 10.938 | 4.90 |
| 15 | 983,040 | 3,029 | 1.870 | 13.738 | 4.90 |
| 16 | 1,048,576 | 3,048 | 10.904 | 11.563 | 4.90 |
| 17 | 1,114,112 | 3,049 | 10.852 | 11.413 | 4.90 |

Scheduled latencies exclude inter-window work, exports and recovery. Only generations 1 and 2 were exported. This run measures correctness under delayed publication.

Receipt SHA-256 `c58e0f150c76d7e98c2289983677e76278580b717c53a34100f7e7f8c486bbe3`
