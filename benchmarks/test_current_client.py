# SPDX-License-Identifier: Apache-2.0
"""Check the small loopback client independently of native server builds."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import struct
import unittest


spec = spec_from_file_location("current_client", Path(__file__).resolve().parents[1] / "clients/current_sql.py")
client = module_from_spec(spec)
spec.loader.exec_module(client)


class Peer:
    def __init__(self, *words):
        self.reply = bytearray(struct.pack(f"<{len(words)}Q", *words))
        self.sent = bytearray()

    def sendall(self, request):
        self.sent.extend(request)

    def recv(self, size):
        size = min(size, 3)
        data = self.reply[:size]
        del self.reply[:size]
        return data


class CurrentClient(unittest.TestCase):
    def test_fragmented_projection(self):
        peer = Peer(2, 9, 0, 0, 2**64 - 1)
        sql = "SELECT c2 FROM data"
        self.assertEqual(client.query(peer, sql), {"high": 9, "values": [0, 2**64 - 1]})
        self.assertEqual(peer.sent[:20], struct.pack("<4sHHIQ", b"CQL1", 1500, 0, len(sql), 0))
        self.assertEqual(peer.sent[20:], sql.encode().ljust(12000, b"\0"))
        self.assertFalse(peer.reply)

    def test_empty_null_and_zero(self):
        for words, expected in [((0, 0, 0), []), ((0, 0, 1), [None]), ((1, 0, 0, 0), [0])]:
            self.assertEqual(client.query(Peer(*words), "SELECT SUM(c1) FROM data")["values"], expected)

    def test_incomplete_oversize_and_errors(self):
        for words in [(0,), (1, 2, 0), (5, 1, 0), (65, 1), (1, 2, 1, 3),
                      (0, 2, 2), (0, 2, 3), (0, 2, 4), (0, 2, 5)]:
            with self.subTest(words=words), self.assertRaises(ValueError):
                client.query(Peer(*words), "SELECT c1 FROM data")

    def test_invalid_input_never_sent(self):
        for sql in ["", "a" * 4097, "£"]:
            peer = Peer()
            with self.assertRaises(ValueError):
                client.query(peer, sql)
            self.assertFalse(peer.sent)
