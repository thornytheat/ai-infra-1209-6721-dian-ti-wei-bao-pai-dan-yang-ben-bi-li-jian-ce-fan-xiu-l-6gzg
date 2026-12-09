"""SQLite WAL state store, optimistic locking, Tarjan DAG validation, and cache invalidation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class LiftStoreError(Exception):
    """Structured persistence or concurrency error."""

    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


def canonical_json(payload: Any) -> str:
    """Serialize any JSON-compatible value canonically for deterministic hashing."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_config_hash(payload: Any) -> str:
    """Compute a 16-hex-char SHA-256 fingerprint from canonical JSON payload."""
    digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    return digest[:16]


def parse_utc_iso(raw_ts: str) -> datetime:
    """Parse ISO-8601 timestamps (including trailing Z or offsets) to timezone-aware UTC."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise ValueError("Empty timestamp string")
    normalized = raw_ts.strip()
    if normalized.endswith("Z") or normalized.endswith("z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        raise ValueError(f"Timestamp missing explicit timezone offset: {raw_ts!r}")
    return parsed.astimezone(timezone.utc)


def detect_stage_cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    """Detect directed cycles and self-loops via non-recursive Tarjan SCC."""
    nodes = sorted(set(graph.keys()) | {dst for deps in graph.values() for dst in deps})
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    tarjan_stack: list[str] = []
    cycles: list[list[str]] = []

    for start in nodes:
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        tarjan_stack.append(start)
        on_stack.add(start)

        while call_stack:
            node, neighbor_idx = call_stack[-1]
            neighbors = sorted(graph.get(node, ()))
            if neighbor_idx < len(neighbors):
                call_stack[-1] = (node, neighbor_idx + 1)
                nxt = neighbors[neighbor_idx]
                if nxt not in indices:
                    indices[nxt] = index_counter
                    lowlink[nxt] = index_counter
                    index_counter += 1
                    tarjan_stack.append(nxt)
                    on_stack.add(nxt)
                    call_stack.append((nxt, 0))
                elif nxt in on_stack:
                    lowlink[node] = min(lowlink[node], indices[nxt])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[node])
                if lowlink[node] == indices[node]:
                    component: list[str] = []
                    while True:
                        member = tarjan_stack.pop()
                        on_stack.remove(member)
                        component.append(member)
                        if member == node:
                            break
                    component.reverse()
                    if len(component) > 1:
                        cycles.append(component)
                    elif node in graph.get(node, ()):
                        cycles.append([node, node])
    return cycles


def validate_stage_dag(graph: dict[str, list[str]]) -> list[str]:
    """Validate stage dependency graph is acyclic and return topological order."""
    cycles = detect_stage_cycles(graph)
    if cycles:
        cycle_text = " -> ".join(cycles[0])
        raise LiftStoreError(
            "CYCLIC_STAGE_DEPENDENCY",
            f"Cyclic dependency detected in stage graph: {cycle_text}",
            {"cycles": cycles},
        )
    all_nodes = sorted(set(graph.keys()) | {dst for deps in graph.values() for dst in deps})
    in_degree = {node: 0 for node in all_nodes}
    for src, deps in graph.items():
        for dst in deps:
            in_degree[dst] += 1
    queue = sorted(node for node, deg in in_degree.items() if deg == 0)
    order: list[str] = []
    while queue:
        current = queue.pop(0)
        order.append(current)
        for nxt in sorted(graph.get(current, ())):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
        queue.sort()
    return order


@dataclass
class CacheEntry:
    namespace: str
    config_hash: str
    value: Any
    hits: int = 0


class ConfigCacheRegistry:
    """Thread-safe configuration-hash bound cache registry across downstream subsystems."""

    def __init__(self, initial_hash: str = "bootstrap-000000") -> None:
        self._lock = threading.RLock()
        self._active_hash = initial_hash
        self._entries: dict[str, CacheEntry] = {}
        self._invalidation_log: list[dict[str, Any]] = []

    @property
    def active_hash(self) -> str:
        with self._lock:
            return self._active_hash

    def get(self, namespace: str, expected_hash: str | None = None) -> Any | None:
        with self._lock:
            entry = self._entries.get(namespace)
            target_hash = expected_hash or self._active_hash
            if entry is None or entry.config_hash != target_hash:
                return None
            entry.hits += 1
            return entry.value

    def put(self, namespace: str, config_hash: str, value: Any) -> None:
        with self._lock:
            self._entries[namespace] = CacheEntry(
                namespace=namespace,
                config_hash=config_hash,
                value=value,
            )

    def propagate_hash(self, new_hash: str, reason: str, target_namespaces: list[str] | None = None) -> list[str]:
        """Advance active config_hash and evict stale downstream module caches."""
        with self._lock:
            prev_hash = self._active_hash
            self._active_hash = new_hash
            evicted: list[str] = []
            candidates = target_namespaces or list(self._entries.keys())
            for ns in list(candidates):
                entry = self._entries.get(ns)
                if entry is not None and entry.config_hash != new_hash:
                    del self._entries[ns]
                    evicted.append(ns)
            self._invalidation_log.append(
                {
                    "previous_hash": prev_hash,
                    "new_hash": new_hash,
                    "reason": reason,
                    "evicted_namespaces": sorted(evicted),
                    "recorded_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            return sorted(evicted)

    def snapshot_stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_hash": self._active_hash,
                "cached_namespaces": {
                    ns: {"config_hash": item.config_hash, "hits": item.hits}
                    for ns, item in sorted(self._entries.items())
                },
                "invalidation_count": len(self._invalidation_log),
                "recent_invalidations": list(self._invalidation_log[-5:]),
            }


def atomic_export_json(target_path: str | Path, payload: Any) -> dict[str, Any]:
    """Atomically write JSON via temp file + fsync + os.replace with fallback on unwritable path."""
    dest = Path(target_path)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".ema_export_",
            suffix=".tmp",
            dir=str(dest.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, dest)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return {
            "exported_path": str(dest),
            "fallback_used": False,
            "error": None,
            "bytes_written": len(serialized.encode("utf-8")),
        }
    except OSError as exc:
        fallback_dir = Path(tempfile.gettempdir()) / "elevator_maint_ab_exports"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        fallback_dest = fallback_dir / dest.name
        fd, tmp_name = tempfile.mkstemp(
            prefix=".ema_fallback_",
            suffix=".tmp",
            dir=str(fallback_dir),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, fallback_dest)
        return {
            "exported_path": str(fallback_dest),
            "fallback_used": True,
            "error": f"{type(exc).__name__}: {exc}",
            "bytes_written": len(serialized.encode("utf-8")),
        }


@dataclass
class WalStatus:
    requested_path: str
    active_path: str
    journal_mode: str
    fallback_mode: bool = False
    fallback_reason: str | None = None


class LiftWalStore:
    """SQLite WAL persistence engine with BEGIN IMMEDIATE optimistic locking."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw_path = str(
            db_path
            or os.environ.get("EMA_DB_PATH")
            or Path(tempfile.gettempdir()) / "elevator_maint_ab.sqlite3"
        )
        self._lock = threading.RLock()
        self.status = WalStatus(
            requested_path=raw_path,
            active_path=raw_path,
            journal_mode="WAL",
        )
        self.cache_registry = ConfigCacheRegistry()
        self._conn = self._open_connection_with_fallback(raw_path)
        self._init_schema()

    def _open_connection_with_fallback(self, raw_path: str) -> sqlite3.Connection:
        if raw_path == ":memory:":
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            self.status.journal_mode = "MEMORY"
            return conn
        target = Path(raw_path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(target), check_same_thread=False, timeout=5.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            mode = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            self.status.journal_mode = str(mode[0]).upper() if mode else "WAL"
            return conn
        except (OSError, sqlite3.Error) as exc:
            fallback_file = Path(tempfile.gettempdir()) / f"ema_fallback_{os.getpid()}.sqlite3"
            self.status.fallback_mode = True
            self.status.fallback_reason = f"{type(exc).__name__}: {exc}"
            self.status.active_path = str(fallback_file)
            conn = sqlite3.connect(str(fallback_file), check_same_thread=False, timeout=5.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            mode = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            self.status.journal_mode = str(mode[0]).upper() if mode else "WAL"
            return conn

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lift_exp_snapshots (
                    exp_key TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    control_arm TEXT NOT NULL,
                    effective_start TEXT NOT NULL,
                    effective_end TEXT NOT NULL,
                    overlap_flags_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lift_flight_windows (
                    flight_id TEXT PRIMARY KEY,
                    layer_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    effective_start TEXT NOT NULL,
                    effective_end TEXT NOT NULL,
                    status TEXT NOT NULL,
                    config_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lift_routing_journal (
                    entry_id TEXT PRIMARY KEY,
                    entry_kind TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    assigned_arm TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason_codes_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def get_snapshot(self, exp_key: str = "active_dispatch_grid") -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM lift_exp_snapshots WHERE exp_key = ?",
                (exp_key,),
            ).fetchone()
            if row is None:
                return None
            return {
                "exp_key": row["exp_key"],
                "version": int(row["version"]),
                "config_hash": row["config_hash"],
                "status": row["status"],
                "control_arm": row["control_arm"],
                "effective_start": row["effective_start"],
                "effective_end": row["effective_end"],
                "overlap_flags": json.loads(row["overlap_flags_json"]),
                "payload": json.loads(row["payload_json"]),
                "updated_at": row["updated_at"],
            }

    def list_flights(self, layer_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if layer_id:
                rows = self._conn.execute(
                    "SELECT * FROM lift_flight_windows WHERE layer_id = ? ORDER BY effective_start ASC",
                    (layer_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM lift_flight_windows ORDER BY effective_start ASC"
                ).fetchall()
            return [dict(row) for row in rows]

    def publish_experiment_tx(
        self,
        exp_key: str,
        flight_id: str,
        layer_id: str,
        expected_version: int,
        control_arm: str,
        effective_start: str,
        effective_end: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        start_dt = parse_utc_iso(effective_start)
        end_dt = parse_utc_iso(effective_end)
        if start_dt >= end_dt:
            raise LiftStoreError(
                "INVALID_EFFECTIVE_WINDOW",
                f"Half-open window requires effective_start < effective_end: [{effective_start}, {effective_end})",
            )
        norm_start = start_dt.isoformat().replace("+00:00", "Z")
        norm_end = end_dt.isoformat().replace("+00:00", "Z")

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur_row = self._conn.execute(
                    "SELECT version, config_hash FROM lift_exp_snapshots WHERE exp_key = ?",
                    (exp_key,),
                ).fetchone()
                current_version = int(cur_row["version"]) if cur_row else 0
                if expected_version != current_version:
                    self._conn.execute("ROLLBACK;")
                    raise LiftStoreError(
                        "STALE_VERSION_CONFLICT",
                        f"Expected version {expected_version} does not match current version {current_version}",
                        {"expected_version": expected_version, "current_version": current_version},
                    )

                existing_flights = self._conn.execute(
                    "SELECT flight_id, effective_start, effective_end, status FROM lift_flight_windows "
                    "WHERE layer_id = ? AND status = 'ACTIVE' AND flight_id != ?",
                    (layer_id, flight_id),
                ).fetchall()
                overlap_flags: list[dict[str, str]] = []
                for row in existing_flights:
                    other_start = parse_utc_iso(row["effective_start"])
                    other_end = parse_utc_iso(row["effective_end"])
                    if start_dt < other_end and other_start < end_dt:
                        overlap_flags.append(
                            {
                                "conflicting_flight_id": row["flight_id"],
                                "conflicting_window": f"[{row['effective_start']}, {row['effective_end']})",
                                "code": "OVERLAPPING_EFFECTIVE_WINDOW",
                            }
                        )

                next_version = current_version + 1
                hash_basis = {
                    "exp_key": exp_key,
                    "flight_id": flight_id,
                    "layer_id": layer_id,
                    "version": next_version,
                    "control_arm": control_arm,
                    "effective_start": norm_start,
                    "effective_end": norm_end,
                    "payload": payload,
                }
                new_hash = compute_config_hash(hash_basis)
                now_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                status = "ACTIVE_WITH_OVERLAP" if overlap_flags else "ACTIVE"

                self._conn.execute(
                    """
                    INSERT INTO lift_exp_snapshots (
                        exp_key, version, config_hash, status, control_arm,
                        effective_start, effective_end, overlap_flags_json, payload_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(exp_key) DO UPDATE SET
                        version=excluded.version,
                        config_hash=excluded.config_hash,
                        status=excluded.status,
                        control_arm=excluded.control_arm,
                        effective_start=excluded.effective_start,
                        effective_end=excluded.effective_end,
                        overlap_flags_json=excluded.overlap_flags_json,
                        payload_json=excluded.payload_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        exp_key,
                        next_version,
                        new_hash,
                        status,
                        control_arm,
                        norm_start,
                        norm_end,
                        json.dumps(overlap_flags, ensure_ascii=False),
                        canonical_json(payload),
                        now_utc,
                    ),
                )
                self._conn.execute(
                    """
                    INSERT INTO lift_flight_windows (
                        flight_id, layer_id, version, effective_start, effective_end, status, config_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(flight_id) DO UPDATE SET
                        layer_id=excluded.layer_id,
                        version=excluded.version,
                        effective_start=excluded.effective_start,
                        effective_end=excluded.effective_end,
                        status=excluded.status,
                        config_hash=excluded.config_hash
                    """,
                    (flight_id, layer_id, next_version, norm_start, norm_end, "ACTIVE", new_hash),
                )
                self._conn.execute("COMMIT;")
            except LiftStoreError:
                raise
            except Exception as exc:
                self._conn.execute("ROLLBACK;")
                raise LiftStoreError("WAL_PUBLISH_FAILED", str(exc)) from exc

        return {
            "exp_key": exp_key,
            "flight_id": flight_id,
            "layer_id": layer_id,
            "version": next_version,
            "config_hash": new_hash,
            "status": status,
            "control_arm": control_arm,
            "effective_start": norm_start,
            "effective_end": norm_end,
            "overlap_flags": overlap_flags,
            "updated_at": now_utc,
        }

    def trip_rollback_tx(
        self,
        exp_key: str,
        expected_version: int,
        reason_code: str,
        voucher_id: str,
        fallback_arm: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                cur_row = self._conn.execute(
                    "SELECT * FROM lift_exp_snapshots WHERE exp_key = ?",
                    (exp_key,),
                ).fetchone()
                if cur_row is None:
                    self._conn.execute("ROLLBACK;")
                    raise LiftStoreError(
                        "EXPERIMENT_NOT_FOUND",
                        f"No published snapshot for key {exp_key}",
                        {"exp_key": exp_key},
                    )
                current_version = int(cur_row["version"])
                if expected_version != current_version:
                    self._conn.execute("ROLLBACK;")
                    raise LiftStoreError(
                        "STALE_VERSION_CONFLICT",
                        f"Expected version {expected_version} does not match current version {current_version}",
                        {"expected_version": expected_version, "current_version": current_version},
                    )
                next_version = current_version + 1
                target_arm = fallback_arm or cur_row["control_arm"]
                payload = json.loads(cur_row["payload_json"])
                payload["rolled_back_from_hash"] = cur_row["config_hash"]
                payload["rollback_reason"] = reason_code
                payload["voucher_id"] = voucher_id
                payload["forced_control_arm"] = target_arm
                new_hash = compute_config_hash(
                    {
                        "exp_key": exp_key,
                        "version": next_version,
                        "status": "ROLLED_BACK",
                        "control_arm": target_arm,
                        "voucher_id": voucher_id,
                        "reason_code": reason_code,
                    }
                )
                now_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                self._conn.execute(
                    """
                    UPDATE lift_exp_snapshots
                    SET version = ?, config_hash = ?, status = 'ROLLED_BACK',
                        control_arm = ?, payload_json = ?, updated_at = ?
                    WHERE exp_key = ?
                    """,
                    (next_version, new_hash, target_arm, canonical_json(payload), now_utc, exp_key),
                )
                self._conn.execute(
                    "UPDATE lift_flight_windows SET status = 'ROLLED_BACK', config_hash = ? WHERE status = 'ACTIVE'",
                    (new_hash,),
                )
                self._conn.execute("COMMIT;")
            except LiftStoreError:
                raise
            except Exception as exc:
                self._conn.execute("ROLLBACK;")
                raise LiftStoreError("WAL_ROLLBACK_FAILED", str(exc)) from exc

        return {
            "exp_key": exp_key,
            "version": next_version,
            "previous_hash": cur_row["config_hash"],
            "config_hash": new_hash,
            "status": "ROLLED_BACK",
            "control_arm": target_arm,
            "reason_code": reason_code,
            "voucher_id": voucher_id,
            "updated_at": now_utc,
        }

    def append_journal_entry(
        self,
        entry_id: str,
        entry_kind: str,
        request_id: str,
        experiment_id: str,
        assigned_arm: str,
        config_hash: str,
        status: str,
        reason_codes: list[str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        now_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO lift_routing_journal (
                        entry_id, entry_kind, request_id, experiment_id, assigned_arm,
                        config_hash, status, reason_codes_json, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_id,
                        entry_kind,
                        request_id,
                        experiment_id,
                        assigned_arm,
                        config_hash,
                        status,
                        json.dumps(reason_codes, ensure_ascii=False),
                        canonical_json(payload),
                        now_utc,
                    ),
                )
                self._conn.execute("COMMIT;")
            except Exception as exc:
                self._conn.execute("ROLLBACK;")
                raise LiftStoreError("WAL_JOURNAL_WRITE_FAILED", str(exc)) from exc
        return {
            "entry_id": entry_id,
            "entry_kind": entry_kind,
            "request_id": request_id,
            "experiment_id": experiment_id,
            "assigned_arm": assigned_arm,
            "config_hash": config_hash,
            "status": status,
            "reason_codes": reason_codes,
            "created_at": now_utc,
        }

    def query_journal_entries(
        self,
        entry_kind: str | None = None,
        config_hash: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if entry_kind:
                clauses.append("entry_kind = ?")
                params.append(entry_kind)
            if config_hash:
                clauses.append("config_hash = ?")
                params.append(config_hash)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(1, min(limit, 1000)))
            rows = self._conn.execute(
                f"SELECT * FROM lift_routing_journal {where_sql} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                results.append(
                    {
                        "entry_id": row["entry_id"],
                        "entry_kind": row["entry_kind"],
                        "request_id": row["request_id"],
                        "experiment_id": row["experiment_id"],
                        "assigned_arm": row["assigned_arm"],
                        "config_hash": row["config_hash"],
                        "status": row["status"],
                        "reason_codes": json.loads(row["reason_codes_json"]),
                        "payload": json.loads(row["payload_json"]),
                        "created_at": row["created_at"],
                    }
                )
            return results

    def close(self) -> None:
        with self._lock:
            self._conn.close()
