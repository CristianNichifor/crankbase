# SPDX-License-Identifier: Apache-2.0
"""Check manual full-size rollover evidence with one 64-request group per span."""

from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import generation_endurance as e
import journal_oracle
from stress import digest
from sustained import packet
from test_journal64 import group
from test_row import checksum, word


def fixture(out):
    data = dict(identity={"engine": "e", "compiler": "c"}, span=64, free_bytes=e.MINIMUM, heap_limit_bytes=8 << 20,
                programs={name: digest(name.encode()) for name in e.PROGRAMS},
                plan=dict(available=[0, 1, 2], siblings={"0": "0", "1": "1", "2": "2"},
                          server=0, client=1, worker=2),
                masks=dict(server=[[0]], client=[[1]]), windows=[], files={}, retired={},
                switches=[], exported=2, heads=[])
    sizes, hashes, markers = [], [], []
    for gen in range(1, 18):
        high = gen * 64
        entries = [packet(key, gen, high-key) for key in range(64)]
        samples = [dict(due_ns=0, send_ns=1, submitted_ns=2, outq_bytes=0,
                        end_ns=500, sequence=high-k, high=high) for k in range(64)]
        replies = b"".join(struct.pack("<QQ", high-k, high) for k in range(64))
        run = dict(start_ns=1000 * gen, samples=samples, reply_sha256=digest(replies),
                   memory=[dict(peak_kib=4000, rss_kib=3800)] * 2)
        path = out / f"window-{gen:02}.json"
        e.write(path, run)
        body = group(high-63, entries[::-1])
        seals = body[:24] + body[-20:]
        data["windows"].append(dict(sha256=digest(path.read_bytes()), seals=seals.hex()))
        sizes.append(len(body))
        hashes.append(checksum(seals))
        files = data["retired"] if gen < 3 else data["files"]
        files[f"j{gen:016x}"] = digest(body)
        if gen < 3:
            pax, state = journal_oracle.pax(samples, base=high-64, generation=gen)
            files = data["files"]
            files.update(pax)
            body = struct.pack("<7Q", 0x314d4247, 1, 64, gen, sizes[-1], hashes[-1], state)
            markers.append(body + word(checksum(body)))
            files[f"m{gen:016x}"] = digest(markers[-1])
        if gen <= 16:
            data["switches"].extend((high, 100))
        live = digest(b"".join(entries))
        if gen in (15, 17):
            data[f"snapshot{gen}"] = live
        if gen >= 16:
            data[f"pressure{gen}"] = dict(refused=[0, high], retries=replies.hex(), live=live)
        if gen == 16:
            data["heartbeats"] = [replies.hex()]
    data["restart"] = dict(data["pressure17"], refused=None)

    def pointer(version, gen, lengths, checks):
        body = struct.pack("<36Q", 0x31474243, version, 64, gen, *lengths, *checks)
        return digest(body + word(checksum(body)))

    data["heads"] = [
        pointer(1, 16, sizes[:15] + [0], hashes[:15] + [0]),
        pointer(2, 17, [1] + sizes[1:16], [checksum(markers[0])] + hashes[1:16]),
    ]
    data["files"]["ACTIVE"] = pointer(2, 18, [sizes[16], 2] + sizes[2:16],
                                      [hashes[16], checksum(b"".join(markers))] + hashes[2:16])
    data["files"]["j0000000000000012"] = digest(b"")
    return data


class Endurance(unittest.TestCase):
    @patch("generation_endurance.shutil.disk_usage")
    def test_require_space_before_start_and_every_window(self, usage):
        usage.return_value.free = e.MINIMUM - 1
        with self.assertRaisesRegex(ValueError, "Insufficient disk"):
            e.space(".")
        usage.return_value.free = e.MINIMUM
        self.assertEqual(e.space("."), e.MINIMUM)
        e.space(".", 17)
        usage.return_value.free = 6 << 30
        with self.assertRaisesRegex(ValueError, "Insufficient disk"):
            e.space(".", 1)

    @patch.object(e.g, "SPAN", 64)
    def test_replay_rejects_lost_state_wrong_pressure_and_modified_acks(self):
        with TemporaryDirectory() as work:
            out = Path(work)
            data = fixture(out)
            receipt = out / "receipt.json"
            e.write(receipt, data)
            self.assertIn("1,088 writes", e.verify(out, data["identity"]))
            for key, wrong in (("restart", data["pressure17"]), ("snapshot15", data["snapshot17"]),
                               ("pressure16", dict(data["pressure16"], refused=[1, 1024])),
                               ("heads", data["heads"][::-1]), ("switches", data["switches"][:-2]),
                               ("files", dict(data["files"], ACTIVE="")), ("retired", {}), ("heartbeats", [""])):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    receipt.unlink()
                    e.write(receipt, dict(data, **{key: wrong}))
                    e.verify(out, data["identity"])
            receipt.unlink()
            e.write(receipt, data)
            (out / "window-01.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "window SHA-256 mismatch"):
                e.verify(out, data["identity"])
