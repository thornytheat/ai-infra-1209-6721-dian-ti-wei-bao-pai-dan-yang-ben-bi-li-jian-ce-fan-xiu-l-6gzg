"""Unit tests for lift_ab_journal module."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from elevator_maint_ab.core import LiftWalStore
from elevator_maint_ab.lift_ab_journal import LiftAbJournalService
from elevator_maint_ab.maint_layer_grid.contracts import LayerArbitrationVerdict
from elevator_maint_ab.rework_breaker.contracts import RollbackVoucher


class TestLiftAbJournal(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.store = LiftWalStore(db_path=Path(self.tmp_dir.name) / "journal.sqlite3")
        self.service = LiftAbJournalService(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp_dir.cleanup()

    def _sample_verdict(self, req_id: str = "REQ-J1", config_hash: str = "hash-j1") -> LayerArbitrationVerdict:
        return LayerArbitrationVerdict(
            request_id=req_id,
            config_hash=config_hash,
            winning_rule_id="exp_skill_graph_v3",
            winning_layer_id="layer_dispatch_recall",
            winning_tier="orthogonal_layer",
            assigned_arm="treatment_skill_graph",
            bucket_slot=222,
            cache_hit=False,
            conflict_report=(),
            reason_codes=("ELIGIBLE_ROUTED", "ARBITRATED_ORTHOGONAL_LAYER"),
        )

    def test_record_verdict_and_filter_by_kind_and_hash(self) -> None:
        rec = self.service.record_verdict(self._sample_verdict("REQ-J1", "hash-j1"))
        self.assertTrue(rec.entry_id.startswith("VRD-"))
        entries = self.service.list_entries(entry_kind="DISPATCH_VERDICT", config_hash="hash-j1")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["request_id"], "REQ-J1")

    def test_record_rollback_voucher(self) -> None:
        voucher = RollbackVoucher(
            voucher_id="RBV-99887766",
            experiment_id="exp_skill_graph_v3",
            config_hash="hash-j1",
            fallback_control_arm="control_nearest_cert",
            trigger_codes=("REWORK_RATE_SPIKE",),
            treatment_rework_rate_7d=0.092,
            control_rework_rate_7d=0.031,
            chi_square_stat=18.2,
            issued_at_utc="2026-12-06T12:00:00Z",
            signature_sha256="a" * 64,
        )
        rec = self.service.record_voucher(voucher)
        self.assertEqual(rec.entry_kind, "ROLLBACK_VOUCHER")
        self.assertEqual(rec.status, "ROLLED_BACK")
        rows = self.service.list_entries(entry_kind="ROLLBACK_VOUCHER")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["entry_id"], "RBV-99887766")

    def test_journal_summary_cache_hit_and_invalidation(self) -> None:
        self.store.cache_registry.propagate_hash("hash-s1", reason="init")
        self.service.record_verdict(self._sample_verdict("REQ-S1", "hash-s1"))
        s1 = self.service.get_summary("hash-s1")
        s2 = self.service.get_summary("hash-s1")
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)
        self.assertEqual(s2.verdict_count, 1)

        self.store.cache_registry.propagate_hash("hash-s2", reason="bump")
        s3 = self.service.get_summary("hash-s2")
        self.assertFalse(s3.cache_hit)

    def test_record_publish_event_with_overlap_flag(self) -> None:
        rec = self.service.record_publish_event(
            flight_id="FLT-OV",
            version=2,
            config_hash="hash-ov",
            control_arm="control_nearest_cert",
            status="ACTIVE_WITH_OVERLAP",
            overlap_flags=[{"conflicting_flight_id": "FLT-01", "code": "OVERLAPPING_EFFECTIVE_WINDOW"}],
        )
        self.assertEqual(rec.entry_kind, "CONFIG_PUBLISH")
        self.assertIn("OVERLAPPING_EFFECTIVE_WINDOW", rec.reason_codes)

    def test_atomic_json_export_writes_valid_bundle(self) -> None:
        self.service.record_verdict(self._sample_verdict("REQ-EXP1", "hash-exp"))
        export_path = Path(self.tmp_dir.name) / "exports" / "journal.json"
        res = self.service.export_atomic(export_path)
        self.assertFalse(res.fallback_used)
        self.assertEqual(res.record_count, 1)
        data = json.loads(Path(res.exported_path).read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "elevator_maint_ab.journal.v1")
        self.assertEqual(data["record_count"], 1)

    def test_atomic_export_unwritable_parent_file_fallback(self) -> None:
        # Regular file as parent directory deterministically raises NotADirectoryError even as UID 0 (root).
        blocker = Path(self.tmp_dir.name) / "unwritable_blocker"
        blocker.write_text("blocker", encoding="utf-8")
        res = self.service.export_atomic(blocker / "journal_fallback.json")
        self.assertTrue(res.fallback_used)
        self.assertIsNotNone(res.error)
        self.assertTrue(Path(res.exported_path).is_file())


if __name__ == "__main__":
    unittest.main()
