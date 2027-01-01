#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Build a disposable CrankBase Column snapshot and query it with local psql."""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PIN = (ROOT / "tools/crank-revision").read_text().strip()


def compiler_path(path):
    compiler = Path(path).resolve()
    if not (compiler / "crank").is_file():
        raise ValueError(f"expected a crank-lang checkout at {compiler} (use --compiler PATH)")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=compiler, text=True).strip()
    if revision != PIN or subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=compiler).returncode:
        raise ValueError(f"use a clean crank-lang checkout at {PIN} with --compiler PATH")
    return compiler


def build(compiler, work, name, limit):
    target = work / name
    subprocess.run([sys.executable, compiler / "crank", "build", ROOT / "engine/column" / f"{name}.crk",
                    "--target", "native", "--release", "--memory-limit", limit, "-o", target],
                   check=True, stdout=subprocess.DEVNULL, timeout=180)
    return target / "program"


def load(loader, root):
    store = root / "store"
    store.mkdir()
    batch = struct.pack("<4sHHIQ", b"CBI1", 4, 0, 257, 1)
    rows = b"".join(struct.pack("<4Q", i, i * 7, 8192 - i, 42) for i in range(257))
    if subprocess.check_output([loader], input=batch + rows, cwd=store, timeout=15) != b"1\n":
        raise RuntimeError("loader did not publish the demo snapshot")


@contextmanager
def endpoint(compiler, server, root):
    # Reuse the pinned compiler's native launcher, granting one peer and
    # one exact loopback source address. Never accept a caller-supplied host.
    sys.path.insert(0, str(compiler))
    try:
        from tools.connected_stream import _listen
    finally:
        sys.path.pop(0)
    family, address, _ = _listen.local_endpoint("127.0.0.1:0")
    with _listen.bound_listener(family, address, 0, 1) as listener:
        port = listener.getsockname()[1]
        peers = _listen.peer_ranges(["127.0.0.1/32"], address)
        grant = _listen.grant_text(listener.fileno(), 1, address, port, peers, 1)
        process = _listen.start(server, [], root, listener, grant, _listen.SERVER_VARIABLE)
        try:
            listener.close()
            yield port
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                status = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
            if status and status != -signal.SIGTERM:
                raise RuntimeError(f"demo server exited with status {status}")


def client(psql, port, query, root):
    # Inherited libpq settings such as PGHOSTADDR and PGSERVICE can
    # otherwise redirect even an explicit host. No startup or history file.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    dsn = (f"host=127.0.0.1 hostaddr=127.0.0.1 port={port} user=crankbase dbname=crankbase "
           "sslmode=disable gssencmode=disable connect_timeout=5")
    args = [psql, "-X", "-n", "-w", "-P", "pager=off", "-v", "HISTFILE=/dev/null", "-d", dsn]
    if query is None:
        print("Temporary read-only data, 257 rows. c0 ranges from 0 to 256, c1 = 7*c0, c2 = 8192-c0.\n"
              "Try SELECT c1 FROM data WHERE c0 >= 254; or SELECT COUNT(*) FROM data;\n"
              "Enter \\q to exit. The server closes idle connections after 30 seconds.", file=sys.stderr)
    else:
        args += ["-qAt", "-v", "ON_ERROR_STOP=1", "-c", query]
    return subprocess.run(args, cwd=root, env=env, timeout=30 if query else None).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, default=ROOT.parent / "crank-lang",
                        help="clean checkout at tools/crank-revision (default: sibling crank-lang)")
    parser.add_argument("-c", "--query", help="run one literal SELECT and exit instead of opening psql")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("this demo requires Linux")
    if args.query is None and not sys.stdin.isatty():
        parser.error("use --query for non-interactive input")
    if args.query is not None:
        # psql treats a leading backslash as a client command. The demo
        # SQL grammar has no string literals or comments to escape.
        sql = args.query.strip().removesuffix(";")
        if not sql or "\\" in sql or ";" in sql or sql.split()[0].upper() != "SELECT":
            parser.error("--query expects one SELECT statement")
        if len(args.query.encode()) > 4090:
            parser.error("query exceeds the 4096-byte wire frame")
    psql = shutil.which("psql")
    if not psql:
        parser.error("install the psql 16 client and put it on PATH")
    try:
        compiler = compiler_path(args.compiler)
        print(f"Building CrankBase with Crank {PIN[:12]} for a temporary loopback demo.", file=sys.stderr)
        with tempfile.TemporaryDirectory(prefix="crankbase-demo-") as directory:
            root = Path(directory)
            loader = build(compiler, root, "loader", "8MiB")
            server = build(compiler, root, "pg_server", "4MiB")
            load(loader, root)
            with endpoint(compiler, server, root) as port:
                return client(psql, port, args.query, root)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"pg_demo: {error}\n")


def interrupted(number, _frame):
    raise SystemExit(128 + number)


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupted)
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
