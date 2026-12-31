# SPDX-License-Identifier: Apache-2.0
"""Replay scheduled TCP cadence trials from independent durable records."""

from copy import deepcopy
import unittest
from unittest.mock import patch

import cadence
import sustained
from test_sustained import fixture


class Cadence(unittest.TestCase):
    def test_driver_lag_and_same_peer_phase(self):
        run = fixture()
        samples = run["samples"]
        samples[0].update(send_ns=0, end_ns=10_000_101)
        # Peer 1 sends its next request 2 ms late. Its first reply arrives
        # after the next scheduled arrival but before the next actual send.
        samples[1].update(end_ns=11_000_000)
        samples[3].update(send_ns=12_000_000, submitted_ns=12_000_050, end_ns=12_000_600)
        observed = cadence.split([run], 2)
        self.assertEqual(observed["driver_p50_ns"], 100)
        self.assertEqual(observed["late"], 1)
        self.assertEqual(observed["compared"], 2)
        self.assertEqual(observed["later"], 1)
        self.assertEqual(observed["near"], 1)
        self.assertEqual(observed["response"]["p50_ns"], 600)
        samples[1]["end_ns"] = 13_000_000
        samples[3]["end_ns"] = 13_000_600
        self.assertEqual(cadence.split([run], 2)["near"], 1)

    @patch.object(sustained, "CLIENTS", (2,))
    @patch.dict(cadence.WAVES, smoke=2)
    def test_replay_checks_clients_server_order_and_storage(self):
        plan = dict(server=3, client=1)
        data = dict(profile="smoke", runs=[])
        order = cadence.schedule()
        self.assertEqual(order[:9], order[:8:-1])
        for count, period, variant in order:
            run = fixture()
            for sample in run["samples"][count:]:
                for field in ("due_ns", "send_ns", "submitted_ns", "end_ns"):
                    sample[field] += period - sustained.PERIOD
            run.update(cpu_masks=dict(server=[[3]], client=[[1]]), client_nodelay=[1, 1])
            run["metrics"] = sustained.metrics(run, count, 2, period=period)
            self.assertEqual(run["metrics"]["elapsed_ns"], period * 2)
            data["runs"].append(dict(variant=variant, period_ns=period, observation=run,
                                     server_nodelay={"updates": "", "nagle": "00", "nodelay": "11"}[variant]))
        self.assertIn("NODELAY on", cadence.render(data, "smoke", plan))
        for change in (lambda r: r.update(variant="nagle"),
                       lambda r: r.update(period_ns=20_000_000),
                       lambda r: r.update(server_nodelay="10"),
                       lambda r: r["observation"].update(client_nodelay=[1, True]),
                       lambda r: r["observation"]["cpu_masks"].update(server=[[1]]),
                       lambda r: r["observation"]["samples"][2].update(due_ns=0),
                       lambda r: r["observation"].update(wal_sha256=""),
                       lambda r: r["observation"]["metrics"].update(elapsed_ns=0)):
            altered = deepcopy(data)
            change(altered["runs"][2])
            with self.assertRaises(ValueError):
                cadence.render(altered, "smoke", plan)
        data["runs"].pop()
        with self.assertRaises(ValueError):
            cadence.render(data, "smoke", plan)
