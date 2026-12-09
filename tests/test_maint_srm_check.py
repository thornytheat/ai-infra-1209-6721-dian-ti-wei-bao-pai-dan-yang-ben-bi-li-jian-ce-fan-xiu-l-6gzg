"""Unit tests for maint_srm_check module."""

from __future__ import annotations

import math
import unittest
from pathlib import Path

from elevator_maint_ab.maint_srm_check import MaintSrmCheckService


POLICY_PATH = Path(__file__).resolve().parents[1] / "configs" / "rework_guard_policy.json"


class TestMaintSrmCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MaintSrmCheckService.from_policy_file(POLICY_PATH)

    def test_balanced_srm_and_healthy_rework_rate(self) -> None:
        report = self.service.evaluate(
            {
                "experiment_id": "exp_skill_graph_v3",
                "expected_ratios": {"control": 0.20, "trt_a": 0.45, "trt_b": 0.35},
                "observed_counts": {"control": 201, "trt_a": 450, "trt_b": 349},
                "control_rework_rate_7d": 0.030,
                "treatment_rework_rate_7d": 0.036,
                "latency_ms_stream": [140.0 + i * 0.2 for i in range(12)],
            }
        )
        self.assertFalse(report.srm_detected)
        self.assertEqual(report.srm_status_code, "SRM_BALANCED")
        self.assertFalse(report.rework_spike_detected)
        self.assertIn("GUARD_HEALTHY", report.alert_codes)

    def test_skewed_srm_and_rework_spike_detected(self) -> None:
        report = self.service.evaluate(
            {
                "experiment_id": "exp_skill_graph_v3",
                "expected_ratios": {"control": 0.20, "trt_a": 0.80},
                "observed_counts": {"control": 350, "trt_a": 650},
                "control_rework_rate_7d": 0.030,
                "treatment_rework_rate_7d": 0.095,
                "latency_ms_stream": [140.0] * 10 + [220.0],
            }
        )
        self.assertTrue(report.srm_detected)
        self.assertTrue(report.rework_spike_detected)
        self.assertIn("SRM_CHI_SQUARE_ALERT", report.alert_codes)
        self.assertIn("REWORK_RATE_SPIKE", report.alert_codes)
        self.assertIn("REWORK_UPLIFT_EXCEEDED", report.alert_codes)

    def test_srm_empty_traffic_safe_no_zero_division(self) -> None:
        report = self.service.evaluate(
            {
                "experiment_id": "exp_empty_villa",
                "expected_ratios": {"control": 0.5, "trt": 0.5},
                "observed_counts": {"control": 0, "trt": 0},
                "control_rework_rate_7d": 0.0,
                "treatment_rework_rate_7d": 0.0,
                "latency_ms_stream": [],
            }
        )
        self.assertEqual(report.total_observed, 0)
        self.assertEqual(report.srm_status_code, "EMPTY_TRAFFIC")
        self.assertFalse(report.srm_detected)
        self.assertEqual(report.welford_stats.status_code, "EMPTY_TELEMETRY_STREAM")

    def test_zero_expected_bucket_traffic_safe(self) -> None:
        report = self.service.evaluate(
            {
                "experiment_id": "exp_zero_quota",
                "expected_ratios": {"control": 1.0, "deprecated_arm": 0.0},
                "observed_counts": {"control": 500, "deprecated_arm": 7},
                "control_rework_rate_7d": 0.02,
                "treatment_rework_rate_7d": 0.02,
            }
        )
        self.assertEqual(report.srm_status_code, "ZERO_EXPECTED_BUCKET_TRAFFIC")
        self.assertIn("deprecated_arm", report.zero_expected_buckets)
        self.assertTrue(report.srm_detected)

    def test_welford_large_offset_and_zero_variance(self) -> None:
        # Compare against large constant offset 1e5 + tiny perturbations where naive E[x^2]-E[x]^2 loses precision.
        stream = [100000.0 + (i % 3) * 1e-4 for i in range(15)]
        stats = self.service.summarize_stream(stream)
        self.assertGreaterEqual(stats.variance, 0.0)
        self.assertFalse(math.isnan(stats.std_dev))
        self.assertFalse(stats.zero_variance)

        const_stats = self.service.summarize_stream([42.0] * 12)
        self.assertTrue(const_stats.zero_variance)
        self.assertEqual(const_stats.latest_z_score, 0.0)
        self.assertEqual(const_stats.status_code, "ZERO_VARIANCE_CONSTANT_STREAM")

    def test_negative_counts_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.service.evaluate(
                {
                    "experiment_id": "exp_bad",
                    "expected_ratios": {"control": 0.5, "trt": 0.5},
                    "observed_counts": {"control": -1, "trt": 10},
                }
            )


if __name__ == "__main__":
    unittest.main()
