"""Public facade for orthogonal layer slot allocation and 4-tier priority arbitration."""

from .contracts import (
    TIER_PRIORITY,
    ArbitrationConflict,
    CompiledLayerGrid,
    LayerArbitrationVerdict,
    LayerRuleSpec,
)
from .service import MaintLayerGridService

__all__ = [
    "ArbitrationConflict",
    "CompiledLayerGrid",
    "LayerArbitrationVerdict",
    "LayerRuleSpec",
    "MaintLayerGridService",
    "TIER_PRIORITY",
]
