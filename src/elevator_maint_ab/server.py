"""Standard-library ThreadingHTTPServer and runtime orchestration for elevator_maint_ab."""

from __future__ import annotations

import json
import os
import signal
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from elevator_maint_ab.core import LiftStoreError, LiftWalStore
from elevator_maint_ab.lift_ab_journal import LiftAbJournalService
from elevator_maint_ab.lift_exp_store import LiftExpStoreService
from elevator_maint_ab.lift_req_router import FlightWindowSpec, LiftReqRouterService
from elevator_maint_ab.maint_layer_grid import MaintLayerGridService
from elevator_maint_ab.maint_srm_check import MaintSrmCheckService
from elevator_maint_ab.maint_uplift_cal import MaintUpliftCalService
from elevator_maint_ab.rework_breaker import ReworkBreakerService
from elevator_maint_ab.rework_stream_guard import ReworkStreamGuardService


def resolve_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class DispatchEngineRuntime:
    """Wires the seven independent modules through their public service facades."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_dir: str | Path | None = None,
    ) -> None:
        base_dir = Path(
            policy_dir
            or os.environ.get("EMA_POLICY_DIR")
            or (resolve_project_root() / "configs")
        )
        layer_policy = base_dir / "dispatch_layer_policy.json"
        guard_policy = base_dir / "rework_guard_policy.json"

        self.store = LiftWalStore(db_path=db_path)
        self.router = LiftReqRouterService.from_policy_file(layer_policy)
        self.layer_grid = MaintLayerGridService.from_policy_file(
            layer_policy,
            cache_registry=self.store.cache_registry,
        )
        self.srm_check = MaintSrmCheckService.from_policy_file(guard_policy)
        self.breaker = ReworkBreakerService.from_policy_file(
            guard_policy,
            cache_registry=self.store.cache_registry,
        )
        self.uplift_cal = MaintUpliftCalService.from_policy_file(guard_policy)
        self.stream_guard = ReworkStreamGuardService.from_policy_file(
            guard_policy,
            cache_registry=self.store.cache_registry,
        )
        self.journal = LiftAbJournalService(self.store)
        self.exp_store = LiftExpStoreService(
            store=self.store,
            layer_grid=self.layer_grid,
            breaker=self.breaker,
            journal=self.journal,
        )

    def route_dispatch_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        snapshot = self.store.get_snapshot()
        window_override = None
        control_arm = self.layer_grid.control_arm
        forced_reason: str | None = None

        if snapshot is not None:
            window_override = FlightWindowSpec(
                effective_start=snapshot["effective_start"],
                effective_end=snapshot["effective_end"],
            )
            control_arm = snapshot["control_arm"]
            if snapshot["status"] == "ROLLED_BACK":
                forced_reason = "FORCED_CONTROL_AFTER_ROLLBACK"

        routing = self.router.route_request(
            payload,
            window_override=window_override,
        )
        calibration_dict: dict[str, Any] | None = None
        logits = payload.get("candidate_logits")
        if isinstance(logits, list) and logits:
            cal = self.uplift_cal.calibrate_logits(logits)
            calibration_dict = cal.to_dict()
            if cal.ood_rejected and forced_reason is None:
                forced_reason = "FORCED_CONTROL_OOD_HELMHOLTZ"

        active_hash = (
            snapshot["config_hash"]
            if snapshot is not None
            else self.store.cache_registry.active_hash
        )
        experiment_id = payload.get("experiment_id") or "exp_skill_graph_v3"
        breaker_snap = self.breaker.get_snapshot(
            experiment_id=experiment_id,
            config_hash=active_hash,
        )
        if breaker_snap.state == "OPEN" and forced_reason is None:
            forced_reason = "FORCED_CONTROL_ON_BREAKER"

        # Scoped guard: only the active config_hash scopes are consulted, so
        # stale-version evaluations can never force the new strategy to control.
        equipment_class = str(payload.get("equipment_class") or "").strip()
        if (
            forced_reason is None
            and equipment_class
            and self.stream_guard.is_scope_open(experiment_id, active_hash, equipment_class)
        ):
            forced_reason = "FORCED_CONTROL_ON_SCOPED_BREAKER"

        verdict = self.layer_grid.arbitrate(
            routing=routing,
            config_hash=active_hash,
            forced_control_reason=forced_reason,
        )
        if forced_reason and verdict.assigned_arm != control_arm:
            # Ensure control arm matches published snapshot control_arm.
            self.layer_grid.control_arm = control_arm
            verdict = self.layer_grid.arbitrate(
                routing=routing,
                config_hash=active_hash,
                forced_control_reason=forced_reason,
            )

        record = self.journal.record_verdict(verdict, calibration_meta=calibration_dict)
        return {
            "routing": routing.to_dict(),
            "calibration": calibration_dict,
            "verdict": verdict.to_dict(),
            "journal_entry_id": record.entry_id,
        }

    def evaluate_guardrail(self, payload: dict[str, Any]) -> dict[str, Any]:
        srm_report = self.srm_check.evaluate(payload)
        snapshot = self.store.get_snapshot()
        active_hash = (
            snapshot["config_hash"]
            if snapshot is not None
            else self.store.cache_registry.active_hash
        )
        decision = self.breaker.evaluate_guard(srm_report, config_hash=active_hash)
        rollback_receipt = None
        if decision.tripped and decision.voucher is not None:
            self.journal.record_voucher(decision.voucher)
            if snapshot is not None and snapshot["status"] != "ROLLED_BACK":
                rollback_receipt = self.exp_store.rollback_flight(
                    {
                        "expected_version": snapshot["version"],
                        "reason_code": ",".join(decision.reason_codes),
                        "voucher_id": decision.voucher.voucher_id,
                        "fallback_arm": decision.voucher.fallback_control_arm,
                    }
                ).to_dict()
        return {
            "srm_report": srm_report.to_dict(),
            "breaker_decision": decision.to_dict(),
            "rollback_receipt": rollback_receipt,
        }

    def publish_experiment(self, payload: dict[str, Any]) -> dict[str, Any]:
        receipt = self.exp_store.publish_flight(payload)
        return receipt.to_dict()

    def ingest_stream_chunk(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ingest one out-of-order telemetry chunk into the scoped stream guard."""
        return self.stream_guard.ingest_chunk(payload).to_dict()

    def finalize_stream_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Finalize a telemetry batch: scoped adjudication + idempotent vouchers."""
        outcome = self.stream_guard.finalize_batch(payload)
        for voucher in outcome.vouchers:
            self.journal.record_scoped_voucher(voucher)
        return outcome.to_dict()

    def rollback_experiment(self, payload: dict[str, Any]) -> dict[str, Any]:
        receipt = self.exp_store.rollback_flight(payload)
        return receipt.to_dict()

    def query_journal(
        self,
        entry_kind: str | None = None,
        config_hash: str | None = None,
        limit: int = 100,
        export_path: str | None = None,
    ) -> dict[str, Any]:
        entries = self.journal.list_entries(
            entry_kind=entry_kind,
            config_hash=config_hash,
            limit=limit,
        )
        summary = self.journal.get_summary()
        export_info = (
            self.journal.export_atomic(export_path, entry_kind=entry_kind, limit=limit).to_dict()
            if export_path
            else None
        )
        return {
            "summary": summary.to_dict(),
            "entries": entries,
            "export": export_info,
            "experiment_state": self.exp_store.get_active_state(),
        }

    def health_snapshot(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "elevator_maint_ab",
            "wal_mode": self.store.status.journal_mode,
            "wal_fallback": self.store.status.fallback_mode,
            "active_config_hash": self.store.cache_registry.active_hash,
        }

    def close(self) -> None:
        self.store.close()


ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service and SQLite WAL health check"},
    {"method": "GET", "path": "/routes", "description": "Available API endpoint catalog"},
    {"method": "POST", "path": "/api/lift/route", "description": "Deterministic dispatch request routing and arbitration"},
    {"method": "POST", "path": "/api/lift/guard/eval", "description": "Chi-square SRM, Welford variance, and rework breaker evaluation"},
    {"method": "POST", "path": "/api/lift/guard/stream/chunk", "description": "Order-invariant chunked telemetry ingestion into scoped stream guard"},
    {"method": "POST", "path": "/api/lift/guard/stream/finalize", "description": "Idempotent scoped batch adjudication and rollback voucher issuance"},
    {"method": "POST", "path": "/api/lift/exp/publish", "description": "Optimistic-locked experiment flight publish and cache propagation"},
    {"method": "POST", "path": "/api/lift/exp/rollback", "description": "Optimistic-locked experiment rollback and control failover"},
    {"method": "GET", "path": "/api/lift/journal", "description": "Config-hash-bound routing verdicts and rollback vouchers"},
]


def make_handler_class(runtime: DispatchEngineRuntime) -> type[BaseHTTPRequestHandler]:
    """Create HTTP handler class bound to a DispatchEngineRuntime instance."""

    class ElevatorMaintHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_error_json(
            self,
            status_code: int,
            code: str,
            message: str,
            detail: dict[str, Any] | None = None,
        ) -> None:
            self._send_json(
                status_code,
                {
                    "error": {
                        "code": code,
                        "message": message,
                        "detail": detail or {},
                    }
                },
            )

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                raise ValueError("Missing Content-Length header")
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length header") from exc
            if length <= 0 or length > 2 * 1024 * 1024:
                raise ValueError(f"Unsupported request payload size: {length}")
            raw_bytes = self.rfile.read(length)
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"Malformed JSON payload: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object")
            return parsed

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/healthz":
                self._send_json(HTTPStatus.OK, runtime.health_snapshot())
                return
            if parsed.path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
                return
            if parsed.path == "/api/lift/journal":
                qs = parse_qs(parsed.query)
                kind = qs.get("kind", [None])[0]
                cfg_hash = qs.get("config_hash", [None])[0]
                export_path = qs.get("export_path", [None])[0]
                raw_limit = qs.get("limit", ["100"])[0]
                try:
                    limit = int(raw_limit)
                except ValueError:
                    self._send_error_json(
                        HTTPStatus.BAD_REQUEST,
                        "INVALID_QUERY_PARAM",
                        f"limit must be an integer, got {raw_limit!r}",
                    )
                    return
                self._send_json(
                    HTTPStatus.OK,
                    runtime.query_journal(
                        entry_kind=kind,
                        config_hash=cfg_hash,
                        limit=limit,
                        export_path=export_path,
                    ),
                )
                return
            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                "ROUTE_NOT_FOUND",
                f"Unknown GET path: {parsed.path}",
            )

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "INVALID_JSON_PAYLOAD", str(exc))
                return

            try:
                if parsed.path == "/api/lift/route":
                    self._send_json(HTTPStatus.OK, runtime.route_dispatch_request(body))
                    return
                if parsed.path == "/api/lift/guard/eval":
                    self._send_json(HTTPStatus.OK, runtime.evaluate_guardrail(body))
                    return
                if parsed.path == "/api/lift/guard/stream/chunk":
                    self._send_json(HTTPStatus.OK, runtime.ingest_stream_chunk(body))
                    return
                if parsed.path == "/api/lift/guard/stream/finalize":
                    self._send_json(HTTPStatus.OK, runtime.finalize_stream_batch(body))
                    return
                if parsed.path == "/api/lift/exp/publish":
                    self._send_json(HTTPStatus.OK, runtime.publish_experiment(body))
                    return
                if parsed.path == "/api/lift/exp/rollback":
                    self._send_json(HTTPStatus.OK, runtime.rollback_experiment(body))
                    return
            except LiftStoreError as exc:
                status = (
                    HTTPStatus.CONFLICT
                    if exc.code == "STALE_VERSION_CONFLICT"
                    else HTTPStatus.BAD_REQUEST
                )
                self._send_error_json(status, exc.code, exc.message, exc.detail)
                return
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "VALIDATION_ERROR", str(exc))
                return

            self._send_error_json(
                HTTPStatus.NOT_FOUND,
                "ROUTE_NOT_FOUND",
                f"Unknown POST path: {parsed.path}",
            )

    return ElevatorMaintHandler


def create_http_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path | None = None,
    policy_dir: str | Path | None = None,
) -> tuple[ThreadingHTTPServer, DispatchEngineRuntime]:
    runtime = DispatchEngineRuntime(db_path=db_path, policy_dir=policy_dir)
    handler_cls = make_handler_class(runtime)
    server = ThreadingHTTPServer((host, port), handler_cls)
    return server, runtime


def main() -> int:
    host = os.environ.get("EMA_HOST", "0.0.0.0")
    port = int(os.environ.get("EMA_PORT", "8000"))
    server, runtime = create_http_server(host=host, port=port)

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        server.shutdown()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
