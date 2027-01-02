# SPDX-License-Identifier: Apache-2.0
"""Bounded request and reply codec for the experimental RCD2 CLI."""

from dataclasses import dataclass
import struct

MAGIC = 0x32444352
EMPTY = 0xCBF29CE484222325


def _checksum(data, value=EMPTY):
    for byte in data:
        value = ((value ^ byte) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return value


@dataclass(frozen=True)
class Cursor:
    stream: bytes
    sequence: int
    prefix: int
    observed: int
    observed_hash: int


def request(stream, cursor=None, *, enroll=False, limit=32):
    """Use a trusted 16-byte ID and the cursor persisted with the applied state."""
    if not isinstance(stream, bytes) or len(stream) != 16 or not any(stream):
        raise ValueError("invalid stream ID")
    if cursor is None:
        mode = 0 if enroll else 1
        tail = (0,) * 5
    else:
        if enroll or stream != cursor.stream or not 1 <= limit <= 32:
            raise ValueError("invalid resume request")
        if not 0 <= cursor.sequence <= cursor.observed <= 256:
            raise ValueError("invalid cursor order")
        if cursor.sequence == cursor.observed and cursor.prefix != cursor.observed_hash:
            raise ValueError("inconsistent cursor")
        mode = 2
        tail = cursor.sequence, cursor.prefix, cursor.observed, cursor.observed_hash, limit
    body = struct.pack("<QQ16s5Q", MAGIC, mode, stream, *tail)
    return body + struct.pack("<Q", _checksum(body))


def _batch(frame, expected):
    magic, version, length, batch_id, sequence, count = struct.unpack_from("<6Q", frame)
    if (magic != 0x31574243 or version != 1 or length != len(frame) or not batch_id or
            sequence != expected or not 1 <= count <= 16 or length != 56 + count * 24 or
            _checksum(frame[:-8]) != struct.unpack_from("<Q", frame, length - 8)[0]):
        raise ValueError("invalid transaction frame")
    changes = tuple(struct.iter_unpack("<3Q", frame[48:-8]))
    if (len({key for key, _, _ in changes}) != count or
            any(flag > 1 or (flag and value) for _, value, flag in changes)):
        raise ValueError("invalid transaction changes")
    return batch_id, changes


def accept(stream, reply, cursor=None, *, enroll=False, limit=32):
    """Check the entire response against current local state before applying anything.

    Return (next_cursor, sorted_rows) for bootstrap or (next_cursor, batches)
    for resume. Each batch contains (key, value, deleted) triples.
    """
    sent = request(stream, cursor, enroll=enroll, limit=limit)
    if not 120 <= len(reply) <= 120 + 32 * 440 or reply[:72] != sent[:72]:
        raise ValueError("unexpected reply or cursor")
    head, high_hash, end, prefix, length, check = struct.unpack_from("<6Q", reply, 72)
    data = reply[120:]
    if length != len(data) or check != _checksum(reply[:112] + data) or end > head or head > 256:
        raise ValueError("invalid reply envelope")
    if (end == head and prefix != high_hash) or (end == 0 and prefix != EMPTY):
        raise ValueError("inconsistent head")
    next_cursor = Cursor(stream, end, prefix, head, high_hash)
    if cursor is None:
        if head != end or length % 16 or length > min(128, head * 16) * 16:
            raise ValueError("bad snapshot bounds")
        rows = tuple(struct.iter_unpack("<2Q", data))
        if any(a[0] >= b[0] for a, b in zip(rows, rows[1:])):
            raise ValueError("unordered snapshot")
        return next_cursor, rows

    if head < cursor.observed or end != min(cursor.sequence + limit, head):
        raise ValueError("head regression or wrong page boundary")
    if head == cursor.observed and high_hash != cursor.observed_hash:
        raise ValueError("changed head")
    batches = []
    at, prior, running = 0, 0, cursor.prefix
    for sequence in range(cursor.sequence + 1, end + 1):
        if len(data) - at < 80:
            raise ValueError("short transaction")
        size, = struct.unpack_from("<Q", data, at + 16)
        if not 80 <= size <= min(440, len(data) - at):
            raise ValueError("invalid transaction size")
        frame = data[at:at + size]
        batch_id, changes = _batch(frame, sequence)
        if batch_id <= prior:
            raise ValueError("reordered transaction")
        prior = batch_id
        running = _checksum(frame, running)
        if sequence == cursor.observed and running != cursor.observed_hash:
            raise ValueError("changed observed prefix")
        batches.append(changes)
        at += size
    if at != length or running != prefix:
        raise ValueError("invalid page prefix or trailing data")
    return next_cursor, tuple(batches)
