"""Unit tests for lift_req_router module."""

from __future__ import annotations

import unittest
from pathlib import Path

from elevator_maint_ab.lift_req_router import (
    DispatchRequest,
    FlightWindowSpec,
    LiftReqRouterService,
)


POLICY_PATH = Path(__file__).resolve().parents[1] / "configs" / "dispatch_layer_policy.json"


class TestLiftReqRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.service = LiftReqRouterService.from_policy_file(POLICY_PATH)
        self.base_req = {
            "request_id": "REQ-1001",
            "property_id": "PROP-PD-108",
            "elevator_id": "ELEV-310115-0042",
            "district": "pudong",
            "equipment_class": "traction_passenger",
            "cert_required": "T2_TRACTION",
            "rated_speed_mps": 4.0,
            "urgency": "ROUTINE_PM",
            "timestamp": "2026-12-06T08:30:00+08:00",
            "candidate_logits": [3.2, 1.5, 0.4],
        }

    def test_deterministic_salted_bucketing(self) -> None:
        r1 = self.service.route_request(self.base_req, layer_salt="salt-a")
        r2 = self.service.route_request(self.base_req, layer_salt="salt-a")
        r3 = self.service.route_request(self.base_req, layer_salt="salt-b")
        self.assertEqual(r1.bucket_slot, r2.bucket_slot)
        self.assertEqual(r1.unit_hash_hex, r2.unit_hash_hex)
        self.assertTrue(0 <= r1.bucket_slot < 1000)
        self.assertNotEqual(r1.unit_hash_hex, r3.unit_hash_hex)

    def test_utc_half_open_window_and_timezone_equivalence(self) -> None:
        req_plus8 = dict(self.base_req, timestamp="2026-12-06T08:30:00+08:00")
        req_z = dict(self.base_req, timestamp="2026-12-06T00:30:00Z")
        res_plus8 = self.service.route_request(req_plus8)
        res_z = self.service.route_request(req_z)
        self.assertEqual(res_plus8.utc_timestamp, "2026-12-06T00:30:00Z")
        self.assertEqual(res_plus8.utc_timestamp, res_z.utc_timestamp)
        self.assertEqual(res_plus8.bucket_slot, res_z.bucket_slot)

        window = FlightWindowSpec("2026-12-01T00:00:00Z", "2026-12-31T00:00:00Z")
        at_start = self.service.route_request(
            dict(self.base_req, timestamp="2026-12-01T00:00:00Z"),
            window_override=window,
        )
        at_end = self.service.route_request(
            dict(self.base_req, timestamp="2026-12-31T00:00:00Z"),
            window_override=window,
        )
        self.assertTrue(at_start.in_flight_window)
        self.assertTrue(at_start.eligible_for_experiment)
        self.assertFalse(at_end.in_flight_window)
        self.assertFalse(at_end.eligible_for_experiment)
        self.assertIn("OUTSIDE_FLIGHT_WINDOW", at_end.reason_codes)

    def test_ood_non_elevator_equipment_and_invalid_cert_rejected(self) -> None:
        bad_eq = dict(self.base_req, equipment_class="escalator_heavy_overhaul", elevator_id="ESC-99")
        res_eq = self.service.route_request(bad_eq)
        self.assertTrue(res_eq.ood_rejected)
        self.assertFalse(res_eq.eligible_for_experiment)
        self.assertIn("OOD_EQUIPMENT_DOMAIN", res_eq.reason_codes)
        self.assertIn("OOD_NON_ELEVATOR_ASSET_ID", res_eq.reason_codes)

        bad_cert = dict(self.base_req, cert_required="EXPIRED_CERT", rated_speed_mps=15.0)
        res_cert = self.service.route_request(bad_cert)
        self.assertTrue(res_cert.ood_rejected)
        self.assertIn("OOD_CERT_INVALID", res_cert.reason_codes)
        self.assertIn("OOD_SPEED_ENVELOPE", res_cert.reason_codes)

    def test_emergency_trapped_flagged_in_reasons(self) -> None:
        emg = dict(self.base_req, urgency="EMERGENCY_TRAPPED")
        res = self.service.route_request(emg)
        self.assertTrue(res.eligible_for_experiment)
        self.assertIn("EMERGENCY_SAFETY_PRIORITY", res.reason_codes)

    def test_batch_invariance_across_mixed_requests(self) -> None:
        other = dict(self.base_req, request_id="REQ-1002", equipment_class="boiler_vessel")
        single = self.service.route_request(self.base_req)
        batched = self.service.route_batch([other, self.base_req])
        self.assertEqual(single, batched[1])

    def test_validation_rejects_naive_timestamp_and_missing_fields(self) -> None:
        with self.assertRaises(ValueError):
            self.service.route_request(dict(self.base_req, timestamp="2026-12-06T08:30:00"))
        with self.assertRaises(ValueError):
            DispatchRequest.from_dict({"request_id": "ONLY-ID"})


if __name__ == "__main__":
    unittest.main()
