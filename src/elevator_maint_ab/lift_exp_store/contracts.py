"""Data contracts for optimistic-locked experiment publish and rollback propagation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from elevator_maint_ab.maint_layer_grid.contracts import LayerRuleSpec


DEFAULT_STAGE_DAG: dict[str, list[str]] = {
    "lift_req_router": ["maint_layer_grid"],
    "maint_uplift_cal": ["maint_layer_grid"],
    "maint_srm_check": ["rework_breaker"],
    "maint_layer_grid": ["lift_ab_journal"],
    "rework_breaker": ["lift_ab_journal"],
    "lift_exp_store": ["maint_layer_grid", "rework_breaker", "lift_ab_journal"],
    "lift_ab_journal": [],
}


@dataclass(frozen=True)
class ExperimentPublishRequest:
    """Payload for publishing an experiment flight under optimistic version locking."""

    flight_id: str
    layer_id: str
    expected_version: int
    effective_start: str
    effective_end: str
    control_arm: str
    rules: tuple[LayerRuleSpec, ...]
    exp_key: str = "active_dispatch_grid"
    stage_dependencies: dict[str, list[str]] | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ExperimentPublishRequest:
        flight_id = str(raw.get("flight_id") or "").strip()
        layer_id = str(raw.get("layer_id") or "layer_dispatch_recall").strip()
        if not flight_id:
            raise ValueError("flight_id is required to publish experiment flight")
        if "expected_version" not in raw:
            raise ValueError("expected_version is required for optimistic locking")
        expected_version = int(raw["expected_version"])
        if expected_version < 0:
            raise ValueError("expected_version must be non-negative")
        effective_start = str(raw.get("effective_start") or "").strip()
        effective_end = str(raw.get("effective_end") or "").strip()
        if not effective_start or not effective_end:
            raise ValueError("effective_start and effective_end are required")
        control_arm = str(raw.get("control_arm") or "control_nearest_cert").strip()
        raw_rules = raw.get("rules")
        if not isinstance(raw_rules, list) or not raw_rules:
            raise ValueError("rules must be a non-empty list of LayerRuleSpec mappings")
        parsed_rules = tuple(
            LayerRuleSpec.from_dict(r, default_layer_id=layer_id) for r in raw_rules
        )
        stage_deps = raw.get("stage_dependencies")
        if stage_deps is not None and not isinstance(stage_deps, dict):
            raise ValueError("stage_dependencies must be an adjacency dictionary")
        return cls(
            flight_id=flight_id,
            layer_id=layer_id,
            expected_version=expected_version,
            effective_start=effective_start,
            effective_end=effective_end,
            control_arm=control_arm,
            rules=parsed_rules,
            exp_key=str(raw.get("exp_key") or "active_dispatch_grid"),
            stage_dependencies=stage_deps,
        )


@dataclass(frozen=True)
class ExperimentPublishReceipt:
    """Confirmation of optimistic-locked flight publish and cache invalidation."""

    exp_key: str
    flight_id: str
    layer_id: str
    version: int
    config_hash: str
    status: str
    control_arm: str
    effective_start: str
    effective_end: str
    overlap_flags: tuple[dict[str, str], ...]
    invalidated_modules: tuple[str, ...]
    stage_order: tuple[str, ...]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_key": self.exp_key,
            "flight_id": self.flight_id,
            "layer_id": self.layer_id,
            "version": self.version,
            "config_hash": self.config_hash,
            "status": self.status,
            "control_arm": self.control_arm,
            "effective_start": self.effective_start,
            "effective_end": self.effective_end,
            "overlap_flags": list(self.overlap_flags),
            "invalidated_modules": list(self.invalidated_modules),
            "stage_order": list(self.stage_order),
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class ExperimentRollbackRequest:
    """Payload for tripping experiment configuration back to control."""

    expected_version: int
    reason_code: str
    voucher_id: str
    fallback_arm: str | None = None
    exp_key: str = "active_dispatch_grid"

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ExperimentRollbackRequest:
        if "expected_version" not in raw:
            raise ValueError("expected_version is required for rollback")
        expected_version = int(raw["expected_version"])
        reason_code = str(raw.get("reason_code") or "MANUAL_REWORK_ROLLBACK").strip()
        voucher_id = str(raw.get("voucher_id") or "").strip()
        if not voucher_id:
            raise ValueError("voucher_id is required for rollback")
        fallback_arm = raw.get("fallback_arm")
        return cls(
            expected_version=expected_version,
            reason_code=reason_code,
            voucher_id=voucher_id,
            fallback_arm=str(fallback_arm).strip() if fallback_arm else None,
            exp_key=str(raw.get("exp_key") or "active_dispatch_grid"),
        )


@dataclass(frozen=True)
class ExperimentRollbackReceipt:
    """Confirmation of atomic rollback and downstream cache invalidation."""

    exp_key: str
    version: int
    previous_hash: str
    config_hash: str
    status: str
    control_arm: str
    reason_code: str
    voucher_id: str
    invalidated_modules: tuple[str, ...]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_key": self.exp_key,
            "version": self.version,
            "previous_hash": self.previous_hash,
            "config_hash": self.config_hash,
            "status": self.status,
            "control_arm": self.control_arm,
            "reason_code": self.reason_code,
            "voucher_id": self.voucher_id,
            "invalidated_modules": list(self.invalidated_modules),
            "updated_at": self.updated_at,
        }
