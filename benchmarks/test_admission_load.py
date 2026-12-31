# SPDX-License-Identifier: Apache-2.0
"""Check admission receipt replay independently of socket availability."""

from copy import deepcopy
from hashlib import sha256
import struct
import unittest
from unittest.mock import call, patch

import admission_load as load
from test_updates import manifest
from sustained import packet


def fixture(count):
    sample = dict(rss_kib=100, peak_kib=120)
    steps = (1, 64, 128, count)
    probes = [sha256(struct.pack("<QQ", 1, 1) * n).hexdigest() for n in steps]
    probes.append(sha256(struct.pack("<QQ", 2, 2) * count).hexdigest())
    data = dict(peers=count, idle=[dict(sample, peers=n) for n in steps], pressure=sample.copy(),
                drained=sample.copy(), busy_ns=[42] * (count - 64), options="+" * count, probe_sha256=probes)
    log = b""
    for version, stage in enumerate(("before", "after"), 1):
        log += packet(0, version, version)
        data[stage] = {"VERSIONS.MANIFEST": sha256(manifest(log, version)).hexdigest(),
                       "VERSIONS.WAL": sha256(log).hexdigest()}
    return data


class AdmissionReceipt(unittest.TestCase):
    def test_refusals_and_retries(self):
        data = dict(profile="smoke", runs=[fixture(256)])
        self.assertIn("| 192 |", load.render(data, "smoke"))
        for mutate in (lambda d: d["idle"].reverse(), lambda d: d["busy_ns"].pop(),
                       lambda d: d.update(options="+" * 255), lambda d: d.update(after=d["before"]),
                       lambda d: d["pressure"].update(rss_kib=121), lambda d: d["probe_sha256"].pop(),
                       lambda d: d["probe_sha256"].reverse(), lambda d: d["drained"].update(peak_kib=False)):
            changed = deepcopy(data)
            mutate(changed["runs"][0])
            with self.assertRaises(ValueError):
                load.render(changed, "smoke")

    def test_scale_and_memory_targets(self):
        data = dict(profile="chunk", runs=[fixture(n) for n in (256, 1024, 4096)])
        data["runs"][1]["pressure"]["peak_kib"] = 6144
        data["runs"][2]["drained"]["peak_kib"] = 8192
        report = load.render(data, "chunk")
        self.assertIn("6,144 | Missed | Met | 960", report)
        self.assertIn("8,192 | Missed | Missed | 4,032", report)
        with self.assertRaises(ValueError):
            load.render(data, "smoke")
        data["runs"].pop()
        with self.assertRaises(ValueError):
            load.render(data, "chunk")

    def test_temporary_descriptor_budget(self):
        with patch.object(load.resource, "getrlimit", return_value=(1024, 8192)), \
                patch.object(load.resource, "setrlimit") as limits:
            with self.assertRaises(RuntimeError), load.descriptors(4096):
                raise RuntimeError("interrupted trial")
            fd = load.resource.RLIMIT_NOFILE
            self.assertEqual(limits.call_args_list, [call(fd, (4160, 8192)), call(fd, (1024, 8192))])
        with patch.object(load.resource, "getrlimit", return_value=(1024, 4096)), \
                patch.object(load.resource, "setrlimit") as limits:
            with self.assertRaisesRegex(ValueError, "descriptor limit"), load.descriptors(4096):
                pass
            limits.assert_not_called()
