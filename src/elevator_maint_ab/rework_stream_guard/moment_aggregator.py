"""Exact integer-moment streaming accumulators for split-invariant rework guard.

All accumulators are mergeable commutative monoids over exact integer arithmetic:

- Observation/rework counts are plain integer sums.
- Latency moments keep microsecond-scaled integer ``n / sum / sum-of-squares``
  plus integer min/max, so chunk merges are exact adds with zero floating-point
  drift and no catastrophic cancellation (the variance numerator
  ``sumsq * n - sum * sum`` is evaluated as one exact integer before a single
  final float division).

Consequences:

- Any chunking or arrival order of the same observation set yields bit-identical
  breaker conclusions (split invariance / order invariance).
- Memory is O(#equipment_classes x #arms), independent of observation count;
  100k observations add only a handful of accumulators, far below 32 MB.
"""

from __future__ import annotations

import math

from elevator_maint_ab.maint_srm_check.contracts import WelfordStreamStats


class LatencyMomentAccumulator:
    """Microsecond-scaled exact integer moments for one latency stream."""

    __slots__ = ("scale", "count", "sum_scaled", "sumsq_scaled", "min_scaled", "max_scaled")

    def __init__(self, scale: int = 1_000_000) -> None:
        if scale <= 0:
            raise ValueError(f"latency scale must be positive, got {scale}")
        self.scale = int(scale)
        self.count = 0
        self.sum_scaled = 0
        self.sumsq_scaled = 0
        self.min_scaled: int | None = None
        self.max_scaled: int | None = None

    def update(self, value_ms: float) -> None:
        x = float(value_ms)
        if not math.isfinite(x):
            raise ValueError(f"Non-finite latency value: {value_ms!r}")
        scaled = int(round(x * self.scale))
        self.count += 1
        self.sum_scaled += scaled
        self.sumsq_scaled += scaled * scaled
        self.min_scaled = scaled if self.min_scaled is None else min(self.min_scaled, scaled)
        self.max_scaled = scaled if self.max_scaled is None else max(self.max_scaled, scaled)

    def merge(self, other: LatencyMomentAccumulator) -> None:
        if other.scale != self.scale:
            raise ValueError(f"Cannot merge latency accumulators with different scales: {other.scale} vs {self.scale}")
        self.count += other.count
        self.sum_scaled += other.sum_scaled
        self.sumsq_scaled += other.sumsq_scaled
        if other.min_scaled is not None:
            self.min_scaled = other.min_scaled if self.min_scaled is None else min(self.min_scaled, other.min_scaled)
        if other.max_scaled is not None:
            self.max_scaled = other.max_scaled if self.max_scaled is None else max(self.max_scaled, other.max_scaled)

    def summarize(
        self,
        *,
        variance_eps: float = 1e-12,
        min_samples: int = 10,
        z_threshold: float = 3.0,
    ) -> WelfordStreamStats:
        """Fold exact moments into the shared Welford-style stats contract.

        ``latest_value`` has no batch meaning and is reported as ``None``;
        ``latest_z_score`` carries the order-invariant extreme-point z-score
        computed from the exact integer min/max against the batch mean/std.
        """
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
        scale_f = float(self.scale)
        mean_scaled = self.sum_scaled / self.count
        mean = mean_scaled / scale_f
        if self.count == 1:
            return WelfordStreamStats(
                sample_count=1,
                mean=mean,
                m2=0.0,
                variance=0.0,
                std_dev=math.sqrt(max(variance_eps, 0.0)),
                latest_value=None,
                latest_z_score=0.0,
                zero_variance=True,
                spike_detected=False,
                status_code="INSUFFICIENT_SAMPLES",
            )
        numerator = self.sumsq_scaled * self.count - self.sum_scaled * self.sum_scaled
        if numerator < 0:  # mathematically impossible with exact ints; defensive clamp
            numerator = 0
        denominator = self.count * (self.count - 1)
        var_scaled = numerator / denominator
        eps_scaled = max(float(variance_eps), 0.0) * scale_f * scale_f
        std_scaled = math.sqrt(var_scaled + eps_scaled)
        variance = var_scaled / (scale_f * scale_f)
        std_dev = std_scaled / scale_f
        m2 = var_scaled * (self.count - 1) / (scale_f * scale_f)
        zero_var = var_scaled <= eps_scaled * 10.0

        extreme_z = 0.0
        spike = False
        if (
            self.count >= max(int(min_samples), 2)
            and not zero_var
            and std_scaled > 0.0
            and self.min_scaled is not None
            and self.max_scaled is not None
        ):
            dev_low = abs(self.min_scaled - mean_scaled)
            dev_high = abs(self.max_scaled - mean_scaled)
            extreme_z = max(dev_low, dev_high) / std_scaled
            spike = extreme_z >= float(z_threshold)

        if zero_var:
            status = "ZERO_VARIANCE_CONSTANT_STREAM"
        elif spike:
            status = "WELFORD_SPIKE_ALERT"
        else:
            status = "STREAM_STABLE"
        return WelfordStreamStats(
            sample_count=self.count,
            mean=mean,
            m2=m2,
            variance=variance,
            std_dev=std_dev,
            latest_value=None,
            latest_z_score=extreme_z,
            zero_variance=zero_var,
            spike_detected=spike,
            status_code=status,
        )


class ClassEvidenceAccumulator:
    """Mergeable per-equipment-class evidence: arm counts, rework counts, latency moments."""

    __slots__ = ("arm_counts", "arm_reworks", "latency", "max_observed_at", "event_count")

    def __init__(self, latency_scale: int = 1_000_000) -> None:
        self.arm_counts: dict[str, int] = {}
        self.arm_reworks: dict[str, int] = {}
        self.latency = LatencyMomentAccumulator(scale=latency_scale)
        self.max_observed_at: str | None = None
        self.event_count = 0

    def update(
        self,
        *,
        arm: str,
        reworked_7d: bool,
        latency_ms: float | None,
        observed_at: str | None,
    ) -> None:
        self.arm_counts[arm] = self.arm_counts.get(arm, 0) + 1
        if reworked_7d:
            self.arm_reworks[arm] = self.arm_reworks.get(arm, 0) + 1
        if latency_ms is not None:
            self.latency.update(latency_ms)
        if observed_at is not None:
            self.max_observed_at = (
                observed_at
                if self.max_observed_at is None
                else max(self.max_observed_at, observed_at)
            )
        self.event_count += 1

    def merge(self, other: ClassEvidenceAccumulator) -> None:
        for arm, count in other.arm_counts.items():
            self.arm_counts[arm] = self.arm_counts.get(arm, 0) + count
        for arm, count in other.arm_reworks.items():
            self.arm_reworks[arm] = self.arm_reworks.get(arm, 0) + count
        self.latency.merge(other.latency)
        if other.max_observed_at is not None:
            self.max_observed_at = (
                other.max_observed_at
                if self.max_observed_at is None
                else max(self.max_observed_at, other.max_observed_at)
            )
        self.event_count += other.event_count


class BatchEvidenceAccumulator:
    """Per-batch container of class accumulators plus chunk-level dedup metadata."""

    __slots__ = (
        "experiment_id",
        "batch_id",
        "latency_scale",
        "classes",
        "seen_chunks",
        "config_hash",
        "control_arm",
        "expected_ratios",
        "total_events",
        "duplicate_chunks",
    )

    def __init__(self, experiment_id: str, batch_id: str, latency_scale: int = 1_000_000) -> None:
        self.experiment_id = experiment_id
        self.batch_id = batch_id
        self.latency_scale = int(latency_scale)
        self.classes: dict[str, ClassEvidenceAccumulator] = {}
        self.seen_chunks: set[str] = set()
        self.config_hash: str | None = None
        self.control_arm: str | None = None
        self.expected_ratios: dict[str, float] | None = None
        self.total_events = 0
        self.duplicate_chunks = 0

    def class_accumulator(self, equipment_class: str) -> ClassEvidenceAccumulator:
        accum = self.classes.get(equipment_class)
        if accum is None:
            accum = ClassEvidenceAccumulator(latency_scale=self.latency_scale)
            self.classes[equipment_class] = accum
        return accum
