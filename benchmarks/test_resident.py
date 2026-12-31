# SPDX-License-Identifier: Apache-2.0
"""Recheck the writer baseline and the paired resident report."""

import hashlib
import json
from pathlib import Path
import struct
import unittest

import resident
import writers

ARCHIVE = Path(__file__).resolve().parents[1] / "docs/evidence"


def baseline():
    return json.loads((ARCHIVE / "writers-6420e45.json").read_bytes())


def fixture(profile="smoke"):
    def write(size):
        store = json.loads((ARCHIVE / "row-b64397b/session.json").read_bytes())["groups"][0]["store"]
        return {"size": size, "ack_ns": [500000] * (128 // size),
                "replies": [(i // size + 1) * size for i in range(128)], "store": store}

    answer = resident.projected(resident.PROFILES[profile] + 1, 1499)
    binary = struct.pack("<6Q", *map(int, answer.splitlines()))
    hashes = {"cli": hashlib.sha256(answer * 37).hexdigest(),
              "control": hashlib.sha256(binary * 37).hexdigest(),
              "tcp": hashlib.sha256(binary * 37).hexdigest()}
    projections = {"cli_ns": [4000000] * 36, "tcp_ns": [1000000] * 36, "control_ns": [2000000] * 36,
                   "answer": answer.decode(), "start_to_first_ns": 8000000, "control_start_ns": 12000000,
                   "first_cli_ns": 5000000, "answer_sha256": hashes}
    writer = baseline()
    return {"profile": profile, "cpu": 0, "host": writer["host"], "engine": writer["engine"],
            "compiler": writer["compiler"], "binary_sha256": {
                name: hashlib.sha256(name.encode()).hexdigest() for name in resident.BINARIES},
            "wide": {"ack_ns": [900000] * 37, "wal_bytes": 37 * 12020},
            "writes": [write(1), write(4)], "projections": projections}


class ResidentTests(unittest.TestCase):
    def test_baseline(self):
        data = baseline()
        self.assertEqual(data["engine"]["commit"], "6420e458954557c874802313574604704eb3b604")
        self.assertIn("128 frames in 9 commits", writers.render(data))

    def test_writer_file_and_group_validation(self):
        data = baseline()
        automatic = data["row"]["automatic"]
        for obj, key, wrong in ((data, "host", {}), (data, "binary_sha256", {}),
                                (data["binary_sha256"], "loader", "g" * 64),
                                (data["column"]["sha256"], "MANIFEST", ""),
                                (data["column"], "sha256", {"MANIFEST": "a" * 64}),
                                (automatic["sequences"], 1, float(automatic["sequences"][1])),
                                (automatic, "sequences", automatic["sequences"][:-1]),
                                (data["hybrid"][0], "rows", True)):
            with self.subTest(key=key):
                original = obj[key]
                obj[key] = wrong
                with self.assertRaises(ValueError):
                    writers.render(data)
                obj[key] = original

    def test_matching_but_incorrect_row_files(self):
        for file in ("MANIFEST", "WAL"):
            data = baseline()
            for writer in data["row"].values():
                writer["sha256"]["ROW." + file] = "b" * 64
            with self.assertRaisesRegex(ValueError, "workload"):
                writers.render(data)
            data = fixture()
            for writer in data["writes"]:
                writer["store"][file.lower() + "_sha256"] = "b" * 64
            with self.assertRaisesRegex(ValueError, "workload"):
                resident.render(data)

    def test_ack_and_latency_controls(self):
        data = fixture()
        projections = data["projections"]
        result = resident.render(data, require_hashes=True)
        self.assertIn("| Loopback · same CRC as CLI | 36 | 2.000", result)
        self.assertIn("32 commits", result)
        single, pipeline = data["writes"]
        for obj, key, wrong in ((projections, "answer", ""), (projections, "tcp_ns", [1]),
                                (projections["control_ns"], 0, 0), (pipeline, "replies", [128] * 128),
                                (pipeline["replies"], 2, 3), (pipeline["replies"], 1, 4.0),
                                (single, "store", {"id": 2}), (single["ack_ns"], 0, -1),
                                (pipeline, "ack_ns", [1] * 31), (data["wide"]["ack_ns"], 0, False),
                                (data["wide"], "ack_ns", [1] * 38), (data, "cpu", False),
                                (data["binary_sha256"], "server", "a" * 63),
                                (projections, "start_to_first_ns", 0), (projections, "control_start_ns", -1),
                                (projections, "first_cli_ns", 1.5)):
            with self.subTest(key=key):
                original = obj[key]
                obj[key] = wrong
                with self.assertRaises(ValueError):
                    resident.render(data)
                obj[key] = original

    def test_ack_cannot_cross_send_boundary(self):
        data = fixture()
        # Valid groups of one, four and three frames, but group two uses
        # one frame from a send which cannot yet have taken place.
        data["writes"][1]["replies"][:8] = [1, 5, 5, 5, 5, 8, 8, 8]
        with self.assertRaisesRegex(ValueError, "send boundary"):
            resident.render(data)

    def test_hashes_include_initial_replies_and_both_loopback_paths(self):
        data = fixture()
        reads = data["projections"]
        hashes = reads.pop("answer_sha256")
        resident.render(data)
        with self.assertRaisesRegex(ValueError, "observed"):
            resident.render(data, require_hashes=True)
        for key in hashes:
            with self.subTest(key=key):
                reads["answer_sha256"] = {**hashes, key: "a" * 64}
                with self.assertRaisesRegex(ValueError, "observed"):
                    resident.render(data)
        reads["answer_sha256"] = {**hashes, "cli": hashlib.sha256(reads["answer"].encode() * 36).hexdigest()}
        with self.assertRaisesRegex(ValueError, "observed"):
            resident.render(data)

    def test_quantiles(self):
        self.assertEqual(resident.stats([i * 1000000 for i in range(36, 0, -1)]), [18, 35, 36])
