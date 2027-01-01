# SPDX-License-Identifier: Apache-2.0
"""Check concurrent CQM1 writes and CQL1 SUM snapshots across 8-row cutovers."""

import argparse
from pathlib import Path
import socket
import struct
import threading
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_sql_mutations import mutation, query, read_exact
else:
    from test_sql_mutations import mutation, query, read_exact

REPLY = struct.Struct("<3Q")


def ask_sum(peer, sent=None):
    peer.sendall(query("SELECT SUM(c2) FROM data"))
    if sent is not None:
        sent.wait()
    count, high, status = REPLY.unpack(read_exact(peer, REPLY.size))
    if status == 0 and count == 1:
        values = (struct.unpack("<Q", read_exact(peer, 8))[0],)
    elif status == 1 and count == 0:
        values = (None,)
    else:
        raise AssertionError(f"unexpected SUM reply {(count, high, status)}")
    return high, values[0]


def connect(peer):
    other = socket.create_connection(peer.getpeername(), timeout=10)
    other.settimeout(10)
    other.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return other


@unittest.skipUnless(__name__ == "__main__", "needs native live query server")
class LiveConcurrency(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-live-concurrency-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "store").mkdir()

    @staticmethod
    def statement(key, version, value):
        if version == 1:
            return f"INSERT INTO data (c0,c1,c2) VALUES ({key},1,{value})"
        return f"UPDATE data SET c2={value} WHERE c0={key} AND c1={version - 1}"

    def run_phase(self, control, operations, snapshots):
        # Two independent writer sockets and one reader advance in lockstep.
        # The barriers make each pair of writes overlap the corresponding SUM.
        start = threading.Barrier(3, timeout=10)
        sent = threading.Barrier(3, timeout=10)
        done = threading.Barrier(3, timeout=10)
        acknowledgements = [[], []]
        steps = max(map(len, operations))
        failures = []
        failure_lock = threading.Lock()

        def fail(exc):
            with failure_lock:
                failures.append(exc)

        def writer(index):
            try:
                for key, version, value in operations[index]:
                    start.wait()
                    peers[index].sendall(mutation(self.statement(key, version, value)))
                    sent.wait()
                    sequence, high = struct.unpack("<QQ", read_exact(peers[index], 16))
                    if sequence == 0 or sequence > high:
                        raise AssertionError(f"invalid acknowledgement {(sequence, high)}")
                    acknowledgements[index].append((sequence, high, key, version, value))
                    done.wait()
            except BaseException as exc:
                fail(exc)
                start.abort()
                sent.abort()
                done.abort()

        def reader():
            try:
                for _ in range(steps):
                    start.wait()
                    snapshots.append(ask_sum(reader_peer, sent))
                    done.wait()
            except BaseException as exc:
                fail(exc)
                start.abort()
                sent.abort()
                done.abort()

        with connect(control) as writer_a, connect(control) as writer_b, connect(control) as reader_peer:
            peers = (writer_a, writer_b)
            threads = [threading.Thread(target=writer, args=(i,), daemon=True) for i in range(2)]
            threads.append(threading.Thread(target=reader, daemon=True))
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            self.assertFalse(any(thread.is_alive() for thread in threads), "concurrent protocol step timed out")
        if failures:
            raise failures[0]
        return [ack for writer_acks in acknowledgements for ack in writer_acks]

    def test_two_writers_and_sum_reads_track_every_acknowledged_lsn(self):
        with serve(compiler, query_server, self.root) as (peer, _):
            peer.settimeout(10)
            peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            acks = []
            observations = []

            for key in range(4):
                peer.sendall(mutation(self.statement(key, 1, 100 + key)))
                sequence, high = struct.unpack("<QQ", read_exact(peer, 16))
                self.assertEqual((sequence, high), (key + 1, key + 1))
                acks.append((sequence, high, key, 1, 100 + key))
            observations.append(ask_sum(peer))

            for version, base in ((2, 1000), (3, 2000), (4, 3000)):
                operations = (
                    [(key, version, base + key * version) for key in (0, 1)],
                    [(key, version, base + key * version) for key in (2, 3)],
                )
                begin = len(observations)
                phase_acks = self.run_phase(peer, operations, observations)
                for step, (high, _) in enumerate(observations[begin:]):
                    # Both writes from prior rounds were acknowledged before
                    # this query. No later round can have started yet.
                    floor = len(acks) + 2 * step
                    self.assertLessEqual(floor, high)
                    self.assertLessEqual(high, floor + 2)
                acks.extend(phase_acks)
                # Check the completed phase after all concurrent acknowledgements.
                high, total = ask_sum(peer)
                expected_high = 4 + (version - 1) * 4
                expected_sum = sum(base + key * version for key in range(4))
                self.assertEqual((high, total), (expected_high, expected_sum))
                observations.append((high, total))

            by_lsn = {}
            for sequence, high, key, version, value in acks:
                self.assertLessEqual(sequence, high)
                self.assertNotIn(sequence, by_lsn)
                by_lsn[sequence] = (key, version, value)
            self.assertEqual(sorted(by_lsn), list(range(1, 17)))

            def sum_at(watermark):
                latest = {}
                for sequence in range(1, watermark + 1):
                    self.assertIn(sequence, by_lsn, f"missing acknowledged LSN {sequence}")
                    key, version, value = by_lsn[sequence]
                    prior_version = latest.get(key, (0, 0))[0]
                    self.assertEqual(version, prior_version + 1, f"invalid key history at LSN {sequence}")
                    latest[key] = (version, value)
                return sum(value for _, value in latest.values()) if latest else None

            for high, total in observations:
                self.assertLessEqual(high, 16)
                self.assertEqual(total, sum_at(high), f"wrong SUM at published watermark {high}")
            self.assertIn((8, 4012), observations)
            self.assertIn((16, 12024), observations)


if __name__ == "__main__":
    from resident import serve
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("generations", type=Path)
    args = parser.parse_args()
    compiler, out = (path.resolve() for path in (args.compiler, args.generations))
    query_server = out / "query_server/program"
    native_main(argv=[__file__])
