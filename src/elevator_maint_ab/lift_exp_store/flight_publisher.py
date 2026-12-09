"""Optimistic-locked WAL publisher, DAG validator, and config_hash propagator."""

from __future__ import annotations

from typing import Any

from elevator_maint_ab.core import LiftWalStore, validate_stage_dag

from .contracts import (
    DEFAULT_STAGE_DAG,
    ExperimentPublishRequest,
    ExperimentRollbackRequest,
)


DOWNSTREAM_CACHE_NAMESPACES: tuple[str, ...] = (
    "maint_layer_grid",
    "rework_breaker",
    "lift_ab_journal",
)


def execute_publish_transaction(
    store: LiftWalStore,
    req: ExperimentPublishRequest,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Validate stage DAG, commit WAL flight snapshot, and propagate config_hash."""
    dag = req.stage_dependencies if req.stage_dependencies is not None else DEFAULT_STAGE_DAG
    topo_order = validate_stage_dag(dag)

    payload = {
        "flight_id": req.flight_id,
        "layer_id": req.layer_id,
        "control_arm": req.control_arm,
        "rules": [r.to_dict() for r in req.rules],
    }
    tx_result = store.publish_experiment_tx(
        exp_key=req.exp_key,
        flight_id=req.flight_id,
        layer_id=req.layer_id,
        expected_version=req.expected_version,
        control_arm=req.control_arm,
        effective_start=req.effective_start,
        effective_end=req.effective_end,
        payload=payload,
    )
    evicted = store.cache_registry.propagate_hash(
        new_hash=tx_result["config_hash"],
        reason=f"publish:{req.flight_id}:v{tx_result['version']}",
        target_namespaces=list(DOWNSTREAM_CACHE_NAMESPACES),
    )
    return tx_result, evicted, topo_order


def execute_rollback_transaction(
    store: LiftWalStore,
    req: ExperimentRollbackRequest,
) -> tuple[dict[str, Any], list[str]]:
    """Commit WAL rollback snapshot and propagate config_hash invalidation."""
    tx_result = store.trip_rollback_tx(
        exp_key=req.exp_key,
        expected_version=req.expected_version,
        reason_code=req.reason_code,
        voucher_id=req.voucher_id,
        fallback_arm=req.fallback_arm,
    )
    evicted = store.cache_registry.propagate_hash(
        new_hash=tx_result["config_hash"],
        reason=f"rollback:{req.voucher_id}:v{tx_result['version']}",
        target_namespaces=list(DOWNSTREAM_CACHE_NAMESPACES),
    )
    return tx_result, evicted
