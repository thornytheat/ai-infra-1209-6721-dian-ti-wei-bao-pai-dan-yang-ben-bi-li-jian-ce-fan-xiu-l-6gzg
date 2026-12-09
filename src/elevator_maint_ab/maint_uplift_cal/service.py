"""Service facade for dispatch logit calibration, Helmholtz OOD, and IPS uplift."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from .contracts import (
    BinaryMetricsReport,
    CalibratedScoreResult,
    CalibrationFitResult,
    IpsUpliftEstimate,
)
from .uplift_calibrator import (
    decimal_softmax_oracle,
    estimate_ips_uplift,
    evaluate_binary_rework_metrics,
    fit_temperature_scaling,
    score_and_check_ood,
    stable_logsumexp,
)


class MaintUpliftCalService:
    """Service coordinating calibrated dispatch scoring, OOD rejection, and uplift estimation."""

    def __init__(
        self,
        default_temperature: float = 1.45,
        min_propensity_clip: float = 0.05,
        helmholtz_threshold: float = -3.0,
        ece_num_bins: int = 10,
    ) -> None:
        self.default_temperature = default_temperature
        self.min_propensity_clip = min_propensity_clip
        self.helmholtz_threshold = helmholtz_threshold
        self.ece_num_bins = ece_num_bins

    @classmethod
    def from_policy_file(cls, policy_path: str | Path) -> MaintUpliftCalService:
        raw = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        cal = raw.get("calibration") or {}
        return cls(
            default_temperature=float(cal.get("default_temperature", 1.45)),
            min_propensity_clip=float(cal.get("min_propensity_clip", 0.05)),
            helmholtz_threshold=float(cal.get("helmholtz_energy_threshold", -3.0)),
            ece_num_bins=int(cal.get("ece_num_bins", 10)),
        )

    def calibrate_logits(
        self,
        logits: Sequence[float],
        temperature_override: float | None = None,
        helmholtz_threshold_override: float | None = None,
    ) -> CalibratedScoreResult:
        return score_and_check_ood(
            logits=logits,
            temperature=(
                temperature_override
                if temperature_override is not None
                else self.default_temperature
            ),
            helmholtz_threshold=(
                helmholtz_threshold_override
                if helmholtz_threshold_override is not None
                else self.helmholtz_threshold
            ),
        )

    def fit_temperature(
        self,
        logits_batch: Sequence[Sequence[float]],
        labels: Sequence[int],
    ) -> CalibrationFitResult:
        return fit_temperature_scaling(
            logits_batch=logits_batch,
            labels=labels,
            num_bins=self.ece_num_bins,
        )

    def estimate_uplift(
        self,
        outcomes: Sequence[float],
        treatments: Sequence[int],
        propensities: Sequence[float],
    ) -> IpsUpliftEstimate:
        return estimate_ips_uplift(
            outcomes=outcomes,
            treatments=treatments,
            propensities=propensities,
            min_propensity=self.min_propensity_clip,
        )

    def evaluate_binary_batch(
        self,
        y_true: Sequence[int],
        y_prob: Sequence[float],
        threshold: float = 0.5,
    ) -> BinaryMetricsReport:
        return evaluate_binary_rework_metrics(y_true=y_true, y_prob=y_prob, threshold=threshold)

    def verify_against_decimal_oracle(
        self,
        logits: Sequence[float],
        temperature: float | None = None,
    ) -> dict[str, Any]:
        temp = temperature if temperature is not None else self.default_temperature
        result = self.calibrate_logits(logits, temperature_override=temp)
        oracle = decimal_softmax_oracle(logits, temperature=temp)
        max_abs_err = max(
            abs(p - float(o)) for p, o in zip(result.probabilities, oracle)
        )
        return {
            "logsumexp": stable_logsumexp([float(v) / temp for v in logits]),
            "max_abs_error_vs_decimal": max_abs_err,
            "decimal_sum": result.decimal_sum,
        }
