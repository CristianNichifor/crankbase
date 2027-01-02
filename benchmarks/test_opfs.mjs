// SPDX-License-Identifier: Apache-2.0
// Exercise both real Wasm modules. OPFS is a deterministic close-to-publish fake.
import assert from "node:assert/strict"
import {readFile} from "node:fs/promises"
import {createPageScanner, openOpfsStore} from "../sdks/browser/opfs.mjs"
import {sealedPageStore} from "../sdks/browser/sealed.mjs"

function origin() {
  const files = new Map()
  const directory = {
    async getFileHandle(name, options) {
      if (!files.has(name)) {
        if (!options?.create) throw new DOMException("Missing page", "NotFoundError")
        files.set(name, new Uint8Array())
      }
      return {
        async getFile() { return new Blob([files.get(name)]) },
        async createWritable() {
          let pending
          return {
            async write(bytes) { pending = bytes.slice() },
            async close() {
              if (name === "p-quota") throw new DOMException("Quota", "QuotaExceededError")
              if (name === "p-torn") pending = pending.slice(0, -1)
              files.set(name, pending)
            },
            async abort() { pending = undefined },
          }
        },
      }
    },
  }
  return {
    files,
    storage: {getDirectory: async () => ({getDirectoryHandle: async () => directory})},
    locks: {request: async (name, work) => work()},
  }
}

async function persistence() {
  const host = origin()
  const store = await openOpfsStore(host)
  await assert.rejects(openOpfsStore({}), /required/)
  await assert.rejects(store.get("missing"), {name: "NotFoundError"})
  await assert.rejects(store.put("../x", Uint8Array.of(1)), TypeError)
  await assert.rejects(store.put("bad", new Uint8Array(0)), RangeError)
  await assert.rejects(store.put("bad", new Uint8Array(3073025)), RangeError)
  const input = Uint8Array.of(42)
  const pending = store.put("foo", input)
  input[0] = 0
  await assert.rejects(store.get("foo"), {name: "InvalidStateError"})
  await pending
  assert.deepEqual(await store.get("foo"), Uint8Array.of(42))
  await store.put("foo", Uint8Array.of(42))
  await assert.rejects(store.put("foo", input), {name: "ConstraintError"})
  host.files.set("p-bar", host.files.get("p-foo").slice())
  await assert.rejects(store.get("bar"), /integrity/)
  host.files.get("p-foo")[64] ^= 1
  await assert.rejects(store.get("foo"), /integrity/)
  await assert.rejects(store.put("foo", input), /integrity/)
  await assert.rejects(store.put("quota", input), {name: "QuotaExceededError"})
  await assert.rejects(store.get("quota"), /length/)
  await assert.rejects(store.put("torn", Uint8Array.of(1, 2)), /integrity/)
}

async function exercise(path) {
  const module = await WebAssembly.compile(await readFile(path))
  const host = origin()
  const plain = await openOpfsStore(host)
  const writer = createPageScanner(module, plain)
  const cells = new BigUint64Array(512).fill(999n)
  cells.set([255n, 256n])
  cells.set([7n, 11n], 256)
  const expected = {rows: 2n, columns: 2n, selected: 1n, total: 529n, weighted: 269n}
  await assert.rejects(writer.save("a", 257, cells), RangeError)
  await assert.rejects(writer.save("a", 1, cells.subarray(0, 257)), RangeError)
  await writer.save("a", 2, cells)
  const frame = await plain.get("a")
  assert.equal(frame[16 + 16], 0)
  const reader = createPageScanner(module, await openOpfsStore(host))
  assert.deepEqual(await reader.scan("a"), expected)
  assert.deepEqual(await reader.project("a", 1),
    {rows: 2n, columns: 1n, selected: 1n, total: 18n, weighted: 14n})
  await assert.rejects(reader.project("a", 2), RangeError)
  frame[0] ^= 1
  await plain.put("bad", frame)
  await assert.rejects(reader.scan("bad"), /Unsupported/)
  await plain.put("short", frame.subarray(0, 12))
  await assert.rejects(reader.scan("short"), /Short/)
  const overflow = new BigUint64Array(256).fill(2n ** 64n - 1n)
  await writer.save("overflow", 2, overflow)
  await assert.rejects(reader.scan("overflow"), /scan failed/)
  assert.deepEqual(await reader.scan("a"), expected)

  const key = await crypto.subtle.generateKey({name: "AES-GCM", length: 256},
    false, ["encrypt", "decrypt"])
  const reopen = async () => createPageScanner(module,
    sealedPageStore(await openOpfsStore(host), key, {tenant: "a", database: "b", epoch: "1"}))
  const encrypted = await reopen()
  await encrypted.save("a", 2, cells)
  await encrypted.save("a", 2, cells)
  cells[0]++
  await assert.rejects(encrypted.save("a", 2, cells), {name: "ConstraintError"})
  assert.deepEqual(await (await reopen()).scan("a"), expected)
  const wide = new BigUint64Array(1500 * 256)
  wide[wide.length - 1] = 23n
  await encrypted.save("wide", 256, wide)
  assert.deepEqual(await (await reopen()).scan("wide"),
    {rows: 256n, columns: 1500n, selected: 256n, total: 23n, weighted: 34500n})
}

const paths = process.argv.slice(2)
assert.ok(paths.length > 0)
await persistence()
for (const path of paths) await exercise(path)
console.log("OPFS host model passed corruption, conflict, failed close and torn write checks.")
console.log(paths.length, "Wasm modules passed plain and sealed page reopen, projection and full-width scan.")
