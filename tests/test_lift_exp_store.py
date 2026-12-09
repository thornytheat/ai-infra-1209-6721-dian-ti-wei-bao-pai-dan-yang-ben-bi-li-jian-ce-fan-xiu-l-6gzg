"""Unit tests for lift_exp_store module."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from elevator_maint_ab.core import LiftStoreError, LiftWalStore
from elevator_maint_ab.lift_ab_journal import LiftAbJournalService
from elevator_maint_ab.lift_exp_store import LiftExpStoreService
from elevator_maint_ab.lift_req_router import RoutingEligibilityResult
from elevator_maint_ab.maint_layer_grid import MaintLayerGridService
from elevator_maint_ab.maint_srm_check.contracts import SrmEvaluationReport, WelfordStreamStats
from elevator_maint_ab.rework_breaker import ReworkBreakerService


CONFIG_DIR = Path(__file__).resolve().parents[1] / "configs"


class TestLiftExpStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "exp_store.sqlite3"
        self.store = LiftWalStore(db_path=self.db_path)
        self.layer_grid = MaintLayerGridService.from_policy_file(
            CONFIG_DIR / "dispatch_layer_policy.json",
            cache_registry=self.store.cache_registry,
        )
        self.breaker = ReworkBreakerService.from_policy_file(
            CONFIG_DIR / "rework_guard_policy.json",
            cache_registry=self.store.cache_registry,
        )
        self.journal = LiftAbJournalService(self.store)
        self.service = LiftExpStoreService(
            store=self.store,
            layer_grid=self.layer_grid,
            breaker=self.breaker,
            journal=self.journal,
        )

    def tearDown(self) -> None:
        self.store.close()
        self.tmp_dir.cleanup()

    def _flight_payload(
        self,
        flight_id: str = "FLT-01",
        expected_version: int = 0,
        start: str = "2026-12-01T00:00:00Z",
        end: str = "2026-12-15T00:00:00Z",
    ) -> dict:
        return {
            "flight_id": flight_id,
            "layer_id": "layer_dispatch_recall",
            "expected_version": expected_version,
            "effective_start": start,
            "effective_end": end,
            "control_arm": "control_nearest_cert",
            "rules": [
                {
                    "rule_id": "exp_skill_graph_v3",
                    "tier": "orthogonal_layer",
                    "arm": "treatment_skill_graph",
                    "weight": 0.7,
                    "target_districts": ["pudong"],
                },
                {
                    "rule_id": "ctrl_dispatch_baseline",
                    "tier": "control",
                    "arm": "control_nearest_cert",
                    "weight": 0.3,
                    "target_districts": ["pudong"],
                },
            ],
        }

    def test_optimistic_lock_rejects_stale_version(self) -> None:
        receipt = self.service.publish_flight(self._flight_payload(expected_version=0))
        self.assertEqual(receipt.version, 1)
        with self.assertRaises(LiftStoreError) as ctx:
            self.service.publish_flight(self._flight_payload("FLT-02", expected_version=0))
        self.assertEqual(ctx.exception.code, "STALE_VERSION_CONFLICT")

    def test_overlapping_effective_window_flagged(self) -> None:
        r1 = self.service.publish_flight(
            self._flight_payload("FLT-A", expected_version=0, start="2026-12-01T00:00:00Z", end="2026-12-15T00:00:00Z")
        )
        r2 = self.service.publish_flight(
            self._flight_payload("FLT-B", expected_version=r1.version, start="2026-12-10T00:00:00Z", end="2026-12-20T00:00:00Z")
        )
        self.assertEqual(r2.status, "ACTIVE_WITH_OVERLAP")
        self.assertEqual(len(r2.overlap_flags), 1)
        self.assertEqual(r2.overlap_flags[0]["code"], "OVERLAPPING_EFFECTIVE_WINDOW")

    def test_config_hash_propagation_invalidates_three_modules(self) -> None:
        r1 = self.service.publish_flight(self._flight_payload("FLT-A", expected_version=0))
        routing = RoutingEligibilityResult(
            request_id="REQ-X1",
            property_id="PROP-1",
            elevator_id="ELEV-1",
            district="pudong",
            urgency="ROUTINE_PM",
            utc_timestamp="2026-12-05T00:00:00Z",
            in_flight_window=True,
            ood_rejected=False,
            eligible_for_experiment=True,
            bucket_slot=100,
            unit_hash_hex="1234567890abcdef",
            reason_codes=("ELIGIBLE_ROUTED",),
        )
        # Warm caches in all 3 downstream modules under r1.config_hash
        self.layer_grid.arbitrate(routing, config_hash=r1.config_hash)
        self.breaker.evaluate_guard(
            SrmEvaluationReport(
                experiment_id="exp_skill_graph_v3",
                total_observed=100,
                chi_square_stat=0.1,
                degrees_of_freedom=1,
                critical_value=6.6349,
                srm_detected=False,
                srm_status_code="SRM_BALANCED",
                zero_expected_buckets=(),
                control_rework_rate_7d=0.03,
                treatment_rework_rate_7d=0.03,
                rework_uplift_delta=0.0,
                rework_spike_detected=False,
                welford_stats=WelfordStreamStats(10, 140.0, 1.0, 0.1, 0.3, 140.0, 0.0, False, False, "STREAM_STABLE"),
                alert_codes=("GUARD_HEALTHY",),
            ),
            config_hash=r1.config_hash,
        )
        self.journal.get_summary(config_hash=r1.config_hash)

        # Verify cache hits before publish v2
        self.assertTrue(self.layer_grid.arbitrate(routing, config_hash=r1.config_hash).cache_hit)
        self.assertTrue(self.breaker.get_snapshot("exp_skill_graph_v3", config_hash=r1.config_hash).cache_hit)
        self.assertTrue(self.journal.get_summary(config_hash=r1.config_hash).cache_hit)

        # Publish v2 -> must evict all 3 modules' caches
        r2 = self.service.publish_flight(
            self._flight_payload("FLT-B", expected_version=r1.version, start="2026-12-20T00:00:00Z", end="2026-12-30T00:00:00Z")
        )
        self.assertNotEqual(r1.config_hash, r2.config_hash)
        self.assertEqual(
            set(r2.invalidated_modules),
            {"maint_layer_grid", "rework_breaker", "lift_ab_journal"},
        )
        self.assertFalse(self.layer_grid.arbitrate(routing, config_hash=r2.config_hash).cache_hit)
        self.assertFalse(self.journal.get_summary(config_hash=r2.config_hash).cache_hit)

    def test_cyclic_stage_dependency_blocked_by_tarjan(self) -> None:
        cyclic_graph = {
            "lift_req_router": ["maint_layer_grid"],
            "maint_layer_grid": ["lift_ab_journal"],
            "lift_ab_journal": ["lift_req_router"],
        }
        payload = self._flight_payload(expected_version=0)
        payload["stage_dependencies"] = cyclic_graph
        with self.assertRaises(LiftStoreError) as ctx:
            self.service.publish_flight(payload)
        self.assertEqual(ctx.exception.code, "CYCLIC_STAGE_DEPENDENCY")

    def test_rollback_bumps_version_and_changes_config_hash(self) -> None:
        r1 = self.service.publish_flight(self._flight_payload(expected_version=0))
        rb = self.service.rollback_flight(
            {
                "expected_version": r1.version,
                "reason_code": "REWORK_RATE_SPIKE",
                "voucher_id": "RBV-TEST0001",
            }
        )
        self.assertEqual(rb.version, 2)
        self.assertEqual(rb.status, "ROLLED_BACK")
        self.assertNotEqual(rb.config_hash, r1.config_hash)

    def test_wal_store_unwritable_parent_file_falls_back_safely(self) -> None:
        blocker = Path(self.tmp_dir.name) / "regular_file_blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        fallback_store = LiftWalStore(db_path=blocker / "nested.sqlite3")
        try:
            self.assertTrue(fallback_store.status.fallback_mode)
            self.assertIsNotNone(fallback_store.status.fallback_reason)
            self.assertTrue(Path(fallback_store.status.active_path).exists())
        finally:
            fallback_store.close()


if __name__ == "__main__":
    unittest.main()
