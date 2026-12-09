"""Service facade for 7-day rework circuit breaker and config-bound state caching."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from elevator_maint_ab.core import ConfigCacheRegistry
from elevator_maint_ab.maint_srm_check.contracts import SrmEvaluationReport

from .breaker_controller import ReworkBreakerFSM
from .contracts import BreakerDecision, BreakerPolicyConfig, BreakerSnapshot


CACHE_NAMESPACE = "rework_breaker"


class ReworkBreakerService:
    """Evaluates guardrail telemetry, trips rework breakers, and caches active policy state."""

    def __init__(
        self,
        policy: BreakerPolicyConfig,
        cache_registry: ConfigCacheRegistry | None = None,
    ) -> None:
        self.policy = policy
        self.cache_registry = cache_registry or ConfigCacheRegistry()
        self._fsm = ReworkBreakerFSM(policy)

    @classmethod
    def from_policy_file(
        cls,
        policy_path: str | Path,
        cache_registry: ConfigCacheRegistry | None = None,
    ) -> ReworkBreakerService:
        raw = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        return cls(
            policy=BreakerPolicyConfig.from_dict(raw),
            cache_registry=cache_registry,
        )

    def _sync_policy_cache(self, config_hash: str) -> bool:
        cached = self.cache_registry.get(CACHE_NAMESPACE, expected_hash=config_hash)
        if cached is not None:
            return True
        self.cache_registry.put(
            CACHE_NAMESPACE,
            config_hash,
            {
                "guard_policy_id": self.policy.guard_policy_id,
                "control_arm": self.policy.control_arm,
                "config_hash": config_hash,
            },
        )
        return False

    def evaluate_guard(
        self,
        report: SrmEvaluationReport,
        config_hash: str | None = None,
        issued_at_utc: str | None = None,
    ) -> BreakerDecision:
        active_hash = config_hash or self.cache_registry.active_hash
        self._sync_policy_cache(active_hash)
        return self._fsm.evaluate_report(
            report=report,
            config_hash=active_hash,
            issued_at_utc=issued_at_utc,
        )

    def get_snapshot(self, experiment_id: str, config_hash: str | None = None) -> BreakerSnapshot:
        active_hash = config_hash or self.cache_registry.active_hash
        cache_hit = self._sync_policy_cache(active_hash)
        return self._fsm.get_snapshot(experiment_id, active_hash, cache_hit=cache_hit)

    def begin_half_open_probe(self, experiment_id: str, config_hash: str | None = None) -> BreakerSnapshot:
        active_hash = config_hash or self.cache_registry.active_hash
        return self._fsm.transition_half_open(experiment_id, active_hash)

    def on_config_published(self, experiment_id: str, new_config_hash: str) -> BreakerSnapshot:
        """Reset cached policy binding when a fresh experiment configuration is published."""
        self._sync_policy_cache(new_config_hash)
        return self._fsm.reset_closed(experiment_id, new_config_hash)

    def inspect_status(self, experiment_id: str) -> dict[str, Any]:
        snap = self.get_snapshot(experiment_id)
        return snap.to_dict()
