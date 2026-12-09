"""Data contracts for orthogonal experiment layers and priority arbitration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


TIER_PRIORITY: dict[str, int] = {
    "emergency_safety_hold": 400,
    "exclusive_zone": 300,
    "orthogonal_layer": 200,
    "control": 100,
}


@dataclass(frozen=True)
class LayerRuleSpec:
    """Single experiment allocation rule within an orthogonal or exclusive layer."""

    rule_id: str
    layer_id: str
    tier: str
    arm: str
    weight: float
    target_districts: tuple[str, ...]
    require_emergency: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any], default_layer_id: str = "layer_dispatch_recall") -> LayerRuleSpec:
        rule_id = str(raw.get("rule_id") or "").strip()
        if not rule_id:
            raise ValueError("rule_id is required in LayerRuleSpec")
        tier = str(raw.get("tier") or "orthogonal_layer").strip()
        if tier not in TIER_PRIORITY:
            raise ValueError(f"Unsupported layer tier {tier!r}; expected one of {sorted(TIER_PRIORITY)}")
        arm = str(raw.get("arm") or "").strip()
        if not arm:
            raise ValueError(f"arm is required for rule {rule_id}")
        weight = float(raw.get("weight", 0.0))
        if weight < 0.0:
            raise ValueError(f"Negative weight {weight} for rule {rule_id}")
        districts = tuple(str(d).strip().lower() for d in (raw.get("target_districts") or []))
        return cls(
            rule_id=rule_id,
            layer_id=str(raw.get("layer_id") or default_layer_id).strip(),
            tier=tier,
            arm=arm,
            weight=weight,
            target_districts=districts,
            require_emergency=bool(raw.get("require_emergency", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "layer_id": self.layer_id,
            "tier": self.tier,
            "arm": self.arm,
            "weight": self.weight,
            "target_districts": list(self.target_districts),
            "require_emergency": self.require_emergency,
        }


@dataclass(frozen=True)
class CompiledLayerGrid:
    """Compiled 1000-slot allocation map bound to a specific config_hash."""

    layer_id: str
    config_hash: str
    total_slots: int
    slot_counts: dict[str, int]
    slot_owners: tuple[str, ...]


@dataclass(frozen=True)
class ArbitrationConflict:
    """Suppressed candidate rule details recorded during priority arbitration."""

    suppressed_rule_id: str
    suppressed_layer_id: str
    suppressed_tier: str
    suppressed_arm: str
    suppression_reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "suppressed_rule_id": self.suppressed_rule_id,
            "suppressed_layer_id": self.suppressed_layer_id,
            "suppressed_tier": self.suppressed_tier,
            "suppressed_arm": self.suppressed_arm,
            "suppression_reason": self.suppression_reason,
        }


@dataclass(frozen=True)
class LayerArbitrationVerdict:
    """Final deterministic layered dispatch routing verdict and conflict log."""

    request_id: str
    config_hash: str
    winning_rule_id: str
    winning_layer_id: str
    winning_tier: str
    assigned_arm: str
    bucket_slot: int
    cache_hit: bool
    conflict_report: tuple[ArbitrationConflict, ...]
    reason_codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "config_hash": self.config_hash,
            "winning_rule_id": self.winning_rule_id,
            "winning_layer_id": self.winning_layer_id,
            "winning_tier": self.winning_tier,
            "assigned_arm": self.assigned_arm,
            "bucket_slot": self.bucket_slot,
            "cache_hit": self.cache_hit,
            "conflict_report": [c.to_dict() for c in self.conflict_report],
            "reason_codes": list(self.reason_codes),
        }
