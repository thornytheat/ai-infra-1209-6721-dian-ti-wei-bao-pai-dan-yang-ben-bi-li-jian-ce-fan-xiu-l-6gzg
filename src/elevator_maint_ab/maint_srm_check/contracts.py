"""Data contracts for SRM chi-square verification and Welford variance monitoring."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class WelfordStreamStats:
    """Single-pass streaming mean, variance, and z-score diagnostics."""

    sample_count: int
    mean: float
    m2: float
    variance: float
    std_dev: float
    latest_value: float | None
    latest_z_score: float
    zero_variance: bool
    spike_detected: bool
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "mean": round(self.mean, 8),
            "m2": round(self.m2, 10),
            "variance": round(self.variance, 10),
            "std_dev": round(self.std_dev, 8),
            "latest_value": self.latest_value,
            "latest_z_score": round(self.latest_z_score, 6),
            "zero_variance": self.zero_variance,
            "spike_detected": self.spike_detected,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class SrmEvaluationInput:
    """7-day elevator dispatch traffic and callback/rework evaluation payload."""

    experiment_id: str
    expected_ratios: dict[str, float]
    observed_counts: dict[str, int]
    control_rework_rate_7d: float
    treatment_rework_rate_7d: float
    telemetry_stream: tuple[float, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SrmEvaluationInput:
        exp_id = str(raw.get("experiment_id") or "").strip()
        if not exp_id:
            raise ValueError("experiment_id is required for SRM evaluation")
        raw_ratios = raw.get("expected_ratios")
        raw_counts = raw.get("observed_counts")
        if not isinstance(raw_ratios, dict) or not raw_ratios:
            raise ValueError("expected_ratios must be a non-empty mapping")
        if not isinstance(raw_counts, dict):
            raise ValueError("observed_counts must be a mapping")
        ratios = {str(k): float(v) for k, v in raw_ratios.items()}
        counts = {str(k): int(v) for k, v in raw_counts.items()}
        for arm, ratio in ratios.items():
            if ratio < 0.0:
                raise ValueError(f"Negative expected ratio for arm {arm}: {ratio}")
        for arm, cnt in counts.items():
            if cnt < 0:
                raise ValueError(f"Negative observed count for arm {arm}: {cnt}")
        ctrl_rate = float(raw.get("control_rework_rate_7d", 0.0))
        trt_rate = float(raw.get("treatment_rework_rate_7d", 0.0))
        if not (0.0 <= ctrl_rate <= 1.0) or not (0.0 <= trt_rate <= 1.0):
            raise ValueError("7-day rework rates must lie within [0.0, 1.0]")
        stream_raw = raw.get("latency_ms_stream") or raw.get("telemetry_stream") or []
        stream = tuple(float(x) for x in stream_raw)
        return cls(
            experiment_id=exp_id,
            expected_ratios=ratios,
            observed_counts=counts,
            control_rework_rate_7d=ctrl_rate,
            treatment_rework_rate_7d=trt_rate,
            telemetry_stream=stream,
        )


@dataclass(frozen=True)
class SrmEvaluationReport:
    """Chi-square SRM, 7-day rework delta, and Welford streaming monitor verdict."""

    experiment_id: str
    total_observed: int
    chi_square_stat: float
    degrees_of_freedom: int
    critical_value: float
    srm_detected: bool
    srm_status_code: str
    zero_expected_buckets: tuple[str, ...]
    control_rework_rate_7d: float
    treatment_rework_rate_7d: float
    rework_uplift_delta: float
    rework_spike_detected: bool
    welford_stats: WelfordStreamStats
    alert_codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "experiment_id": self.experiment_id,
            "total_observed": self.total_observed,
            "chi_square_stat": round(self.chi_square_stat, 6),
            "degrees_of_freedom": self.degrees_of_freedom,
            "critical_value": self.critical_value,
            "srm_detected": self.srm_detected,
            "srm_status_code": self.srm_status_code,
            "zero_expected_buckets": list(self.zero_expected_buckets),
            "control_rework_rate_7d": round(self.control_rework_rate_7d, 6),
            "treatment_rework_rate_7d": round(self.treatment_rework_rate_7d, 6),
            "rework_uplift_delta": round(self.rework_uplift_delta, 6),
            "rework_spike_detected": self.rework_spike_detected,
            "welford_stats": self.welford_stats.to_dict(),
            "alert_codes": list(self.alert_codes),
        }
