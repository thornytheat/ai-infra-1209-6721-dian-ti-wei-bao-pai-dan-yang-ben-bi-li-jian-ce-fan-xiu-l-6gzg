"""Unit and integration tests for the rework_stream_guard module.

Covers the seven production requirements:

1. Re-chunking the same rework evidence must not change breaker conclusions
   (split invariance -> no false trips from a different cut).
2. A stale-config batch finalized after a version switch must not roll back the
   freshly published strategy (quarantine).
3. Out-of-order chunked ingestion of 100k observations matches the whole-batch
   conclusion and stays within a 32 MB added-peak-memory budget.
4. Concurrent version switches: old-version evaluation never affects the new
   strategy's actual dispatching.
5. Retrying the same batch evaluation never issues duplicate rollback vouchers.
6. Partial evidence rolls back only the breaching equipment class; healthy
   classes stay in the experiment (no district-wide shutdown, no waiting for
   all classes to report).
7. Under incomplete evidence the system adjudicates deterministically.
"""

from __future__ import annotations

import json
import random
import tempfile
import threading
import tracemalloc
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from elevator_maint_ab.core import ConfigCacheRegistry, LiftStoreError
from elevator_maint_ab.rework_stream_guard import (
    ADJUDICATED_HOLD_HEALTHY,
    ADJUDICATED_HOLD_INSUFFICIENT_EVIDENCE,
    ADJUDICATED_ROLLBACK_SCOPE,
    ALREADY_OPEN_NO_DUPLICATE_VOUCHER,
    STALE_CONFIG_BATCH_QUARANTINED,
    ReworkStreamGuardService,
    StreamGuardPolicy,
)
from elevator_maint_ab.server import DispatchEngineRuntime, create_http_server


PROJECT_ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = PROJECT_ROOT / "configs" / "rework_guard_policy.json"
SAMPLE_DIR = PROJECT_ROOT / "sample_data"

EXPECTED_RATIOS = {
    "control_nearest_cert": 0.20,
    "treatment_skill_graph": 0.45,
    "treatment_sla_boost": 0.35,
}
CLASSES = ("traction_passenger", "machine_roomless_passenger", "hospital_bed_lift")
ARMS = ("control_nearest_cert", "treatment_skill_graph", "treatment_sla_boost")
ARM_WEIGHTS = (0.20, 0.45, 0.35)


def _random_events(total: int, seed: int) -> list[dict]:
    """Deterministically generate observations; traction+skill arm breaches rework."""
    rng = random.Random(seed)
    events: list[dict] = []
    for i in range(total):
        equipment_class = CLASSES[i % 3]
        arm = rng.choices(ARMS, weights=ARM_WEIGHTS, k=1)[0]
        rework_p = 0.15 if (equipment_class == "traction_passenger" and arm == "treatment_skill_graph") else 0.03
        events.append(
            {
                "equipment_class": equipment_class,
                "arm": arm,
                "reworked_7d": rng.random() < rework_p,
                "latency_ms": 140.0 + rng.random() * 8.0,
                "observed_at": f"2026-12-{(i % 6) + 1:02d}T08:{i % 60:02d}:{(i * 7) % 60:02d}Z",
            }
        )
    return events


def _iter_random_chunks(total: int, chunk_size: int, seed: int):
    """Lazily yield event chunks so the memory test never materializes all events."""
    rng = random.Random(seed)
    chunk: list[dict] = []
    for i in range(total):
        equipment_class = CLASSES[i % 3]
        arm = rng.choices(ARMS, weights=ARM_WEIGHTS, k=1)[0]
        rework_p = 0.15 if (equipment_class == "traction_passenger" and arm == "treatment_skill_graph") else 0.03
        chunk.append(
            {
                "equipment_class": equipment_class,
                "arm": arm,
                "reworked_7d": rng.random() < rework_p,
                "latency_ms": 140.0 + rng.random() * 8.0,
                "observed_at": f"2026-12-{(i % 6) + 1:02d}T08:{i % 60:02d}:{(i * 7) % 60:02d}Z",
            }
        )
        if len(chunk) >= chunk_size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def _spec_events(specs: list[tuple[str, list[tuple[str, int, int]]]], start_seq: int = 0) -> list[dict]:
    """Expand (class, [(arm, count, reworked)]) specs into deterministic observations."""
    events: list[dict] = []
    seq = start_seq
    for equipment_class, arm_outcomes in specs:
        for arm, count, reworked in arm_outcomes:
            for idx in range(count):
                events.append(
                    {
                        "equipment_class": equipment_class,
                        "arm": arm,
                        "reworked_7d": idx < reworked,
                        "latency_ms": 140.0 + float(seq % 7),
                        "observed_at": f"2026-12-{(seq % 6) + 1:02d}T08:{seq % 60:02d}:{(seq * 7) % 60:02d}Z",
                    }
                )
                seq += 1
    return events


def _breaching_specs() -> list[tuple[str, list[tuple[str, int, int]]]]:
    return [
        ("traction_passenger", [("control_nearest_cert", 20, 1), ("treatment_skill_graph", 40, 7), ("treatment_sla_boost", 30, 1)]),
        ("machine_roomless_passenger", [("control_nearest_cert", 20, 1), ("treatment_skill_graph", 40, 1), ("treatment_sla_boost", 30, 1)]),
        ("hospital_bed_lift", [("control_nearest_cert", 2, 0), ("treatment_skill_graph", 3, 1)]),
    ]


def _make_service(active_hash: str = "hash-guard-01") -> ReworkStreamGuardService:
    return ReworkStreamGuardService.from_policy_file(
        POLICY_PATH,
        cache_registry=ConfigCacheRegistry(active_hash),
    )


def _evaluate_events(events: list[dict], chunk_sizes: list[int], active_hash: str) -> dict:
    """Ingest events in the given chunking and return the comparable outcome projection."""
    service = _make_service(active_hash)
    cursor = 0
    for chunk_no, size in enumerate(chunk_sizes):
        chunk = events[cursor : cursor + size]
        cursor += size
        service.ingest_chunk(
            {
                "batch_id": "B-INV",
                "experiment_id": "exp_skill_graph_v3",
                "chunk_id": f"chunk-{chunk_no:05d}",
                "expected_ratios": EXPECTED_RATIOS,
                "observations": chunk,
            }
        )
    assert cursor == len(events)
    outcome = service.finalize_batch({"batch_id": "B-INV", "experiment_id": "exp_skill_graph_v3"})
    return _projection(outcome.to_dict())


def _projection(outcome: dict) -> dict:
    return {
        "quarantined": outcome["quarantined"],
        "total_events": outcome["total_events"],
        "rolled_back_classes": outcome["rolled_back_classes"],
        "held_classes": outcome["held_classes"],
        "class_decisions": [
            {
                "equipment_class": d["equipment_class"],
                "state": d["state"],
                "tripped": d["tripped"],
                "applied": d["applied"],
                "adjudication_code": d["adjudication_code"],
                "reason_codes": d["reason_codes"],
                "voucher_id": d["voucher_id"],
                "total_observed": d["total_observed"],
                "control_rework_rate_7d": d["control_rework_rate_7d"],
                "treatment_rework_rate_7d": d["treatment_rework_rate_7d"],
                "chi_square_stat": d["chi_square_stat"],
                "latency_status_code": d["latency_status_code"],
            }
            for d in outcome["class_decisions"]
        ],
        "voucher_ids": [v["voucher_id"] for v in outcome["vouchers"]],
        "voucher_signatures": [v["signature_sha256"] for v in outcome["vouchers"]],
    }


def _make_runtime(tmp_dir: str) -> DispatchEngineRuntime:
    return DispatchEngineRuntime(
        db_path=Path(tmp_dir) / "guard.sqlite3",
        policy_dir=PROJECT_ROOT / "configs",
    )


def _publish_v1(runtime: DispatchEngineRuntime) -> dict:
    flights = json.loads((SAMPLE_DIR / "experiment_flights.json").read_text(encoding="utf-8"))
    payload = dict(flights["flights"][0], expected_version=0)
    return runtime.publish_experiment(payload)


def _publish_v2(runtime: DispatchEngineRuntime, expected_version: int) -> dict:
    flights = json.loads((SAMPLE_DIR / "experiment_flights.json").read_text(encoding="utf-8"))
    payload = dict(flights["flights"][1], expected_version=expected_version)
    return runtime.publish_experiment(payload)


def _traction_request_v2_window() -> dict:
    requests = json.loads((SAMPLE_DIR / "dispatch_requests.json").read_text(encoding="utf-8"))
    req = dict(requests["normal_requests"][0])
    req["request_id"] = "REQ-SH-9001B"
    req["timestamp"] = "2026-12-12T08:30:00+08:00"
    return req


class TestSplitInvariance(unittest.TestCase):
    """Requirement 1 & 3: any chunking/order of the same batch yields the whole-batch conclusion."""

    def test_out_of_order_chunked_finalize_matches_whole_batch(self) -> None:
        events = _random_events(100_000, seed=20261209)

        whole = _evaluate_events(events, [len(events)], active_hash="hash-inv-01")

        shuffled = list(events)
        random.Random(4242).shuffle(shuffled)
        chunked_64 = _evaluate_events(shuffled, [1_562] * 32 + [1_563] * 32, active_hash="hash-inv-01")

        reversed_chunks = _evaluate_events(
            events,
            [997] * (len(events) // 997) + ([len(events) % 997] if len(events) % 997 else []),
            active_hash="hash-inv-01",
        )

        self.assertEqual(whole, chunked_64)
        self.assertEqual(whole, reversed_chunks)
        self.assertEqual(whole["rolled_back_classes"], ["traction_passenger"])
        self.assertEqual(whole["total_events"], 100_000)
        self.assertEqual(len(whole["voucher_ids"]), 1)

    def test_chunk_dedup_makes_chunk_retry_a_no_op(self) -> None:
        service = _make_service()
        events = _spec_events(_breaching_specs())
        first = service.ingest_chunk(
            {
                "batch_id": "B-DEDUP",
                "experiment_id": "exp_skill_graph_v3",
                "chunk_id": "chunk-000",
                "expected_ratios": EXPECTED_RATIOS,
                "observations": events[:40],
            }
        )
        replay = service.ingest_chunk(
            {
                "batch_id": "B-DEDUP",
                "experiment_id": "exp_skill_graph_v3",
                "chunk_id": "chunk-000",
                "expected_ratios": EXPECTED_RATIOS,
                "observations": events[:40],
            }
        )
        self.assertFalse(first.duplicate_chunk)
        self.assertTrue(replay.duplicate_chunk)
        self.assertEqual(replay.accumulated_events, 40)
        # Content-identical chunk without explicit id dedups via derived content hash.
        auto_first = service.ingest_chunk(
            {"batch_id": "B-DEDUP", "experiment_id": "exp_skill_graph_v3", "observations": events[40:60]}
        )
        auto_replay = service.ingest_chunk(
            {"batch_id": "B-DEDUP", "experiment_id": "exp_skill_graph_v3", "observations": events[40:60]}
        )
        self.assertFalse(auto_first.duplicate_chunk)
        self.assertTrue(auto_replay.duplicate_chunk)
        service.ingest_chunk(
            {
                "batch_id": "B-DEDUP",
                "experiment_id": "exp_skill_graph_v3",
                "chunk_id": "chunk-001",
                "observations": events[60:],
            }
        )
        outcome = service.finalize_batch({"batch_id": "B-DEDUP", "experiment_id": "exp_skill_graph_v3"})
        self.assertEqual(outcome.total_events, len(events))
        self.assertEqual(outcome.duplicate_chunks_skipped, 2)

    def test_ingest_100k_observations_peak_memory_under_32mb(self) -> None:
        service = _make_service("hash-mem-01")
        tracemalloc.start()
        baseline_current, _ = tracemalloc.get_traced_memory()
        for chunk_no, chunk in enumerate(_iter_random_chunks(100_000, chunk_size=2_500, seed=777)):
            service.ingest_chunk(
                {
                    "batch_id": "B-MEM",
                    "experiment_id": "exp_skill_graph_v3",
                    "chunk_id": f"chunk-{chunk_no:05d}",
                    "expected_ratios": EXPECTED_RATIOS,
                    "observations": chunk,
                }
            )
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        added_peak = peak - baseline_current
        self.assertLessEqual(
            added_peak,
            32 * 1024 * 1024,
            f"streaming ingest added peak {added_peak / 1024 / 1024:.1f} MB exceeds 32 MB budget",
        )
        stats = service.state_stats()
        self.assertEqual(stats["pending_events"]["exp_skill_graph_v3/B-MEM"], 100_000)
        self.assertEqual(len(stats["pending_classes"]["exp_skill_graph_v3/B-MEM"]), 3)
        outcome = service.finalize_batch({"batch_id": "B-MEM", "experiment_id": "exp_skill_graph_v3"})
        self.assertEqual(outcome.total_events, 100_000)
        self.assertEqual(outcome.rolled_back_classes, ("traction_passenger",))
        stats_after = service.state_stats()
        self.assertEqual(stats_after["pending_batches"], 0)
        self.assertEqual(stats_after["finalized_batches"], 1)


class TestPartialEvidenceAdjudication(unittest.TestCase):
    """Requirements 6 & 7: scoped rollback on partial evidence; deterministic holds."""

    def test_partial_evidence_rolls_back_only_breaching_class(self) -> None:
        service = _make_service()
        service.ingest_chunk(
            {
                "batch_id": "B-PARTIAL",
                "experiment_id": "exp_skill_graph_v3",
                "expected_ratios": EXPECTED_RATIOS,
                "observations": _spec_events(_breaching_specs()),
            }
        )
        outcome = service.finalize_batch({"batch_id": "B-PARTIAL", "experiment_id": "exp_skill_graph_v3"})
        self.assertEqual(outcome.rolled_back_classes, ("traction_passenger",))
        self.assertEqual(
            outcome.held_classes,
            ("hospital_bed_lift", "machine_roomless_passenger"),
        )
        decisions = {d.equipment_class: d for d in outcome.class_decisions}
        self.assertEqual(decisions["traction_passenger"].adjudication_code, ADJUDICATED_ROLLBACK_SCOPE)
        self.assertEqual(decisions["machine_roomless_passenger"].adjudication_code, ADJUDICATED_HOLD_HEALTHY)
        # 5 observations with a 40% raw rework rate still holds: evidence insufficient.
        self.assertEqual(
            decisions["hospital_bed_lift"].adjudication_code,
            ADJUDICATED_HOLD_INSUFFICIENT_EVIDENCE,
        )
        self.assertFalse(decisions["hospital_bed_lift"].applied)
        self.assertEqual(len(outcome.vouchers), 1)
        voucher = outcome.vouchers[0]
        self.assertEqual(voucher.equipment_class, "traction_passenger")
        self.assertTrue(voucher.voucher_id.startswith("RBV-SCOPED-"))
        self.assertEqual(len(voucher.signature_sha256), 64)

    def test_insufficient_evidence_adjudication_is_deterministic(self) -> None:
        projections = []
        for run in range(3):
            service = _make_service(f"hash-det-{run}")
            service.ingest_chunk(
                {
                    "batch_id": "B-SPARSE",
                    "experiment_id": "exp_skill_graph_v3",
                    "observations": _spec_events(
                        [("hydraulic_villa", [("treatment_skill_graph", 4, 4), ("control_nearest_cert", 3, 0)])]
                    ),
                }
            )
            outcome = service.finalize_batch({"batch_id": "B-SPARSE", "experiment_id": "exp_skill_graph_v3"})
            projections.append(_projection(outcome.to_dict()))
        self.assertEqual(projections[0], projections[1])
        self.assertEqual(projections[1], projections[2])
        self.assertEqual(
            projections[0]["class_decisions"][0]["adjudication_code"],
            ADJUDICATED_HOLD_INSUFFICIENT_EVIDENCE,
        )

    def test_zero_variance_and_empty_latency_streams_are_safe(self) -> None:
        service = _make_service()
        flat_events = [
            {
                "equipment_class": "freight_traction",
                "arm": arm,
                "reworked_7d": False,
                "latency_ms": 42.0,
            }
            for arm in ("control_nearest_cert", "treatment_skill_graph")
            for _ in range(25)
        ]
        service.ingest_chunk(
            {
                "batch_id": "B-ZEROVAR",
                "experiment_id": "exp_skill_graph_v3",
                "expected_ratios": {"control_nearest_cert": 0.5, "treatment_skill_graph": 0.5},
                "observations": flat_events,
            }
        )
        no_latency_events = [
            {"equipment_class": "hydraulic_villa", "arm": arm, "reworked_7d": False}
            for arm in ("control_nearest_cert", "treatment_skill_graph")
            for _ in range(20)
        ]
        service.ingest_chunk(
            {
                "batch_id": "B-ZEROVAR",
                "experiment_id": "exp_skill_graph_v3",
                "chunk_id": "chunk-nolat",
                "observations": no_latency_events,
            }
        )
        outcome = service.finalize_batch({"batch_id": "B-ZEROVAR", "experiment_id": "exp_skill_graph_v3"})
        decisions = {d.equipment_class: d for d in outcome.class_decisions}
        self.assertEqual(decisions["freight_traction"].latency_status_code, "ZERO_VARIANCE_CONSTANT_STREAM")
        self.assertEqual(decisions["hydraulic_villa"].latency_status_code, "EMPTY_TELEMETRY_STREAM")
        self.assertEqual(outcome.rolled_back_classes, ())

    def test_latency_spike_conclusion_is_order_invariant(self) -> None:
        policy = StreamGuardPolicy(trip_on_welford_spike=True, min_class_samples=30)
        ordered_events = [
            {
                "equipment_class": "freight_traction",
                "arm": "treatment_skill_graph" if i % 2 else "control_nearest_cert",
                "reworked_7d": False,
                "latency_ms": 9_000.0 if i == 199 else 140.0 + float(i % 5),
            }
            for i in range(200)
        ]
        projections = []
        for seed in (11, 22):
            shuffled = list(ordered_events)
            random.Random(seed).shuffle(shuffled)
            service = ReworkStreamGuardService(policy=policy, cache_registry=ConfigCacheRegistry("hash-welford"))
            service.ingest_chunk(
                {
                    "batch_id": "B-SPIKE",
                    "experiment_id": "exp_skill_graph_v3",
                    "expected_ratios": {"control_nearest_cert": 0.5, "treatment_skill_graph": 0.5},
                    "observations": shuffled,
                }
            )
            outcome = service.finalize_batch({"batch_id": "B-SPIKE", "experiment_id": "exp_skill_graph_v3"})
            projections.append(_projection(outcome.to_dict()))
        self.assertEqual(projections[0], projections[1])
        self.assertEqual(
            projections[0]["class_decisions"][0]["latency_status_code"],
            "WELFORD_SPIKE_ALERT",
        )
        self.assertEqual(projections[0]["rolled_back_classes"], ["freight_traction"])


class TestIdempotentVoucherIssuance(unittest.TestCase):
    """Requirement 5: same-batch retries never duplicate rollback vouchers."""

    def test_retry_finalize_returns_cached_outcome_without_new_voucher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp)
            try:
                pub1 = _publish_v1(runtime)
                events = _spec_events(_breaching_specs())
                runtime.ingest_stream_chunk(
                    {
                        "batch_id": "B-RETRY",
                        "experiment_id": "exp_skill_graph_v3",
                        "expected_ratios": EXPECTED_RATIOS,
                        "observations": events,
                    }
                )
                first = runtime.finalize_stream_batch(
                    {"batch_id": "B-RETRY", "experiment_id": "exp_skill_graph_v3"}
                )
                second = runtime.finalize_stream_batch(
                    {"batch_id": "B-RETRY", "experiment_id": "exp_skill_graph_v3"}
                )
                third = runtime.finalize_stream_batch(
                    {"batch_id": "B-RETRY", "experiment_id": "exp_skill_graph_v3"}
                )
                self.assertFalse(first["idempotent_replay"])
                self.assertTrue(second["idempotent_replay"])
                self.assertTrue(third["idempotent_replay"])
                self.assertEqual(len(first["vouchers"]), 1)
                self.assertEqual(second["vouchers"], [])
                self.assertEqual(third["vouchers"], [])
                voucher_ids = [
                    [d["voucher_id"] for d in out["class_decisions"] if d["voucher_id"]]
                    for out in (first, second, third)
                ]
                self.assertEqual(voucher_ids[0], voucher_ids[1])
                self.assertEqual(voucher_ids[1], voucher_ids[2])

                scoped_entries = runtime.journal.list_entries(entry_kind="SCOPED_ROLLBACK_VOUCHER")
                self.assertEqual(len(scoped_entries), 1)
                scope = runtime.stream_guard.get_scope_snapshot(
                    "exp_skill_graph_v3", pub1["config_hash"], "traction_passenger"
                )
                self.assertEqual(scope["state"], "OPEN")
                self.assertEqual(scope["trip_count"], 1)
            finally:
                runtime.close()

    def test_second_breaching_batch_on_open_scope_does_not_reissue(self) -> None:
        service = _make_service()
        for batch_id in ("B-FIRST", "B-SECOND"):
            service.ingest_chunk(
                {
                    "batch_id": batch_id,
                    "experiment_id": "exp_skill_graph_v3",
                    "expected_ratios": EXPECTED_RATIOS,
                    "observations": _spec_events(_breaching_specs()),
                }
            )
        first = service.finalize_batch({"batch_id": "B-FIRST", "experiment_id": "exp_skill_graph_v3"})
        second = service.finalize_batch({"batch_id": "B-SECOND", "experiment_id": "exp_skill_graph_v3"})
        self.assertEqual(len(first.vouchers), 1)
        self.assertEqual(second.vouchers, ())
        decisions = {d.equipment_class: d for d in second.class_decisions}
        self.assertEqual(
            decisions["traction_passenger"].adjudication_code,
            ALREADY_OPEN_NO_DUPLICATE_VOUCHER,
        )
        self.assertEqual(
            decisions["traction_passenger"].voucher_id,
            first.vouchers[0].voucher_id,
        )
        scope = service.get_scope_snapshot("exp_skill_graph_v3", "hash-guard-01", "traction_passenger")
        self.assertEqual(scope["trip_count"], 1)

    def test_ingest_after_finalize_is_rejected(self) -> None:
        service = _make_service()
        service.ingest_chunk(
            {
                "batch_id": "B-CLOSED",
                "experiment_id": "exp_skill_graph_v3",
                "observations": _spec_events(_breaching_specs()),
            }
        )
        service.finalize_batch({"batch_id": "B-CLOSED", "experiment_id": "exp_skill_graph_v3"})
        with self.assertRaises(LiftStoreError) as ctx:
            service.ingest_chunk(
                {
                    "batch_id": "B-CLOSED",
                    "experiment_id": "exp_skill_graph_v3",
                    "chunk_id": "late-chunk",
                    "observations": [],
                }
            )
        self.assertEqual(ctx.exception.code, "BATCH_ALREADY_FINALIZED")


class TestVersionSwitchIsolation(unittest.TestCase):
    """Requirements 2 & 4: stale batches and concurrent switches never touch the new strategy."""

    def test_stale_config_batch_quarantined_after_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp)
            try:
                pub1 = _publish_v1(runtime)
                hash_v1 = pub1["config_hash"]
                runtime.ingest_stream_chunk(
                    {
                        "batch_id": "B-STALE",
                        "experiment_id": "exp_skill_graph_v3",
                        "config_hash": hash_v1,
                        "expected_ratios": EXPECTED_RATIOS,
                        "observations": _spec_events(_breaching_specs()),
                    }
                )
                pub2 = _publish_v2(runtime, expected_version=pub1["version"])
                hash_v2 = pub2["config_hash"]

                outcome = runtime.finalize_stream_batch(
                    {"batch_id": "B-STALE", "experiment_id": "exp_skill_graph_v3"}
                )
                self.assertTrue(outcome["quarantined"])
                self.assertEqual(outcome["vouchers"], [])
                self.assertEqual(outcome["rolled_back_classes"], [])
                for decision in outcome["class_decisions"]:
                    self.assertEqual(decision["adjudication_code"], STALE_CONFIG_BATCH_QUARANTINED)
                    self.assertFalse(decision["applied"])

                snapshot = runtime.store.get_snapshot()
                self.assertIn(snapshot["status"], {"ACTIVE", "ACTIVE_WITH_OVERLAP"})
                old_scope = runtime.stream_guard.get_scope_snapshot(
                    "exp_skill_graph_v3", hash_v1, "traction_passenger"
                )
                self.assertEqual(old_scope["state"], "CLOSED")

                routed = runtime.route_dispatch_request(_traction_request_v2_window())
                self.assertEqual(routed["verdict"]["config_hash"], hash_v2)
                self.assertEqual(routed["verdict"]["assigned_arm"], "treatment_dual_senior_pair")
                self.assertNotIn("FORCED_CONTROL_ON_SCOPED_BREAKER", routed["verdict"]["reason_codes"])
                self.assertEqual(runtime.journal.list_entries(entry_kind="SCOPED_ROLLBACK_VOUCHER"), [])
            finally:
                runtime.close()

    def test_old_version_trip_does_not_leak_into_new_version_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = _make_runtime(tmp)
            try:
                pub1 = _publish_v1(runtime)
                hash_v1 = pub1["config_hash"]
                runtime.ingest_stream_chunk(
                    {
                        "batch_id": "B-OLDTRIP",
                        "experiment_id": "exp_skill_graph_v3",
                        "expected_ratios": EXPECTED_RATIOS,
                        "observations": _spec_events(_breaching_specs()),
                    }
                )
                outcome = runtime.finalize_stream_batch(
                    {"batch_id": "B-OLDTRIP", "experiment_id": "exp_skill_graph_v3"}
                )
                self.assertEqual(outcome["rolled_back_classes"], ["traction_passenger"])

                requests = json.loads((SAMPLE_DIR / "dispatch_requests.json").read_text(encoding="utf-8"))
                routed_v1 = runtime.route_dispatch_request(requests["normal_requests"][0])
                self.assertEqual(routed_v1["verdict"]["config_hash"], hash_v1)
                self.assertIn("FORCED_CONTROL_ON_SCOPED_BREAKER", routed_v1["verdict"]["reason_codes"])
                self.assertEqual(routed_v1["verdict"]["assigned_arm"], "control_nearest_cert")

                pub2 = _publish_v2(runtime, expected_version=pub1["version"])
                hash_v2 = pub2["config_hash"]
                routed_v2 = runtime.route_dispatch_request(_traction_request_v2_window())
                self.assertEqual(routed_v2["verdict"]["config_hash"], hash_v2)
                self.assertEqual(routed_v2["verdict"]["assigned_arm"], "treatment_dual_senior_pair")
                self.assertNotIn("FORCED_CONTROL_ON_SCOPED_BREAKER", routed_v2["verdict"]["reason_codes"])
            finally:
                runtime.close()

    def test_concurrent_publish_and_stale_finalize_never_blocks_new_dispatch(self) -> None:
        for round_idx in range(20):
            with tempfile.TemporaryDirectory() as tmp:
                runtime = _make_runtime(tmp)
                try:
                    pub1 = _publish_v1(runtime)
                    hash_v1 = pub1["config_hash"]
                    runtime.ingest_stream_chunk(
                        {
                            "batch_id": f"B-RACE-{round_idx}",
                            "experiment_id": "exp_skill_graph_v3",
                            "config_hash": hash_v1,
                            "expected_ratios": EXPECTED_RATIOS,
                            "observations": _random_events(3_000, seed=1000 + round_idx),
                        }
                    )
                    errors: list[Exception] = []

                    def _publish() -> None:
                        try:
                            _publish_v2(runtime, expected_version=pub1["version"])
                        except Exception as exc:  # noqa: BLE001
                            errors.append(exc)

                    def _finalize() -> None:
                        try:
                            runtime.finalize_stream_batch(
                                {"batch_id": f"B-RACE-{round_idx}", "experiment_id": "exp_skill_graph_v3"}
                            )
                        except Exception as exc:  # noqa: BLE001
                            errors.append(exc)

                    t_finalize = threading.Thread(target=_finalize)
                    t_publish = threading.Thread(target=_publish)
                    t_finalize.start()
                    t_publish.start()
                    t_finalize.join()
                    t_publish.join()

                    self.assertEqual(errors, [])
                    snapshot = runtime.store.get_snapshot()
                    self.assertNotEqual(snapshot["status"], "ROLLED_BACK")
                    routed = runtime.route_dispatch_request(_traction_request_v2_window())
                    self.assertEqual(routed["verdict"]["config_hash"], snapshot["config_hash"])
                    self.assertNotIn(
                        "FORCED_CONTROL_ON_SCOPED_BREAKER",
                        routed["verdict"]["reason_codes"],
                    )
                finally:
                    runtime.close()


class TestStreamGuardHttp(unittest.TestCase):
    """HTTP surface: chunked ingest, idempotent finalize, scoped failover routing."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.server, self.runtime = create_http_server(
            host="127.0.0.1",
            port=0,
            db_path=Path(self.tmp_dir.name) / "http_guard.sqlite3",
            policy_dir=PROJECT_ROOT / "configs",
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.runtime.close()
        self.tmp_dir.cleanup()

    def _http_json(self, path: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_stream_endpoints_scoped_failover_and_idempotent_retry(self) -> None:
        flights = json.loads((SAMPLE_DIR / "experiment_flights.json").read_text(encoding="utf-8"))
        code, pub = self._http_json(
            "/api/lift/exp/publish",
            method="POST",
            body=dict(flights["flights"][0], expected_version=0),
        )
        self.assertEqual(code, 200)

        events = _spec_events(_breaching_specs())
        mid = len(events) // 2
        # Out-of-order: second half first.
        code, receipt_b = self._http_json(
            "/api/lift/guard/stream/chunk",
            method="POST",
            body={
                "batch_id": "B-HTTP",
                "experiment_id": "exp_skill_graph_v3",
                "chunk_id": "chunk-001",
                "expected_ratios": EXPECTED_RATIOS,
                "observations": events[mid:],
            },
        )
        self.assertEqual(code, 200)
        self.assertFalse(receipt_b["duplicate_chunk"])
        code, receipt_a = self._http_json(
            "/api/lift/guard/stream/chunk",
            method="POST",
            body={
                "batch_id": "B-HTTP",
                "experiment_id": "exp_skill_graph_v3",
                "chunk_id": "chunk-000",
                "expected_ratios": EXPECTED_RATIOS,
                "observations": events[:mid],
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(receipt_a["accumulated_events"], len(events))

        code, outcome = self._http_json(
            "/api/lift/guard/stream/finalize",
            method="POST",
            body={"batch_id": "B-HTTP", "experiment_id": "exp_skill_graph_v3"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(outcome["rolled_back_classes"], ["traction_passenger"])
        self.assertEqual(len(outcome["vouchers"]), 1)

        requests = json.loads((SAMPLE_DIR / "dispatch_requests.json").read_text(encoding="utf-8"))
        code, routed = self._http_json(
            "/api/lift/route", method="POST", body=requests["normal_requests"][0]
        )
        self.assertEqual(code, 200)
        self.assertIn("FORCED_CONTROL_ON_SCOPED_BREAKER", routed["verdict"]["reason_codes"])
        self.assertEqual(routed["verdict"]["assigned_arm"], "control_nearest_cert")

        # Healthy equipment class in the same district stays in the experiment.
        code, healthy = self._http_json(
            "/api/lift/route", method="POST", body=requests["normal_requests"][2]
        )
        self.assertEqual(code, 200)
        self.assertNotIn("FORCED_CONTROL_ON_SCOPED_BREAKER", healthy["verdict"]["reason_codes"])
        self.assertNotEqual(healthy["verdict"]["winning_rule_id"], "forced_control_guard")

        # Idempotent retry: no new voucher, journal keeps exactly one scoped voucher.
        code, retry = self._http_json(
            "/api/lift/guard/stream/finalize",
            method="POST",
            body={"batch_id": "B-HTTP", "experiment_id": "exp_skill_graph_v3"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["vouchers"], [])
        code, journal = self._http_json("/api/lift/journal?kind=SCOPED_ROLLBACK_VOUCHER")
        self.assertEqual(code, 200)
        self.assertEqual(len(journal["entries"]), 1)
        self.assertEqual(journal["summary"]["voucher_count"], 1)

    def test_ingest_after_finalize_returns_400(self) -> None:
        code, _ = self._http_json(
            "/api/lift/guard/stream/chunk",
            method="POST",
            body={
                "batch_id": "B-LATE",
                "experiment_id": "exp_skill_graph_v3",
                "observations": _spec_events(_breaching_specs()),
            },
        )
        self.assertEqual(code, 200)
        code, _ = self._http_json(
            "/api/lift/guard/stream/finalize",
            method="POST",
            body={"batch_id": "B-LATE", "experiment_id": "exp_skill_graph_v3"},
        )
        self.assertEqual(code, 200)
        code, err = self._http_json(
            "/api/lift/guard/stream/chunk",
            method="POST",
            body={
                "batch_id": "B-LATE",
                "experiment_id": "exp_skill_graph_v3",
                "chunk_id": "late-chunk",
                "observations": [],
            },
        )
        self.assertEqual(code, 400)
        self.assertEqual(err["error"]["code"], "BATCH_ALREADY_FINALIZED")


if __name__ == "__main__":
    unittest.main()
