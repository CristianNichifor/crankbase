// SPDX-License-Identifier: Apache-2.0
import assert from "node:assert/strict";
import { sealedPageStore } from "../sdks/browser/sealed.mjs";

const frames = new Map();
const storage = {
  async put(name, frame) {
    if (frames.has(name)) throw new DOMException("immutable", "ConstraintError");
    frames.set(name, frame);
  },
  async get(name) {
    if (!frames.has(name)) throw new Error("missing");
    return frames.get(name);
  },
};
const makeKey = (extractable = false) => crypto.subtle.generateKey(
  {name: "AES-GCM", length: 256}, extractable, ["encrypt", "decrypt"]);
const key = await makeKey();
const scope = {tenant: "eu", database: "mail", epoch: "7"};
const open = (params = scope, secret = key, backend = storage) => sealedPageStore(backend, secret, params);
const insecure = await makeKey(true);
assert.throws(() => open(scope, insecure), TypeError);
assert.throws(() => open({...scope, tenant: "a/b"}), TypeError);
const db = open();
await assert.rejects(db.get("missing"), /missing/);
await assert.rejects(db.get(""), TypeError);
for (const length of [0, 3_072_065]) await assert.rejects(db.put("p", new Uint8Array(length)), RangeError);
const original = new Uint8Array([0, 128, 255]);
const input = original.slice();
const pending = db.put("p", input);
input.fill(9);
await assert.rejects(db.get("p"), {name: "InvalidStateError"});
await pending;
await db.put("p", original);
await assert.rejects(db.put("p", input), {name: "ConstraintError"});
assert.equal(frames.size, 1);
assert.deepEqual(await open().get("p"), original);
const [frame] = frames.values();
assert.equal(frame.length, original.length + 32);
const redirected = {get: async () => frame};
for (const field of Object.keys(scope)) {
  await assert.rejects(open({...scope, [field]: "other"}, key, redirected).get("p"), {name: "OperationError"});
}
await assert.rejects(open(scope, key, redirected).get("q"), {name: "OperationError"});
await assert.rejects(open(scope, await makeKey()).get("p"), {name: "OperationError"});
for (const pos of [0, 4, 16, frame.length - 1]) {
  frame[pos] ^= 1;
  await assert.rejects(db.get("p"));
  await assert.rejects(db.put("p", original));
  frame[pos] ^= 1;
}
await assert.rejects(open(scope, key, {get: async () => frame.slice(0, 32)}).get("p"), /invalid/);
await assert.rejects(open(scope, key, {...storage, put: async () => { throw new Error("quota"); }}).put("p", original), /quota/);
const full = new Uint8Array(3_072_064);
await db.put("full", full);
assert.deepEqual(await db.get("full"), full);
