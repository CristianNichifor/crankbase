<!-- SPDX-License-Identifier: Apache-2.0 -->
# Cold column experiment

The Linux Benchmarks workflow accepts profile `cold`. Only its separate
host control links the distribution's Zstd library. The Crank byte
shuffle operates on 2, 4 or 8 byte words, up to 65,536 values. There is
no change to database readers, writers or persistent data.

The control runs four deterministic 512 KiB inputs, with and without
byte shuffle, at levels 1 and 3. It probes 256 KiB and 512 KiB workspace
budgets and runs four balanced rotations with a 4 MiB allowance.
Admission uses the larger of the library's encoder and decoder context
estimates. Each uses the same allocation in turn. Refusals are part of
the result. This reservation excludes the I/O arrays, library overhead,
stack, process and Crank shuffle. It cannot establish a process RSS cap.

Replay the extracted archive at the tested revision with Python 3.14
or a system Zstd CLI. Supply the immutable run and compiler identities
from the workflow. Keep the 16 frames in cold-data next to cold.json.

```sh
python3 benchmarks/cold_control.py --receipt cold.json \
  --engine "$(git rev-parse HEAD)" --compiler "$COMPILER_REV" \
  --run-id "$RUN_ID" --attempt "$ATTEMPT"
```

Replay regenerates each input, checks the shuffle layout, verifies the
frame hashes and decodes each saved frame independently. The medians
time individual library calls and exclude shuffle and inverse. Selecting
a storage format would also need end-to-end reads, integrity checks,
memory accounting and measurements on representative persisted data.
