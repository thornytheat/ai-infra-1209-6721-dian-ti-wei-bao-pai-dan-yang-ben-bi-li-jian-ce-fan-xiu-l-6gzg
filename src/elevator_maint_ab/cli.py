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


def _expand_stream_sample(sample: dict[str, Any]) -> list[dict[str, Any]]:
    """Deterministically expand compact class evidence specs into observation dicts."""
    events: list[dict[str, Any]] = []
    seq = 0
    for spec in sample["class_evidence_specs"]:
        equipment_class = spec["equipment_class"]
        for outcome in spec["arm_outcomes"]:
            for idx in range(int(outcome["count"])):
                events.append(
                    {
                        "equipment_class": equipment_class,
                        "arm": outcome["arm"],
                        "reworked_7d": idx < int(outcome["reworked"]),
                        "latency_ms": 140.0 + float(seq % 7),
                        "observed_at": f"2026-12-0{(seq % 6) + 1}T08:{seq % 60:02d}:00Z",
                    }
                )
                seq += 1
    return events


def run_stream_guard_scenario(runtime: DispatchEngineRuntime) -> dict[str, Any]:
    """Run chunked out-of-order scoped guard ingest, idempotent finalize, and version switch."""
    sample_dir = resolve_project_root() / "sample_data"
    flights = json.loads((sample_dir / "experiment_flights.json").read_text(encoding="utf-8"))
    requests = json.loads((sample_dir / "dispatch_requests.json").read_text(encoding="utf-8"))
    stream_sample = json.loads((sample_dir / "rework_stream_batches.json").read_text(encoding="utf-8"))

    f1 = dict(flights["flights"][0])
    f1["expected_version"] = 0
    pub1 = runtime.publish_experiment(f1)

    header = dict(stream_sample["batch_header"])
    events = _expand_stream_sample(stream_sample)
    chunk_count = int(stream_sample.get("chunk_count", 3))
    chunks: list[list[dict[str, Any]]] = [[] for _ in range(chunk_count)]
    for idx, event in enumerate(events):
        chunks[idx % chunk_count].append(event)

    # Out-of-order ingestion with one duplicated chunk (retry).
    ingest_order = [chunk_count - 1, chunk_count - 1] + list(range(chunk_count - 1))
    ingest_receipts = []
    for chunk_idx in ingest_order:
        payload = dict(header)
        payload["chunk_id"] = f"chunk-{chunk_idx:03d}"
        payload["observations"] = chunks[chunk_idx]
        ingest_receipts.append(runtime.ingest_stream_chunk(payload))

    finalize_payload = {"batch_id": header["batch_id"], "experiment_id": header["experiment_id"]}
    first_outcome = runtime.finalize_stream_batch(finalize_payload)
    retry_outcome = runtime.finalize_stream_batch(finalize_payload)

    scoped_forced = runtime.route_dispatch_request(requests["normal_requests"][0])
    healthy_class_route = runtime.route_dispatch_request(requests["normal_requests"][2])

    # Concurrent-style version switch: publish v2, old batch must not affect new dispatch.
    f2 = dict(flights["flights"][1])
    f2["expected_version"] = pub1["version"]
    pub2 = runtime.publish_experiment(f2)
    switched_request = dict(requests["normal_requests"][0])
    switched_request["request_id"] = "REQ-SH-9001B"
    switched_request["timestamp"] = "2026-12-12T08:30:00+08:00"
    after_switch_route = runtime.route_dispatch_request(switched_request)

    journal_res = runtime.query_journal(limit=50)
    return {
        "scenario": "stream_guard_scoped_rollback",
        "initial_publish": pub1,
        "ingest_receipts": ingest_receipts,
        "first_finalize": first_outcome,
        "retry_finalize": retry_outcome,
        "scoped_forced_route": scoped_forced,
        "healthy_class_route": healthy_class_route,
        "second_publish": pub2,
        "after_switch_route": after_switch_route,
        "journal_summary": journal_res["summary"],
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
    sub.add_parser("streamdemo", help="Run chunked scoped stream-guard ingest and idempotent finalize workflow")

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
        if args.command in {"demo", "degraded", "streamdemo"}
        else None
    )
    if args.command in {"demo", "degraded", "streamdemo"} and args.db_path is None and Path(db_path).exists():
        Path(db_path).unlink()

    runtime = DispatchEngineRuntime(db_path=db_path, policy_dir=args.policy_dir)
    try:
        if args.command == "demo":
            result = run_demo_scenario(runtime)
        elif args.command == "degraded":
            result = run_degraded_scenario(runtime)
        elif args.command == "streamdemo":
            result = run_stream_guard_scenario(runtime)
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
