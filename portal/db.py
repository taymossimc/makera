"""SQLite persistence for queued CNC jobs and execution run reports."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    queue_order INTEGER NOT NULL DEFAULT 0,
    params_json TEXT NOT NULL DEFAULT '{}',
    nc_path TEXT NOT NULL DEFAULT '',
    checklist_json TEXT NOT NULL DEFAULT '{}',
    sim_summary_json TEXT NOT NULL DEFAULT '{}',
    artifacts_json TEXT NOT NULL DEFAULT '{}',
    estimated_sec INTEGER NOT NULL DEFAULT 0,
    logs TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_runs (
    id TEXT PRIMARY KEY,
    job_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    nc_file TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'running',
    actual_sec REAL NOT NULL DEFAULT 0,
    estimated_sec INTEGER NOT NULL DEFAULT 0,
    lines_done INTEGER NOT NULL DEFAULT 0,
    lines_total INTEGER NOT NULL DEFAULT 0,
    timelapse_mp4 TEXT NOT NULL DEFAULT '',
    timelapse_json TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS font_usage (
    family TEXT PRIMARY KEY,
    uses INTEGER NOT NULL DEFAULT 0,
    last_used TEXT NOT NULL DEFAULT ''
);
"""


def _decode_job(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for field in ("params_json", "checklist_json", "sim_summary_json", "artifacts_json"):
        key = field[:-5]
        try:
            d[key] = json.loads(d.pop(field) or "{}")
        except json.JSONDecodeError:
            d[key] = {}
    return d


def _decode_run(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


class PortalDB:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self):
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=15)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    def next_queue_order(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(queue_order), 0) AS m FROM jobs").fetchone()
            return int(row["m"]) + 10

    def create_job(
        self,
        *,
        title: str,
        kind: str,
        status: str = "building",
        params: dict[str, Any] | None = None,
        nc_path: str = "",
        checklist: dict[str, Any] | None = None,
        sim_summary: dict[str, Any] | None = None,
        artifacts: dict[str, Any] | None = None,
        estimated_sec: int = 0,
        logs: str = "",
        job_id: str | None = None,
        queue_order: int | None = None,
    ) -> dict[str, Any]:
        jid = job_id or f"job-{uuid.uuid4().hex[:8]}"
        now = utcnow_iso()
        qord = self.next_queue_order() if queue_order is None else queue_order
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    id, title, kind, status, queue_order, params_json, nc_path,
                    checklist_json, sim_summary_json, artifacts_json, estimated_sec,
                    logs, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
                """,
                (
                    jid,
                    title,
                    kind,
                    status,
                    qord,
                    json.dumps(params or {}),
                    nc_path,
                    json.dumps(checklist or {}),
                    json.dumps(sim_summary or {}),
                    json.dumps(artifacts or {}),
                    int(estimated_sec or 0),
                    logs,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone()
            return _decode_job(row)

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return _decode_job(row) if row else None

    def list_jobs(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY queue_order ASC, created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY queue_order ASC, created_at DESC"
                ).fetchall()
            return [_decode_job(r) for r in rows]

    def update_job(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        mapping = {
            "params": "params_json",
            "checklist": "checklist_json",
            "sim_summary": "sim_summary_json",
            "artifacts": "artifacts_json",
        }
        cols: list[str] = []
        vals: list[Any] = []
        for k, v in fields.items():
            if k in mapping:
                cols.append(f"{mapping[k]} = ?")
                vals.append(json.dumps(v))
            elif k in {"title", "kind", "status", "queue_order", "nc_path", "estimated_sec", "logs", "error"}:
                cols.append(f"{k} = ?")
                vals.append(v)
        if not cols:
            return self.get_job(job_id)
        cols.append("updated_at = ?")
        vals.append(utcnow_iso())
        vals.append(job_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE jobs SET {', '.join(cols)} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return _decode_job(row) if row else None

    def append_log(self, job_id: str, line: str) -> None:
        with self._connect() as conn:
            row = conn.execute("SELECT logs FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return
            current = row["logs"] or ""
            updated = (current + "\n" + line).strip() if current else line
            # Keep last 40k chars
            if len(updated) > 40000:
                updated = updated[-40000:]
            conn.execute("UPDATE jobs SET logs = ?, updated_at = ? WHERE id = ?", (updated, utcnow_iso(), job_id))

    def reorder_queue(self, job_ids: list[str]) -> None:
        with self._connect() as conn:
            for idx, jid in enumerate(job_ids, start=1):
                conn.execute("UPDATE jobs SET queue_order = ?, updated_at = ? WHERE id = ?", (idx * 10, utcnow_iso(), jid))

    def delete_job(self, job_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            return cur.rowcount > 0

    def find_loaded_job_for_file(self, filename: str) -> dict[str, Any] | None:
        base = Path(filename).name if filename else ""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status IN ('loaded', 'queued', 'running') ORDER BY updated_at DESC"
            ).fetchall()
            for r in rows:
                job = _decode_job(r)
                if base and job["nc_path"] and Path(job["nc_path"]).name == base:
                    return job
            for r in rows:
                job = _decode_job(r)
                if job["status"] == "loaded":
                    return job
            return None

    # ---- job runs / reports ----

    def create_run(
        self,
        *,
        job_id: str | None,
        title: str,
        nc_file: str,
        estimated_sec: int = 0,
        started_at: str | None = None,
        finished_at: str = "",
        outcome: str = "running",
        actual_sec: float = 0.0,
        timelapse_mp4: str = "",
        timelapse_json: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        rid = f"run-{uuid.uuid4().hex[:8]}"
        start = started_at or utcnow_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO job_runs (
                    id, job_id, title, nc_file, started_at, finished_at, outcome,
                    actual_sec, estimated_sec, lines_done, lines_total,
                    timelapse_mp4, timelapse_json, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                """,
                (
                    rid,
                    job_id,
                    title,
                    nc_file,
                    start,
                    finished_at,
                    outcome,
                    float(actual_sec),
                    int(estimated_sec or 0),
                    timelapse_mp4,
                    timelapse_json,
                    notes,
                ),
            )
            row = conn.execute("SELECT * FROM job_runs WHERE id = ?", (rid,)).fetchone()
            return _decode_run(row)

    def update_run(self, run_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "job_id",
            "title",
            "nc_file",
            "finished_at",
            "outcome",
            "actual_sec",
            "estimated_sec",
            "lines_done",
            "lines_total",
            "timelapse_mp4",
            "timelapse_json",
            "notes",
        }
        cols, vals = [], []
        for k, v in fields.items():
            if k in allowed:
                cols.append(f"{k} = ?")
                vals.append(v)
        if not cols:
            return self.get_run(run_id)
        vals.append(run_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE job_runs SET {', '.join(cols)} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM job_runs WHERE id = ?", (run_id,)).fetchone()
            return _decode_run(row) if row else None

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM job_runs WHERE id = ?", (run_id,)).fetchone()
            return _decode_run(row) if row else None

    def list_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM job_runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [_decode_run(r) for r in rows]

    # ---- engraving font usage ----

    def bump_font_usage(self, family: str) -> None:
        """Count one more engraving job made with this font family."""
        if not family:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO font_usage (family, uses, last_used) VALUES (?, 1, ?)
                ON CONFLICT(family) DO UPDATE SET uses = uses + 1, last_used = excluded.last_used
                """,
                (family, utcnow_iso()),
            )

    def font_usage(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT family, uses FROM font_usage").fetchall()
            return {r["family"]: int(r["uses"]) for r in rows}

    def has_run_with_timelapse(self, mp4_name: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM job_runs WHERE timelapse_mp4 = ?", (mp4_name,)).fetchone()
            return row is not None
