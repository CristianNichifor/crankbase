#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Transfer verified anchored backups through a local immutable-object provider."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import tempfile
from typing import Protocol


HEAD = "ANCHORED.HEAD"
WAL = "ANCHORED.WAL"
LIMITS = {WAL: 24 + 40 * 65536, HEAD: 56 + 8192}
FORMAT = "crankbase-anchored-objects-1"
DIGEST = re.compile("[0-9a-f]{64}")


class Objects(Protocol):
    def put_if_absent(self, key: str, data: bytes) -> None:
        """Atomically publish a complete object or leave its existing bytes intact."""
        ...

    def get(self, key: str, limit: int) -> bytes:
        """Return at most limit bytes. Reject larger objects without truncating."""
        ...


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError(f"invalid file type or size for {path.name}")
        with os.fdopen(fd, "rb", closefd=False) as source:
            data = source.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError(f"size changed while reading {path.name}")
        return data
    finally:
        os.close(fd)


class LocalObjects:
    """A private, pre-existing Linux directory on a filesystem with hard links."""

    def __init__(self, directory):
        self.directory = Path(directory)
        if self.directory.is_symlink() or not self.directory.is_dir():
            raise ValueError("use an existing object directory")

    def _path(self, key):
        if not re.fullmatch("(blob|manifest)-[0-9a-f]{64}", key):
            raise ValueError("invalid object name")
        return self.directory / key

    def get(self, key, limit):
        return _read(self._path(key), limit)

    def put_if_absent(self, key, data):
        target = self._path(key)
        with tempfile.NamedTemporaryFile(dir=self.directory) as staged:
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
            try:
                os.link(staged.name, target)
            except FileExistsError:
                pass  # The caller checks existing and newly written objects alike.
        _sync(self.directory)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _put(objects, kind, data):
    digest = _digest(data)
    key = f"{kind}-{digest}"
    objects.put_if_absent(key, data)
    if objects.get(key, len(data)) != data:
        raise ValueError(f"object does not match {key}")
    return digest


def _manifest(pair):
    files = {name: {"bytes": len(data), "sha256": _digest(data)} for name, data in pair.items()}
    return json.dumps({"format": FORMAT, "files": files}, sort_keys=True, separators=(",", ":")).encode()


def _fetch(objects, digest):
    if not DIGEST.fullmatch(digest):
        raise ValueError("expected a trusted lowercase SHA-256 manifest digest")
    raw = objects.get(f"manifest-{digest}", 512)
    if _digest(raw) != digest:
        raise ValueError("manifest digest mismatch")
    manifest = json.loads(raw)
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise ValueError("unknown manifest format")
    files = manifest.get("files")
    if not isinstance(files, dict) or files.keys() != LIMITS.keys():
        raise ValueError("invalid backup file set")
    pair = {}
    for name, limit in LIMITS.items():
        entry = files[name]
        if not isinstance(entry, dict):
            raise ValueError("invalid object metadata")
        size, expected = entry.get("bytes"), entry.get("sha256")
        if type(size) is not int or not 0 < size <= limit:
            raise ValueError(f"invalid size for {name}")
        if not isinstance(expected, str) or not DIGEST.fullmatch(expected):
            raise ValueError(f"invalid digest for {name}")
        data = objects.get(f"blob-{expected}", size)
        if len(data) != size or _digest(data) != expected:
            raise ValueError(f"size or SHA-256 mismatch for {name}")
        pair[name] = data
    if _manifest(pair) != raw:
        raise ValueError("noncanonical manifest")
    return pair


def _recover(work, pair, lsn, program):
    if type(lsn) is not int or not 0 <= lsn <= 65536:
        raise ValueError("invalid restore LSN")
    backup = work / "backup"
    backup.mkdir()
    for name, data in pair.items():
        (backup / name).write_bytes(data)
    (work / "RESTORE.LSN").write_text(f"{lsn}\n", encoding="ascii")
    subprocess.run([Path(program).resolve(strict=True)], cwd=work, timeout=60, check=True)
    return work / "store"


def publish(objects: Objects, backup: Path, program: Path) -> str:
    """Validate an offline native backup, then return its manifest SHA-256."""
    if backup.is_symlink() or {p.name for p in backup.iterdir()} != LIMITS.keys():
        raise ValueError("expected a quiescent two-file anchored backup")
    if isinstance(objects, LocalObjects) and objects.directory.samefile(backup):
        raise ValueError("use a separate object directory")
    pair = {name: _read(backup / name, limit) for name, limit in LIMITS.items()}
    if len(pair[HEAD]) < 56:
        raise ValueError("short anchored header")
    high, = struct.unpack_from("<Q", pair[HEAD], 24)
    with tempfile.TemporaryDirectory(dir=backup.parent) as tmp:
        store = _recover(Path(tmp), pair, high, program)
        for name, data in pair.items():
            if _read(store / name, len(data)) != data:
                raise ValueError("native full restore differs from source")
    for data in pair.values():
        _put(objects, "blob", data)
    return _put(objects, "manifest", _manifest(pair))


def restore(objects: Objects, digest: str, lsn: int, destination: Path, program: Path) -> Path:
    """Recover a verified prefix into a fresh private destination/store."""
    pair = _fetch(objects, digest)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        work = Path(tmp)
        store = _recover(work, pair, lsn, program)
        destination.mkdir(mode=0o700)  # Exclusive even for an empty existing directory.
        target = destination / "store"
        store.rename(target)
        _sync(destination)
        _sync(work)
        _sync(destination.parent)
        return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--objects", type=Path, required=True)
    parser.add_argument("--restore-tool", type=Path, required=True)
    command = parser.add_subparsers(dest="action", required=True)
    put = command.add_parser("publish")
    put.add_argument("backup", type=Path)
    get = command.add_parser("restore")
    get.add_argument("digest")
    get.add_argument("lsn", type=int)
    get.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        objects = LocalObjects(args.objects)
        if args.action == "publish":
            print(publish(objects, args.backup, args.restore_tool))
        else:
            print(restore(objects, args.digest, args.lsn, args.destination, args.restore_tool))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"transfer failed: {error}\n")


if __name__ == "__main__":
    main()
