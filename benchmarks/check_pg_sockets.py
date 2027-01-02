# SPDX-License-Identifier: Apache-2.0
"""A configuration failure must release the only pgwire connection slot."""

from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory

from resident import serve
from test_pg_current import startup


def check(compiler, binary):
    with TemporaryDirectory() as work:
        root = Path(work)
        (root / "store").mkdir()
        trace = root / "trace"
        with trace.open("xb") as sink, serve(compiler, binary, root, places=1, stdout=sink) as (first, _):
            address = first.getpeername()
            if first.recv(1):
                raise AssertionError("accepted peer after NODELAY failure")
            with socket.create_connection(address, timeout=5) as second:
                if second.recv(1):
                    raise AssertionError("accepted peer after KEEPALIVE failure")
            with socket.create_connection(address, timeout=5) as third:
                startup(third)
        if set(trace.read_bytes()) != {ord("V")}:
            raise AssertionError("missing accepted-socket readback")
        print("Verified both accepted-socket flags and reused one slot after two option failures.")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
