# SPDX-License-Identifier: Apache-2.0
"""Run a single SELECT against the experimental loopback Hybrid query server."""

import argparse
import json
import socket
import struct


def receive(peer, size):
    data = bytearray()
    while len(data) < size:
        part = peer.recv(size - len(data))
        if not part:
            raise ValueError("truncated query reply")
        data.extend(part)
    return data


def query(peer, statement):
    sql = statement.encode("ascii")
    if not 1 <= len(sql) <= 4096:
        raise ValueError("expected 1 to 4096 SQL bytes")
    peer.sendall(struct.pack("<4sHHIQ", b"CQL1", 1500, 0, len(sql), 0) + sql.ljust(12000, b"\0"))
    count, high = struct.unpack("<QQ", receive(peer, 16))
    if count == 65:
        raise ValueError("server busy")
    if count > 4:
        raise ValueError("unexpected result size")
    status, = struct.unpack("<Q", receive(peer, 8))
    if status == 0:
        values = list(struct.unpack(f"<{count}Q", receive(peer, count * 8)))
    elif status == 1 and count == 0:
        values = [None]
    else:
        errors = {2: "invalid SQL", 3: "access denied", 4: "sum overflow"}
        raise ValueError(errors.get(status, "invalid response status"))
    return {"high": high, "values": values}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("statement")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    try:
        with socket.create_connection(("127.0.0.1", args.port), timeout=5) as peer:
            print(json.dumps(query(peer, args.statement)))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
