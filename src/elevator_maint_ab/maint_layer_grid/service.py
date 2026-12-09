"""Service facade for orthogonal layer grid compilation and priority arbitration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from elevator_maint_ab.core import ConfigCacheRegistry
from elevator_maint_ab.lift_req_router.contracts import RoutingEligibilityResult

from .contracts import CompiledLayerGrid, LayerArbitrationVerdict, LayerRuleSpec
from .layer_arbitrator import arbitrate_rules, compile_layer_grid


CACHE_NAMESPACE = "maint_layer_grid"


class MaintLayerGridService:
    """Compiles config_hash-bound slot grids and arbitrates competing rules."""

    def __init__(
        self,
        rules: Sequence[LayerRuleSpec],
        total_slots: int = 1000,
        control_arm: str = "control_nearest_cert",
        cache_registry: ConfigCacheRegistry | None = None,
    ) -> None:
        self._rules = list(rules)
        self.total_slots = total_slots
        self.control_arm = control_arm
        self.cache_registry = cache_registry or ConfigCacheRegistry()

    @classmethod
    def from_policy_file(
        cls,
        policy_path: str | Path,
        cache_registry: ConfigCacheRegistry | None = None,
    ) -> MaintLayerGridService:
        raw = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        rules: list[LayerRuleSpec] = []
        for layer in raw.get("default_layers") or []:
            layer_id = str(layer.get("layer_id") or "layer_dispatch_recall")
            for alloc in layer.get("allocations") or []:
                rules.append(LayerRuleSpec.from_dict(alloc, default_layer_id=layer_id))
        return cls(
            rules=rules,
            total_slots=int(raw.get("total_slots_per_layer", 1000)),
            cache_registry=cache_registry,
        )

    def update_rules(self, rules: Sequence[LayerRuleSpec], control_arm: str | None = None) -> None:
        self._rules = list(rules)
        if control_arm:
            self.control_arm = control_arm

    def get_compiled_grids(self, config_hash: str) -> tuple[dict[str, CompiledLayerGrid], bool]:
        """Fetch compiled slot grids for config_hash or recompile on cache miss."""
        cached = self.cache_registry.get(CACHE_NAMESPACE, expected_hash=config_hash)
        if cached is not None:
            return cached, True

        by_layer: dict[str, list[LayerRuleSpec]] = {}
        for rule in self._rules:
            by_layer.setdefault(rule.layer_id, []).append(rule)
        compiled = {
            layer_id: compile_layer_grid(
                layer_id=layer_id,
                rules=layer_rules,
                config_hash=config_hash,
                total_slots=self.total_slots,
            )
            for layer_id, layer_rules in sorted(by_layer.items())
        }
        self.cache_registry.put(CACHE_NAMESPACE, config_hash, compiled)
        return compiled, False

    def arbitrate(
        self,
        routing: RoutingEligibilityResult,
        config_hash: str | None = None,
        rules_override: Sequence[LayerRuleSpec] | None = None,
        forced_control_reason: str | None = None,
    ) -> LayerArbitrationVerdict:
        active_hash = config_hash or self.cache_registry.active_hash
        if rules_override is not None:
            override_by_layer: dict[str, list[LayerRuleSpec]] = {}
            for r in rules_override:
                override_by_layer.setdefault(r.layer_id, []).append(r)
            grids = {
                lid: compile_layer_grid(lid, rlist, active_hash, self.total_slots)
                for lid, rlist in sorted(override_by_layer.items())
            }
            return arbitrate_rules(
                routing=routing,
                rules=rules_override,
                grids_by_layer=grids,
                config_hash=active_hash,
                cache_hit=False,
                control_arm=self.control_arm,
                forced_control_reason=forced_control_reason,
            )

        grids, cache_hit = self.get_compiled_grids(active_hash)
        return arbitrate_rules(
            routing=routing,
            rules=self._rules,
            grids_by_layer=grids,
            config_hash=active_hash,
            cache_hit=cache_hit,
            control_arm=self.control_arm,
            forced_control_reason=forced_control_reason,
        )

    def summarize_grid(self, config_hash: str | None = None) -> dict[str, Any]:
        active_hash = config_hash or self.cache_registry.active_hash
        grids, cache_hit = self.get_compiled_grids(active_hash)
        return {
            "config_hash": active_hash,
            "cache_hit": cache_hit,
            "layers": {
                lid: {"total_slots": g.total_slots, "slot_counts": g.slot_counts}
                for lid, g in grids.items()
            },
        }
