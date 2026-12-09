"""Unit tests for rework_breaker module."""

from __future__ import annotations

import unittest
from pathlib import Path

from elevator_maint_ab.core import ConfigCacheRegistry
from elevator_maint_ab.maint_srm_check.contracts import SrmEvaluationReport, WelfordStreamStats
from elevator_maint_ab.rework_breaker import ReworkBreakerService


POLICY_PATH = Path(__file__).resolve().parents[1] / "configs" / "rework_guard_policy.json"


def _make_srm_report(
    experiment_id: str = "exp_skill_graph_v3",
    srm_detected: bool = False,
    rework_spike: bool = False,
    srm_status: str = "SRM_BALANCED",
    treatment_rate: float = 0.035,
    chi_sq: float = 0.4,
) -> SrmEvaluationReport:
    alerts = []
    if srm_detected:
        alerts.append("SRM_CHI_SQUARE_ALERT")
    if rework_spike:
        alerts.append("REWORK_RATE_SPIKE")
    if not alerts:
        alerts.append("GUARD_HEALTHY")
    return SrmEvaluationReport(
        experiment_id=experiment_id,
        total_observed=0 if srm_status == "EMPTY_TRAFFIC" else 1000,
        chi_square_stat=chi_sq,
        degrees_of_freedom=1,
        critical_value=6.6349,
        srm_detected=srm_detected,
        srm_status_code=srm_status,
        zero_expected_buckets=(),
        control_rework_rate_7d=0.030,
        treatment_rework_rate_7d=treatment_rate,
        rework_uplift_delta=treatment_rate - 0.030,
        rework_spike_detected=rework_spike,
        welford_stats=WelfordStreamStats(
            sample_count=10,
            mean=142.0,
            m2=12.0,
            variance=1.33,
            std_dev=1.15,
            latest_value=142.5,
            latest_z_score=0.4,
            zero_variance=False,
            spike_detected=False,
            status_code="STREAM_STABLE",
        ),
        alert_codes=tuple(alerts),
    )


class TestReworkBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ConfigCacheRegistry("hash-v1")
        self.service = ReworkBreakerService.from_policy_file(
            POLICY_PATH,
            cache_registry=self.registry,
        )

    def test_trips_on_seven_day_rework_spike_and_emits_voucher(self) -> None:
        report = _make_srm_report(rework_spike=True, treatment_rate=0.095)
        decision = self.service.evaluate_guard(report, issued_at_utc="2026-12-06T12:00:00Z")
        self.assertTrue(decision.tripped)
        self.assertEqual(decision.previous_state, "CLOSED")
        self.assertEqual(decision.current_state, "OPEN")
        self.assertTrue(decision.failover_to_control)
        self.assertEqual(decision.assigned_fallback_arm, "control_nearest_cert")
        self.assertIsNotNone(decision.voucher)
        self.assertTrue(decision.voucher.voucher_id.startswith("RBV-"))
        self.assertEqual(len(decision.voucher.signature_sha256), 64)

    def test_trips_on_srm_mismatch(self) -> None:
        report = _make_srm_report(srm_detected=True, chi_sq=24.5)
        decision = self.service.evaluate_guard(report)
        self.assertTrue(decision.tripped)
        self.assertEqual(decision.current_state, "OPEN")
        self.assertIn("SRM_CHI_SQUARE_ALERT", decision.reason_codes)

    def test_empty_traffic_keeps_closed_without_tripping(self) -> None:
        report = _make_srm_report(srm_status="EMPTY_TRAFFIC")
        decision = self.service.evaluate_guard(report)
        self.assertFalse(decision.tripped)
        self.assertEqual(decision.current_state, "CLOSED")
        self.assertIn("EMPTY_TRAFFIC_NO_OP", decision.reason_codes)

    def test_half_open_probe_recovery_to_closed(self) -> None:
        self.service.evaluate_guard(_make_srm_report(rework_spike=True))
        snap = self.service.begin_half_open_probe("exp_skill_graph_v3")
        self.assertEqual(snap.state, "HALF_OPEN")

        healthy = _make_srm_report()
        for _ in range(4):
            d = self.service.evaluate_guard(healthy)
            self.assertEqual(d.current_state, "HALF_OPEN")
        final_d = self.service.evaluate_guard(healthy)
        self.assertEqual(final_d.current_state, "CLOSED")
        self.assertIn("HALF_OPEN_RECOVERED_TO_CLOSED", final_d.reason_codes)

    def test_half_open_probe_failure_reopens_breaker(self) -> None:
        self.service.evaluate_guard(_make_srm_report(rework_spike=True))
        self.service.begin_half_open_probe("exp_skill_graph_v3")
        self.service.evaluate_guard(_make_srm_report())
        relapse = self.service.evaluate_guard(_make_srm_report(rework_spike=True))
        self.assertTrue(relapse.tripped)
        self.assertEqual(relapse.current_state, "OPEN")

    def test_config_publish_resets_breaker_and_cache(self) -> None:
        self.service.evaluate_guard(_make_srm_report(rework_spike=True))
        snap_before = self.service.get_snapshot("exp_skill_graph_v3", config_hash="hash-v1")
        self.assertEqual(snap_before.state, "OPEN")
        self.registry.propagate_hash("hash-v2", reason="new_publish")
        snap_after = self.service.on_config_published("exp_skill_graph_v3", "hash-v2")
        self.assertEqual(snap_after.state, "CLOSED")
        self.assertEqual(snap_after.config_hash, "hash-v2")


if __name__ == "__main__":
    unittest.main()
