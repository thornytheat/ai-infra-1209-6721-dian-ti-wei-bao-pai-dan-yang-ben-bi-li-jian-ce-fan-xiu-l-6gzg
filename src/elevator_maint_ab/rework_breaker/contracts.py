"""Data contracts for 7-day callback/rework circuit breaker and rollback vouchers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


VALID_BREAKER_STATES = frozenset({"CLOSED", "HALF_OPEN", "OPEN"})


@dataclass(frozen=True)
class BreakerPolicyConfig:
    """Threshold policy for automatic rework and SRM circuit breaking."""

    guard_policy_id: str
    cooldown_seconds: int = 900
    half_open_probe_quota: int = 5
    control_arm: str = "control_nearest_cert"
    trip_on_srm: bool = True
    trip_on_welford_spike: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BreakerPolicyConfig:
        return cls(
            guard_policy_id=str(raw.get("guard_policy_id", "rework_7d_guard_v1")),
            cooldown_seconds=int(raw.get("cooldown_seconds", 900)),
            half_open_probe_quota=int(raw.get("half_open_probe_quota", 5)),
            control_arm=str(raw.get("control_arm", "control_nearest_cert")),
            trip_on_srm=bool(raw.get("trip_on_srm", True)),
            trip_on_welford_spike=bool(raw.get("trip_on_welford_spike", False)),
        )


@dataclass(frozen=True)
class RollbackVoucher:
    """Signed rollback voucher emitted when circuit breaker trips to control."""

    voucher_id: str
    experiment_id: str
    config_hash: str
    fallback_control_arm: str
    trigger_codes: tuple[str, ...]
    treatment_rework_rate_7d: float
    control_rework_rate_7d: float
    chi_square_stat: float
    issued_at_utc: str
    signature_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "experiment_id": self.experiment_id,
            "config_hash": self.config_hash,
            "fallback_control_arm": self.fallback_control_arm,
            "trigger_codes": list(self.trigger_codes),
            "treatment_rework_rate_7d": round(self.treatment_rework_rate_7d, 6),
            "control_rework_rate_7d": round(self.control_rework_rate_7d, 6),
            "chi_square_stat": round(self.chi_square_stat, 6),
            "issued_at_utc": self.issued_at_utc,
            "signature_sha256": self.signature_sha256,
        }


@dataclass(frozen=True)
class BreakerSnapshot:
    """Current state machine snapshot bound to active config_hash."""

    experiment_id: str
    state: str
    config_hash: str
    consecutive_healthy_probes: int
    trip_count: int
    active_control_arm: str
    last_reason_codes: tuple[str, ...]
    cache_hit: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "state": self.state,
            "config_hash": self.config_hash,
            "consecutive_healthy_probes": self.consecutive_healthy_probes,
            "trip_count": self.trip_count,
            "active_control_arm": self.active_control_arm,
            "last_reason_codes": list(self.last_reason_codes),
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class BreakerDecision:
    """Result of evaluating SRM/rework guardrail report against the breaker FSM."""

    experiment_id: str
    previous_state: str
    current_state: str
    tripped: bool
    failover_to_control: bool
    assigned_fallback_arm: str | None
    reason_codes: tuple[str, ...]
    voucher: RollbackVoucher | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "previous_state": self.previous_state,
            "current_state": self.current_state,
            "tripped": self.tripped,
            "failover_to_control": self.failover_to_control,
            "assigned_fallback_arm": self.assigned_fallback_arm,
            "reason_codes": list(self.reason_codes),
            "voucher": self.voucher.to_dict() if self.voucher else None,
        }
