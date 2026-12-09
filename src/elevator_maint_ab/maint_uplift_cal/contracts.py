"""Data contracts for dispatch score calibration, Helmholtz OOD energy, and uplift metrics."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CalibratedScoreResult:
    """Calibrated technician dispatch probabilities and OOD free-energy verdict."""

    temperature: float
    logsumexp: float
    helmholtz_energy: float
    ood_rejected: bool
    reason_code: str
    probabilities: tuple[float, ...]
    decimal_probabilities: tuple[str, ...]
    decimal_sum: str
    max_confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": self.temperature,
            "logsumexp": round(self.logsumexp, 8),
            "helmholtz_energy": round(self.helmholtz_energy, 8),
            "ood_rejected": self.ood_rejected,
            "reason_code": self.reason_code,
            "probabilities": [round(p, 8) for p in self.probabilities],
            "decimal_probabilities": list(self.decimal_probabilities),
            "decimal_sum": self.decimal_sum,
            "max_confidence": round(self.max_confidence, 8),
        }


@dataclass(frozen=True)
class CalibrationFitResult:
    """Fitted temperature scaling and ECE comparison before/after calibration."""

    fitted_temperature: float
    ece_before: float
    ece_after: float
    nll_before: float
    nll_after: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fitted_temperature": round(self.fitted_temperature, 4),
            "ece_before": round(self.ece_before, 6),
            "ece_after": round(self.ece_after, 6),
            "nll_before": round(self.nll_before, 6),
            "nll_after": round(self.nll_after, 6),
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True)
class IpsUpliftEstimate:
    """Clipped Inverse Propensity Scoring dispatch rework uplift estimate."""

    clipped_uplift: float
    raw_uplift: float
    clipped_count: int
    min_propensity_clip: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "clipped_uplift": round(self.clipped_uplift, 6),
            "raw_uplift": round(self.raw_uplift, 6),
            "clipped_count": self.clipped_count,
            "min_propensity_clip": self.min_propensity_clip,
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True)
class BinaryMetricsReport:
    """Safe binary classification metrics resilient to empty positive/negative batches."""

    sample_count: int
    positive_count: int
    negative_count: int
    precision: float
    recall: float
    f1: float
    pr_auc: float
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "positive_count": self.positive_count,
            "negative_count": self.negative_count,
            "precision": round(self.precision, 6),
            "recall": round(self.recall, 6),
            "f1": round(self.f1, 6),
            "pr_auc": round(self.pr_auc, 6),
            "status_code": self.status_code,
        }
