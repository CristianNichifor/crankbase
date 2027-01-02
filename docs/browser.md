# Experimental OPFS page scans

The [browser adapter](../sdks/browser/opfs.mjs) persists one immutable,
fixed-stride PAX page per ID. The browser handles files. The existing
freestanding Crank exports compute the result. Use it from a secure origin
with OPFS, Web Locks, Web Crypto and Wasm enabled. Prefer a dedicated worker
for large pages. This interface has no Row journal, SQL service, database
manifest, cross-page transactions or offline synchronization.

## Try a real browser

Run from the repository root with the pinned compiler. Serve an isolated
directory so the HTTP server exposes only these four files.

```sh
out=$(mktemp -d)
../crank-lang/crank build engine/column/freestanding.crk --profile freestanding \
  --target wasm --wasm-backend direct --release -o "$out/build"
mkdir "$out/site"
cp sdks/browser/opfs.mjs sdks/browser/sealed.mjs benchmarks/opfs.html \
  "$out/build/module.wasm" "$out/site/"
python3 -m http.server 8765 --bind 127.0.0.1 --directory "$out/site"
```

Open [the smoke page](http://127.0.0.1:8765/opfs.html) in a disposable
browser profile. It writes plain and sealed pages and stores a disposable
nonextractable key in IndexedDB. After navigation it verifies the plain
scan and uses the reopened key to project from the sealed page. Expect **PASS**. Delete the profile after the run. The test leaves
files and test keys in this origin and generates a new sealed ID on every run.

The hosted correctness workflow runs `benchmarks/test_opfs.mjs` with both
Direct and Clang Wasm and a Node model of OPFS. It checks torn writes,
failed close, stale padding, conflicting retries, invalid dimensions,
overflow and a full 1,500-column sealed page. It also runs the smoke page
with Direct Wasm in preinstalled headless Chrome via
`node benchmarks/opfs_chrome.mjs "$out/build/module.wasm"`.
The harness requires a positive result within 30 seconds. It starts Chrome
with a new profile and an ephemeral loopback port for each run.

## API and bounds

```js
import {createPageScanner, openOpfsStore} from "./opfs.mjs"

const module = await WebAssembly.compileStreaming(fetch("./module.wasm"))
const store = await openOpfsStore()
const scanner = createPageScanner(module, store)
const cells = new BigUint64Array(512)
cells[0] = 4n
cells[256] = 7n
await scanner.save("page-1", 1, cells)
console.log(await scanner.scan("page-1"))       // total 11n, weighted 18n
console.log(await scanner.project("page-1", 1)) // total 7n, weighted 14n
```

Use a trusted compiler artifact. Each scanner owns one zero-import instance
and grows memory once by 47 Wasm pages (3,080,192 bytes). This is separate
from initial guest memory, caller data, JavaScript copies, browser buffers
and storage quota. Each scanner and each store accepts one in-flight
operation and rejects overlap with `InvalidStateError`. Web Locks serialize
cooperating stores for a given physical ID across tabs.

Supply 1–256 active rows and 1–1,500 columns. The address of a cell is
`column * 256 + row`. Inactive cells are written as zero. Each page has
a 16-byte header with magic `CBP1`, rows, columns and stride as four
little-endian 32-bit words. Its payload is little-endian u64. Queries
verify and fetch the entire page, including for a projection. Results
are BigInts with the [kernel's scan semantics](column.md).

IDs match `[a-z0-9][a-z0-9_-]{0,62}`. The store's asynchronous
`put(id, bytes)` and `get(id)` handle 1–3,073,024 bytes. Files live in
`crankbase-pages-1/p-<id>`. Each stores the zero-padded 64-byte ID,
payload, then SHA-256 over both. This detects accidental damage. Plain
pages are readable and replaceable by other same-origin code. Applications
can wrap the store with [sealedPageStore](sealed-pages.md)
before creating the scanner.

Writes finish after close and verified readback. A matching retry succeeds.
A different valid value rejects with `ConstraintError`. Missing, malformed
and damaged records reject. A failed write may leave an empty file that
requires manual recovery or a fresh ID. A lost response can leave a valid
page, so retry the same ID and bytes. Browser quota, eviction, clearing
site data and power loss remain outside this check. Keep an independent
backup. There is no durability or backward-compatibility guarantee.
