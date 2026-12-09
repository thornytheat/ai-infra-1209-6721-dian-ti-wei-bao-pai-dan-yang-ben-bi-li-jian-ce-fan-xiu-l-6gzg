"""WAL journal writer, summary aggregator, and atomic JSON voucher exporter."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from elevator_maint_ab.core import LiftWalStore, atomic_export_json
from elevator_maint_ab.maint_layer_grid.contracts import LayerArbitrationVerdict
from elevator_maint_ab.rework_breaker.contracts import RollbackVoucher

from .contracts import JournalArchiveRecord, JournalExportResult, JournalSummarySnapshot


def build_entry_id(prefix: str, key_material: str) -> str:
    """Build deterministic short entry identifier."""
    digest = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:12].upper()
    return f"{prefix}-{digest}"


def persist_routing_verdict(
    store: LiftWalStore,
    verdict: LayerArbitrationVerdict,
    extra_metadata: dict[str, Any] | None = None,
) -> JournalArchiveRecord:
    """Persist a layered routing verdict bound to active config_hash."""
    entry_id = build_entry_id(
        "VRD",
        f"{verdict.request_id}:{verdict.config_hash}:{verdict.winning_rule_id}:{verdict.bucket_slot}",
    )
    payload = verdict.to_dict()
    if extra_metadata:
        payload["calibration"] = extra_metadata
    row = store.append_journal_entry(
        entry_id=entry_id,
        entry_kind="DISPATCH_VERDICT",
        request_id=verdict.request_id,
        experiment_id=verdict.winning_rule_id,
        assigned_arm=verdict.assigned_arm,
        config_hash=verdict.config_hash,
        status=verdict.winning_tier.upper(),
        reason_codes=list(verdict.reason_codes),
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


def persist_rollback_voucher(
    store: LiftWalStore,
    voucher: RollbackVoucher,
) -> JournalArchiveRecord:
    """Persist a circuit-breaker rollback voucher bound to config_hash."""
    payload = voucher.to_dict()
    row = store.append_journal_entry(
        entry_id=voucher.voucher_id,
        entry_kind="ROLLBACK_VOUCHER",
        request_id=voucher.voucher_id,
        experiment_id=voucher.experiment_id,
        assigned_arm=voucher.fallback_control_arm,
        config_hash=voucher.config_hash,
        status="ROLLED_BACK",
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


def summarize_journal_records(
    records: list[dict[str, Any]],
    config_hash: str,
    cache_hit: bool,
) -> JournalSummarySnapshot:
    verdicts = 0
    vouchers = 0
    publishes = 0
    arms: dict[str, int] = {}
    for row in records:
        kind = row.get("entry_kind")
        if kind == "DISPATCH_VERDICT":
            verdicts += 1
        elif kind in {"ROLLBACK_VOUCHER", "SCOPED_ROLLBACK_VOUCHER"}:
            vouchers += 1
        elif kind == "CONFIG_PUBLISH":
            publishes += 1
        arm = str(row.get("assigned_arm") or "unknown")
        arms[arm] = arms.get(arm, 0) + 1
    return JournalSummarySnapshot(
        config_hash=config_hash,
        total_entries=len(records),
        verdict_count=verdicts,
        voucher_count=vouchers,
        publish_count=publishes,
        arm_distribution=dict(sorted(arms.items())),
        cache_hit=cache_hit,
    )


def export_journal_bundle(
    store: LiftWalStore,
    target_path: str | Path,
    config_hash: str,
    entry_kind: str | None = None,
    limit: int = 200,
) -> JournalExportResult:
    rows = store.query_journal_entries(entry_kind=entry_kind, limit=limit)
    bundle = {
        "schema": "elevator_maint_ab.journal.v1",
        "active_config_hash": config_hash,
        "record_count": len(rows),
        "records": rows,
    }
    meta = atomic_export_json(target_path, bundle)
    return JournalExportResult(
        exported_path=meta["exported_path"],
        fallback_used=bool(meta["fallback_used"]),
        error=meta["error"],
        record_count=len(rows),
        bytes_written=int(meta["bytes_written"]),
        config_hash=config_hash,
    )
