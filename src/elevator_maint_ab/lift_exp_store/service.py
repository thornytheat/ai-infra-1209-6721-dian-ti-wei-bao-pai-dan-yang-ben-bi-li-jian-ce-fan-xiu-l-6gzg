"""Service facade coordinating experiment publish, rollback, and downstream invalidation."""

from __future__ import annotations

from typing import Any

from elevator_maint_ab.core import LiftWalStore, validate_stage_dag
from elevator_maint_ab.lift_ab_journal.service import LiftAbJournalService
from elevator_maint_ab.maint_layer_grid.service import MaintLayerGridService
from elevator_maint_ab.rework_breaker.service import ReworkBreakerService

from .contracts import (
    ExperimentPublishReceipt,
    ExperimentPublishRequest,
    ExperimentRollbackReceipt,
    ExperimentRollbackRequest,
)
from .flight_publisher import (
    DOWNSTREAM_CACHE_NAMESPACES,
    execute_publish_transaction,
    execute_rollback_transaction,
)


class LiftExpStoreService:
    """Publishes/rolls back experiment flights and propagates config_hash invalidation."""

    def __init__(
        self,
        store: LiftWalStore,
        layer_grid: MaintLayerGridService,
        breaker: ReworkBreakerService,
        journal: LiftAbJournalService,
    ) -> None:
        self.store = store
        self.layer_grid = layer_grid
        self.breaker = breaker
        self.journal = journal

    def validate_pipeline_graph(self, graph: dict[str, list[str]]) -> list[str]:
        return validate_stage_dag(graph)

    def publish_flight(
        self,
        raw_request: dict[str, Any] | ExperimentPublishRequest,
    ) -> ExperimentPublishReceipt:
        req = (
            raw_request
            if isinstance(raw_request, ExperimentPublishRequest)
            else ExperimentPublishRequest.from_dict(raw_request)
        )
        tx_result, evicted, topo_order = execute_publish_transaction(self.store, req)
        new_hash = tx_result["config_hash"]
        self.layer_grid.update_rules(req.rules, control_arm=req.control_arm)
        for rule in req.rules:
            self.breaker.on_config_published(rule.rule_id, new_hash)
        self.journal.record_publish_event(
            flight_id=req.flight_id,
            version=int(tx_result["version"]),
            config_hash=new_hash,
            control_arm=tx_result["control_arm"],
            status=tx_result["status"],
            overlap_flags=tx_result["overlap_flags"],
        )
        return ExperimentPublishReceipt(
            exp_key=tx_result["exp_key"],
            flight_id=tx_result["flight_id"],
            layer_id=tx_result["layer_id"],
            version=int(tx_result["version"]),
            config_hash=new_hash,
            status=tx_result["status"],
            control_arm=tx_result["control_arm"],
            effective_start=tx_result["effective_start"],
            effective_end=tx_result["effective_end"],
            overlap_flags=tuple(tx_result["overlap_flags"]),
            invalidated_modules=tuple(evicted or DOWNSTREAM_CACHE_NAMESPACES),
            stage_order=tuple(topo_order),
            updated_at=tx_result["updated_at"],
        )

    def rollback_flight(
        self,
        raw_request: dict[str, Any] | ExperimentRollbackRequest,
    ) -> ExperimentRollbackReceipt:
        req = (
            raw_request
            if isinstance(raw_request, ExperimentRollbackRequest)
            else ExperimentRollbackRequest.from_dict(raw_request)
        )
        tx_result, evicted = execute_rollback_transaction(self.store, req)
        return ExperimentRollbackReceipt(
            exp_key=tx_result["exp_key"],
            version=int(tx_result["version"]),
            previous_hash=tx_result["previous_hash"],
            config_hash=tx_result["config_hash"],
            status=tx_result["status"],
            control_arm=tx_result["control_arm"],
            reason_code=tx_result["reason_code"],
            voucher_id=tx_result["voucher_id"],
            invalidated_modules=tuple(evicted or DOWNSTREAM_CACHE_NAMESPACES),
            updated_at=tx_result["updated_at"],
        )

    def get_active_state(self, exp_key: str = "active_dispatch_grid") -> dict[str, Any]:
        snap = self.store.get_snapshot(exp_key)
        return {
            "snapshot": snap,
            "flights": self.store.list_flights(),
            "cache_registry": self.store.cache_registry.snapshot_stats(),
            "wal_status": {
                "active_path": self.store.status.active_path,
                "journal_mode": self.store.status.journal_mode,
                "fallback_mode": self.store.status.fallback_mode,
                "fallback_reason": self.store.status.fallback_reason,
            },
        }
