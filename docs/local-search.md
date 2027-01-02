<!-- SPDX-License-Identifier: Apache-2.0 -->
# Local document prefix search

[local_search.crk](../engine/column/local_search.crk) provides a pure Crank
inverted index for one caller-owned block of up to 64 document slots.
The caller supplies the term storage and maps slots to document identities.
The index keeps words and membership masks in plaintext memory. Only feed it
documents accessible to the current user and keep each authorization scope
separate. It has no network calls, encryption, persistence or SQL binding.

## Example

From another module beside the index, import the public operations and
allocate one entry per distinct word in the block.

```crk
import local_search.{Term, blank, empty_index, add_document, prefix_documents, remove_document}

test "local lookup" {
    let zero = blank()
    mut storage = [16]Term { repeat zero }
    mut index = empty_index(mut storage)
    try add_document(mut index, 0, "Invoices from April")
    try add_document(mut index, 1, "April receipts")
    let month = try prefix_documents(index, "apr")
    let invoice = try prefix_documents(index, "inv")
    assert_equal(month, 3)
    assert_equal(month & invoice, 1)
    assert(try remove_document(mut index, 0))
    assert_equal(try prefix_documents(index, "apr"), 2)
}
```

Use one mutable index for each backing slice. Treat the fields as internal.
For a large dictionary use arena storage in place of a large stack array.
The index allocates no heap memory. Each term stores up to 63 bytes, a
one-byte length and one 64-bit bitmap. New distinct words shift entries
in sorted order. A query binary-searches the first candidate and scans
only the contiguous completions plus at most one neighboring term.

## Matching and failure semantics

- A token is a maximal run of ASCII letters, ASCII digits or non-ASCII
  UTF-8 bytes. ASCII punctuation, whitespace and underscores separate
  tokens. Non-ASCII punctuation stays inside the token. Both documents
  and prefixes must be valid UTF-8.
- ASCII letters fold to lowercase. All other characters compare byte for
  byte, without Unicode normalization. A query must contain exactly one
  nonempty token. A prefix matches only at the start of a token.
- Bit `i` represents slot `i`. Repeated words and multiple completions set
  the bit once. Combine masks with bitwise AND or OR within the same block.
- Slots 0 through 63 are valid. Even an empty document reserves its slot.
  Reusing a live slot returns `Occupied`. Removal returns false for a vacant
  slot and releases terms with no remaining documents. Removal followed by
  insertion is two separate operations.
- A token above 63 bytes returns `LongToken`. A new distinct word beyond
  the supplied term budget returns `Full`. Failed insertions undo every
  posting added for that slot, including changes to shared terms. Callers
  can retry in a larger block or report the capacity error.

## Focused check

```sh
../crank-lang/crank test engine/column/local_search.crk --backend all --steps 50000000
```

The Column CI loop discovers these tests. They cover all 64 slots, deletion
and reuse, overlapping prefixes, malformed UTF-8, rollback and zero capacity.
