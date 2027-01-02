# SPDX-License-Identifier: Apache-2.0
"""Check bounded CBT2 route permits, revocation and failure isolation."""

import argparse
import os
from pathlib import Path
import signal
import socket
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_tenants import receive, request
from test_winner_runs import fnv64

OK, DENIED, EXHAUSTED, UNAVAILABLE = range(4)


def frame(tenant, epoch, column=0):
    return struct.pack("<4sHHQ", b"CBT2", tenant, column, epoch)


def policy(tenant, epoch, budget, first=0, limit=1500):
    body = struct.pack("<6Q", 0x31525443, tenant, epoch, first, limit, budget)
    return body + struct.pack("<Q", fnv64(body))


@unittest.skipUnless(__name__ == "__main__", "needs native guarded tenant server and gate")
class GuardedTenants(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="cb-guarded-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for tenant in (1, 2, 1024):
            path = self.root / str(tenant)
            path.mkdir()
            for name, data in fixture(tenant)[0].items():
                (path / name).write_bytes(data)

    def publish(self, tenant, data):
        stage = self.root / "staged"
        stage.write_bytes(data)
        stage.replace(self.root / f"ROUTE.{tenant}")

    def check(self, peer, status, tenant, epoch, column=0, *, send=True):
        if send:
            peer.sendall(frame(tenant, epoch, column))
        value = (tenant << 32) + column if status == OK else 0
        self.assertEqual(receive(peer), (status, tenant, column, epoch, value))

    def test_shared_budget_fragmentation_pipeline_retry_and_reconnect(self):
        self.publish(1, policy(1, 17, 2, 3, 5))
        self.publish(2, policy(2, 1, 2))
        self.publish(1024, policy(1024, 2, 1))
        with serve(compiler, guarded, self.root) as (first, _):
            self.check(first, DENIED, 1, 18, 3)
            self.check(first, DENIED, 1, 17, 2)
            self.check(first, DENIED, 1, 17, 5)
            partial = frame(1, 17, 3)
            first.sendall(partial[:12])
            with socket.create_connection(first.getpeername(), timeout=10) as other:
                other.sendall(frame(1, 17, 4) + frame(2, 1, 1499))
                self.check(other, OK, 1, 17, 4, send=False)
                self.check(other, OK, 2, 1, 1499, send=False)
            first.sendall(partial[12:] + partial)
            self.check(first, OK, 1, 17, 3, send=False)
            self.check(first, EXHAUSTED, 1, 17, 3, send=False)
            with socket.create_connection(first.getpeername(), timeout=10) as retry:
                self.check(retry, EXHAUSTED, 1, 17, 4)
                self.check(retry, OK, 1024, 2, 1499)
            self.publish(1, policy(1, 18, 1))
            self.check(first, DENIED, 1, 17, 3)
            self.check(first, OK, 1, 18, 3)
            self.check(first, EXHAUSTED, 1, 18, 3)
            self.check(first, OK, 2, 1)
        # Admission counters are local to one server lifetime.
        with serve(compiler, guarded, self.root) as (peer, _):
            self.check(peer, OK, 1, 18, 3)

    def test_bad_policy_revoke_and_rollback_skip_denied_store(self):
        self.publish(2, policy(2, 1, 1))
        with patch.dict(os.environ, CB_FORBID_FIRST_STORE="1"), serve(compiler, gate, self.root) as (peer, _):
            self.check(peer, DENIED, 1, 1)
            valid = policy(1, 1, 1)
            for data in (b"", valid[:-1], valid + b"x", valid[:-1] + bytes([valid[-1] ^ 1]),
                         policy(2, 1, 1), policy(1, 0, 1), policy(1, 1, 1, 17, 10), policy(1, 1, 1, 0, 1501)):
                self.publish(1, data)
                self.check(peer, DENIED, 1, 1)
            self.publish(1, policy(1, 3, 0))
            self.check(peer, DENIED, 1, 3)
            self.publish(1, policy(1, 3, 12))
            self.check(peer, DENIED, 1, 3)
            self.publish(1, policy(1, 2, 12))
            self.check(peer, DENIED, 1, 2)
            self.publish(1, policy(1, 4, 1, 1, 10))
            self.check(peer, DENIED, 1, 4, 0)
            self.check(peer, DENIED, 1, 5, 1)
            self.check(peer, OK, 2, 1)

    def test_revocation_while_store_open_drops_result(self):
        self.publish(1, policy(1, 10, 4))
        children = []
        with patch.dict(os.environ, CB_PAUSE_TENANT="1"), \
                serve(compiler, gate, self.root, on_start=children.append) as (peer, _):
            try:
                peer.sendall(frame(1, 10, 7))
                wait_stopped(children[0])
                self.publish(1, policy(1, 11, 0))
            finally:
                children[0].send_signal(signal.SIGCONT)
            self.check(peer, DENIED, 1, 10, 7, send=False)
            self.check(peer, DENIED, 1, 11, 7)
            self.publish(1, policy(1, 12, 1))
            self.check(peer, OK, 1, 12, 7)
            (self.root / "ROUTE.1").unlink()
            self.check(peer, DENIED, 1, 12, 7)
            self.publish(1, policy(1, 12, 1))
            self.check(peer, DENIED, 1, 12, 7)

    def test_failed_checks_are_charged_short_send_is_not_rebilled(self):
        self.publish(1, policy(1, 1, 2))
        self.publish(2, policy(2, 2, 1))
        with patch.dict(os.environ, CB_SHORT_REPLY="1"), serve(compiler, gate, self.root) as (peer, _):
            self.check(peer, OK, 1, 1, 5)
            for name, data in fixture(2)[0].items():
                (self.root / "1" / name).write_bytes(data)
            self.check(peer, UNAVAILABLE, 1, 1, 5)
            self.check(peer, EXHAUSTED, 1, 1, 5)
            self.check(peer, OK, 2, 2, 5)
            self.publish(1, policy(1, 2, 2))
            self.check(peer, UNAVAILABLE, 1, 2, 5)
            for name, data in fixture(1)[0].items():
                (self.root / "1" / name).write_bytes(data)
            self.check(peer, OK, 1, 2, 5)

    def test_legacy_or_partial_frame_never_admitted(self):
        self.publish(1, policy(1, 1, 1))
        with serve(compiler, guarded, self.root) as (peer, _):
            for data in (request(1) * 2, frame(1, 1)[:-1], frame(0, 1), frame(1025, 1), frame(1, 1, 1500)):
                with socket.create_connection(peer.getpeername(), timeout=10) as other:
                    other.sendall(data)
                    other.shutdown(socket.SHUT_WR)
                    self.assertEqual(drain(other), b"")
            self.check(peer, OK, 1, 1)


if __name__ == "__main__":
    from resident import serve
    from tenant_cost import fixture
    from test_generations import wait_stopped
    from test_hybrid_server import drain
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("binary", type=Path)
    args = parser.parse_args()
    compiler, guarded = args.compiler.resolve(), args.binary.resolve()
    gate = guarded.with_name("gate")
    native_main(argv=[__file__])
