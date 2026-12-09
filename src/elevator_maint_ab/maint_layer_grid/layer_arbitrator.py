"""Hamilton slot grid compiler and order-invariant 4-tier priority arbitrator."""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Sequence

from elevator_maint_ab.lift_req_router.contracts import RoutingEligibilityResult

from .contracts import (
    TIER_PRIORITY,
    ArbitrationConflict,
    CompiledLayerGrid,
    LayerArbitrationVerdict,
    LayerRuleSpec,
)


def allocate_slots_hamilton(
    rules: Sequence[LayerRuleSpec],
    total_slots: int = 1000,
) -> dict[str, int]:
    """Allocate integer bucket slots strictly summing to total_slots via Hamilton method."""
    if total_slots <= 0:
        raise ValueError(f"total_slots must be positive, got {total_slots}")
    if not rules:
        return {}
    sorted_rules = sorted(rules, key=lambda r: r.rule_id)
    total_weight = sum(Decimal(str(r.weight)) for r in sorted_rules)
    if total_weight <= Decimal("0"):
        equal_share = total_slots // len(sorted_rules)
        counts = {r.rule_id: equal_share for r in sorted_rules}
        rem = total_slots - sum(counts.values())
        for idx in range(rem):
            counts[sorted_rules[idx].rule_id] += 1
        return counts

    exact_shares = [
        (r.rule_id, (Decimal(str(r.weight)) / total_weight) * Decimal(total_slots))
        for r in sorted_rules
    ]
    floored = {
        rule_id: int(share.to_integral_value(rounding=ROUND_DOWN))
        for rule_id, share in exact_shares
    }
    remainder = total_slots - sum(floored.values())
    ranked = sorted(
        exact_shares,
        key=lambda item: (item[1] - Decimal(floored[item[0]]), item[0]),
        reverse=True,
    )
    for step in range(max(0, remainder)):
        rule_id = ranked[step % len(ranked)][0]
        floored[rule_id] += 1
    return floored


def compile_layer_grid(
    layer_id: str,
    rules: Sequence[LayerRuleSpec],
    config_hash: str,
    total_slots: int = 1000,
) -> CompiledLayerGrid:
    """Compile a deterministic slot ownership vector for a single experiment layer."""
    slot_eligible_rules = [r for r in rules if r.tier != "emergency_safety_hold"]
    if not slot_eligible_rules:
        slot_eligible_rules = list(rules)
    counts = allocate_slots_hamilton(slot_eligible_rules, total_slots=total_slots)
    owners: list[str] = []
    for rule_id in sorted(counts.keys()):
        owners.extend([rule_id] * counts[rule_id])
    return CompiledLayerGrid(
        layer_id=layer_id,
        config_hash=config_hash,
        total_slots=total_slots,
        slot_counts=counts,
        slot_owners=tuple(owners),
    )


def _rule_matches_request(
    rule: LayerRuleSpec,
    routing: RoutingEligibilityResult,
    grid: CompiledLayerGrid | None,
) -> bool:
    if rule.target_districts and routing.district not in rule.target_districts:
        return False
    if rule.require_emergency and routing.urgency != "EMERGENCY_TRAPPED":
        return False
    if rule.tier == "emergency_safety_hold":
        return routing.urgency == "EMERGENCY_TRAPPED"
    if grid is not None and grid.slot_owners:
        slot_owner = grid.slot_owners[routing.bucket_slot % len(grid.slot_owners)]
        if rule.tier in {"orthogonal_layer", "control"}:
            return slot_owner == rule.rule_id
    return True


def arbitrate_rules(
    routing: RoutingEligibilityResult,
    rules: Sequence[LayerRuleSpec],
    grids_by_layer: dict[str, CompiledLayerGrid],
    config_hash: str,
    cache_hit: bool,
    control_arm: str = "control_nearest_cert",
    forced_control_reason: str | None = None,
) -> LayerArbitrationVerdict:
    """Perform input-order-invariant 4-tier priority arbitration and emit conflicts."""
    if forced_control_reason:
        return LayerArbitrationVerdict(
            request_id=routing.request_id,
            config_hash=config_hash,
            winning_rule_id="forced_control_guard",
            winning_layer_id="control_fallback",
            winning_tier="control",
            assigned_arm=control_arm,
            bucket_slot=routing.bucket_slot,
            cache_hit=cache_hit,
            conflict_report=(),
            reason_codes=(forced_control_reason,) + routing.reason_codes,
        )

    if not routing.eligible_for_experiment:
        return LayerArbitrationVerdict(
            request_id=routing.request_id,
            config_hash=config_hash,
            winning_rule_id="ineligible_control_fallback",
            winning_layer_id="control_fallback",
            winning_tier="control",
            assigned_arm=control_arm,
            bucket_slot=routing.bucket_slot,
            cache_hit=cache_hit,
            conflict_report=(),
            reason_codes=("FALLBACK_CONTROL_ON_INELIGIBLE",) + routing.reason_codes,
        )

    matched = [
        rule
        for rule in rules
        if _rule_matches_request(rule, routing, grids_by_layer.get(rule.layer_id))
    ]
    if not matched:
        return LayerArbitrationVerdict(
            request_id=routing.request_id,
            config_hash=config_hash,
            winning_rule_id="default_control_fallback",
            winning_layer_id="control_fallback",
            winning_tier="control",
            assigned_arm=control_arm,
            bucket_slot=routing.bucket_slot,
            cache_hit=cache_hit,
            conflict_report=(),
            reason_codes=("NO_RULE_MATCHED_CONTROL",) + routing.reason_codes,
        )

    # Order-invariant ranking: tier priority DESC, weight DESC, rule_id ASC.
    ranked = sorted(
        matched,
        key=lambda r: (-TIER_PRIORITY[r.tier], -r.weight, r.rule_id),
    )
    winner = ranked[0]
    conflicts: list[ArbitrationConflict] = []
    for loser in ranked[1:]:
        supp_reason = (
            f"SUPPRESSED_BY_{winner.tier.upper()}"
            if TIER_PRIORITY[winner.tier] > TIER_PRIORITY[loser.tier]
            else "SUPPRESSED_BY_DETERMINISTIC_TIEBREAK"
        )
        conflicts.append(
            ArbitrationConflict(
                suppressed_rule_id=loser.rule_id,
                suppressed_layer_id=loser.layer_id,
                suppressed_tier=loser.tier,
                suppressed_arm=loser.arm,
                suppression_reason=supp_reason,
            )
        )

    reasons = list(routing.reason_codes)
    reasons.append(f"ARBITRATED_{winner.tier.upper()}")
    if conflicts:
        reasons.append("MULTI_RULE_CONFLICT_RESOLVED")

    return LayerArbitrationVerdict(
        request_id=routing.request_id,
        config_hash=config_hash,
        winning_rule_id=winner.rule_id,
        winning_layer_id=winner.layer_id,
        winning_tier=winner.tier,
        assigned_arm=winner.arm,
        bucket_slot=routing.bucket_slot,
        cache_hit=cache_hit,
        conflict_report=tuple(conflicts),
        reason_codes=tuple(reasons),
    )
