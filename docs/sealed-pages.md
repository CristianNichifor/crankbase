# Authenticated browser pages

The optional [sealed store](../sdks/browser/sealed.mjs) wraps immutable
[OPFS storage](browser.md) before the scanner sees a page. Only the
application supplies keys. This experimental adapter uses the host's
[Web Crypto AES-GCM](https://developer.mozilla.org/en-US/docs/Web/API/AesGcmParams).
It adds no native dependency to CrankBase.

```js
import {createPageScanner, openOpfsStore} from "./opfs.mjs";
import {sealedPageStore} from "./sealed.mjs";

// Obtain this nonextractable AES-GCM-256 CryptoKey from the application.
const store = sealedPageStore(await openOpfsStore(), key, {
  tenant: "north", database: "mail", epoch: "7"
});
const scanner = createPageScanner(module, store);
await scanner.save("p42", rows, cells);
const stats = await scanner.scan("p42");
```

Use a dedicated key for each tenant, database and epoch. Never reuse
a page ID for different contents in an epoch. Select the epoch from
trusted state outside the page store. The wrapper validates each label
as 1–63 lowercase ASCII letters, digits, underscores or hyphens, beginning
with a letter or digit. It authenticates the UTF-8 JSON array
`["CBE1",tenant,database,epoch,id]` as additional data. The physical ID
uses the prefix `e_` and the first 24 bytes of SHA-256 of those same bytes
as lowercase hex. Reserve this namespace for sealed records.

Each write attempt draws a fresh random 96-bit IV using Web Crypto.
The frame holds four ASCII bytes `CBE1`, the IV, ciphertext and a 128-bit
tag. Identical retries authenticate and compare the stored winner.
Different content at the same identity fails. A wrapper admits one
operation at a time and at most 3,072,064 plaintext bytes per page.
JavaScript copies, Wasm memory and browser allocations are separate.

A key holder can read plaintext. A compromised origin can use the key.
Storage observers can see sizes, equality of physical IDs and access
patterns. Predictable labels are guessable. The wrapper cannot detect
a rollback of trusted state, enforce a per-key usage budget across devices,
distribute or revoke keys, or restore deleted pages. A deployment needs
those controls and an authenticated manifest before remote synchronization.
The smoke test checks same-origin key persistence only. It cannot recover lost keys.

Run `node benchmarks/test_sealed.mjs` to check namespace substitution,
tampering, wrong keys, retries, contention, quota errors and size bounds.
