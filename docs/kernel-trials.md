# Generated scan experiments

Run the manual chunk trial on Linux. It keeps the default compiler,
query and generator unchanged.

```sh
gh workflow run column.yml --ref dev -f profile=chunk -f kernel_trials=true
```

The [driver](../benchmarks/trials.py) copies the original sources into a
temporary directory. It changes one expression or switches imports at
known sites and stops if those sites no longer match. Every variant uses
a reusable 3,072,000-byte page and must match the independent model at
page, four-lane and chunk boundaries. Timed and original processes cover
the same input. The original process has no in-loop clock calls.

| Variant | Generation | Checked aggregation |
| --- | --- | --- |
| reference | Original modulo | Scalar |
| mask | Replace only the modulo with a ten-bit mask | Scalar |
| wrapping | Hoist column offset, wrap the synthetic formula and mask | Scalar |
| wide | Original modulo | Four logical u64 lanes |
| wrapping-wide | Wrapping generator | Four logical u64 lanes |

The generator needs only the low ten bits. Reduction modulo 2⁶⁴ preserves
those bits because 1,024 divides 2⁶⁴. Index arithmetic, memory checks and
query overflow handling stay checked. The mask-only control tests what
the compiler already eliminates. Source-level operators alone cannot
tell us which instructions are executed.

The default pin runs the first three variants. The second group uses
[Crank ebcd234](https://github.com/CristianNichifor/crank-lang/commit/ebcd2340f1e16b7bc75ac06e21d9d0bd2b0a8a47)
with `--native-simd` for all five. Its four-lane implementation checks
lane overflow, scalar remainders, horizontal reductions and weighted
sums. It handles arbitrary unsigned page values. A logical 256-bit
operation can lower to several smaller instructions.

Each variant occupies each timing position twice. Rounds rotate in both
directions. The CI summary compares each original process with the
reference from its own round. Inspect generation and scan medians in
separate timed processes. The artifact includes `trials/trials.json`,
variant disassembly and `peers-asm` from the exact binaries used by the
ordinary C, Rust and Crank comparison. Compare within each compiler
group. CPUs, compiler versions and code generation flags can affect
results. A single host does not establish a portable speedup.


## Why the scalar scan stays enabled

The [first hosted trial](https://github.com/CristianNichifor/crankbase/actions/runs/52993713659)
on an EPYC 9V45 compared 65,537 × 1,500 values. Here are the process
medians in milliseconds from the [raw rounds](evidence/trials-e65d461.json).

| Compiler | Original | Mask only | Wrapping and hoisting | Four lanes | Wrapping and four lanes |
| --- | ---: | ---: | ---: | ---: | ---: |
| 6057e13 | 90.749 | 89.966 | 59.463 | — | — |
| ebcd234 | 90.077 | 90.711 | 59.008 | 109.133 | 82.356 |

On the pinned compiler the wrapping variant won six of six process
pairs. Its generation median fell from 49.134 to 21.226 ms. Masking
alone measured 49.028 ms. The scalar scan source was unchanged but
its measured time changed as well. Code layout, compiler optimization
and cache state may all affect the timed executable. This experiment
cannot attribute the whole process difference to arithmetic checks.

The four-lane version lost all ten pairs against the scalar reference
on the second compiler. Hosted disassembly showed pairs of XMM loads
and additions. The C peer also emitted XMM operations, storing generated
values before loading them for the scan. There was no ZMM loop in
that binary. These observations apply to the recorded flags and host.

The [second trial](https://github.com/CristianNichifor/crankbase/actions/runs/52994665569)
on an EPYC 9V74 [recorded](evidence/trials-72d7497.json) 167.763 ms for
the pinned reference, 168.236 ms with only a mask and 107.267 ms with
wrapping and hoisting. The latter won six of six process pairs again.
The four-lane version lost ten of ten pairs on the trial compiler.

Both generated entry points now import the wrapping generator. The
original generator remains the `reference` control. This change only
affects synthetic input generation. It does not change scans of
persisted tables, the checked scalar query or the compiler pin.
