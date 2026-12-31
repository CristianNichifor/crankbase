# SPDX-License-Identifier: Apache-2.0
"""Exercise replay of retained storage, distinct tenant identities and restore evidence."""

from copy import deepcopy
from hashlib import sha256
import unittest

import tenant_cost as cost


def sample(number):
    files, restored = cost.fixture(number)
    return dict(directory_blocks=8, restored_sha256=sha256(restored).hexdigest(),
                files={name: dict(size=len(value), blocks=((len(value)+4095)//4096)*8,
                                  sha256=sha256(value).hexdigest()) for name, value in files.items()})


class TenantCost(unittest.TestCase):
    def setUp(self):
        stores = [sample(i) for i in range(1, 5)]
        self.data = dict(profile="smoke", stores=stores, first_reopened=deepcopy(stores[0]))

    def test_logical_and_allocated_bytes_are_separate(self):
        report = cost.render(self.data, "smoke")
        self.assertIn("| File total | 24,172 | 96,688 | 114,688 |", report)
        self.assertIn("16,384 reported bytes", report)

    def test_reject_swapped_stores_and_bad_evidence(self):
        for change in (lambda d: d["stores"].reverse(),
                       lambda d: d["stores"].pop(),
                       lambda d: d["stores"][1]["files"].pop("HYBRID.WAL"),
                       lambda d: d["stores"][2]["files"]["HYBRID.MANIFEST"].update(size=65),
                       lambda d: d["stores"][3]["files"]["HYBRID.CHECKPOINT"].update(blocks=-1),
                       lambda d: d["stores"][0].update(directory_blocks=True),
                       lambda d: d.update(first_reopened=d["stores"][1]),
                       lambda d: d["first_reopened"]["files"]["HYBRID.WAL"].update(sha256="")):
            data = deepcopy(self.data)
            change(data)
            with self.assertRaises(ValueError):
                cost.render(data, "smoke")
