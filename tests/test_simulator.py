"""Self-checks for the queue simulator.

Run with: python -m pytest tests/  (or python tests/test_simulator.py)
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import simulator  # noqa: E402


def run(rates=(650, 650), buf=20, threshold=6, echo=25, count=80, jitter=0.12):
    cfg = simulator.Config(
        egress_rate_pps=1000,
        buffer_packets=buf,
        threshold_packets=threshold,
        echo_delay_ms=echo,
        flows=[
            simulator.FlowConfig(
                "new", "new", True, rates[0], count, 0.0, jitter, seed=1
            ),
            simulator.FlowConfig(
                "legacy", "legacy", False, rates[1], count, 0.0, jitter, seed=2
            ),
        ],
    )
    return simulator.simulate(cfg)


class TailDropTests(unittest.TestCase):
    def test_full_buffer_drops_new_arrival_only(self):
        out = run(rates=(650, 650), buf=4, threshold=2, echo=25)
        td = out["tail_drop"]
        # In tail drop nothing is ever marked, and every loss is a full-queue
        # drop of the packet that just arrived.
        self.assertEqual(td["totals"]["marked_delivered"], 0)
        self.assertEqual(td["totals"]["dropped_threshold"], 0)
        self.assertGreater(td["totals"]["dropped_full"], 0)
        self.assertEqual(td["peak_queue"], 4)
        for flow in td["flows"]:
            self.assertEqual(
                flow["delivered"] + flow["dropped_full"], flow["sent"]
            )
        self.assertTrue(td["invariants"]["accounting_ok"])
        self.assertIsNone(td["first_ecn_decision_ms"])

    def test_no_loss_without_oversubscription(self):
        out = run(rates=(400, 400), buf=50, threshold=10, echo=25, count=40)
        td = out["tail_drop"]
        self.assertEqual(td["totals"]["delivered"], td["totals"]["sent"])
        self.assertEqual(td["totals"]["dropped_full"], 0)
        self.assertEqual(td["totals"]["dropped_threshold"], 0)
        self.assertEqual(td["queue_series"][-1], [td["duration_ms"], 0.0])
        self.assertTrue(td["invariants"]["queue_empty_at_end"])


class EcnTests(unittest.TestCase):
    def test_ecn_marks_capable_and_drops_legacy_at_threshold(self):
        out = run(rates=(650, 650), buf=20, threshold=6, echo=25)
        ecn = out["ecn"]
        capable = ecn["flows"][0]
        legacy = ecn["flows"][1]
        self.assertTrue(capable["ecn_capable"])
        self.assertGreater(capable["marked_delivered"], 0)
        # The legacy flow has no ECN support and must never be marked; at
        # threshold it is dropped and its packets never get queued.
        self.assertEqual(legacy["marked_delivered"], 0)
        self.assertEqual(legacy["echo_generated"], 0)
        self.assertGreater(legacy["dropped_threshold"], 0)
        self.assertGreaterEqual(ecn["first_ecn_decision_ms"] is not None, True)
        self.assertLessEqual(ecn["first_ecn_decision_ms"], ecn["first_threshold_ms"])
        self.assertTrue(ecn["invariants"]["marked_only_on_capable"])

    def test_ecn_queue_stays_under_buffer_while_legacy_drops(self):
        out = run(rates=(650, 650), buf=20, threshold=6, echo=25)
        ecn = out["ecn"]
        # With ECN enabled the queue is capped near the threshold and never
        # fills the buffer, so no "full" drops are needed.
        self.assertLessEqual(ecn["peak_queue"], 6)
        self.assertEqual(ecn["totals"]["dropped_full"], 0)
        self.assertEqual(ecn["first_full_ms"], None)

    def test_echo_only_from_marked_delivered(self):
        out = run(rates=(650, 650), buf=20, threshold=6, echo=25)
        ecn = out["ecn"]
        for flow in ecn["flows"]:
            self.assertEqual(flow["echo_generated"], flow["marked_delivered"])
            self.assertEqual(
                flow["echoes_valid"] + flow["echoes_ignored"],
                flow["echo_generated"],
            )
        self.assertTrue(ecn["invariants"]["echoes_only_from_marked"])

    def test_rate_halves_and_reductions_are_spaced(self):
        out = run(rates=(650, 650), buf=20, threshold=6, echo=25)
        new = out["ecn"]["flows"][0]
        self.assertGreater(len(new["rate_reductions"]), 0)
        prev = new["initial_rate_pps"]
        last_ms = None
        for red in new["rate_reductions"]:
            self.assertAlmostEqual(red["old_rate_pps"], prev, places=6)
            self.assertAlmostEqual(red["new_rate_pps"], prev / 2, places=6)
            # Echo arrival = marked delivery + echo delay.
            self.assertAlmostEqual(
                red["time_ms"], red["delivered_at_ms"] + 25.0, places=3
            )
            if last_ms is not None:
                self.assertGreaterEqual(red["time_ms"] - last_ms, 25.0 - 1e-6)
            last_ms = red["time_ms"]
            prev = red["new_rate_pps"]
        self.assertAlmostEqual(new["final_rate_pps"], prev, places=6)

    def test_echo_burst_within_one_delay_is_ignored(self):
        # Short echo delay + dense marks => several echoes land within one
        # delay window; only the first may reduce the rate.
        out = run(rates=(900, 900), buf=12, threshold=2, echo=8, count=60)
        new = out["ecn"]["flows"][0]
        self.assertGreater(new["echoes_ignored"], 0)
        self.assertEqual(
            new["echoes_valid"] + new["echoes_ignored"], new["echo_generated"]
        )
        gaps = [
            b["time_ms"] - a["time_ms"]
            for a, b in zip(new["rate_reductions"], new["rate_reductions"][1:])
        ]
        for gap in gaps:
            self.assertGreaterEqual(gap, 8.0 - 1e-6)


class SendPlanTests(unittest.TestCase):
    def test_same_send_plan_in_both_runs(self):
        out = run(rates=(650, 650))
        self.assertEqual(
            out["tail_drop"]["totals"]["sent"], out["ecn"]["totals"]["sent"]
        )
        for a, b in zip(out["tail_drop"]["flows"], out["ecn"]["flows"]):
            self.assertEqual(a["sent"], b["sent"])
            self.assertEqual(a["packet_count"], b["packet_count"])

    def test_deterministic(self):
        first = run(rates=(650, 650))
        second = run(rates=(650, 650))
        self.assertEqual(first, second)


class ValidationTests(unittest.TestCase):
    def test_bad_threshold(self):
        with self.assertRaises(simulator.ValidationError):
            simulator.parse_config({"threshold_packets": 30, "buffer_packets": 20})
        with self.assertRaises(simulator.ValidationError):
            simulator.parse_config({"egress_rate_pps": 0})
        with self.assertRaises(simulator.ValidationError):
            simulator.parse_config({"buffer_packets": 4.5})

    def test_echo_zero(self):
        cfg = simulator.parse_config({"echo_delay_ms": 0})
        self.assertEqual(cfg.echo_delay_ms, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
