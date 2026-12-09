"""Service facade for elevator maintenance dispatch request routing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .contracts import (
    DispatchRequest,
    FlightWindowSpec,
    RouterPolicyConfig,
    RoutingEligibilityResult,
    SafetyDomainEnvelope,
)
from .salted_bucketer import evaluate_request_routing, normalize_utc_timestamp


class LiftReqRouterService:
    """Stateless, batch-invariant dispatch request router."""

    def __init__(self, policy: RouterPolicyConfig) -> None:
        self.policy = policy

    @classmethod
    def from_policy_file(
        cls,
        policy_path: str | Path,
        default_window: FlightWindowSpec | None = None,
    ) -> LiftReqRouterService:
        raw = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        envelope = SafetyDomainEnvelope.from_dict(raw)
        window = default_window or FlightWindowSpec(
            effective_start="2026-12-01T00:00:00Z",
            effective_end="2026-12-31T00:00:00Z",
        )
        cfg = RouterPolicyConfig(
            global_salt=str(raw.get("salt_secret", "elev-maint-dispatch-2026-salt")),
            total_slots=int(raw.get("total_slots_per_layer", 1000)),
            envelope=envelope,
            default_window=window,
        )
        return cls(cfg)

    def normalize_utc(self, raw_timestamp: str) -> str:
        """Convert any offset ISO-8601 timestamp into canonical UTC Z notation."""
        return normalize_utc_timestamp(raw_timestamp).isoformat().replace("+00:00", "Z")

    def route_request(
        self,
        raw_request: dict[str, Any] | DispatchRequest,
        layer_salt: str = "salt-recall-grid-2026",
        window_override: FlightWindowSpec | None = None,
    ) -> RoutingEligibilityResult:
        """Validate and assign a single dispatch request deterministically."""
        req = (
            raw_request
            if isinstance(raw_request, DispatchRequest)
            else DispatchRequest.from_dict(raw_request)
        )
        return evaluate_request_routing(
            req=req,
            policy=self.policy,
            layer_salt=layer_salt,
            window_override=window_override,
        )

    def route_batch(
        self,
        raw_requests: list[dict[str, Any] | DispatchRequest],
        layer_salt: str = "salt-recall-grid-2026",
        window_override: FlightWindowSpec | None = None,
    ) -> list[RoutingEligibilityResult]:
        """Route a batch of dispatch requests with strict per-request batch invariance."""
        return [
            self.route_request(
                raw_request=item,
                layer_salt=layer_salt,
                window_override=window_override,
            )
            for item in raw_requests
        ]
