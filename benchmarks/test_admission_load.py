# SPDX-License-Identifier: Apache-2.0
"""Check admission receipt replay independently of socket availability."""

from copy import deepcopy
from hashlib import sha256
import unittest

import admission_load as load
from test_updates import manifest
from sustained import packet


class AdmissionReceipt(unittest.TestCase):
    def test_refusals_and_retries(self):
        sample = dict(rss_kib=100, peak_kib=120)
        data = dict(idle=[dict(sample, peers=n) for n in load.COUNTS], pressure=sample,
                    busy_ns=[42] * 192, options="+" * 256)
        log = b""
        for version, stage in enumerate(("before", "after"), 1):
            log += packet(0, version, version)
            data[stage] = {"VERSIONS.MANIFEST": sha256(manifest(log, version)).hexdigest(),
                           "VERSIONS.WAL": sha256(log).hexdigest()}
        self.assertIn("192 sequential attempts", load.render(data))
        for mutate in (lambda d: d["idle"].reverse(), lambda d: d["busy_ns"].pop(),
                       lambda d: d.update(options="+" * 255), lambda d: d.update(after=d["before"]),
                       lambda d: d["pressure"].update(rss_kib=121)):
            changed = deepcopy(data)
            mutate(changed)
            with self.assertRaises(ValueError):
                load.render(changed)
