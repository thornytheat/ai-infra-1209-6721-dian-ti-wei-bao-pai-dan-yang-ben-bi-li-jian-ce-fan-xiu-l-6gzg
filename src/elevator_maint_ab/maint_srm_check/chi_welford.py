"""Chi-square SRM calculator and Welford online variance estimator."""

from __future__ import annotations

import math
from typing import Iterable

from .contracts import SrmEvaluationInput, SrmEvaluationReport, WelfordStreamStats


class WelfordStreamMonitor:
    """Single-pass Welford accumulator resilient to large offsets and zero variance."""

    def __init__(self, eps: float = 1e-12, min_samples: int = 10, z_threshold: float = 3.0) -> None:
        self.eps = max(float(eps), 1e-18)
        self.min_samples = max(int(min_samples), 2)
        self.z_threshold = float(z_threshold)
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0
        self.latest_value: float | None = None
        self.prior_mean = 0.0
        self.prior_std = 0.0

    def update(self, value: float) -> None:
        x = float(value)
        if not math.isfinite(x):
            raise ValueError(f"Non-finite value passed to Welford monitor: {value!r}")
        if self.count >= 2:
            prev_var = max(0.0, self.m2 / (self.count - 1))
            self.prior_mean = self.mean
            self.prior_std = math.sqrt(prev_var + self.eps)
        self.count += 1
        delta = x - self.mean
        self.mean += delta / self.count
        delta2 = x - self.mean
        self.m2 += delta * delta2
        self.latest_value = x

    def extend(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(val)

    def summarize(self) -> WelfordStreamStats:
        if self.count == 0:
            return WelfordStreamStats(
                sample_count=0,
                mean=0.0,
                m2=0.0,
                variance=0.0,
                std_dev=0.0,
                latest_value=None,
                latest_z_score=0.0,
                zero_variance=True,
                spike_detected=False,
                status_code="EMPTY_TELEMETRY_STREAM",
            )
        if self.count == 1:
            return WelfordStreamStats(
                sample_count=1,
                mean=self.mean,
                m2=0.0,
                variance=0.0,
                std_dev=math.sqrt(self.eps),
                latest_value=self.latest_value,
                latest_z_score=0.0,
                zero_variance=True,
                spike_detected=False,
                status_code="INSUFFICIENT_SAMPLES",
            )
        raw_var = max(0.0, self.m2 / (self.count - 1))
        std_dev = math.sqrt(raw_var + self.eps)
        is_zero_var = raw_var <= self.eps * 10.0

        z_score = 0.0
        spike = False
        if self.latest_value is not None and self.count >= self.min_samples:
            denom = self.prior_std if self.prior_std > 0.0 else std_dev
            if denom > math.sqrt(self.eps) * 10.0:
                z_score = abs(self.latest_value - self.prior_mean) / denom
                spike = z_score >= self.z_threshold
            elif abs(self.latest_value - self.prior_mean) > 1e-6 and self.prior_std > 0.0:
                z_score = abs(self.latest_value - self.prior_mean) / denom
                spike = z_score >= self.z_threshold

        status = "ZERO_VARIANCE_CONSTANT_STREAM" if is_zero_var else ("WELFORD_SPIKE_ALERT" if spike else "STREAM_STABLE")
        return WelfordStreamStats(
            sample_count=self.count,
            mean=self.mean,
            m2=self.m2,
            variance=raw_var,
            std_dev=std_dev,
            latest_value=self.latest_value,
            latest_z_score=z_score,
            zero_variance=is_zero_var,
            spike_detected=spike,
            status_code=status,
        )


def compute_chi_square_srm(
    expected_ratios: dict[str, float],
    observed_counts: dict[str, int],
    critical_1df: float = 6.6349,
    critical_multidf: float = 13.2767,
) -> tuple[int, float, int, float, bool, str, tuple[str, ...]]:
    """Evaluate Chi-square SRM safely across empty traffic and zero-expected buckets."""
    all_arms = sorted(set(expected_ratios.keys()) | set(observed_counts.keys()))
    total_obs = sum(observed_counts.get(arm, 0) for arm in all_arms)
    total_ratio = sum(expected_ratios.get(arm, 0.0) for arm in all_arms)
    df = max(1, len(all_arms) - 1)
    crit = critical_1df if df == 1 else critical_multidf

    if total_obs <= 0:
        return 0, 0.0, df, crit, False, "EMPTY_TRAFFIC", ()
    if total_ratio <= 0.0:
        return total_obs, 0.0, df, crit, True, "ZERO_TOTAL_EXPECTED_RATIO", tuple(all_arms)

    chi_sq = 0.0
    zero_expected: list[str] = []
    unexpected_nonempty = False
    for arm in all_arms:
        obs = float(observed_counts.get(arm, 0))
        norm_ratio = expected_ratios.get(arm, 0.0) / total_ratio
        expected = total_obs * norm_ratio
        if expected <= 0.0:
            zero_expected.append(arm)
            if obs > 0.0:
                unexpected_nonempty = True
            continue
        diff = obs - expected
        chi_sq += (diff * diff) / expected

    if zero_expected:
        status = "ZERO_EXPECTED_BUCKET_TRAFFIC"
        srm_hit = unexpected_nonempty or (chi_sq >= crit)
    else:
        srm_hit = chi_sq >= crit
        status = "SRM_MISMATCH_DETECTED" if srm_hit else "SRM_BALANCED"
    return total_obs, chi_sq, df, crit, srm_hit, status, tuple(zero_expected)


def evaluate_srm_and_rework(
    payload: SrmEvaluationInput,
    max_rework_rate: float = 0.065,
    max_uplift_delta: float = 0.020,
    critical_1df: float = 6.6349,
    critical_multidf: float = 13.2767,
    welford_min_samples: int = 10,
    welford_z_threshold: float = 3.0,
    variance_eps: float = 1e-12,
) -> SrmEvaluationReport:
    """Combine SRM chi-square test, 7-day rework rate spike check, and Welford stream."""
    (
        total_obs,
        chi_sq,
        df,
        crit,
        srm_hit,
        srm_status,
        zero_buckets,
    ) = compute_chi_square_srm(
        expected_ratios=payload.expected_ratios,
        observed_counts=payload.observed_counts,
        critical_1df=critical_1df,
        critical_multidf=critical_multidf,
    )
    monitor = WelfordStreamMonitor(
        eps=variance_eps,
        min_samples=welford_min_samples,
        z_threshold=welford_z_threshold,
    )
    monitor.extend(payload.telemetry_stream)
    welford_stats = monitor.summarize()

    uplift_delta = payload.treatment_rework_rate_7d - payload.control_rework_rate_7d
    rate_breach = payload.treatment_rework_rate_7d > max_rework_rate
    uplift_breach = uplift_delta > max_uplift_delta
    rework_spike = rate_breach or uplift_breach

    alerts: list[str] = []
    if srm_status == "EMPTY_TRAFFIC":
        alerts.append("EMPTY_TRAFFIC")
    if zero_buckets:
        alerts.append("ZERO_EXPECTED_BUCKET_TRAFFIC")
    if srm_hit:
        alerts.append("SRM_CHI_SQUARE_ALERT")
    if rate_breach:
        alerts.append("REWORK_RATE_SPIKE")
    if uplift_breach:
        alerts.append("REWORK_UPLIFT_EXCEEDED")
    if welford_stats.spike_detected:
        alerts.append("WELFORD_LATENCY_SPIKE")
    if not alerts:
        alerts.append("GUARD_HEALTHY")

    return SrmEvaluationReport(
        experiment_id=payload.experiment_id,
        total_observed=total_obs,
        chi_square_stat=chi_sq,
        degrees_of_freedom=df,
        critical_value=crit,
        srm_detected=srm_hit,
        srm_status_code=srm_status,
        zero_expected_buckets=zero_buckets,
        control_rework_rate_7d=payload.control_rework_rate_7d,
        treatment_rework_rate_7d=payload.treatment_rework_rate_7d,
        rework_uplift_delta=uplift_delta,
        rework_spike_detected=rework_spike,
        welford_stats=welford_stats,
        alert_codes=tuple(alerts),
    )
