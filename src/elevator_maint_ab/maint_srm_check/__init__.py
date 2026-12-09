"""Public facade for Chi-square SRM detection and Welford streaming rework telemetry."""

from .contracts import (
    SrmEvaluationInput,
    SrmEvaluationReport,
    WelfordStreamStats,
)
from .service import MaintSrmCheckService

__all__ = [
    "MaintSrmCheckService",
    "SrmEvaluationInput",
    "SrmEvaluationReport",
    "WelfordStreamStats",
]
