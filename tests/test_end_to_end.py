"""End-to-end integration tests covering CLI, HTTP server, sample data, and cross-module state."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from elevator_maint_ab.server import create_http_server


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


def _http_json(url: str, method: str = "GET", body: dict | bytes | None = None) -> tuple[int, dict]:
    data = None
    headers = {}
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif isinstance(body, bytes):
        data = body
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "e2e.sqlite3"
        self.server, self.runtime = create_http_server(
            host="127.0.0.1",
            port=0,
            db_path=self.db_path,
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

    def test_healthz_and_routes_catalog(self) -> None:
        code, health = _http_json(f"{self.base_url}/healthz")
        self.assertEqual(code, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["wal_mode"], "WAL")

        code_r, routes_res = _http_json(f"{self.base_url}/routes")
        self.assertEqual(code_r, 200)
        paths = {item["path"] for item in routes_res["routes"]}
        self.assertIn("/api/lift/route", paths)
        self.assertIn("/api/lift/guard/eval", paths)
        self.assertIn("/api/lift/exp/publish", paths)
        self.assertIn("/api/lift/exp/rollback", paths)
        self.assertIn("/api/lift/journal", paths)

    def test_http_publish_route_guard_trip_failover_and_journal_roundtrip(self) -> None:
        flights = json.loads((SAMPLE_DIR / "experiment_flights.json").read_text(encoding="utf-8"))
        requests = json.loads((SAMPLE_DIR / "dispatch_requests.json").read_text(encoding="utf-8"))
        telemetry = json.loads((SAMPLE_DIR / "rework_telemetry_7d.json").read_text(encoding="utf-8"))

        pub_payload = dict(flights["flights"][0], expected_version=0)
        code, pub = _http_json(f"{self.base_url}/api/lift/exp/publish", method="POST", body=pub_payload)
        self.assertEqual(code, 200)
        self.assertEqual(pub["version"], 1)
        initial_hash = pub["config_hash"]

        # Route normal request
        code, routed = _http_json(
            f"{self.base_url}/api/lift/route",
            method="POST",
            body=requests["normal_requests"][0],
        )
        self.assertEqual(code, 200)
        self.assertEqual(routed["verdict"]["config_hash"], initial_hash)

        # Rework spike trips circuit breaker -> WAL auto-rollbacks & config_hash advances
        code, guard = _http_json(
            f"{self.base_url}/api/lift/guard/eval",
            method="POST",
            body=telemetry["degraded_scenarios"]["rework_spike_and_srm"],
        )
        self.assertEqual(code, 200)
        self.assertTrue(guard["breaker_decision"]["tripped"])
        self.assertIsNotNone(guard["rollback_receipt"])
        rolled_hash = guard["rollback_receipt"]["config_hash"]
        self.assertNotEqual(initial_hash, rolled_hash)

        # Subsequent dispatch request must failover cleanly to control under new config_hash
        code, post_trip = _http_json(
            f"{self.base_url}/api/lift/route",
            method="POST",
            body=requests["normal_requests"][0],
        )
        self.assertEqual(code, 200)
        self.assertEqual(post_trip["verdict"]["assigned_arm"], "control_nearest_cert")
        self.assertEqual(post_trip["verdict"]["config_hash"], rolled_hash)
        self.assertIn("FORCED_CONTROL_AFTER_ROLLBACK", post_trip["verdict"]["reason_codes"])

        # Journal endpoint returns archived verdicts, publish, and rollback voucher
        export_file = Path(self.tmp_dir.name) / "http_journal_export.json"
        code, jrn = _http_json(f"{self.base_url}/api/lift/journal?export_path={export_file}")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(jrn["summary"]["verdict_count"], 2)
        self.assertGreaterEqual(jrn["summary"]["voucher_count"], 1)
        self.assertTrue(export_file.is_file())

    def test_http_malformed_json_and_validation_return_400(self) -> None:
        code_bad, err_bad = _http_json(f"{self.base_url}/api/lift/route", method="POST", body=b"{broken-json")
        self.assertEqual(code_bad, 400)
        self.assertEqual(err_bad["error"]["code"], "INVALID_JSON_PAYLOAD")

        code_val, err_val = _http_json(
            f"{self.base_url}/api/lift/route",
            method="POST",
            body={"request_id": "ONLY-ID"},
        )
        self.assertEqual(code_val, 400)
        self.assertEqual(err_val["error"]["code"], "VALIDATION_ERROR")

    def test_http_stale_publish_returns_409_conflict(self) -> None:
        flights = json.loads((SAMPLE_DIR / "experiment_flights.json").read_text(encoding="utf-8"))
        pub_payload = dict(flights["flights"][0], expected_version=0)
        code1, _ = _http_json(f"{self.base_url}/api/lift/exp/publish", method="POST", body=pub_payload)
        self.assertEqual(code1, 200)
        code2, err2 = _http_json(f"{self.base_url}/api/lift/exp/publish", method="POST", body=pub_payload)
        self.assertEqual(code2, 409)
        self.assertEqual(err2["error"]["code"], "STALE_VERSION_CONFLICT")

    def test_cli_demo_and_degraded_subcommands(self) -> None:
        env = {"PYTHONPATH": str(PROJECT_ROOT / "src")}
        res_demo = subprocess.run(
            [sys.executable, "-m", "elevator_maint_ab.cli", "demo"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        demo_json = json.loads(res_demo.stdout)
        self.assertEqual(demo_json["scenario"], "demo_normal")
        self.assertEqual(len(demo_json["routed_requests"]), 3)

        res_deg = subprocess.run(
            [sys.executable, "-m", "elevator_maint_ab.cli", "degraded"],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        deg_json = json.loads(res_deg.stdout)
        self.assertEqual(deg_json["scenario"], "degraded_resilience")
        self.assertTrue(deg_json["rework_spike_trip"]["breaker_decision"]["tripped"])
        self.assertEqual(
            deg_json["post_trip_failover_route"]["verdict"]["assigned_arm"],
            "control_nearest_cert",
        )

    def test_http_manual_rollback_endpoint(self) -> None:
        flights = json.loads((SAMPLE_DIR / "experiment_flights.json").read_text(encoding="utf-8"))
        pub_payload = dict(flights["flights"][0], expected_version=0)
        _, pub = _http_json(f"{self.base_url}/api/lift/exp/publish", method="POST", body=pub_payload)
        code, rb = _http_json(
            f"{self.base_url}/api/lift/exp/rollback",
            method="POST",
            body={
                "expected_version": pub["version"],
                "reason_code": "OPERATOR_SAFETY_ABORT",
                "voucher_id": "RBV-MANUAL-001",
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(rb["status"], "ROLLED_BACK")
        self.assertEqual(rb["version"], 2)


if __name__ == "__main__":
    unittest.main()
