"""Thread-safe service facade for streaming scoped rework guard evaluation.

Ingestion contract:

- ``ingest_chunk`` accepts observations in any order and any chunking; chunk
  dedup keys make retries of the same chunk a no-op, and all per-class
  accumulators are exact integer moments, so the finalized breaker conclusion
  is bit-identical to evaluating the whole batch at once (split invariance).
- ``finalize_batch`` is idempotent per ``(experiment_id, batch_id)``: retries
  return the cached outcome with ``idempotent_replay=True`` and never re-issue
  rollback vouchers. Voucher ids are content-addressed, so even a cold
  recompute converges to the same id.
- A batch whose ``config_hash`` is stale relative to the active registry hash
  is quarantined: adjudicated for audit, but it mutates no live scope and
  issues no voucher, so an old batch can never roll back a new strategy.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any

from elevator_maint_ab.core import ConfigCacheRegistry, LiftStoreError, canonical_json

from .contracts import (
    BatchGuardOutcome,
    ChunkIngestReceipt,
    StreamChunkEnvelope,
    StreamGuardPolicy,
)
from .moment_aggregator import BatchEvidenceAccumulator
from .scoped_breaker import ScopedBreakerEngine


def _derive_chunk_id(envelope: StreamChunkEnvelope) -> str:
    """Derive a deterministic chunk id from explicit id or observation content."""
    if envelope.chunk_id:
        return envelope.chunk_id
    material = canonical_json(
        {
            "batch_id": envelope.batch_id,
            "experiment_id": envelope.experiment_id,
            "observations": [
                {
                    "equipment_class": obs.equipment_class,
                    "arm": obs.arm,
                    "reworked_7d": obs.reworked_7d,
                    "latency_ms": obs.latency_ms,
                    "observed_at": obs.observed_at,
                }
                for obs in envelope.observations
            ],
        }
    )
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"chunk-auto-{digest[:12]}"


class ReworkStreamGuardService:
    """Streaming scoped rework breaker with split-invariant, idempotent finalize."""

    def __init__(
        self,
        policy: StreamGuardPolicy,
        cache_registry: ConfigCacheRegistry | None = None,
    ) -> None:
        self.policy = policy
        self.cache_registry = cache_registry or ConfigCacheRegistry()
        self._engine = ScopedBreakerEngine(policy)
        self._pending: dict[tuple[str, str], BatchEvidenceAccumulator] = {}
        self._finalized: dict[tuple[str, str], BatchGuardOutcome] = {}
        self._finalized_order: deque[tuple[str, str]] = deque()
        self._lock = threading.RLock()

    @classmethod
    def from_policy_file(
        cls,
        policy_path: str | Path,
        cache_registry: ConfigCacheRegistry | None = None,
    ) -> ReworkStreamGuardService:
        raw = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        return cls(
            policy=StreamGuardPolicy.from_dict(raw),
            cache_registry=cache_registry,
        )

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------
    def ingest_chunk(self, raw_payload: dict[str, Any]) -> ChunkIngestReceipt:
        envelope = StreamChunkEnvelope.from_dict(raw_payload)
        chunk_id = _derive_chunk_id(envelope)
        with self._lock:
            key = (envelope.experiment_id, envelope.batch_id)
            if key in self._finalized:
                raise LiftStoreError(
                    "BATCH_ALREADY_FINALIZED",
                    f"Batch {envelope.batch_id!r} for experiment {envelope.experiment_id!r} "
                    "is already finalized; late chunks are rejected to keep conclusions stable",
                    {"batch_id": envelope.batch_id, "experiment_id": envelope.experiment_id},
                )
            batch = self._pending.get(key)
            if batch is None:
                batch = BatchEvidenceAccumulator(
                    experiment_id=envelope.experiment_id,
                    batch_id=envelope.batch_id,
                    latency_scale=self.policy.latency_scale,
                )
                self._pending[key] = batch

            if chunk_id in batch.seen_chunks:
                batch.duplicate_chunks += 1
                return ChunkIngestReceipt(
                    batch_id=envelope.batch_id,
                    experiment_id=envelope.experiment_id,
                    chunk_id=chunk_id,
                    duplicate_chunk=True,
                    ingested_events=0,
                    accumulated_events=batch.total_events,
                    config_hash=batch.config_hash,
                    tracked_classes=tuple(sorted(batch.classes.keys())),
                )
            batch.seen_chunks.add(chunk_id)

            if envelope.config_hash is not None:
                if batch.config_hash is not None and batch.config_hash != envelope.config_hash:
                    raise LiftStoreError(
                        "CONFIG_HASH_MISMATCH_WITHIN_BATCH",
                        f"Chunk {chunk_id} carries config_hash {envelope.config_hash!r} but batch "
                        f"{envelope.batch_id!r} is bound to {batch.config_hash!r}",
                        {"batch_id": envelope.batch_id, "chunk_id": chunk_id},
                    )
                batch.config_hash = envelope.config_hash
            if envelope.control_arm is not None:
                if batch.control_arm is not None and batch.control_arm != envelope.control_arm:
                    raise LiftStoreError(
                        "CONTROL_ARM_MISMATCH_WITHIN_BATCH",
                        f"Chunk {chunk_id} carries control_arm {envelope.control_arm!r} but batch "
                        f"{envelope.batch_id!r} is bound to {batch.control_arm!r}",
                        {"batch_id": envelope.batch_id, "chunk_id": chunk_id},
                    )
                batch.control_arm = envelope.control_arm
            if envelope.expected_ratios is not None:
                if (
                    batch.expected_ratios is not None
                    and canonical_json(batch.expected_ratios) != canonical_json(envelope.expected_ratios)
                ):
                    raise LiftStoreError(
                        "EXPECTED_RATIOS_MISMATCH_WITHIN_BATCH",
                        f"Chunk {chunk_id} carries conflicting expected_ratios for batch "
                        f"{envelope.batch_id!r}",
                        {"batch_id": envelope.batch_id, "chunk_id": chunk_id},
                    )
                batch.expected_ratios = dict(envelope.expected_ratios)

            for obs in envelope.observations:
                batch.class_accumulator(obs.equipment_class).update(
                    arm=obs.arm,
                    reworked_7d=obs.reworked_7d,
                    latency_ms=obs.latency_ms,
                    observed_at=obs.observed_at,
                )
            batch.total_events += len(envelope.observations)
            return ChunkIngestReceipt(
                batch_id=envelope.batch_id,
                experiment_id=envelope.experiment_id,
                chunk_id=chunk_id,
                duplicate_chunk=False,
                ingested_events=len(envelope.observations),
                accumulated_events=batch.total_events,
                config_hash=batch.config_hash,
                tracked_classes=tuple(sorted(batch.classes.keys())),
            )

    # ------------------------------------------------------------------
    # Finalization
    # ------------------------------------------------------------------
    def finalize_batch(self, raw_payload: dict[str, Any]) -> BatchGuardOutcome:
        if not isinstance(raw_payload, dict):
            raise ValueError("finalize payload must be a JSON object")
        batch_id = str(raw_payload.get("batch_id") or "").strip()
        experiment_id = str(raw_payload.get("experiment_id") or "").strip()
        if not batch_id or not experiment_id:
            raise ValueError("batch_id and experiment_id are required to finalize a stream batch")
        payload_hash_raw = raw_payload.get("config_hash")
        payload_hash = str(payload_hash_raw).strip() if payload_hash_raw is not None else None
        payload_ratios_raw = raw_payload.get("expected_ratios")
        payload_ratios: dict[str, float] | None = None
        if payload_ratios_raw is not None:
            if not isinstance(payload_ratios_raw, dict) or not payload_ratios_raw:
                raise ValueError("expected_ratios must be a non-empty mapping when provided")
            payload_ratios = {str(k): float(v) for k, v in payload_ratios_raw.items()}

        with self._lock:
            key = (experiment_id, batch_id)
            cached = self._finalized.get(key)
            if cached is not None:
                return replace(cached, vouchers=(), idempotent_replay=True)

            batch = self._pending.pop(key, None)
            if batch is None:
                raise LiftStoreError(
                    "BATCH_NOT_FOUND",
                    f"No pending stream batch {batch_id!r} for experiment {experiment_id!r}",
                    {"batch_id": batch_id, "experiment_id": experiment_id},
                )

            if payload_hash is not None and batch.config_hash is not None and payload_hash != batch.config_hash:
                raise LiftStoreError(
                    "CONFIG_HASH_MISMATCH_WITHIN_BATCH",
                    f"Finalize config_hash {payload_hash!r} conflicts with batch-bound "
                    f"{batch.config_hash!r}",
                    {"batch_id": batch_id},
                )
            effective_hash = payload_hash or batch.config_hash or self.cache_registry.active_hash
            active_hash = self.cache_registry.active_hash
            quarantined = effective_hash != active_hash

            control_arm = batch.control_arm or self.policy.control_arm
            decisions = []
            vouchers = []
            rolled_back: list[str] = []
            held: list[str] = []
            for equipment_class in sorted(batch.classes.keys()):
                evidence = batch.classes[equipment_class]
                expected_ratios = (
                    payload_ratios
                    or batch.expected_ratios
                    or {arm: 1.0 for arm in sorted(evidence.arm_counts.keys())}
                )
                decision, voucher = self._engine.evaluate_class(
                    batch_id=batch_id,
                    experiment_id=experiment_id,
                    config_hash=effective_hash,
                    equipment_class=equipment_class,
                    evidence=evidence,
                    expected_ratios=expected_ratios,
                    control_arm=control_arm,
                    quarantined=quarantined,
                )
                decisions.append(decision)
                if voucher is not None:
                    vouchers.append(voucher)
                if decision.state == "OPEN":
                    rolled_back.append(equipment_class)
                else:
                    held.append(equipment_class)

            outcome = BatchGuardOutcome(
                batch_id=batch_id,
                experiment_id=experiment_id,
                config_hash=effective_hash,
                quarantined=quarantined,
                idempotent_replay=False,
                total_events=batch.total_events,
                chunks_ingested=len(batch.seen_chunks),
                duplicate_chunks_skipped=batch.duplicate_chunks,
                class_decisions=tuple(decisions),
                rolled_back_classes=tuple(rolled_back),
                held_classes=tuple(held),
                vouchers=tuple(vouchers),
            )
            self._finalized[key] = outcome
            self._finalized_order.append(key)
            while len(self._finalized_order) > self.policy.max_retained_batches:
                evicted = self._finalized_order.popleft()
                self._finalized.pop(evicted, None)
            return outcome

    # ------------------------------------------------------------------
    # Dispatch-time scoped queries
    # ------------------------------------------------------------------
    def is_scope_open(self, experiment_id: str, config_hash: str, equipment_class: str) -> bool:
        """True when the (experiment, config_hash, class) scope is rolled back.

        Dispatch only queries the currently active config_hash, so evaluations
        of superseded versions can never force the new strategy to control.
        """
        with self._lock:
            return self._engine.is_scope_open(experiment_id, config_hash, equipment_class)

    def get_scope_snapshot(
        self,
        experiment_id: str,
        config_hash: str,
        equipment_class: str,
    ) -> dict[str, Any]:
        with self._lock:
            return self._engine.scope_snapshot(experiment_id, config_hash, equipment_class)

    def state_stats(self) -> dict[str, Any]:
        """Bounded-memory introspection: counts only, never observation payloads."""
        with self._lock:
            return {
                "pending_batches": len(self._pending),
                "finalized_batches": len(self._finalized),
                "tracked_scopes": len(self._engine._scopes),
                "pending_events": {
                    f"{exp}/{bid}": batch.total_events
                    for (exp, bid), batch in sorted(self._pending.items())
                },
                "pending_classes": {
                    f"{exp}/{bid}": sorted(batch.classes.keys())
                    for (exp, bid), batch in sorted(self._pending.items())
                },
            }
