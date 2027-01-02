// SPDX-License-Identifier: Apache-2.0
// Immutable, independently authenticated browser pages. The application supplies
// the key and selects the trusted epoch before opening this store.
const MAGIC = new Uint8Array([67, 66, 69, 49]); // CBE1
const PREFIX = 16; // magic and 96-bit IV
const OVERHEAD = PREFIX + 16;
const MAX_PAGE = 3_072_064;

function label(value) {
  if (typeof value !== "string" || !/^[a-z0-9][a-z0-9_-]{0,62}$/.test(value)) {
    throw new TypeError("invalid scope or page identifier");
  }
  return value;
}

export function sealedPageStore(store, key, {tenant, database, epoch}) {
  if (key.type !== "secret" || key.extractable || key.algorithm.name !== "AES-GCM" ||
      key.algorithm.length !== 256 || !key.usages.includes("decrypt") ||
      !key.usages.includes("encrypt")) {
    throw new TypeError("expected a nonextractable AES-GCM-256 read/write key");
  }
  const scope = ["CBE1", label(tenant), label(database), label(epoch)];
  async function address(id) {
    const additionalData = new TextEncoder().encode(JSON.stringify([...scope, label(id)]));
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", additionalData));
    const name = "e_" + Array.from(hash.slice(0, 24), x => x.toString(16).padStart(2, "0")).join("");
    return {name, additionalData};
  }

  async function read({name, additionalData}) {
    const frame = await store.get(name);
    if (!(frame instanceof Uint8Array) || frame.length <= OVERHEAD ||
        frame.length > MAX_PAGE + OVERHEAD || MAGIC.some((v, i) => frame[i] !== v)) {
      throw new Error("invalid sealed page");
    }
    const iv = frame.subarray(4, PREFIX);
    const plain = await crypto.subtle.decrypt(
      {name: "AES-GCM", iv, additionalData, tagLength: 128}, key, frame.subarray(PREFIX));
    return new Uint8Array(plain);
  }

  let active = false;
  async function run(operation) {
    if (active) throw new DOMException("Sealed page operation in progress", "InvalidStateError");
    active = true;
    try {
      return await operation();
    } finally {
      active = false;
    }
  }

  return Object.freeze({
    get: id => run(async () => read(await address(id))),
    put: (id, bytes) => run(async () => {
      if (!(bytes instanceof Uint8Array) || !bytes.length || bytes.length > MAX_PAGE) {
        throw new RangeError("invalid page size");
      }
      const plain = new Uint8Array(bytes);
      const target = await address(id);
      const frame = new Uint8Array(plain.length + OVERHEAD);
      frame.set(MAGIC);
      const iv = crypto.getRandomValues(frame.subarray(4, PREFIX));
      const encrypted = await crypto.subtle.encrypt(
        {name: "AES-GCM", iv, additionalData: target.additionalData, tagLength: 128}, key, plain);
      frame.set(new Uint8Array(encrypted), PREFIX);
      try {
        await store.put(target.name, frame);
      } catch (error) {
        if (error?.name !== "ConstraintError") throw error;
        // A retry has a fresh IV. Compare only after authenticating the winner.
        const existing = await read(target);
        if (existing.length !== plain.length || existing.some((v, i) => v !== plain[i])) throw error;
      }
    }),
  });
}
