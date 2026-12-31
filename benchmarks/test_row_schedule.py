# SPDX-License-Identifier: Apache-2.0
"""Run a seeded acknowledgement, crash, retry, and snapshot schedule."""

import argparse
import json
import os
from pathlib import Path
import random
import signal
import struct
import subprocess
import tempfile
import unittest

if __package__:
    from .test_row import expected_output, frame
else:
    from test_row import expected_output, frame

SEED = 0xCB07
SECOND_TRACE = b"DWFWFRDD"
INITIAL_TRACE = b"DFDWFRDDWFWFRDD"
KEYS = tuple(range(12))


def query_bytes(key, snapshot):
    return struct.pack("<QQ", key, snapshot)


@unittest.skipUnless(__name__ == "__main__", "needs wrapped row writer and reader")
class RowSchedule(unittest.TestCase):
    def test_seeded_crash_retry_schedule(self):
        rng = random.Random(SEED)
        events = []
        tick = 0
        batches = []
        frames = []
        next_batch_id = 1

        def write(encoded, fault=None):
            nonlocal tick
            tick += 1
            env = os.environ.copy()
            if fault:
                env["CB_TEST_FAULT"] = fault
            else:
                env.pop("CB_TEST_FAULT", None)
            result = subprocess.run([str(writer)], cwd=root, env=env, input=encoded,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    check=False, timeout=30)
            return result

        def read_at(key, snapshot, visible_batches):
            nonlocal tick
            tick += 1
            result = subprocess.run([str(reader)], cwd=root, input=query_bytes(key, snapshot),
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    check=False, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, expected_output(visible_batches, key, snapshot))
            return result

        def check_snapshots(label):
            current = len(batches)
            # A torn append may leave an unpublished suffix. No previously
            # committed frame may disappear or change under a later retry.
            prefix = b"".join(frames)
            self.assertTrue((root / "ROW.WAL").read_bytes().startswith(prefix))
            key_now = rng.choice(KEYS)
            read_at(key_now, current, list(batches))
            historical = rng.randint(0, current)
            key_old = rng.choice(KEYS)
            read_at(key_old, historical, list(batches))
            events.append({"tick": tick, "phase": label, "current": current,
                           "current_key": key_now, "historical": historical,
                           "historical_key": key_old})

        def build_rows():
            count = rng.randint(1, 4)
            chosen = rng.sample(KEYS, count)
            rows = []
            for key in chosen:
                deleted = rng.random() < 0.22
                value = 0 if deleted else rng.getrandbits(64)
                rows.append((key, value, deleted))
            return rows

        def publish_or_replay(encoded, rows, batch_id, sequence, already_visible):
            """Retry exact bytes, model its visibility, then query the new state."""
            result = write(encoded)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, b"D" if already_visible else SECOND_TRACE)
            expected_sequence = len(batches) if already_visible else sequence
            self.assertEqual(result.stdout, f"{expected_sequence}\n".encode())
            if not already_visible:
                batches.append(rows)
                frames.append(encoded)
            events.append({"tick": tick, "batch": batch_id, "seq": sequence,
                           "phase": "retry", "already_visible": already_visible,
                           "ack": True})

        with tempfile.TemporaryDirectory(prefix="cb-row-schedule-") as directory:
            root = Path(directory)
            first_rows = build_rows()
            first = frame(next_batch_id, 1, first_rows)
            first_result = write(first)
            self.assertEqual(first_result.returncode, 0, first_result.stderr)
            self.assertEqual(first_result.stdout, b"1\n")
            self.assertEqual(first_result.stderr, INITIAL_TRACE)
            batches.append(first_rows)
            frames.append(first)
            events.append({"tick": tick, "batch": next_batch_id, "seq": 1,
                           "phase": "initial", "ack": True})
            next_batch_id += rng.randint(1, 4)
            check_snapshots("initial")

            for schedule_index in range(1, 33):
                sequence = len(batches) + 1
                batch_id = next_batch_id
                next_batch_id += rng.randint(1, 4)
                rows = build_rows()
                encoded = frame(batch_id, sequence, rows)

                # Deterministically mix after/before/error faults, short writes
                # that the wrapper recovers, and successful writes with a lost
                # acknowledgement that are discovered by an exact retry.
                if schedule_index % 7 == 0:
                    mode, index = "lost", None
                else:
                    index = rng.randrange(len(SECOND_TRACE))
                    if schedule_index % 6 == 0:
                        index = (1, 3)[rng.randrange(2)]  # inject a short write on W
                        mode = "S"
                    else:
                        mode = rng.choice(("B", "A", "E"))

                if mode == "lost":
                    result = write(encoded)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, f"{sequence}\n".encode())
                    self.assertEqual(result.stderr, SECOND_TRACE)
                    # The model treats the response as lost; it discovers the
                    # commit through replay before retrying the same frame.
                    batches.append(rows)
                    frames.append(encoded)
                    events.append({"tick": tick, "batch": batch_id, "seq": sequence,
                                   "phase": "lost_response", "ack": False})
                    check_snapshots("before_lost_retry")
                    already_visible = True
                    publish_or_replay(encoded, rows, batch_id, sequence, already_visible)
                    check_snapshots("after_lost_retry")
                    continue

                result = write(encoded, f"{mode}{index + 1}")
                self.assertTrue(result.stderr.startswith(SECOND_TRACE[:index + 1]),
                                result.stderr)
                if mode == "S":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, f"{sequence}\n".encode())
                    self.assertEqual(result.stderr,
                                     SECOND_TRACE[:index] + b"W" + SECOND_TRACE[index:])
                    batches.append(rows)
                    frames.append(encoded)
                    events.append({"tick": tick, "batch": batch_id, "seq": sequence,
                                   "phase": "short_write_recovered", "event": "W",
                                   "ack": True})
                    check_snapshots("after_ack")
                    continue

                if mode in ("B", "A"):
                    self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
                    self.assertEqual(result.stdout, b"")
                else:
                    self.assertEqual(mode, "E")
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, b"")

                rename_index = SECOND_TRACE.index(b"R")
                visible = index > rename_index or (index == rename_index and mode == "A")
                if visible:
                    batches.append(rows)
                    frames.append(encoded)
                events.append({"tick": tick, "batch": batch_id, "seq": sequence,
                               "phase": "fault", "fault": mode,
                               "event": chr(SECOND_TRACE[index]), "event_index": index,
                               "published": visible, "ack": False})

                # A SIGKILL can strand ownership. The store is disposable; clear
                # only that killed writer's lock before opening a fresh reader.
                if result.returncode == -signal.SIGKILL:
                    (root / "ROW.WRITER").unlink(missing_ok=True)

                check_snapshots("before_retry")
                publish_or_replay(encoded, rows, batch_id, sequence, visible)
                check_snapshots("after_retry")

            self.assertEqual(len(batches), 33)
            self.assertLessEqual(sum(map(len, batches)), 132)
            schedule_report.clear()
            schedule_report.update({"seed": SEED, "trace": SECOND_TRACE.decode(),
                                    "ticks": tick, "events": events})


if __name__ == "__main__":
    from unit_report import native_main

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("writer", type=Path)
    parser.add_argument("reader", type=Path)
    args = parser.parse_args()
    writer, reader = args.writer.resolve(), args.reader.resolve()
    schedule_report = {}
    tests = native_main(argv=[__file__], exit=False)
    if not tests.result.wasSuccessful():
        raise SystemExit(1)
    print(json.dumps(schedule_report, separators=(",", ":")))
