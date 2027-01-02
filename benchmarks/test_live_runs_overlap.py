# SPDX-License-Identifier: Apache-2.0
"""Replay synthetic intervals without launching a database or timing a host."""

import unittest

import live_runs_overlap as probe


def fixture(offset=0):
    def event(start, end, **fields):
        return dict(start=start, sent=start + 1, end=end, **fields)

    rounds = []
    for n in range(probe.WARMUP + 1, probe.WARMUP + probe.ROUNDS + 1):
        t = offset + 100 * n
        rounds.append(dict(
            write=event(t, t+40),
            count=event(t+2, t+20, value=n-1),
            sum=event(t+10, t+35, value=probe.expected("sum", n)),
            fence=event(t+42, t+55, value=probe.expected("sum", n)),
            lsn=event(t+60, t+75, value=probe.KEYS+n),
        ))
    restart = dict(
        sum=event(t+80, t+83, value=probe.expected("sum", n)),
        count=event(t+84, t+87, value=n),
        lsn=event(t+90, t+95, value=probe.KEYS+n),
    )
    return dict(schema=1, keys=probe.KEYS, warmup=probe.WARMUP, rounds=rounds,
                restart=restart, restart_points=n)


class ConcurrentAggregates(unittest.TestCase):
    def paired(self):
        trials = []
        for i, mode in enumerate(probe.ORDER):
            trial = fixture(i * 100000)
            trial.update(mode=mode, diagnostics=probe.diagnostics(trial))
            trials.append(trial)
        return dict(schema=3, trials=trials)

    def test_schedule_and_receipt(self):
        data = self.paired()
        self.assertIn("24/24", probe.render(data))
        data["trials"][1]["diagnostics"]["overlap_ns"]["sum"][0] += 1
        with self.assertRaisesRegex(ValueError, "diagnostics"):
            probe.render(data)

    def test_missing_reordered_or_reused_controls(self):
        for change in (lambda t: t.pop(), lambda t: t[0].update(mode="separate"),
                       lambda t: t.__setitem__(4, t[3])):
            data = self.paired()
            change(data["trials"])
            with self.assertRaises(ValueError):
                probe.render(data)

    def test_race_math(self):
        values = {k: k for k in range(1, probe.KEYS + 1)}
        touched = set()
        for n in range(1, probe.WARMUP + probe.ROUNDS + 1):
            key = probe.key_at(n)
            self.assertNotIn(key, touched)
            touched.add(key)
            values[key] = key + n
            self.assertEqual(sum(values.values()), probe.expected("sum", n))
            self.assertEqual(len(touched), probe.expected("count", n))

    def test_no_single_publication_order(self):
        data = fixture()
        # SUM sees the update before a later COUNT returns the old result.
        data["rounds"][0]["sum"].update(start=1, sent=2, end=3)
        data["rounds"][0]["write"].update(start=0, sent=1)
        with self.assertRaisesRegex(ValueError, "publication"):
            probe.diagnostics(data)

    def test_out_of_range_sum_and_stale_ack_or_restart(self):
        for name in ("sum", "count", "fence", "lsn", "restart"):
            data = fixture()
            target = data["restart"]["sum"] if name == "restart" else data["rounds"][0][name]
            target["value"] -= 1
            with self.subTest(name=name), self.assertRaises(ValueError):
                probe.diagnostics(data)

    def test_serial_run_cannot_claim_overlap(self):
        data = fixture()
        for row in data["rounds"]:
            row["write"]["sent"] = row["write"]["end"]
        with self.assertRaisesRegex(ValueError, "overlap"):
            probe.diagnostics(data)
