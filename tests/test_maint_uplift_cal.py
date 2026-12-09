"""Unit tests for maint_uplift_cal module."""

from __future__ import annotations

import math
import unittest
from decimal import Decimal
from pathlib import Path

from elevator_maint_ab.maint_uplift_cal import MaintUpliftCalService


POLICY_PATH = Path(__file__).resolve().parents[1] / "configs" / "rework_guard_policy.json"


class TestMaintUpliftCal(unittest.TestCase):
    def setUp(self) -> None:
        self.service = MaintUpliftCalService.from_policy_file(POLICY_PATH)

    def test_extreme_logits_stability_and_decimal_unity(self) -> None:
        extreme = [500.0, 498.5, -450.0, -500.0]
        res = self.service.calibrate_logits(extreme, temperature_override=1.0)
        self.assertTrue(all(math.isfinite(p) for p in res.probabilities))
        self.assertEqual(Decimal(res.decimal_sum), Decimal("1.000000"))

        oracle_check = self.service.verify_against_decimal_oracle(extreme, temperature=1.0)
        self.assertLess(oracle_check["max_abs_error_vs_decimal"], 1e-6)
        self.assertEqual(oracle_check["decimal_sum"], "1.000000")

    def test_ece_calibration_reduces_overconfidence(self) -> None:
        # Overconfident miscalibrated logits where T=1.0 gives ~0.95 confidence on 50% accuracy.
        logits_batch = [
            [3.0, 0.0],
            [0.0, 3.0],
            [3.0, 0.0],
            [0.0, 3.0],
            [2.8, 0.0],
            [0.0, 2.8],
        ]
        labels = [0, 0, 0, 1, 1, 1]
        fit = self.service.fit_temperature(logits_batch, labels)
        self.assertGreater(fit.fitted_temperature, 1.0)
        self.assertLess(fit.nll_after, fit.nll_before)
        self.assertLess(fit.ece_after, fit.ece_before)

    def test_helmholtz_energy_rejects_flat_ood_logits(self) -> None:
        in_dist = self.service.calibrate_logits([5.2, 1.4, -0.5, -2.1])
        self.assertFalse(in_dist.ood_rejected)
        self.assertEqual(in_dist.reason_code, "CALIBRATED_IN_DOMAIN")

        flat_ood = self.service.calibrate_logits([0.12, 0.11, 0.10, 0.09])
        self.assertTrue(flat_ood.ood_rejected)
        self.assertEqual(flat_ood.reason_code, "OOD_HELMHOLTZ_ENERGY")

    def test_ips_clipping_bounds_rare_propensities(self) -> None:
        outcomes = [1.0, 0.0, 1.0, 0.0]
        treatments = [1, 0, 1, 0]
        propensities = [0.002, 0.5, 0.4, 0.5]
        est = self.service.estimate_uplift(outcomes, treatments, propensities)
        self.assertEqual(est.clipped_count, 1)
        self.assertLess(abs(est.clipped_uplift), abs(est.raw_uplift))

    def test_all_negative_empty_positive_batch_safe(self) -> None:
        report = self.service.evaluate_binary_batch(
            y_true=[0, 0, 0, 0, 0],
            y_prob=[0.8, 0.3, 0.1, 0.9, 0.2],
        )
        self.assertEqual(report.status_code, "EMPTY_POSITIVE_CLASS")
        self.assertEqual(report.precision, 0.0)
        self.assertEqual(report.recall, 0.0)
        self.assertEqual(report.f1, 0.0)
        self.assertEqual(report.pr_auc, 0.0)

    def test_invalid_logits_or_temperature_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.service.calibrate_logits([])
        with self.assertRaises(ValueError):
            self.service.calibrate_logits([1.0, 2.0], temperature_override=0.0)


if __name__ == "__main__":
    unittest.main()
