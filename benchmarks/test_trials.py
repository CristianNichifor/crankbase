# SPDX-License-Identifier: Apache-2.0
"""Boundary checks for isolated generated-query trials."""

from pathlib import Path
import tempfile
import unittest

if __package__:
    from . import trials
else:
    import trials


class TrialTests(unittest.TestCase):
    def test_orders_balance_position_and_direction(self):
        for names in (trials.GENERATORS, trials.GENERATORS + trials.WIDE):
            orders = list(trials.orders(names))
            self.assertEqual(len(set(orders)), 2 * len(names))
            for position in zip(*orders):
                for name in names:
                    self.assertEqual(position.count(name), 2)
            for name in names[1:]:
                self.assertEqual(sum(r.index(name) < r.index("reference") for r in orders), len(names))

    def test_only_requested_switches_change(self):
        with tempfile.TemporaryDirectory() as work:
            for name in trials.GENERATORS + trials.WIDE:
                src = Path(work) / name
                trials.prepare(src, name)
                for entry in ("main.crk", "timed.crk"):
                    self.assertEqual("import masked." in (src / entry).read_text(), name.startswith("wrapping"))
                self.assertEqual("try wide_scan_page(" in (src / "query.crk").read_text(), name in trials.WIDE)
                self.assertEqual("as u64 & 1023" in (src / "generated.crk").read_text(), name == "mask")
                self.assertEqual((src / "pax.crk").read_bytes(), (trials.COLUMN / "pax.crk").read_bytes())

    def test_missing_round_rejected(self):
        with self.assertRaisesRegex(ValueError, "unbalanced"):
            trials.report({"builds": dict.fromkeys(trials.GENERATORS), "rounds": []})
