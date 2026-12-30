#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run from the repository root with a compiler checkout and fresh output path.
set -euo pipefail
compiler=$(realpath "$1")
out=$(realpath -m "$2")
mkdir "$out"
flags=(--target native --release --native-simd --native-artifact shared)
{
    git rev-parse HEAD
    git -C "$compiler" rev-parse HEAD
    printf '%s\n' "${flags[*]}"
    clang --version
    uname -smr
    lscpu
} > "$out/host.txt"

src=engine/column/vector.crk
"$compiler/crank" build "$src" --profile freestanding --target native --release -o "$out/free"
clang -shared "$out/free/module.o" -o "$out/free/module.so"
python3 benchmarks/test_vector.py "$out/free"
"$compiler/crank" build "$src" "${flags[@]}" -o "$out/hosted"
python3 benchmarks/test_vector.py "$out/hosted"
objdump -d "$out/hosted/module.so" > "$out/disassembly.txt"
clang -std=c11 -O3 -Wall -Wextra -Werror -I"$out/hosted" benchmarks/vector.c \
    "$out/hosted/module.so" -o "$out/trial"
"$out/trial" > "$out/samples.csv"
test "$(wc -l < "$out/samples.csv")" -eq 121
