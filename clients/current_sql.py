# SPDX-License-Identifier: Apache-2.0
"""Run one bounded SQL statement against the experimental loopback Hybrid query server."""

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


def _request(peer, statement, magic):
    sql = statement.encode("ascii")
    if not 1 <= len(sql) <= 4096:
        raise ValueError("expected 1 to 4096 SQL bytes")
    peer.sendall(struct.pack("<4sHHIQ", magic, 1500, 0, len(sql), 0) + sql.ljust(12000, b"\0"))
    return struct.unpack("<QQ", receive(peer, 16))


def _read_header(peer, statement, magic):
    count, high = _request(peer, statement, magic)
    if count == 65:
        raise ValueError("server busy")
    if count > 4:
        raise ValueError("unexpected result size")
    status, = struct.unpack("<Q", receive(peer, 8))
    if status == 0:
        return count, high
    if status == 1 and count == 0 and magic == b"CQL1":
        return None, high
    errors = {2: "invalid SQL", 3: "access denied", 4: "sum overflow"}
    raise ValueError(errors.get(status, "invalid response status"))


def query(peer, statement):
    count, high = _read_header(peer, statement, b"CQL1")
    values = [None] if count is None else list(struct.unpack(f"<{count}Q", receive(peer, count * 8)))
    return {"high": high, "values": values}


def grouped(peer, statement):
    count, high = _read_header(peer, statement, b"CGQ1")
    groups = []
    for key, total in struct.iter_unpack("<QQ", receive(peer, count * 16)):
        if groups and key <= groups[-1][0]:
            raise ValueError("group keys must be strictly increasing")
        groups.append([key, total])
    return {"high": high, "groups": groups}


def mutate(peer, statement):
    sequence, high = _request(peer, statement, b"CQM1")
    if sequence == 2**64 - 1:
        raise ValueError("server busy")
    if sequence > high:
        raise ValueError("unexpected mutation response")
    return {"sequence": sequence, "high": high}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mutate", dest="operation", action="store_const", const=mutate,
                      help="send a CQM1 SQL mutation")
    mode.add_argument("--grouped", dest="operation", action="store_const", const=grouped,
                      help="send a CGQ1 grouped SQL query")
    parser.set_defaults(operation=query)
    parser.add_argument("port", type=int)
    parser.add_argument("statement")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    try:
        with socket.create_connection(("127.0.0.1", args.port), timeout=5) as peer:
            print(json.dumps(args.operation(peer, args.statement)))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
