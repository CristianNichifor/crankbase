# SPDX-License-Identifier: Apache-2.0
"""Exercise the opt-in trusted current PostgreSQL wire service."""

import argparse
from contextlib import contextmanager
from pathlib import Path
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
from time import sleep
import unittest


U16 = struct.Struct(">H")
U32 = struct.Struct(">I")
STARTUP = struct.Struct(">II")


def packet(tag, body=b""):
    return tag + U32.pack(len(body) + 4) + body


def take(peer, count):
    result = bytearray()
    while len(result) < count:
        part = peer.recv(count - len(result))
        if not part:
            raise EOFError(f"short pgwire read: received {len(result)} of {count}")
        result.extend(part)
    return bytes(result)


def receive(peer):
    tag = take(peer, 1)
    size, = U32.unpack(take(peer, 4))
    if size < 4 or size > 65536:
        raise ValueError(f"invalid backend frame length {size}")
    return tag, take(peer, size - 4)


def fragmented_send(peer, data):
    # Deliberately split every header and body field across recv boundaries.
    for size in (1, 2, 1, 3, 5, 8, 13, 21):
        if not data:
            break
        peer.sendall(data[:size])
        data = data[size:]
        sleep(0.001)
    if data:
        peer.sendall(data)


def startup(peer, fragmented=False, **params):
    values = {"user": "crankbase", "database": "crankbase", **params}
    body = U32.pack(196608) + b"".join(
        name.encode("ascii") + b"\0" + value.encode("ascii") + b"\0"
        for name, value in values.items()) + b"\0"
    request = U32.pack(len(body) + 4) + body
    if fragmented:
        fragmented_send(peer, request)
    else:
        peer.sendall(request)
    messages = []
    while True:
        message = receive(peer)
        messages.append(message)
        if message[0] == b"Z":
            break
    if messages[-1] != (b"Z", b"I"):
        raise ValueError("startup did not enter idle state")
    return messages


def cycle(peer):
    messages = []
    while True:
        message = receive(peer)
        messages.append(message)
        if message[0] == b"Z":
            if message[1] != b"I":
                raise ValueError("query did not return idle ReadyForQuery")
            return messages


def query(peer, sql, fragmented=False):
    request = packet(b"Q", sql.encode("ascii") + b"\0")
    if fragmented:
        fragmented_send(peer, request)
    else:
        peer.sendall(request)
    return cycle(peer)


def parse_description(body):
    if len(body) < 2:
        raise ValueError("truncated RowDescription")
    count, = U16.unpack_from(body)
    offset = 2
    fields = []
    for _ in range(count):
        end = body.find(b"\0", offset)
        if end < 0 or len(body) < end + 19:
            raise ValueError("truncated RowDescription field")
        name = body[offset:end].decode("ascii")
        table_oid, attr, type_oid = struct.unpack_from(">IhI", body, end + 1)
        type_size, = struct.unpack_from(">h", body, end + 11)
        typmod, format_code = struct.unpack_from(">ih", body, end + 13)
        fields.append((name, table_oid, attr, type_oid, type_size, typmod, format_code))
        offset = end + 19
    if offset != len(body):
        raise ValueError("trailing RowDescription bytes")
    return fields


def parse_datarow(body):
    if len(body) < 2:
        raise ValueError("truncated DataRow")
    count, = U16.unpack_from(body)
    offset = 2
    fields = []
    for _ in range(count):
        if len(body) < offset + 4:
            raise ValueError("truncated DataRow field length")
        length, = struct.unpack_from(">i", body, offset)
        offset += 4
        if length == -1:
            fields.append(None)
        elif length < 0 or len(body) < offset + length:
            raise ValueError("invalid DataRow field length")
        else:
            fields.append(body[offset:offset + length].decode("ascii"))
            offset += length
    if offset != len(body):
        raise ValueError("trailing DataRow bytes")
    return fields


def decode_error(body):
    fields = {}
    offset = 0
    while offset < len(body) and body[offset]:
        key = chr(body[offset])
        offset += 1
        end = body.find(b"\0", offset)
        if end < 0:
            raise ValueError("unterminated ErrorResponse field")
        fields[key] = body[offset:end].decode("utf-8")
        offset = end + 1
    if offset != len(body) - 1:
        raise ValueError("malformed ErrorResponse terminator")
    return fields


def rows(messages):
    tags = [tag for tag, _ in messages]
    if b"E" in tags:
        error = next(body for tag, body in messages if tag == b"E")
        raise AssertionError(f"unexpected SQL error: {decode_error(error)}")
    descriptions = [parse_description(body) for tag, body in messages if tag == b"T"]
    data = [parse_datarow(body) for tag, body in messages if tag == b"D"]
    commands = [body[:-1].decode("ascii") for tag, body in messages if tag == b"C"]
    return descriptions, data, commands


def one(peer, sql, name, values, command):
    messages = query(peer, sql)
    descriptions, data, commands = rows(messages)
    if values is None:
        if descriptions or data or commands != [command]:
            raise AssertionError(f"unexpected mutation reply: {messages!r}")
    else:
        if len(descriptions) != 1 or descriptions[0] != [(name, 0, 0, 20, 8, -1, 0)]:
            raise AssertionError(f"unexpected row description: {descriptions!r}")
        if data != [[value] for value in values] or commands != [command]:
            raise AssertionError(f"unexpected query data/command: {data!r}, {commands!r}")
    if not messages or messages[-1] != (b"Z", b"I"):
        raise AssertionError("missing terminal ReadyForQuery")
    return messages


@unittest.skipUnless(__name__ == "__main__", "needs native trusted current pgwire server and loopback grant")
class PgCurrent(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="cb-pg-current-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "store").mkdir()

    def test_two_sessions_durable_mutations_and_recovery(self):
        with serve(compiler, pg_current, self.root, places=4) as (writer, _):
            startup_messages = startup(writer, fragmented=True, client_encoding="UTF8",
                                       application_name="test-pg-current")
            self.assertEqual(startup_messages[0], (b"R", U32.pack(0)))
            self.assertIn((b"S", b"client_encoding\0UTF8\0"), startup_messages)

            with connect(writer) as reader:
                startup(reader, application_name="reader")
                one(writer, "INSERT INTO data (c0,c1,c2) VALUES (0,1,17)", "", None, "INSERT 0 1")
                one(reader, "SELECT c2 FROM data WHERE c0=0", "c2", ["17"], "SELECT 1")
                one(writer, "UPDATE data SET c2=23 WHERE c0=0 AND c1=1", "", None, "UPDATE 1")
                one(reader, "SELECT c2 FROM data WHERE c0=0", "c2", ["23"], "SELECT 1")
                one(writer, "UPDATE data SET c2=23 WHERE c0=0 AND c1=1", "", None, "UPDATE 1")
                one(reader, "SELECT COUNT(*) FROM data", "count", ["1"], "SELECT 1")

                grouped = query(reader, "SELECT c2, SUM(c1) FROM data GROUP BY c2")
                self.assertEqual(rows(grouped)[1:], ([["23", "2"]], ["SELECT 1"]))
                empty = query(reader, "SELECT COUNT(*) FROM data LIMIT 0")
                self.assertEqual(rows(empty)[1:], ([], ["SELECT 0"]))

                # Both complete frontend frames arrive in one TCP write. The
                # server must preserve the second packet while replying to the first.
                writer.sendall(packet(b"Q", b"SELECT c2 FROM data\0") +
                               packet(b"Q", b"SELECT COUNT(*) FROM data\0"))
                first = cycle(writer)
                second = cycle(writer)
                self.assertEqual(rows(first)[1:], ([["23"]], ["SELECT 1"]))
                self.assertEqual(rows(second)[1:], ([["1"]], ["SELECT 1"]))

        # A fresh service recovers the durable latest version from the store.
        with serve(compiler, pg_current, self.root, places=4) as (peer, _):
            startup(peer)
            one(peer, "SELECT c1 FROM data WHERE c0=0", "c1", ["2"], "SELECT 1")
            one(peer, "SELECT c2 FROM data WHERE c0=0", "c2", ["23"], "SELECT 1")

    def test_grant_syntax_and_protocol_errors_are_framed(self):
        with serve(compiler, pg_current, self.root, places=4) as (peer, _):
            startup(peer)
            for sql, state in (("INSERT INTO data (c0,c1,c2) VALUES (4,1,9)", "42501"),
                               ("UPDATE data SET c2=1 WHERE c0=4 AND c1=1", "42501"),
                               ("INSERT INTO data (c0,c1,c2) VALUES (0,0,9)", "42601"),
                               ("SELECT c1500 FROM data", "42703"),
                               ("INSERT INTO data (c0,c1,c2) VALUES (0,1,7)\0junk", "08P01"),
                               ("SELECT c2 c1 FROM data", "42601"),
                               ("DELETE FROM data", "0A000"),
                               ("SELECT c2 FROM missing", "42P01")):
                with self.subTest(sql=sql):
                    messages = query(peer, sql)
                    errors = [decode_error(body) for tag, body in messages if tag == b"E"]
                    self.assertEqual(len(errors), 1, messages)
                    self.assertEqual(errors[0].get("C"), state, errors[0])
                    self.assertEqual(messages[-1], (b"Z", b"I"))

            # A malformed frontend frame is rejected by closing only its peer.
            with connect(peer) as malformed:
                startup(malformed)
                malformed.sendall(b"Q\0\0\0\x03")
                self.assertEqual(malformed.recv(1), b"")
            one(peer, "SELECT COUNT(*) FROM data", "count", ["0"], "SELECT 1")

    def test_startup_rejects_wrong_database_and_unsupported_encoding(self):
        with serve(compiler, pg_current, self.root, places=4) as (peer, _):
            for params in ({"database": "other"}, {"client_encoding": "LATIN1"}):
                with self.subTest(params=params), connect(peer) as other:
                    with self.assertRaises(EOFError):
                        startup(other, **params)

    def test_fragmented_queries_and_pipelined_frame_order(self):
        with serve(compiler, pg_current, self.root, places=4) as (peer, _):
            startup(peer)
            one(peer, "INSERT INTO data (c0,c1,c2) VALUES (1,1,8)", "", None, "INSERT 0 1")
            one(peer, "SELECT c2 FROM data WHERE c0=1", "c2", ["8"], "SELECT 1")
            fragmented = query(peer, "SELECT COUNT(*) FROM data", fragmented=True)
            self.assertEqual(rows(fragmented)[1:], ([["1"]], ["SELECT 1"]))
            peer.sendall(packet(b"Q", b"SELECT c0 FROM data\0") +
                         packet(b"Q", b"SELECT c1 FROM data\0"))
            first, second = cycle(peer), cycle(peer)
            self.assertEqual(rows(first)[1:], ([["1"]], ["SELECT 1"]))
            self.assertEqual(rows(second)[1:], ([["1"]], ["SELECT 1"]))


if __name__ == "__main__":
    from resident import serve
    from test_updates import connect
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    pg_current = args.generations.resolve() / "pg_current" / "program"
    native_main(argv=[__file__])
