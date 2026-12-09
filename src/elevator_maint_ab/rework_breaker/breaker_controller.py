"""Finite-state circuit breaker controller for 7-day elevator rework spikes."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from elevator_maint_ab.maint_srm_check.contracts import SrmEvaluationReport

from .contracts import (
    BreakerDecision,
    BreakerPolicyConfig,
    BreakerSnapshot,
    RollbackVoucher,
)


def sign_rollback_voucher(
    experiment_id: str,
    config_hash: str,
    fallback_arm: str,
    trigger_codes: tuple[str, ...],
    report: SrmEvaluationReport,
    issued_at: str,
) -> RollbackVoucher:
    """Create a deterministic SHA-256 signed rollback voucher."""
    material = json.dumps(
        {
            "experiment_id": experiment_id,
            "config_hash": config_hash,
            "fallback_arm": fallback_arm,
            "trigger_codes": list(trigger_codes),
            "treatment_rework_rate_7d": round(report.treatment_rework_rate_7d, 6),
            "chi_square_stat": round(report.chi_square_stat, 6),
            "issued_at": issued_at,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    sig = hashlib.sha256(material).hexdigest()
    voucher_id = f"RBV-{sig[:12].upper()}"
    return RollbackVoucher(
        voucher_id=voucher_id,
        experiment_id=experiment_id,
        config_hash=config_hash,
        fallback_control_arm=fallback_arm,
        trigger_codes=trigger_codes,
        treatment_rework_rate_7d=report.treatment_rework_rate_7d,
        control_rework_rate_7d=report.control_rework_rate_7d,
        chi_square_stat=report.chi_square_stat,
        issued_at_utc=issued_at,
        signature_sha256=sig,
    )


class ReworkBreakerFSM:
    """Manages CLOSED / HALF_OPEN / OPEN transitions per experiment."""

    def __init__(self, policy: BreakerPolicyConfig) -> None:
        self.policy = policy
        self._states: dict[str, dict[str, object]] = {}

    def _ensure_entry(self, experiment_id: str, config_hash: str) -> dict[str, object]:
        entry = self._states.get(experiment_id)
        if entry is None:
            entry = {
                "state": "CLOSED",
                "config_hash": config_hash,
                "healthy_probes": 0,
                "trip_count": 0,
                "last_reasons": ("BREAKER_INITIALIZED",),
            }
            self._states[experiment_id] = entry
        return entry

    def get_snapshot(self, experiment_id: str, config_hash: str, cache_hit: bool) -> BreakerSnapshot:
        entry = self._ensure_entry(experiment_id, config_hash)
        return BreakerSnapshot(
            experiment_id=experiment_id,
            state=str(entry["state"]),
            config_hash=config_hash,
            consecutive_healthy_probes=int(entry["healthy_probes"]),
            trip_count=int(entry["trip_count"]),
            active_control_arm=self.policy.control_arm,
            last_reason_codes=tuple(entry["last_reasons"]),
            cache_hit=cache_hit,
        )

    def transition_half_open(self, experiment_id: str, config_hash: str) -> BreakerSnapshot:
        entry = self._ensure_entry(experiment_id, config_hash)
        if entry["state"] == "OPEN":
            entry["state"] = "HALF_OPEN"
            entry["healthy_probes"] = 0
            entry["last_reasons"] = ("COOLDOWN_PROBE_STARTED",)
        return self.get_snapshot(experiment_id, config_hash, cache_hit=False)

    def reset_closed(self, experiment_id: str, config_hash: str) -> BreakerSnapshot:
        self._states[experiment_id] = {
            "state": "CLOSED",
            "config_hash": config_hash,
            "healthy_probes": 0,
            "trip_count": 0,
            "last_reasons": ("CONFIG_VERSION_RESET",),
        }
        return self.get_snapshot(experiment_id, config_hash, cache_hit=False)

    def evaluate_report(
        self,
        report: SrmEvaluationReport,
        config_hash: str,
        issued_at_utc: str | None = None,
    ) -> BreakerDecision:
        entry = self._ensure_entry(report.experiment_id, config_hash)
        prev_state = str(entry["state"])

        triggers: list[str] = []
        if report.rework_spike_detected:
            triggers.extend(
                c for c in report.alert_codes if c in {"REWORK_RATE_SPIKE", "REWORK_UPLIFT_EXCEEDED"}
            )
            if not triggers:
                triggers.append("REWORK_RATE_SPIKE")
        if self.policy.trip_on_srm and report.srm_detected:
            triggers.append("SRM_CHI_SQUARE_ALERT")
        if self.policy.trip_on_welford_spike and report.welford_stats.spike_detected:
            triggers.append("WELFORD_LATENCY_SPIKE")

        if triggers:
            entry["state"] = "OPEN"
            entry["healthy_probes"] = 0
            entry["trip_count"] = int(entry["trip_count"]) + 1
            entry["config_hash"] = config_hash
            entry["last_reasons"] = tuple(triggers)
            ts = issued_at_utc or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            voucher = sign_rollback_voucher(
                experiment_id=report.experiment_id,
                config_hash=config_hash,
                fallback_arm=self.policy.control_arm,
                trigger_codes=tuple(triggers),
                report=report,
                issued_at=ts,
            )
            return BreakerDecision(
                experiment_id=report.experiment_id,
                previous_state=prev_state,
                current_state="OPEN",
                tripped=True,
                failover_to_control=True,
                assigned_fallback_arm=self.policy.control_arm,
                reason_codes=tuple(triggers),
                voucher=voucher,
            )

        # No trip trigger: handle EMPTY_TRAFFIC safely without corrupting probe count.
        if report.srm_status_code == "EMPTY_TRAFFIC":
            reason = ("EMPTY_TRAFFIC_NO_OP",)
            entry["last_reasons"] = reason
            return BreakerDecision(
                experiment_id=report.experiment_id,
                previous_state=prev_state,
                current_state=prev_state,
                tripped=False,
                failover_to_control=(prev_state == "OPEN"),
                assigned_fallback_arm=self.policy.control_arm if prev_state == "OPEN" else None,
                reason_codes=reason,
                voucher=None,
            )

        if prev_state == "HALF_OPEN":
            probes = int(entry["healthy_probes"]) + 1
            entry["healthy_probes"] = probes
            if probes >= self.policy.half_open_probe_quota:
                entry["state"] = "CLOSED"
                entry["last_reasons"] = ("HALF_OPEN_RECOVERED_TO_CLOSED",)
            else:
                entry["last_reasons"] = ("HALF_OPEN_PROBE_PASSED",)
        elif prev_state == "OPEN":
            entry["last_reasons"] = ("BREAKER_HELD_OPEN",)
        else:
            entry["last_reasons"] = ("BREAKER_CLOSED_HEALTHY",)

        cur_state = str(entry["state"])
        return BreakerDecision(
            experiment_id=report.experiment_id,
            previous_state=prev_state,
            current_state=cur_state,
            tripped=False,
            failover_to_control=(cur_state == "OPEN"),
            assigned_fallback_arm=self.policy.control_arm if cur_state == "OPEN" else None,
            reason_codes=tuple(entry["last_reasons"]),
            voucher=None,
        )
