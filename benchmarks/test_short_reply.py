# SPDX-License-Identifier: Apache-2.0
"""Force blocked and partial TCP replies without modifying release binaries."""

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(__name__ == "__main__", "needs a native send wrapper")
class ShortReply(unittest.TestCase):
    def test_pipelined_retries_resume_at_the_unsent_byte(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = root / "store"
            store.mkdir()
            trace = root / "events"
            with trace.open("wb") as sink, serve(compiler, writer, root, stderr=sink) as (peer, _):
                peer.sendall(packet(0, 1) * 2 + packet(0, 2))
                self.assertEqual([receive(peer) for _ in range(3)], [(1, 1), (1, 1), (2, 2)])
            events = trace.read_bytes()
            self.assertTrue(events.startswith(b"BS"))
            self.assertGreaterEqual(events.count(b"S"), 15)
            log = packet(0, 1, 1) + packet(0, 2, 2)
            self.assertEqual((store / "VERSIONS.WAL").read_bytes(), log)
            self.assertEqual((store / "VERSIONS.MANIFEST").read_bytes(), manifest(log, 2))


if __name__ == "__main__":
    from resident import serve
    from test_row_server import receive
    from test_updates import manifest, packet
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("writer", type=Path)
    args = parser.parse_args()
    compiler, writer = args.compiler.resolve(), args.writer.resolve()
    native_main(argv=[__file__])
