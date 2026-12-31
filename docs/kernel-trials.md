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
