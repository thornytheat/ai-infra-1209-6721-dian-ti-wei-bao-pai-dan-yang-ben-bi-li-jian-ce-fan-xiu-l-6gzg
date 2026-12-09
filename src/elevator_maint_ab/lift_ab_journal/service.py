"""Service facade for layered routing verdict and rollback voucher journaling."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from elevator_maint_ab.core import LiftWalStore
from elevator_maint_ab.maint_layer_grid.contracts import LayerArbitrationVerdict
from elevator_maint_ab.rework_breaker.contracts import RollbackVoucher
from elevator_maint_ab.rework_stream_guard.contracts import ScopedRollbackVoucher

from .contracts import JournalArchiveRecord, JournalExportResult, JournalSummarySnapshot
from .voucher_journal import (
    build_entry_id,
    export_journal_bundle,
    persist_rollback_voucher,
    persist_routing_verdict,
    summarize_journal_records,
)


CACHE_NAMESPACE = "lift_ab_journal"


class LiftAbJournalService:
    """WAL-backed archive for routing verdicts, publish events, and rollback vouchers."""

    def __init__(self, store: LiftWalStore) -> None:
        self.store = store

    def record_verdict(
        self,
        verdict: LayerArbitrationVerdict,
        calibration_meta: dict[str, Any] | None = None,
    ) -> JournalArchiveRecord:
        self.store.cache_registry.propagate_hash(
            self.store.cache_registry.active_hash,
            reason="verdict_append",
            target_namespaces=[CACHE_NAMESPACE],
        )
        return persist_routing_verdict(self.store, verdict, extra_metadata=calibration_meta)

    def record_voucher(self, voucher: RollbackVoucher) -> JournalArchiveRecord:
        self.store.cache_registry.propagate_hash(
            self.store.cache_registry.active_hash,
            reason="voucher_append",
            target_namespaces=[CACHE_NAMESPACE],
        )
        return persist_rollback_voucher(self.store, voucher)

    def record_scoped_voucher(self, voucher: ScopedRollbackVoucher) -> JournalArchiveRecord:
        """Archive a scoped (equipment-class) rollback voucher; idempotent on voucher_id."""
        self.store.cache_registry.propagate_hash(
            self.store.cache_registry.active_hash,
            reason="scoped_voucher_append",
            target_namespaces=[CACHE_NAMESPACE],
        )
        payload = voucher.to_dict()
        row = self.store.append_journal_entry(
            entry_id=voucher.voucher_id,
            entry_kind="SCOPED_ROLLBACK_VOUCHER",
            request_id=voucher.batch_id,
            experiment_id=voucher.experiment_id,
            assigned_arm=voucher.fallback_control_arm,
            config_hash=voucher.config_hash,
            status="SCOPED_ROLLBACK",
            reason_codes=list(voucher.trigger_codes),
            payload=payload,
        )
        return JournalArchiveRecord(
            entry_id=row["entry_id"],
            entry_kind=row["entry_kind"],
            request_id=row["request_id"],
            experiment_id=row["experiment_id"],
            assigned_arm=row["assigned_arm"],
            config_hash=row["config_hash"],
            status=row["status"],
            reason_codes=tuple(row["reason_codes"]),
            payload=payload,
            created_at=row["created_at"],
        )

    def record_publish_event(
        self,
        flight_id: str,
        version: int,
        config_hash: str,
        control_arm: str,
        status: str,
        overlap_flags: list[dict[str, str]],
    ) -> JournalArchiveRecord:
        entry_id = build_entry_id("PUB", f"{flight_id}:{version}:{config_hash}")
        reasons = ["EXPERIMENT_PUBLISHED"]
        if overlap_flags:
            reasons.append("OVERLAPPING_EFFECTIVE_WINDOW")
        payload = {
            "flight_id": flight_id,
            "version": version,
            "config_hash": config_hash,
            "control_arm": control_arm,
            "status": status,
            "overlap_flags": overlap_flags,
        }
        row = self.store.append_journal_entry(
            entry_id=entry_id,
            entry_kind="CONFIG_PUBLISH",
            request_id=flight_id,
            experiment_id=flight_id,
            assigned_arm=control_arm,
            config_hash=config_hash,
            status=status,
            reason_codes=reasons,
            payload=payload,
        )
        return JournalArchiveRecord(
            entry_id=row["entry_id"],
            entry_kind=row["entry_kind"],
            request_id=row["request_id"],
            experiment_id=row["experiment_id"],
            assigned_arm=row["assigned_arm"],
            config_hash=row["config_hash"],
            status=row["status"],
            reason_codes=tuple(row["reason_codes"]),
            payload=payload,
            created_at=row["created_at"],
        )

    def list_entries(
        self,
        entry_kind: str | None = None,
        config_hash: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        return self.store.query_journal_entries(
            entry_kind=entry_kind,
            config_hash=config_hash,
            limit=limit,
        )

    def get_summary(self, config_hash: str | None = None) -> JournalSummarySnapshot:
        active_hash = config_hash or self.store.cache_registry.active_hash
        cached = self.store.cache_registry.get(CACHE_NAMESPACE, expected_hash=active_hash)
        if cached is not None:
            return JournalSummarySnapshot(
                config_hash=cached.config_hash,
                total_entries=cached.total_entries,
                verdict_count=cached.verdict_count,
                voucher_count=cached.voucher_count,
                publish_count=cached.publish_count,
                arm_distribution=cached.arm_distribution,
                cache_hit=True,
            )
        rows = self.store.query_journal_entries(limit=500)
        summary = summarize_journal_records(rows, config_hash=active_hash, cache_hit=False)
        self.store.cache_registry.put(CACHE_NAMESPACE, active_hash, summary)
        return summary

    def export_atomic(
        self,
        target_path: str | Path,
        entry_kind: str | None = None,
        limit: int = 200,
    ) -> JournalExportResult:
        active_hash = self.store.cache_registry.active_hash
        return export_journal_bundle(
            store=self.store,
            target_path=target_path,
            config_hash=active_hash,
            entry_kind=entry_kind,
            limit=limit,
        )
