# SPDX-License-Identifier: Apache-2.0
"""Offline verifier tests using synthetic metrics and Zstd raw-block frames."""

from copy import deepcopy
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cold_control as trial


ENGINE = "a" * 40
COMPILER = "b" * 40


def uncompressed_frame(raw):
    # One single-segment frame, four raw 128 KiB blocks. This avoids
    # depending on one specific Zstd encoder's output in verifier tests.
    frame = bytearray(b"\x28\xb5\x2f\xfd\xa0" + struct.pack("<I", len(raw)))
    block = 128 * 1024
    for start in range(0, len(raw), block):
        last = start + block == len(raw)
        frame.extend(((block << 3) | last).to_bytes(3, "little"))
        frame.extend(raw[start:start+block])
    return bytes(frame)


def fixture(directory):
    data = dict(version=1, engine=ENGINE, compiler=COMPILER, repository=trial.REPOSITORY,
                run_id="123", attempt="2", host=dict(kernel="test", cpu="test", python="test", machine="test"),
                binary_sha256=dict(cold_zstd="1" * 64, byte_shuffle_tool="2" * 64), cases=[])
    for name, raw in trial.columns():
        shuffled = b"".join(raw[i::8] for i in range(8))
        frames = {}
        for layout, level in trial.VARIANTS:
            frame = uncompressed_frame(raw if layout == "raw" else shuffled)
            (directory / trial.filename(name, layout, level)).write_bytes(frame)
            frames[layout, level] = frame
        samples = []
        for layout, level, budget in trial.schedule():
            # Deliberately allow the level 1 control to fit 512 KiB so
            # replay exercises both outcomes of a small budget probe.
            need = 400000 if level == 1 else 1200000
            metrics = dict(level=level, input_bytes=trial.SIZE, workspace_limit_bytes=budget,
                           encoder_workspace_bytes=need, decoder_workspace_bytes=96000,
                           zstd_version="1.5.5")
            if budget < need:
                frame = b""
                metrics.update(workspace_allocated_bytes=0, reason="insufficient_workspace")
            else:
                frame = frames[layout, level]
                metrics.update(workspace_allocated_bytes=need, compressed_bytes=len(frame),
                               roundtrip_bytes=trial.SIZE, destination_limit_bytes=trial.BOUND,
                               roundtrip=True, encode_ns=5000, decode_ns=3000)
            samples.append(dict(layout=layout, exit=0 if frame else 3, sha256=trial.digest(frame), metrics=metrics))
        data["cases"].append(dict(name=name, raw_sha256=trial.digest(raw), shuffled_sha256=trial.digest(shuffled),
                                  restored_sha256=trial.digest(raw), samples=samples))
    return data


class ColdReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.directory = cls.root / "cold-data"
        cls.directory.mkdir()
        cls.receipt = fixture(cls.directory)

    def verify(self, receipt):
        return trial.render(receipt, self.directory, ENGINE, COMPILER, "123", "2")

    def test_collection_requires_ci(self):
        with patch.dict(trial.os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, "CI"):
            trial.collect(self.root, self.directory, ENGINE, COMPILER)

    def test_cli_replays_without_native_binaries(self):
        path = self.root / "cold.json"
        path.write_text(json.dumps(self.receipt))
        command = [sys.executable, trial.__file__, "--receipt", path, "--engine", ENGINE, "--compiler", COMPILER,
                   "--run-id", "123", "--attempt", "2"]
        output = subprocess.check_output(command, text=True, timeout=30)
        self.assertIn("Offline Zstd control", output)
        self.assertIn("| 1 | 400,000 | 96,000 | Refused | Accepted | Accepted |", output)
        self.assertIn("| 3 | 1,200,000 | 96,000 | Refused | Refused | Accepted |", output)
        self.assertEqual(output.count("| float-bits |"), 4)

    def test_identity_and_column_order(self):
        for key in ("run_id", "attempt", "engine", "compiler", "repository"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.verify(dict(self.receipt, **{key: "9" * 40}))
        with self.assertRaises(ValueError):
            self.verify(dict(self.receipt, cases=self.receipt["cases"][::-1]))
        data = deepcopy(self.receipt)
        data["cases"][0]["shuffled_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            self.verify(data)

    def test_unexpected_and_missing_paths(self):
        extra = self.directory / "extra"
        extra.touch()
        try:
            with self.assertRaisesRegex(ValueError, "file set"):
                self.verify(self.receipt)
        finally:
            extra.unlink()
        path = self.directory / "timestamp-raw-1.zst"
        frame = path.read_bytes()
        path.unlink()
        try:
            with self.assertRaisesRegex(ValueError, "file set"):
                self.verify(self.receipt)
        finally:
            path.write_bytes(frame)

    def test_independent_decode_rejects_rehashed_wrong_bytes(self):
        path = self.directory / "timestamp-raw-1.zst"
        frame = path.read_bytes()
        wrong = frame[:-1] + bytes([frame[-1] ^ 1])
        data = deepcopy(self.receipt)
        for sample in data["cases"][0]["samples"]:
            if sample["sha256"] == trial.digest(frame):
                sample["sha256"] = trial.digest(wrong)
        path.write_bytes(wrong)
        try:
            with self.assertRaisesRegex(ValueError, "decoded column differs"):
                self.verify(data)
        finally:
            path.write_bytes(frame)

    def test_samples_cannot_change_workspace_refusal_or_timing(self):
        data = deepcopy(self.receipt)
        samples = data["cases"][0]["samples"]
        failure, success = samples[0], samples[8]
        for target, key, value in ((failure, "exit", 0), (failure["metrics"], "workspace_allocated_bytes", 1),
                                   (failure["metrics"], "reason", "other"), (success, "sha256", "0" * 64),
                                   (success, "layout", "shuffled"), (success["metrics"], "level", True),
                                   (success["metrics"], "workspace_limit_bytes", 1),
                                   (success["metrics"], "destination_limit_bytes", trial.BOUND - 1),
                                   (success["metrics"], "roundtrip", False), (success["metrics"], "decode_ns", 0),
                                   (success["metrics"], "encode_ns", 1.5), (success["metrics"], "zstd_version", "1.5.8")):
            old, target[key] = target[key], value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.verify(data)
            target[key] = old
        samples.pop()
        with self.assertRaises(ValueError):
            self.verify(data)
