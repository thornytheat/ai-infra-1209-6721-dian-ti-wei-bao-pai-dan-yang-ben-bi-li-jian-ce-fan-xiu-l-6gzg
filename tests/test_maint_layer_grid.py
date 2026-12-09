"""Unit tests for maint_layer_grid module."""

from __future__ import annotations

import unittest
from pathlib import Path

from elevator_maint_ab.core import ConfigCacheRegistry
from elevator_maint_ab.lift_req_router import RoutingEligibilityResult
from elevator_maint_ab.maint_layer_grid import LayerRuleSpec, MaintLayerGridService


POLICY_PATH = Path(__file__).resolve().parents[1] / "configs" / "dispatch_layer_policy.json"


def _make_routing(
    request_id: str = "REQ-2001",
    district: str = "pudong",
    urgency: str = "ROUTINE_PM",
    eligible: bool = True,
    bucket_slot: int = 120,
) -> RoutingEligibilityResult:
    return RoutingEligibilityResult(
        request_id=request_id,
        property_id="PROP-PD-108",
        elevator_id="ELEV-310115-0042",
        district=district,
        urgency=urgency,
        utc_timestamp="2026-12-06T00:30:00Z",
        in_flight_window=True,
        ood_rejected=not eligible,
        eligible_for_experiment=eligible,
        bucket_slot=bucket_slot,
        unit_hash_hex="abcdef0123456789",
        reason_codes=("ELIGIBLE_ROUTED",) if eligible else ("OOD_EQUIPMENT_DOMAIN",),
    )


class TestMaintLayerGrid(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ConfigCacheRegistry("hash-v1")
        self.service = MaintLayerGridService.from_policy_file(
            POLICY_PATH,
            cache_registry=self.registry,
        )

    def test_hamilton_slot_conservation_sums_to_total(self) -> None:
        summary = self.service.summarize_grid("hash-v1")
        for layer_info in summary["layers"].values():
            self.assertEqual(sum(layer_info["slot_counts"].values()), layer_info["total_slots"])
            self.assertEqual(layer_info["total_slots"], 1000)

    def test_order_invariant_four_tier_arbitration(self) -> None:
        rules = [
            LayerRuleSpec("ctrl_rule", "layer_a", "control", "control_nearest_cert", 0.2, ("pudong",)),
            LayerRuleSpec("ortho_rule", "layer_a", "orthogonal_layer", "treatment_skill_graph", 0.8, ("pudong",)),
            LayerRuleSpec("excl_rule", "layer_b", "exclusive_zone", "treatment_dual_senior_pair", 0.6, ("pudong",)),
        ]
        routing = _make_routing(bucket_slot=400)
        verdict_fwd = self.service.arbitrate(routing, rules_override=rules)
        verdict_rev = self.service.arbitrate(routing, rules_override=list(reversed(rules)))
        self.assertEqual(verdict_fwd.winning_rule_id, "excl_rule")
        self.assertEqual(verdict_fwd.winning_rule_id, verdict_rev.winning_rule_id)
        self.assertEqual(verdict_fwd.assigned_arm, verdict_rev.assigned_arm)
        self.assertGreaterEqual(len(verdict_fwd.conflict_report), 1)
        self.assertIn("MULTI_RULE_CONFLICT_RESOLVED", verdict_fwd.reason_codes)

    def test_emergency_safety_hold_overrides_exclusive_zone(self) -> None:
        routing = _make_routing(district="pudong", urgency="EMERGENCY_TRAPPED", bucket_slot=10)
        verdict = self.service.arbitrate(routing, config_hash="hash-v1")
        self.assertEqual(verdict.winning_tier, "emergency_safety_hold")
        self.assertEqual(verdict.winning_rule_id, "hold_trapped_rescue_override")
        self.assertEqual(verdict.assigned_arm, "control_nearest_cert")

    def test_ineligible_and_forced_breaker_fallback_to_control(self) -> None:
        inelig = self.service.arbitrate(_make_routing(eligible=False), config_hash="hash-v1")
        self.assertEqual(inelig.assigned_arm, "control_nearest_cert")
        self.assertIn("FALLBACK_CONTROL_ON_INELIGIBLE", inelig.reason_codes)

        forced = self.service.arbitrate(
            _make_routing(eligible=True),
            config_hash="hash-v1",
            forced_control_reason="FORCED_CONTROL_ON_BREAKER",
        )
        self.assertEqual(forced.assigned_arm, "control_nearest_cert")
        self.assertIn("FORCED_CONTROL_ON_BREAKER", forced.reason_codes)

    def test_cache_hit_and_invalidation_on_config_hash_change(self) -> None:
        v1 = self.service.arbitrate(_make_routing(), config_hash="hash-v1")
        v2 = self.service.arbitrate(_make_routing(), config_hash="hash-v1")
        self.assertFalse(v1.cache_hit)
        self.assertTrue(v2.cache_hit)
        self.registry.propagate_hash("hash-v2", reason="test_bump")
        v3 = self.service.arbitrate(_make_routing(), config_hash="hash-v2")
        self.assertFalse(v3.cache_hit)

    def test_invalid_tier_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            LayerRuleSpec.from_dict({"rule_id": "bad", "tier": "unknown_tier", "arm": "a", "weight": 0.5})


if __name__ == "__main__":
    unittest.main()
