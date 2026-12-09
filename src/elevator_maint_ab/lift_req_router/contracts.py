"""Data contracts for elevator maintenance dispatch request routing and safety-domain checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


VALID_URGENCIES = frozenset(
    {
        "EMERGENCY_TRAPPED",
        "MAJOR_FAULT",
        "ROUTINE_PM",
        "ANNUAL_INSPECTION",
    }
)


@dataclass(frozen=True)
class SafetyDomainEnvelope:
    """Permitted equipment classes, technician certifications, and speed bounds."""

    allowed_equipment_classes: frozenset[str]
    allowed_technician_certs: frozenset[str]
    min_speed_mps: float = 0.25
    max_speed_mps: float = 10.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SafetyDomainEnvelope:
        bounds = raw.get("rated_speed_mps_bounds") or {}
        eq = raw.get("allowed_equipment_classes") or [
            "traction_passenger",
            "machine_roomless_passenger",
            "freight_traction",
            "hydraulic_villa",
            "hospital_bed_lift",
        ]
        certs = raw.get("allowed_technician_certs") or [
            "T1_ELECTRICAL",
            "T2_TRACTION",
            "T3_HYDRAULIC",
            "T4_RESCUE",
        ]
        return cls(
            allowed_equipment_classes=frozenset(str(x) for x in eq),
            allowed_technician_certs=frozenset(str(x) for x in certs),
            min_speed_mps=float(bounds.get("min", 0.25)),
            max_speed_mps=float(bounds.get("max", 10.0)),
        )


@dataclass(frozen=True)
class FlightWindowSpec:
    """Strict UTC half-open [effective_start, effective_end) experiment flight interval."""

    effective_start: str
    effective_end: str

    def to_dict(self) -> dict[str, str]:
        return {
            "effective_start": self.effective_start,
            "effective_end": self.effective_end,
        }


@dataclass(frozen=True)
class DispatchRequest:
    """Incoming property elevator maintenance technician recommendation request."""

    request_id: str
    property_id: str
    elevator_id: str
    district: str
    equipment_class: str
    cert_required: str
    rated_speed_mps: float
    urgency: str
    timestamp: str
    candidate_logits: tuple[float, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DispatchRequest:
        required_fields = (
            "request_id",
            "property_id",
            "elevator_id",
            "district",
            "equipment_class",
            "cert_required",
            "rated_speed_mps",
            "urgency",
            "timestamp",
        )
        missing = [name for name in required_fields if name not in raw or raw[name] in (None, "")]
        if missing:
            raise ValueError(f"Missing required dispatch request fields: {', '.join(missing)}")
        raw_logits = raw.get("candidate_logits") or []
        if not isinstance(raw_logits, list):
            raise ValueError("candidate_logits must be a list of numbers")
        try:
            speed = float(raw["rated_speed_mps"])
            logits = tuple(float(v) for v in raw_logits)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid numeric field in dispatch request: {exc}") from exc
        urgency = str(raw["urgency"]).strip().upper()
        if urgency not in VALID_URGENCIES:
            raise ValueError(f"Unsupported dispatch urgency: {urgency!r}")
        return cls(
            request_id=str(raw["request_id"]).strip(),
            property_id=str(raw["property_id"]).strip(),
            elevator_id=str(raw["elevator_id"]).strip(),
            district=str(raw["district"]).strip().lower(),
            equipment_class=str(raw["equipment_class"]).strip(),
            cert_required=str(raw["cert_required"]).strip().upper(),
            rated_speed_mps=speed,
            urgency=urgency,
            timestamp=str(raw["timestamp"]).strip(),
            candidate_logits=logits,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "property_id": self.property_id,
            "elevator_id": self.elevator_id,
            "district": self.district,
            "equipment_class": self.equipment_class,
            "cert_required": self.cert_required,
            "rated_speed_mps": self.rated_speed_mps,
            "urgency": self.urgency,
            "timestamp": self.timestamp,
            "candidate_logits": list(self.candidate_logits),
        }


@dataclass(frozen=True)
class RouterPolicyConfig:
    """Configuration for deterministic request hashing and domain checks."""

    global_salt: str
    total_slots: int
    envelope: SafetyDomainEnvelope
    default_window: FlightWindowSpec


@dataclass(frozen=True)
class RoutingEligibilityResult:
    """Output of UTC windowing, OOD domain validation, and salted slot hashing."""

    request_id: str
    property_id: str
    elevator_id: str
    district: str
    urgency: str
    utc_timestamp: str
    in_flight_window: bool
    ood_rejected: bool
    eligible_for_experiment: bool
    bucket_slot: int
    unit_hash_hex: str
    reason_codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "property_id": self.property_id,
            "elevator_id": self.elevator_id,
            "district": self.district,
            "urgency": self.urgency,
            "utc_timestamp": self.utc_timestamp,
            "in_flight_window": self.in_flight_window,
            "ood_rejected": self.ood_rejected,
            "eligible_for_experiment": self.eligible_for_experiment,
            "bucket_slot": self.bucket_slot,
            "unit_hash_hex": self.unit_hash_hex,
            "reason_codes": list(self.reason_codes),
        }
