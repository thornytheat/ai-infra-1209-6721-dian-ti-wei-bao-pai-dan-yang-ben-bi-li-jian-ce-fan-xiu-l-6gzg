"""Data contracts for the streaming, split-invariant scoped rework guard.

The guard ingests 7-day rework telemetry in arbitrary chunkings and orderings,
aggregates per (experiment, config_hash, equipment_class) with mergeable exact
integer-moment accumulators, and issues deterministic scoped rollback rulings:

- Split invariance: any chunking of the same observations yields the whole-batch
  breaker conclusion (integer-moment aggregation is commutative/associative).
- Version isolation: batches carry the config_hash their dispatches were routed
  under; stale-hash batches are quarantined and can never roll back or force
  control on a freshly published strategy.
- Bounded memory: state is O(#equipment_classes x #arms), independent of the
  observation count, so 100k observations add only a few MB of peak memory.
- Idempotency: batch finalize is replay-safe; vouchers are content-addressed so
  retries never duplicate issuance.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from elevator_maint_ab.core import parse_utc_iso


# Deterministic adjudication codes emitted by the partial-evidence arbiter.
ADJUDICATED_ROLLBACK_SCOPE = "ADJUDICATED_ROLLBACK_SCOPE"
ADJUDICATED_HOLD_HEALTHY = "ADJUDICATED_HOLD_HEALTHY"
ADJUDICATED_HOLD_INSUFFICIENT_EVIDENCE = "ADJUDICATED_HOLD_INSUFFICIENT_EVIDENCE"
STALE_CONFIG_BATCH_QUARANTINED = "STALE_CONFIG_BATCH_QUARANTINED"
ALREADY_OPEN_NO_DUPLICATE_VOUCHER = "ALREADY_OPEN_NO_DUPLICATE_VOUCHER"

VALID_SCOPE_STATES = frozenset({"CLOSED", "OPEN"})


@dataclass(frozen=True)
class StreamGuardPolicy:
    """Threshold policy for the streaming scoped rework guard."""

    guard_policy_id: str = "rework_7d_guard_v1"
    control_arm: str = "control_nearest_cert"
    max_rework_rate: float = 0.065
    max_uplift_delta: float = 0.020
    critical_1df: float = 6.6349
    critical_multidf: float = 13.2767
    welford_min_samples: int = 10
    welford_z_threshold: float = 3.0
    variance_eps: float = 1e-12
    trip_on_srm: bool = True
    trip_on_welford_spike: bool = False
    min_class_samples: int = 30
    max_retained_batches: int = 4096
    latency_scale: int = 1_000_000

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StreamGuardPolicy:
        stream_section = raw.get("stream_guard") or {}
        return cls(
            guard_policy_id=str(raw.get("guard_policy_id", "rework_7d_guard_v1")),
            control_arm=str(raw.get("control_arm", "control_nearest_cert")),
            max_rework_rate=float(raw.get("max_treatment_rework_rate", 0.065)),
            max_uplift_delta=float(raw.get("max_rework_uplift_delta", 0.020)),
            critical_1df=float(raw.get("srm_chi_square_critical_1df", 6.6349)),
            critical_multidf=float(raw.get("srm_chi_square_critical_multidf", 13.2767)),
            welford_min_samples=int(raw.get("welford_min_samples", 10)),
            welford_z_threshold=float(raw.get("welford_z_spike_threshold", 3.0)),
            variance_eps=float(raw.get("variance_epsilon", 1e-12)),
            trip_on_srm=bool(raw.get("trip_on_srm", True)),
            trip_on_welford_spike=bool(raw.get("trip_on_welford_spike", False)),
            min_class_samples=int(stream_section.get("min_class_samples", 30)),
            max_retained_batches=int(stream_section.get("max_retained_batches", 4096)),
            latency_scale=int(stream_section.get("latency_scale", 1_000_000)),
        )


@dataclass(frozen=True)
class ReworkObservation:
    """Single 7-day rework telemetry observation for one dispatched unit."""

    equipment_class: str
    arm: str
    reworked_7d: bool
    latency_ms: float | None
    observed_at: str | None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ReworkObservation:
        if not isinstance(raw, dict):
            raise ValueError("observation must be a JSON object")
        equipment_class = str(raw.get("equipment_class") or "").strip()
        if not equipment_class:
            raise ValueError("observation.equipment_class is required")
        arm = str(raw.get("arm") or "").strip()
        if not arm:
            raise ValueError("observation.arm is required")
        raw_reworked = raw.get("reworked_7d", False)
        if isinstance(raw_reworked, bool):
            reworked = raw_reworked
        elif isinstance(raw_reworked, int) and raw_reworked in (0, 1):
            reworked = bool(raw_reworked)
        else:
            raise ValueError(f"observation.reworked_7d must be a boolean, got {raw_reworked!r}")
        latency_raw = raw.get("latency_ms")
        latency: float | None = None
        if latency_raw is not None:
            try:
                latency = float(latency_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"observation.latency_ms must be numeric: {latency_raw!r}") from exc
            if latency != latency or latency in (float("inf"), float("-inf")):
                raise ValueError(f"observation.latency_ms must be finite, got {latency_raw!r}")
        observed_raw = raw.get("observed_at")
        observed_at: str | None = None
        if observed_raw is not None:
            observed_at = parse_utc_iso(str(observed_raw)).isoformat().replace("+00:00", "Z")
        return cls(
            equipment_class=equipment_class,
            arm=arm,
            reworked_7d=reworked,
            latency_ms=latency,
            observed_at=observed_at,
        )


@dataclass(frozen=True)
class StreamChunkEnvelope:
    """One out-of-order telemetry chunk bound to a batch and config_hash."""

    batch_id: str
    experiment_id: str
    chunk_id: str | None
    config_hash: str | None
    control_arm: str | None
    expected_ratios: dict[str, float] | None
    observations: tuple[ReworkObservation, ...]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StreamChunkEnvelope:
        batch_id = str(raw.get("batch_id") or "").strip()
        if not batch_id:
            raise ValueError("batch_id is required for stream chunk ingestion")
        experiment_id = str(raw.get("experiment_id") or "").strip()
        if not experiment_id:
            raise ValueError("experiment_id is required for stream chunk ingestion")
        raw_obs = raw.get("observations")
        if not isinstance(raw_obs, list):
            raise ValueError("observations must be a list of observation objects")
        observations = tuple(ReworkObservation.from_dict(item) for item in raw_obs)
        chunk_id_raw = raw.get("chunk_id")
        chunk_id = str(chunk_id_raw).strip() if chunk_id_raw is not None else None
        if chunk_id is not None and not chunk_id:
            chunk_id = None
        hash_raw = raw.get("config_hash")
        config_hash = str(hash_raw).strip() if hash_raw is not None else None
        if config_hash is not None and not config_hash:
            config_hash = None
        control_raw = raw.get("control_arm")
        control_arm = str(control_raw).strip() if control_raw is not None else None
        if control_arm is not None and not control_arm:
            control_arm = None
        ratios_raw = raw.get("expected_ratios")
        expected_ratios: dict[str, float] | None = None
        if ratios_raw is not None:
            if not isinstance(ratios_raw, dict) or not ratios_raw:
                raise ValueError("expected_ratios must be a non-empty mapping when provided")
            expected_ratios = {}
            for arm_name, ratio in ratios_raw.items():
                value = float(ratio)
                if value < 0.0:
                    raise ValueError(f"Negative expected ratio for arm {arm_name}: {value}")
                expected_ratios[str(arm_name)] = value
        return cls(
            batch_id=batch_id,
            experiment_id=experiment_id,
            chunk_id=chunk_id,
            config_hash=config_hash,
            control_arm=control_arm,
            expected_ratios=expected_ratios,
            observations=observations,
        )


@dataclass(frozen=True)
class ChunkIngestReceipt:
    """Acknowledgement of one chunk ingestion (duplicate chunks are skipped)."""

    batch_id: str
    experiment_id: str
    chunk_id: str
    duplicate_chunk: bool
    ingested_events: int
    accumulated_events: int
    config_hash: str | None
    tracked_classes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "experiment_id": self.experiment_id,
            "chunk_id": self.chunk_id,
            "duplicate_chunk": self.duplicate_chunk,
            "ingested_events": self.ingested_events,
            "accumulated_events": self.accumulated_events,
            "config_hash": self.config_hash,
            "tracked_classes": list(self.tracked_classes),
        }


@dataclass(frozen=True)
class ScopedRollbackVoucher:
    """Content-addressed rollback voucher scoped to one equipment class.

    The signature material excludes wall-clock time, so any re-chunking or
    retry of the same batch evidence derives the identical voucher_id.
    """

    voucher_id: str
    batch_id: str
    experiment_id: str
    config_hash: str
    equipment_class: str
    fallback_control_arm: str
    trigger_codes: tuple[str, ...]
    control_rework_rate_7d: float
    treatment_rework_rate_7d: float
    chi_square_stat: float
    total_observations: int
    evidence_window_end: str | None
    issued_at_utc: str | None
    signature_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "batch_id": self.batch_id,
            "experiment_id": self.experiment_id,
            "config_hash": self.config_hash,
            "equipment_class": self.equipment_class,
            "fallback_control_arm": self.fallback_control_arm,
            "trigger_codes": list(self.trigger_codes),
            "control_rework_rate_7d": round(self.control_rework_rate_7d, 6),
            "treatment_rework_rate_7d": round(self.treatment_rework_rate_7d, 6),
            "chi_square_stat": round(self.chi_square_stat, 6),
            "total_observations": self.total_observations,
            "evidence_window_end": self.evidence_window_end,
            "issued_at_utc": self.issued_at_utc,
            "signature_sha256": self.signature_sha256,
        }


@dataclass(frozen=True)
class ClassBreakerDecision:
    """Per-equipment-class scoped breaker ruling for one finalized batch."""

    equipment_class: str
    state: str
    tripped: bool
    applied: bool
    adjudication_code: str
    reason_codes: tuple[str, ...]
    voucher_id: str | None
    total_observed: int
    control_rework_rate_7d: float
    treatment_rework_rate_7d: float
    chi_square_stat: float
    latency_status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "equipment_class": self.equipment_class,
            "state": self.state,
            "tripped": self.tripped,
            "applied": self.applied,
            "adjudication_code": self.adjudication_code,
            "reason_codes": list(self.reason_codes),
            "voucher_id": self.voucher_id,
            "total_observed": self.total_observed,
            "control_rework_rate_7d": round(self.control_rework_rate_7d, 6),
            "treatment_rework_rate_7d": round(self.treatment_rework_rate_7d, 6),
            "chi_square_stat": round(self.chi_square_stat, 6),
            "latency_status_code": self.latency_status_code,
        }


@dataclass(frozen=True)
class BatchGuardOutcome:
    """Idempotent outcome of finalizing one telemetry batch."""

    batch_id: str
    experiment_id: str
    config_hash: str
    quarantined: bool
    idempotent_replay: bool
    total_events: int
    chunks_ingested: int
    duplicate_chunks_skipped: int
    class_decisions: tuple[ClassBreakerDecision, ...]
    rolled_back_classes: tuple[str, ...]
    held_classes: tuple[str, ...]
    vouchers: tuple[ScopedRollbackVoucher, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "experiment_id": self.experiment_id,
            "config_hash": self.config_hash,
            "quarantined": self.quarantined,
            "idempotent_replay": self.idempotent_replay,
            "total_events": self.total_events,
            "chunks_ingested": self.chunks_ingested,
            "duplicate_chunks_skipped": self.duplicate_chunks_skipped,
            "class_decisions": [d.to_dict() for d in self.class_decisions],
            "rolled_back_classes": list(self.rolled_back_classes),
            "held_classes": list(self.held_classes),
            "vouchers": [v.to_dict() for v in self.vouchers],
        }
