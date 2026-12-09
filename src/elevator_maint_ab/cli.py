"""Command-line interface for elevator maintenance A/B routing and rework breaker."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from elevator_maint_ab.core import LiftStoreError

from .server import DispatchEngineRuntime, resolve_project_root


def _load_json_input(raw_arg: str) -> dict[str, Any]:
    candidate = Path(raw_arg)
    if candidate.is_file():
        data = json.loads(candidate.read_text(encoding="utf-8"))
    else:
        data = json.loads(raw_arg)
    if not isinstance(data, dict):
        raise ValueError("CLI input payload must decode to a JSON object")
    return data


def run_demo_scenario(runtime: DispatchEngineRuntime) -> dict[str, Any]:
    """Run normal end-to-end flight publish, dispatch routing, and healthy guard check."""
    sample_dir = resolve_project_root() / "sample_data"
    flights = json.loads((sample_dir / "experiment_flights.json").read_text(encoding="utf-8"))
    requests = json.loads((sample_dir / "dispatch_requests.json").read_text(encoding="utf-8"))
    telemetry = json.loads((sample_dir / "rework_telemetry_7d.json").read_text(encoding="utf-8"))

    first_flight = dict(flights["flights"][0])
    first_flight["expected_version"] = 0
    pub_receipt = runtime.publish_experiment(first_flight)
    routed = [runtime.route_dispatch_request(req) for req in requests["normal_requests"]]
    guard_res = runtime.evaluate_guardrail(telemetry["normal_window"])
    journal_res = runtime.query_journal(limit=20)
    return {
        "scenario": "demo_normal",
        "publish_receipt": pub_receipt,
        "routed_requests": routed,
        "guard_evaluation": guard_res,
        "journal_summary": journal_res["summary"],
    }


def run_degraded_scenario(runtime: DispatchEngineRuntime) -> dict[str, Any]:
    """Run degraded/dirty inputs, extreme logits, Welford edge cases, and rework breaker trip."""
    sample_dir = resolve_project_root() / "sample_data"
    flights = json.loads((sample_dir / "experiment_flights.json").read_text(encoding="utf-8"))
    requests = json.loads((sample_dir / "dispatch_requests.json").read_text(encoding="utf-8"))
    telemetry = json.loads((sample_dir / "rework_telemetry_7d.json").read_text(encoding="utf-8"))

    f1 = dict(flights["flights"][0])
    f1["expected_version"] = 0
    pub1 = runtime.publish_experiment(f1)

    # Second flight overlaps first flight effective window -> explicitly flagged.
    f2 = dict(flights["flights"][1])
    f2["expected_version"] = pub1["version"]
    pub2 = runtime.publish_experiment(f2)

    degraded_routes = [
        runtime.route_dispatch_request(req) for req in requests["degraded_requests"]
    ]
    zero_var_eval = runtime.evaluate_guardrail(telemetry["degraded_scenarios"]["zero_variance_stream"])
    empty_eval = runtime.evaluate_guardrail(telemetry["degraded_scenarios"]["empty_traffic_bucket"])
    spike_eval = runtime.evaluate_guardrail(telemetry["degraded_scenarios"]["rework_spike_and_srm"])

    post_trip_route = runtime.route_dispatch_request(requests["normal_requests"][0])
    export_dest = Path(tempfile.gettempdir()) / "ema_degraded_journal.json"
    journal_res = runtime.query_journal(limit=50, export_path=str(export_dest))
    return {
        "scenario": "degraded_resilience",
        "initial_publish": pub1,
        "overlapping_publish": pub2,
        "degraded_routes": degraded_routes,
        "zero_variance_guard": zero_var_eval,
        "empty_traffic_guard": empty_eval,
        "rework_spike_trip": spike_eval,
        "post_trip_failover_route": post_trip_route,
        "journal_export": journal_res["export"],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="elevator_maint_ab",
        description="Elevator maintenance technician dispatch A/B routing and rework breaker CLI",
    )
    parser.add_argument("--db-path", default=None, help="Path to SQLite WAL state file")
    parser.add_argument("--policy-dir", default=None, help="Path to policy JSON config directory")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal end-to-end sample dispatch routing workflow")
    sub.add_parser("degraded", help="Run degraded OOD, SRM, and rework circuit-breaker workflow")

    p_route = sub.add_parser("route", help="Route a single dispatch request JSON")
    p_route.add_argument("--input", required=True, help="JSON file path or inline JSON object")

    p_guard = sub.add_parser("guard", help="Evaluate SRM and 7-day rework telemetry JSON")
    p_guard.add_argument("--input", required=True, help="JSON file path or inline JSON object")

    p_pub = sub.add_parser("publish", help="Publish experiment flight JSON with optimistic lock")
    p_pub.add_argument("--input", required=True, help="JSON file path or inline JSON object")

    p_rb = sub.add_parser("rollback", help="Roll back active experiment flight to control")
    p_rb.add_argument("--input", required=True, help="JSON file path or inline JSON object")

    p_jrn = sub.add_parser("journal", help="Inspect or export routing verdicts and vouchers")
    p_jrn.add_argument("--kind", default=None, help="Filter by entry kind")
    p_jrn.add_argument("--config-hash", default=None, help="Filter by config_hash")
    p_jrn.add_argument("--limit", type=int, default=100, help="Maximum entries to return")
    p_jrn.add_argument("--export", default=None, help="Optional atomic JSON export path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = args.db_path or (
        Path(tempfile.gettempdir()) / f"ema_cli_{args.command}.sqlite3"
        if args.command in {"demo", "degraded"}
        else None
    )
    if args.command in {"demo", "degraded"} and args.db_path is None and Path(db_path).exists():
        Path(db_path).unlink()

    runtime = DispatchEngineRuntime(db_path=db_path, policy_dir=args.policy_dir)
    try:
        if args.command == "demo":
            result = run_demo_scenario(runtime)
        elif args.command == "degraded":
            result = run_degraded_scenario(runtime)
        elif args.command == "route":
            result = runtime.route_dispatch_request(_load_json_input(args.input))
        elif args.command == "guard":
            result = runtime.evaluate_guardrail(_load_json_input(args.input))
        elif args.command == "publish":
            result = runtime.publish_experiment(_load_json_input(args.input))
        elif args.command == "rollback":
            result = runtime.rollback_experiment(_load_json_input(args.input))
        elif args.command == "journal":
            result = runtime.query_journal(
                entry_kind=args.kind,
                config_hash=args.config_hash,
                limit=args.limit,
                export_path=args.export,
            )
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (LiftStoreError, ValueError, json.JSONDecodeError) as exc:
        err_payload = {
            "error": {
                "code": getattr(exc, "code", "CLI_EXECUTION_ERROR"),
                "message": str(exc),
            }
        }
        print(json.dumps(err_payload, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        runtime.close()


if __name__ == "__main__":
    sys.exit(main())
