"""Scoped breaker FSM and deterministic partial-evidence adjudicator.

Breaker scopes are keyed ``(experiment_id, config_hash, equipment_class)``:

- A batch whose ``config_hash`` differs from the currently active hash is
  quarantined: its evidence is adjudicated for audit but never mutates live
  scopes, so a stale batch can never roll back a freshly published strategy.
- Dispatch only ever consults scopes under the active ``config_hash``, so
  old-version evaluations cannot force the new strategy's dispatches to control.
- Re-applying a breach to an already-OPEN scope is a no-op (no duplicate
  voucher, no extra trip count), which makes batch retries idempotent even
  beyond the in-memory batch ledger.
- Classes with insufficient evidence are deterministically held in their
  current state by the system arbiter instead of blocking on full reporting
  or disabling an entire district.
"""

from __future__ import annotations

import hashlib

from elevator_maint_ab.core import canonical_json
from elevator_maint_ab.maint_srm_check.chi_welford import compute_chi_square_srm

from .contracts import (
    ADJUDICATED_HOLD_HEALTHY,
    ADJUDICATED_HOLD_INSUFFICIENT_EVIDENCE,
    ADJUDICATED_ROLLBACK_SCOPE,
    ALREADY_OPEN_NO_DUPLICATE_VOUCHER,
    STALE_CONFIG_BATCH_QUARANTINED,
    ClassBreakerDecision,
    ScopedRollbackVoucher,
    StreamGuardPolicy,
)
from .moment_aggregator import ClassEvidenceAccumulator


class _ScopeState:
    __slots__ = ("state", "trip_count", "voucher_id", "last_reason_codes")

    def __init__(self) -> None:
        self.state = "CLOSED"
        self.trip_count = 0
        self.voucher_id: str | None = None
        self.last_reason_codes: tuple[str, ...] = ("SCOPE_INITIALIZED",)


def sign_scoped_voucher(
    *,
    batch_id: str,
    experiment_id: str,
    config_hash: str,
    equipment_class: str,
    fallback_control_arm: str,
    trigger_codes: tuple[str, ...],
    control_rework_rate_7d: float,
    treatment_rework_rate_7d: float,
    chi_square_stat: float,
    total_observations: int,
    evidence_window_end: str | None,
) -> ScopedRollbackVoucher:
    """Derive a deterministic content-addressed scoped rollback voucher.

    The signature material contains only batch evidence (no wall clock), so
    any re-chunking or retry of the same batch yields the identical voucher id.
    """
    material = canonical_json(
        {
            "batch_id": batch_id,
            "experiment_id": experiment_id,
            "config_hash": config_hash,
            "equipment_class": equipment_class,
            "fallback_control_arm": fallback_control_arm,
            "trigger_codes": sorted(trigger_codes),
            "control_rework_rate_7d": round(control_rework_rate_7d, 6),
            "treatment_rework_rate_7d": round(treatment_rework_rate_7d, 6),
            "chi_square_stat": round(chi_square_stat, 6),
            "total_observations": total_observations,
            "evidence_window_end": evidence_window_end or "NA",
        }
    )
    signature = hashlib.sha256(material.encode("utf-8")).hexdigest()
    voucher_id = f"RBV-SCOPED-{signature[:12].upper()}"
    return ScopedRollbackVoucher(
        voucher_id=voucher_id,
        batch_id=batch_id,
        experiment_id=experiment_id,
        config_hash=config_hash,
        equipment_class=equipment_class,
        fallback_control_arm=fallback_control_arm,
        trigger_codes=tuple(sorted(trigger_codes)),
        control_rework_rate_7d=control_rework_rate_7d,
        treatment_rework_rate_7d=treatment_rework_rate_7d,
        chi_square_stat=chi_square_stat,
        total_observations=total_observations,
        evidence_window_end=evidence_window_end,
        issued_at_utc=evidence_window_end,
        signature_sha256=signature,
    )


class ScopedBreakerEngine:
    """Evaluates merged class evidence and mutates scoped breaker state."""

    def __init__(self, policy: StreamGuardPolicy) -> None:
        self.policy = policy
        self._scopes: dict[tuple[str, str, str], _ScopeState] = {}

    def is_scope_open(self, experiment_id: str, config_hash: str, equipment_class: str) -> bool:
        scope = self._scopes.get((experiment_id, config_hash, equipment_class))
        return scope is not None and scope.state == "OPEN"

    def scope_snapshot(
        self,
        experiment_id: str,
        config_hash: str,
        equipment_class: str,
    ) -> dict[str, object]:
        scope = self._scopes.get((experiment_id, config_hash, equipment_class))
        if scope is None:
            return {
                "experiment_id": experiment_id,
                "config_hash": config_hash,
                "equipment_class": equipment_class,
                "state": "CLOSED",
                "trip_count": 0,
                "voucher_id": None,
                "last_reason_codes": ["SCOPE_INITIALIZED"],
            }
        return {
            "experiment_id": experiment_id,
            "config_hash": config_hash,
            "equipment_class": equipment_class,
            "state": scope.state,
            "trip_count": scope.trip_count,
            "voucher_id": scope.voucher_id,
            "last_reason_codes": list(scope.last_reason_codes),
        }

    def _compute_class_metrics(
        self,
        *,
        evidence: ClassEvidenceAccumulator,
        expected_ratios: dict[str, float],
        control_arm: str,
        latency_stats: object,
    ) -> dict[str, object]:
        """Fold merged class evidence into alert/trigger codes (pure function of evidence)."""
        policy = self.policy
        (
            _total,
            chi_sq,
            _df,
            _crit,
            srm_hit,
            _srm_status,
            zero_buckets,
        ) = compute_chi_square_srm(
            expected_ratios=expected_ratios,
            observed_counts=dict(evidence.arm_counts),
            critical_1df=policy.critical_1df,
            critical_multidf=policy.critical_multidf,
        )

        control_count = evidence.arm_counts.get(control_arm, 0)
        control_rate = (
            evidence.arm_reworks.get(control_arm, 0) / control_count if control_count > 0 else 0.0
        )
        treatment_rates = [
            evidence.arm_reworks.get(arm, 0) / count
            for arm, count in sorted(evidence.arm_counts.items())
            if arm != control_arm and count > 0
        ]
        treatment_rate = max(treatment_rates) if treatment_rates else 0.0
        uplift_delta = treatment_rate - control_rate
        rate_breach = bool(treatment_rates) and treatment_rate > policy.max_rework_rate
        uplift_breach = bool(treatment_rates) and uplift_delta > policy.max_uplift_delta

        alert_codes: list[str] = []
        if zero_buckets:
            alert_codes.append("ZERO_EXPECTED_BUCKET_TRAFFIC")
        if srm_hit:
            alert_codes.append("SRM_CHI_SQUARE_ALERT")
        if rate_breach:
            alert_codes.append("REWORK_RATE_SPIKE")
        if uplift_breach:
            alert_codes.append("REWORK_UPLIFT_EXCEEDED")
        if latency_stats.spike_detected:
            alert_codes.append("WELFORD_LATENCY_SPIKE")
        if not alert_codes:
            alert_codes.append("GUARD_HEALTHY")

        triggers: list[str] = []
        if rate_breach:
            triggers.append("REWORK_RATE_SPIKE")
        if uplift_breach:
            triggers.append("REWORK_UPLIFT_EXCEEDED")
        if policy.trip_on_srm and srm_hit:
            triggers.append("SRM_CHI_SQUARE_ALERT")
        if policy.trip_on_welford_spike and latency_stats.spike_detected:
            triggers.append("WELFORD_LATENCY_SPIKE")

        return {
            "chi_sq": chi_sq,
            "control_rate": control_rate,
            "treatment_rate": treatment_rate,
            "alert_codes": alert_codes,
            "triggers": triggers,
        }

    def evaluate_class(
        self,
        *,
        batch_id: str,
        experiment_id: str,
        config_hash: str,
        equipment_class: str,
        evidence: ClassEvidenceAccumulator,
        expected_ratios: dict[str, float],
        control_arm: str,
        quarantined: bool,
    ) -> tuple[ClassBreakerDecision, ScopedRollbackVoucher | None]:
        """Adjudicate one equipment class from its merged batch evidence."""
        policy = self.policy
        total_obs = evidence.event_count

        latency_stats = evidence.latency.summarize(
            variance_eps=policy.variance_eps,
            min_samples=policy.welford_min_samples,
            z_threshold=policy.welford_z_threshold,
        )

        sufficient = total_obs >= policy.min_class_samples
        metrics = (
            self._compute_class_metrics(
                evidence=evidence,
                expected_ratios=expected_ratios,
                control_arm=control_arm,
                latency_stats=latency_stats,
            )
            if sufficient
            else None
        )

        if quarantined:
            # Stale batch: adjudicated for audit only; never mutates live scopes.
            return (
                ClassBreakerDecision(
                    equipment_class=equipment_class,
                    state="CLOSED",
                    tripped=bool(metrics["triggers"]) if metrics else False,
                    applied=False,
                    adjudication_code=STALE_CONFIG_BATCH_QUARANTINED,
                    reason_codes=tuple(metrics["alert_codes"]) if metrics else ("INSUFFICIENT_CLASS_EVIDENCE",),
                    voucher_id=None,
                    total_observed=total_obs,
                    control_rework_rate_7d=metrics["control_rate"] if metrics else 0.0,
                    treatment_rework_rate_7d=metrics["treatment_rate"] if metrics else 0.0,
                    chi_square_stat=metrics["chi_sq"] if metrics else 0.0,
                    latency_status_code=latency_stats.status_code,
                ),
                None,
            )

        if not sufficient:
            return (
                ClassBreakerDecision(
                    equipment_class=equipment_class,
                    state=self.scope_snapshot(experiment_id, config_hash, equipment_class)["state"],
                    tripped=False,
                    applied=False,
                    adjudication_code=ADJUDICATED_HOLD_INSUFFICIENT_EVIDENCE,
                    reason_codes=("INSUFFICIENT_CLASS_EVIDENCE",),
                    voucher_id=None,
                    total_observed=total_obs,
                    control_rework_rate_7d=0.0,
                    treatment_rework_rate_7d=0.0,
                    chi_square_stat=0.0,
                    latency_status_code=latency_stats.status_code,
                ),
                None,
            )

        assert metrics is not None  # sufficient evidence implies metrics computed
        chi_sq = metrics["chi_sq"]
        control_rate = metrics["control_rate"]
        treatment_rate = metrics["treatment_rate"]
        alert_codes = metrics["alert_codes"]
        triggers = metrics["triggers"]

        if not triggers:
            return (
                ClassBreakerDecision(
                    equipment_class=equipment_class,
                    state="CLOSED",
                    tripped=False,
                    applied=False,
                    adjudication_code=ADJUDICATED_HOLD_HEALTHY,
                    reason_codes=tuple(alert_codes),
                    voucher_id=None,
                    total_observed=total_obs,
                    control_rework_rate_7d=control_rate,
                    treatment_rework_rate_7d=treatment_rate,
                    chi_square_stat=chi_sq,
                    latency_status_code=latency_stats.status_code,
                ),
                None,
            )

        scope_key = (experiment_id, config_hash, equipment_class)
        scope = self._scopes.get(scope_key)
        if scope is None:
            scope = _ScopeState()
            self._scopes[scope_key] = scope

        if scope.state == "OPEN":
            return (
                ClassBreakerDecision(
                    equipment_class=equipment_class,
                    state="OPEN",
                    tripped=True,
                    applied=False,
                    adjudication_code=ALREADY_OPEN_NO_DUPLICATE_VOUCHER,
                    reason_codes=tuple(alert_codes),
                    voucher_id=scope.voucher_id,
                    total_observed=total_obs,
                    control_rework_rate_7d=control_rate,
                    treatment_rework_rate_7d=treatment_rate,
                    chi_square_stat=chi_sq,
                    latency_status_code=latency_stats.status_code,
                ),
                None,
            )

        scope.state = "OPEN"
        scope.trip_count += 1
        scope.last_reason_codes = tuple(triggers)
        voucher = sign_scoped_voucher(
            batch_id=batch_id,
            experiment_id=experiment_id,
            config_hash=config_hash,
            equipment_class=equipment_class,
            fallback_control_arm=control_arm,
            trigger_codes=tuple(triggers),
            control_rework_rate_7d=control_rate,
            treatment_rework_rate_7d=treatment_rate,
            chi_square_stat=chi_sq,
            total_observations=total_obs,
            evidence_window_end=evidence.max_observed_at,
        )
        scope.voucher_id = voucher.voucher_id
        return (
            ClassBreakerDecision(
                equipment_class=equipment_class,
                state="OPEN",
                tripped=True,
                applied=True,
                adjudication_code=ADJUDICATED_ROLLBACK_SCOPE,
                reason_codes=tuple(alert_codes),
                voucher_id=voucher.voucher_id,
                total_observed=total_obs,
                control_rework_rate_7d=control_rate,
                treatment_rework_rate_7d=treatment_rate,
                chi_square_stat=chi_sq,
                latency_status_code=latency_stats.status_code,
            ),
            voucher,
        )
