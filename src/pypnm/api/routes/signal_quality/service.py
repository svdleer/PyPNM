from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pypnm.api.routes.cm_reset.service import cm_reset_service
from pypnm.api.routes.cm_snmp_write.service import CmWriteService

from .collect import mac_clean, next_window_open, validate_window
from .package import build_package

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = ("running", "packaging", "waiting_window")
RUNNABLE_STATUSES = ("scheduled", "waiting_window", "running", "packaging")
FINAL_STATUSES = ("completed", "completed_with_errors", "failed", "cancelled")


class SignalQualityService(CmWriteService):
    """Durable storage and packaging for scheduled signal-quality snapshots.

    Reuses the Bulk CM write DB plumbing and confirmation password. The tables
    deliberately have no foreign keys: the application DB user does not hold
    the REFERENCES privilege in every environment.
    """

    def __init__(self) -> None:
        super().__init__()
        self.base_dir = Path(os.environ.get("SQ_SNAPSHOT_DIR") or "/app/data/signal_quality")
        self.min_free_bytes = int(float(os.environ.get("SQ_MIN_FREE_GB", "2")) * 1024**3)

    # ── Schema ────────────────────────────────────────────────────────────
    def ensure_schema(self) -> None:
        if self._schema_ensured:
            return
        ddls = [
            """CREATE TABLE IF NOT EXISTS sq_snapshot_job (
                id BIGINT PRIMARY KEY AUTO_INCREMENT, public_id CHAR(36) NOT NULL,
                status VARCHAR(32) NOT NULL DEFAULT 'scheduled',
                scope_type VARCHAR(24) NOT NULL, scope_json JSON NOT NULL, options_json JSON NOT NULL,
                window_start CHAR(5) NOT NULL DEFAULT '01:00', window_end CHAR(5) NOT NULL DEFAULT '06:00',
                override_window BOOLEAN NOT NULL DEFAULT FALSE,
                scheduled_start DATETIME NULL, requested_by VARCHAR(64) NULL,
                targets_total INT NOT NULL DEFAULT 0, targets_complete INT NOT NULL DEFAULT 0,
                targets_failed INT NOT NULL DEFAULT 0, error_text TEXT NULL,
                package_path VARCHAR(512) NULL, package_bytes BIGINT NULL,
                cancel_requested_at DATETIME NULL, started_at DATETIME NULL, finished_at DATETIME NULL,
                created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
                UNIQUE KEY uk_sq_public_id(public_id),
                INDEX idx_sq_status_due(status, scheduled_start)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
            """CREATE TABLE IF NOT EXISTS sq_snapshot_target (
                id BIGINT PRIMARY KEY AUTO_INCREMENT, job_id BIGINT NOT NULL,
                mac VARCHAR(20) NOT NULL, modem_ip VARCHAR(45) NULL,
                cmts VARCHAR(128) NULL, fiber_node VARCHAR(128) NULL,
                state VARCHAR(24) NOT NULL DEFAULT 'planned', error_text TEXT NULL,
                finished_at DATETIME NULL,
                INDEX idx_sq_target_job_state(job_id, state)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        ]
        conn = self._connect(False)
        try:
            with conn.cursor() as cur:
                for ddl in ddls:
                    cur.execute(ddl)
            conn.commit()
        finally:
            conn.close()
        self._schema_ensured = True

    # ── Options ───────────────────────────────────────────────────────────
    # These read only inventory and topology tables. They deliberately do not
    # call cm_reset_service.ensure_schema(): the reset tables are not needed here
    # and cannot be created where the DB user lacks the REFERENCES privilege.
    def options_cmts(self) -> list[str]:
        return cm_reset_service.get_cmts_options()

    def options_fiber_nodes(self, cmts: str) -> list[str]:
        return cm_reset_service.get_fiber_node_options(cmts)

    # ── Paths ─────────────────────────────────────────────────────────────
    def job_dir(self, public_id: str) -> Path:
        return self.base_dir / str(uuid.UUID(str(public_id)))

    def free_bytes(self) -> int:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(self.base_dir).free

    def disk_ok(self) -> bool:
        return self.free_bytes() >= self.min_free_bytes

    def write_record(self, public_id: str, record: dict[str, Any]) -> None:
        spool = self.job_dir(public_id) / "targets"
        spool.mkdir(parents=True, exist_ok=True)
        target = spool / f"{mac_clean(record['mac'])}.json"
        partial = target.with_suffix(".json.part")
        partial.write_text(json.dumps(record, default=str), encoding="utf-8")
        partial.replace(target)

    def save_capture(self, public_id: str, mac: str, kind: str, ext: str, data: bytes) -> str:
        folder = self.job_dir(public_id) / "captures" / mac_clean(mac)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{kind}.{ext}"
        path.write_bytes(data)
        return str(path.relative_to(self.job_dir(public_id)))

    # ── Planning ──────────────────────────────────────────────────────────
    def create_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.ensure_schema()
        scope = dict(payload.get("scope") or {})
        scope_type = str(scope.get("type") or "").strip().lower()
        if scope_type not in {"cmts", "fiber_node"}:
            raise ValueError("Snapshots are planned per CMTS or per fiber node")
        cmts_value = scope.get("cmts")
        if isinstance(cmts_value, (list, tuple)):
            names = [str(c).strip() for c in cmts_value if str(c).strip()]
            if len(names) != 1:
                raise ValueError("Plan exactly one CMTS per snapshot")
            cmts = names[0]
        else:
            cmts = str(cmts_value or "").strip()
        if not cmts:
            raise ValueError("A CMTS is required")
        if scope_type == "fiber_node":
            nodes = [str(n).strip() for n in (scope.get("fiber_nodes") or []) if str(n).strip()]
            if not nodes:
                raise ValueError("Select at least one fiber node")
            resolve_scope = {"cmts": cmts, "fiber_nodes": nodes}
            stored_scope = {"type": scope_type, "cmts": cmts, "fiber_nodes": nodes}
        else:
            resolve_scope = {"cmts": [cmts]}
            stored_scope = {"type": scope_type, "cmts": cmts}

        window_start = str(payload.get("window_start") or "01:00")
        window_end = str(payload.get("window_end") or "06:00")
        validate_window(window_start, window_end)

        resolved = cm_reset_service._resolve_targets(None, scope_type, resolve_scope)
        targets: dict[str, dict[str, Any]] = {}
        for item in resolved:
            mac = str(item.get("mac") or "").strip().lower()
            if mac and not item.get("_state") and mac not in targets:
                targets[mac] = item
        if not targets:
            raise ValueError("No online modems resolved from this scope")
        ordered = sorted(targets.values(), key=lambda t: (str(t.get("fiber_node") or ""), str(t["mac"]).lower()))

        start = payload.get("scheduled_start")
        if isinstance(start, datetime):
            start = start if start.tzinfo else start.replace(tzinfo=timezone.utc)
            start = start.astimezone(timezone.utc)
        else:
            start = datetime.now(timezone.utc)
        now = self._now()
        public_id = str(uuid.uuid4())
        options = {"include_captures": bool(payload.get("include_captures", True))}
        requested_by = str(payload.get("requested_by") or "user")[:64]

        conn = self._connect(False)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO sq_snapshot_job (public_id,status,scope_type,scope_json,options_json,"
                    "window_start,window_end,override_window,scheduled_start,requested_by,targets_total,"
                    "created_at,updated_at) VALUES (%s,'scheduled',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (public_id, scope_type, json.dumps(stored_scope), json.dumps(options), window_start,
                     window_end, bool(payload.get("override_window")), start.strftime("%Y-%m-%d %H:%M:%S"),
                     requested_by, len(ordered), now, now),
                )
                job_id = cur.lastrowid
                rows = []
                failed = 0
                for t in ordered:
                    ip = str(t.get("ip") or "").strip() or None
                    state = "planned" if ip else "failed"
                    failed += 0 if ip else 1
                    rows.append((job_id, t["mac"], ip, t.get("cmts"), t.get("fiber_node"), state,
                                 None if ip else "No modem IP address in inventory"))
                cur.executemany(
                    "INSERT INTO sq_snapshot_target (job_id,mac,modem_ip,cmts,fiber_node,state,error_text) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)", rows,
                )
                if failed:
                    cur.execute("UPDATE sq_snapshot_job SET targets_failed=%s WHERE id=%s", (failed, job_id))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return self.get_job(public_id)

    # ── Reads ─────────────────────────────────────────────────────────────
    def get_job_row(self, public_id: str) -> dict[str, Any]:
        self.ensure_schema()
        rows = self._query("SELECT * FROM sq_snapshot_job WHERE public_id=%s", (public_id,))
        if not rows:
            raise KeyError(public_id)
        return rows[0]

    def get_job_id(self, public_id: str) -> int:
        return int(self.get_job_row(public_id)["id"])

    @staticmethod
    def _json(value: Any) -> dict[str, Any]:
        if isinstance(value, (bytes, str)):
            try:
                value = json.loads(value)
            except ValueError:
                return {}
        return value if isinstance(value, dict) else {}

    def _format_job(self, row: dict[str, Any]) -> dict[str, Any]:
        scope = self._json(row.get("scope_json"))
        options = self._json(row.get("options_json"))
        total = int(row.get("targets_total") or 0)
        complete = int(row.get("targets_complete") or 0)
        failed = int(row.get("targets_failed") or 0)
        override = bool(row.get("override_window"))
        next_open = None
        if row["status"] in ("scheduled", "waiting_window") and not override:
            scheduled = row.get("scheduled_start")
            reference = datetime.now().astimezone()
            if isinstance(scheduled, datetime):
                reference = max(reference, scheduled.replace(tzinfo=timezone.utc).astimezone())
            next_open = next_window_open(row["window_start"], row["window_end"], reference).isoformat()
        package_path = row.get("package_path")
        return {
            "public_id": row["public_id"],
            "status": row["status"],
            "scope_type": row.get("scope_type"),
            "cmts": scope.get("cmts"),
            "fiber_nodes": list(scope.get("fiber_nodes") or []),
            "window_start": row.get("window_start"),
            "window_end": row.get("window_end"),
            "override_window": override,
            "include_captures": bool(options.get("include_captures", True)),
            "scheduled_start": self._dt(row.get("scheduled_start")),
            "next_window_open": next_open,
            "started_at": self._dt(row.get("started_at")),
            "finished_at": self._dt(row.get("finished_at")),
            "created_at": self._dt(row.get("created_at")),
            "requested_by": row.get("requested_by"),
            "targets_total": total,
            "targets_complete": complete,
            "targets_failed": failed,
            "targets_pending": max(0, total - complete - failed),
            "package_ready": bool(package_path) and Path(package_path).is_file(),
            "package_bytes": row.get("package_bytes"),
            "error_text": row.get("error_text"),
        }

    def get_job(self, public_id: str) -> dict[str, Any]:
        return self._format_job(self.get_job_row(public_id))

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        self.ensure_schema()
        rows = self._query("SELECT * FROM sq_snapshot_job ORDER BY id DESC LIMIT %s", (max(1, min(int(limit), 200)),))
        return [self._format_job(r) for r in rows]

    def list_targets(self, public_id: str, cursor: int = 0, limit: int = 200, state: str | None = None) -> dict[str, Any]:
        job_id = self.get_job_id(public_id)
        safe = max(1, min(int(limit), 1000))
        sql = ("SELECT id,mac,modem_ip,cmts,fiber_node,state,error_text,finished_at FROM sq_snapshot_target "
               "WHERE job_id=%s AND id>%s")
        params: list[Any] = [job_id, max(0, int(cursor))]
        if state:
            sql += " AND state=%s"
            params.append(state)
        sql += " ORDER BY id LIMIT %s"
        params.append(safe + 1)
        rows = self._query(sql, tuple(params))
        more = len(rows) > safe
        page = rows[:safe]
        for row in page:
            row["finished_at"] = self._dt(row.get("finished_at"))
        return {"targets": page, "next_cursor": page[-1]["id"] if more and page else None, "has_more": more}

    def package_file(self, public_id: str) -> Path:
        row = self.get_job_row(public_id)
        path = Path(row.get("package_path") or "")
        root = self.job_dir(public_id).resolve()
        if not path.is_file() or root not in path.resolve().parents:
            raise FileNotFoundError(public_id)
        return path

    # ── State transitions ─────────────────────────────────────────────────
    def due_jobs(self) -> list[dict[str, Any]]:
        self.ensure_schema()
        placeholders = ",".join(["%s"] * len(RUNNABLE_STATUSES))
        return self._query(
            f"SELECT public_id FROM sq_snapshot_job WHERE status IN ({placeholders}) "
            "AND scheduled_start<=UTC_TIMESTAMP() ORDER BY id LIMIT 20",
            RUNNABLE_STATUSES,
        )

    def set_status(self, public_id: str, status: str, error: str | None = None) -> None:
        now = self._now()
        self._execute(
            "UPDATE sq_snapshot_job SET status=%s, error_text=COALESCE(%s,error_text), "
            "started_at=CASE WHEN %s='running' THEN COALESCE(started_at,%s) ELSE started_at END, "
            "updated_at=%s WHERE public_id=%s",
            (status, error, status, now, now, public_id),
        )

    def start_now(self, public_id: str, override_window: bool = False) -> dict[str, Any]:
        row = self.get_job_row(public_id)
        if row["status"] not in ("scheduled", "waiting_window"):
            raise ValueError(f"Job is in state '{row['status']}', cannot start")
        now = self._now()
        self._execute(
            "UPDATE sq_snapshot_job SET scheduled_start=%s, override_window=GREATEST(override_window,%s), "
            "updated_at=%s WHERE public_id=%s",
            (now, bool(override_window), now, public_id),
        )
        return self.get_job(public_id)

    def job_flags(self, job_id: int) -> dict[str, Any]:
        rows = self._query(
            "SELECT window_start,window_end,override_window,cancel_requested_at,options_json "
            "FROM sq_snapshot_job WHERE id=%s", (job_id,))
        return rows[0] if rows else {}

    def cancel(self, public_id: str) -> dict[str, Any]:
        now = self._now()
        self._execute(
            # MySQL applies SET assignments left to right using updated values,
            # so finished_at must be evaluated before status changes.
            "UPDATE sq_snapshot_job SET cancel_requested_at=%s, "
            "finished_at=CASE WHEN status='scheduled' THEN %s ELSE finished_at END, "
            "status=CASE WHEN status='scheduled' THEN 'cancelled' ELSE status END, updated_at=%s "
            "WHERE public_id=%s AND status IN ('scheduled','waiting_window','running','packaging')",
            (now, now, now, public_id),
        )
        return self.get_job(public_id)

    def cancelled(self, job_id: int) -> bool:
        return bool(self._query(
            "SELECT 1 AS x FROM sq_snapshot_job WHERE id=%s AND cancel_requested_at IS NOT NULL", (job_id,)))

    # ── Targets ───────────────────────────────────────────────────────────
    def reset_running_targets(self, job_id: int) -> None:
        self._execute("UPDATE sq_snapshot_target SET state='planned' WHERE job_id=%s AND state='running'", (job_id,))

    def claim_targets(self, job_id: int, limit: int = 100) -> list[dict[str, Any]]:
        return self._query(
            "SELECT id,mac,modem_ip,cmts,fiber_node FROM sq_snapshot_target "
            "WHERE job_id=%s AND state='planned' ORDER BY id LIMIT %s", (job_id, max(1, int(limit))))

    def mark_target(self, target_id: int, state: str, error: str | None = None) -> None:
        self._execute(
            "UPDATE sq_snapshot_target SET state=%s, error_text=%s, "
            "finished_at=CASE WHEN %s IN ('complete','failed') THEN %s ELSE NULL END WHERE id=%s",
            (state, str(error)[:1000] if error else None, state, self._now(), target_id),
        )

    def refresh_counts(self, job_id: int) -> None:
        self._execute(
            "UPDATE sq_snapshot_job SET "
            "targets_complete=(SELECT COUNT(*) FROM sq_snapshot_target WHERE job_id=%s AND state='complete'), "
            "targets_failed=(SELECT COUNT(*) FROM sq_snapshot_target WHERE job_id=%s AND state='failed'), "
            "updated_at=%s WHERE id=%s",
            (job_id, job_id, self._now(), job_id),
        )

    # ── Packaging and completion ──────────────────────────────────────────
    def build_job_package(self, public_id: str) -> tuple[str, int]:
        row = self.get_job_row(public_id)
        job_id = int(row["id"])
        targets = self._query(
            "SELECT mac,cmts,fiber_node,state,error_text FROM sq_snapshot_target WHERE job_id=%s ORDER BY mac",
            (job_id,))
        path, size = build_package(
            self.job_dir(public_id), public_id,
            {"scope": self._json(row.get("scope_json")), "window_start": row.get("window_start"),
             "window_end": row.get("window_end"), "override_window": row.get("override_window")},
            targets,
        )
        return str(path), size

    def finalize(self, public_id: str, status: str, error: str | None = None,
                 package_path: str | None = None, package_bytes: int | None = None) -> None:
        now = self._now()
        self._execute(
            "UPDATE sq_snapshot_job SET status=%s, error_text=%s, package_path=COALESCE(%s,package_path), "
            "package_bytes=COALESCE(%s,package_bytes), finished_at=%s, updated_at=%s WHERE public_id=%s",
            (status, error, package_path, package_bytes, now, now, public_id),
        )

    def final_status(self, job_id: int) -> str:
        rows = self._query(
            "SELECT state, COUNT(*) AS n FROM sq_snapshot_target WHERE job_id=%s GROUP BY state", (job_id,))
        counts = {r["state"]: int(r["n"]) for r in rows}
        if not counts.get("complete"):
            return "failed"
        return "completed_with_errors" if counts.get("failed") else "completed"

    # ── Delete ────────────────────────────────────────────────────────────
    def delete(self, public_id: str) -> dict[str, Any]:
        self.ensure_schema()
        directory = self.job_dir(public_id)
        with self._db_lock:
            conn = self._connect(False)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT id, status FROM sq_snapshot_job WHERE public_id=%s FOR UPDATE", (public_id,))
                    row = cur.fetchone()
                    if not row:
                        raise KeyError(public_id)
                    if row["status"] in ACTIVE_STATUSES:
                        raise ValueError("Cancel the job and wait for it to stop before deleting")
                    cur.execute("DELETE FROM sq_snapshot_target WHERE job_id=%s", (row["id"],))
                    cur.execute("DELETE FROM sq_snapshot_job WHERE id=%s", (row["id"],))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        shutil.rmtree(directory, ignore_errors=True)
        return {"status": "success", "deleted": public_id}


signal_quality_service = SignalQualityService()
