"""Service facade for Chi-square SRM verification and Welford 7-day rework telemetry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .chi_welford import WelfordStreamMonitor, evaluate_srm_and_rework
from .contracts import SrmEvaluationInput, SrmEvaluationReport, WelfordStreamStats


class MaintSrmCheckService:
    """Stateless guardrail monitor for SRM balance and 7-day rework variance."""

    def __init__(
        self,
        max_rework_rate: float = 0.065,
        max_uplift_delta: float = 0.020,
        critical_1df: float = 6.6349,
        critical_multidf: float = 13.2767,
        welford_min_samples: int = 10,
        welford_z_threshold: float = 3.0,
        variance_eps: float = 1e-12,
    ) -> None:
        self.max_rework_rate = max_rework_rate
        self.max_uplift_delta = max_uplift_delta
        self.critical_1df = critical_1df
        self.critical_multidf = critical_multidf
        self.welford_min_samples = welford_min_samples
        self.welford_z_threshold = welford_z_threshold
        self.variance_eps = variance_eps

    @classmethod
    def from_policy_file(cls, policy_path: str | Path) -> MaintSrmCheckService:
        raw = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        return cls(
            max_rework_rate=float(raw.get("max_treatment_rework_rate", 0.065)),
            max_uplift_delta=float(raw.get("max_rework_uplift_delta", 0.020)),
            critical_1df=float(raw.get("srm_chi_square_critical_1df", 6.6349)),
            critical_multidf=float(raw.get("srm_chi_square_critical_multidf", 13.2767)),
            welford_min_samples=int(raw.get("welford_min_samples", 10)),
            welford_z_threshold=float(raw.get("welford_z_spike_threshold", 3.0)),
            variance_eps=float(raw.get("variance_epsilon", 1e-12)),
        )

    def evaluate(self, raw_payload: dict[str, Any] | SrmEvaluationInput) -> SrmEvaluationReport:
        payload = (
            raw_payload
            if isinstance(raw_payload, SrmEvaluationInput)
            else SrmEvaluationInput.from_dict(raw_payload)
        )
        return evaluate_srm_and_rework(
            payload=payload,
            max_rework_rate=self.max_rework_rate,
            max_uplift_delta=self.max_uplift_delta,
            critical_1df=self.critical_1df,
            critical_multidf=self.critical_multidf,
            welford_min_samples=self.welford_min_samples,
            welford_z_threshold=self.welford_z_threshold,
            variance_eps=self.variance_eps,
        )

    def summarize_stream(self, values: list[float]) -> WelfordStreamStats:
        monitor = WelfordStreamMonitor(
            eps=self.variance_eps,
            min_samples=self.welford_min_samples,
            z_threshold=self.welford_z_threshold,
        )
        monitor.extend(values)
        return monitor.summarize()
