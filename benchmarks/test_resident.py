# SPDX-License-Identifier: Apache-2.0
"""Recheck the writer baseline and the paired resident report."""

import hashlib
import json
from pathlib import Path
import struct
import unittest

import pg_latency
import resident
import writers

ARCHIVE = Path(__file__).resolve().parents[1] / "docs/evidence"


def baseline():
    return json.loads((ARCHIVE / "writers-6420e45.json").read_bytes())


def sql_fixture(profile):
    workload, packets = pg_latency.protocol(profile)
    runs = pg_latency.order(profile)
    requests, replies = zip(*(packets[key] for key in (*packets, *runs)), strict=True)
    samples = [[key, (i + 1) * 10_000] for i, key in enumerate(runs)]
    return dict(workload=workload, samples=samples, latency=pg_latency.percentiles(samples),
                affinity=dict(client=1, server=0, worker=1, available=[0, 1], siblings={"0": "0", "1": "1"}),
                masks=[dict(server=[[0]], client=[[1]]) for _ in range(2)],
                request_sha256=hashlib.sha256(b"".join(requests)).hexdigest(),
                reply_sha256=hashlib.sha256(b"".join(replies)).hexdigest())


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
    return {"profile": profile, "pgwire": sql_fixture(profile), "cpu": 0, "host": writer["host"], "engine": writer["engine"],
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

    def test_sql_wire_oracle_order_samples_and_affinity(self):
        data = fixture()
        sql = data["pgwire"]
        report = resident.render(data, require_hashes=True)
        self.assertIn("verified SUM = 38,790", report)
        self.assertIn("| Simple Query | 4 | 0.040 | 0.080 | 0.080 | 0.080 | Smoke only |", report)
        self.assertIn("| Prepared Bind + Execute + Sync | 4 | 0.030", report)
        for obj, key, wrong in ((data, "pgwire", None),
                                (data["binary_sha256"], "pg_latency", data["binary_sha256"]["server"]),
                                (sql, "request_sha256", sql["reply_sha256"]),
                                (sql, "reply_sha256", "0" * 64),
                                (sql["workload"], "total", 0), (sql["workload"], "rows", 257.0),
                                (sql["workload"], "sql", "SELECT COUNT(*) FROM data"),
                                (sql, "samples", sql["samples"][:-1]),
                                (sql["samples"][0], 0, "prepared"), (sql["samples"][1], 1, True),
                                (sql["samples"][2], 1, 0), (sql["samples"][3], 1, 45000),
                                (sql["latency"]["prepared"], "max_ns", 1),
                                (sql["masks"][0], "client", [[0]]), (sql["masks"][1], "server", [[1]]),
                                (sql, "masks", sql["masks"][:1]), (sql["affinity"], "client", 0)):
            with self.subTest(key=key):
                original = obj[key]
                obj[key] = wrong
                with self.assertRaises(ValueError):
                    resident.render(data, require_hashes=True)
                obj[key] = original

    def test_sql_chunk_replay_requires_200_samples_per_path(self):
        data = fixture("chunk")
        report = resident.render(data, require_hashes=True)
        self.assertIn("65,537 rows", report)
        self.assertIn("| Simple Query | 200 | 2.000 | 3.800 | 3.960 | 4.000 | Missed |", report)
        self.assertIn("| Prepared Bind + Execute + Sync | 200 | 1.990 | 3.790 | 3.950 | 3.990 | Missed |", report)
        data["pgwire"] = sql_fixture("smoke")
        with self.assertRaises(ValueError):
            resident.render(data, require_hashes=True)
