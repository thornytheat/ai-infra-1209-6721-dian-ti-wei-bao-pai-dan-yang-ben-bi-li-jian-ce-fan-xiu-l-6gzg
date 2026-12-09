"""Salted SHA-256 bucketer, UTC half-open window evaluator, and elevator OOD guard."""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone

from .contracts import (
    DispatchRequest,
    FlightWindowSpec,
    RouterPolicyConfig,
    RoutingEligibilityResult,
    SafetyDomainEnvelope,
)


def normalize_utc_timestamp(raw_timestamp: str) -> datetime:
    """Normalize an ISO-8601 timestamp with Z or explicit offset into UTC datetime."""
    cleaned = raw_timestamp.strip()
    if not cleaned:
        raise ValueError("Dispatch timestamp must not be empty")
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        raise ValueError(f"Dispatch timestamp requires explicit timezone offset: {raw_timestamp!r}")
    return parsed.astimezone(timezone.utc)


def is_within_half_open_window(ts_utc: datetime, window: FlightWindowSpec) -> bool:
    """Evaluate strict half-open membership: start <= ts_utc < end."""
    start_dt = normalize_utc_timestamp(window.effective_start)
    end_dt = normalize_utc_timestamp(window.effective_end)
    if start_dt >= end_dt:
        raise ValueError(
            f"Invalid flight window [{window.effective_start}, {window.effective_end}): start >= end"
        )
    return start_dt <= ts_utc < end_dt


def compute_salted_slot(
    unit_key: str,
    global_salt: str,
    layer_salt: str,
    total_slots: int,
) -> tuple[int, str]:
    """Compute deterministic SHA-256 salted slot index in [0, total_slots)."""
    if total_slots <= 0:
        raise ValueError(f"total_slots must be positive, got {total_slots}")
    if not unit_key:
        raise ValueError("unit_key must be non-empty for salted bucketing")
    material = f"{global_salt}:{layer_salt}:{unit_key}".encode("utf-8")
    digest = hashlib.sha256(material).hexdigest()
    slot = int(digest[:16], 16) % total_slots
    return slot, digest[:16]


def inspect_safety_domain(
    req: DispatchRequest,
    envelope: SafetyDomainEnvelope,
) -> list[str]:
    """Inspect elevator class, certification, and speed bounds against OOD envelope."""
    reasons: list[str] = []
    if req.equipment_class not in envelope.allowed_equipment_classes:
        reasons.append("OOD_EQUIPMENT_DOMAIN")
    if req.cert_required not in envelope.allowed_technician_certs:
        reasons.append("OOD_CERT_INVALID")
    if not math.isfinite(req.rated_speed_mps) or not (
        envelope.min_speed_mps <= req.rated_speed_mps <= envelope.max_speed_mps
    ):
        reasons.append("OOD_SPEED_ENVELOPE")
    if not req.elevator_id.upper().startswith("ELEV-"):
        reasons.append("OOD_NON_ELEVATOR_ASSET_ID")
    return reasons


def evaluate_request_routing(
    req: DispatchRequest,
    policy: RouterPolicyConfig,
    layer_salt: str = "default-layer-salt",
    window_override: FlightWindowSpec | None = None,
) -> RoutingEligibilityResult:
    """Validate UTC flight window, domain OOD envelope, and assign deterministic slot."""
    active_window = window_override or policy.default_window
    ts_utc = normalize_utc_timestamp(req.timestamp)
    in_window = is_within_half_open_window(ts_utc, active_window)
    ood_reasons = inspect_safety_domain(req, policy.envelope)
    reason_codes = list(ood_reasons)
    if not in_window:
        reason_codes.append("OUTSIDE_FLIGHT_WINDOW")
    if req.urgency == "EMERGENCY_TRAPPED":
        reason_codes.append("EMERGENCY_SAFETY_PRIORITY")

    # Property + elevator identity ensures consistent treatment per physical shaft
    # regardless of timezone representation of the incoming request timestamp.
    unit_key = f"{req.property_id}:{req.elevator_id}:{ts_utc.strftime('%Y-%m-%d')}"
    slot, unit_hash = compute_salted_slot(
        unit_key=unit_key,
        global_salt=policy.global_salt,
        layer_salt=layer_salt,
        total_slots=policy.total_slots,
    )
    ood_rejected = len(ood_reasons) > 0
    eligible = in_window and not ood_rejected
    if not reason_codes:
        reason_codes.append("ELIGIBLE_ROUTED")
    return RoutingEligibilityResult(
        request_id=req.request_id,
        property_id=req.property_id,
        elevator_id=req.elevator_id,
        district=req.district,
        urgency=req.urgency,
        utc_timestamp=ts_utc.isoformat().replace("+00:00", "Z"),
        in_flight_window=in_window,
        ood_rejected=ood_rejected,
        eligible_for_experiment=eligible,
        bucket_slot=slot,
        unit_hash_hex=unit_hash,
        reason_codes=tuple(reason_codes),
    )
