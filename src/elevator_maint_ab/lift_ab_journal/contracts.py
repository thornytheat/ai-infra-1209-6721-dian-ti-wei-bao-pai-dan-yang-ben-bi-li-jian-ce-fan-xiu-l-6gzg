"""Data contracts for dispatch verdict journaling and rollback voucher exports."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class JournalArchiveRecord:
    """Single immutable verdict, publish, or rollback voucher record."""

    entry_id: str
    entry_kind: str
    request_id: str
    experiment_id: str
    assigned_arm: str
    config_hash: str
    status: str
    reason_codes: tuple[str, ...]
    payload: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "entry_kind": self.entry_kind,
            "request_id": self.request_id,
            "experiment_id": self.experiment_id,
            "assigned_arm": self.assigned_arm,
            "config_hash": self.config_hash,
            "status": self.status,
            "reason_codes": list(self.reason_codes),
            "payload": self.payload,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class JournalSummarySnapshot:
    """Config-hash-bound aggregated counters across archived journal records."""

    config_hash: str
    total_entries: int
    verdict_count: int
    voucher_count: int
    publish_count: int
    arm_distribution: dict[str, int]
    cache_hit: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "total_entries": self.total_entries,
            "verdict_count": self.verdict_count,
            "voucher_count": self.voucher_count,
            "publish_count": self.publish_count,
            "arm_distribution": self.arm_distribution,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class JournalExportResult:
    """Metadata describing atomic JSON export outcome and fallback state."""

    exported_path: str
    fallback_used: bool
    error: str | None
    record_count: int
    bytes_written: int
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "exported_path": self.exported_path,
            "fallback_used": self.fallback_used,
            "error": self.error,
            "record_count": self.record_count,
            "bytes_written": self.bytes_written,
            "config_hash": self.config_hash,
        }
