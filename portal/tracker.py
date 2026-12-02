"""Background watcher that records job runs from job-state.json and links timelapses."""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from portal.db import PortalDB, utcnow_iso

logger = logging.getLogger(__name__)
STALE_SEC = 20.0


def _parse_iso(ts: str) -> float | None:
    if not ts:
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


class RunTracker:
    """Polls job-state.json to track live runs and attach finished timelapse videos."""

    def __init__(self, db: PortalDB, state_path: Path, timelapses_dir: Path) -> None:
        self.db = db
        self.state_path = state_path
        self.timelapses_dir = timelapses_dir
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_run_id: str | None = None
        self._active_job_id: str | None = None
        self._active_started_ts: float = 0.0
        self._pending_timelapse_runs: list[tuple[str, str, float]] = []

    def start(self) -> None:
        self.sync_historical_timelapses()
        self._thread = threading.Thread(target=self._loop, name="run-tracker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def read_state(self) -> dict[str, Any] | None:
        if not self.state_path.exists():
            return None
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        ts = _parse_iso(payload.get("updated", ""))
        if ts is None or (time.time() - ts) > STALE_SEC:
            payload = dict(payload)
            payload["playing"] = False
            payload["stale"] = True
        return payload

    def sync_historical_timelapses(self) -> None:
        """Ensure pre-existing timelapse MP4s show up in the Reports tab."""
        if not self.timelapses_dir.exists():
            return
        for mp4 in sorted(self.timelapses_dir.glob("*.mp4")):
            if self.db.has_run_with_timelapse(mp4.name):
                continue
            sidecar = mp4.with_suffix(".json")
            meta: dict[str, Any] = {}
            if sidecar.exists():
                try:
                    meta = json.loads(sidecar.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    meta = {}
            started = meta.get("started") or datetime.fromtimestamp(mp4.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            finished = meta.get("finished") or started
            s_ts = _parse_iso(started)
            f_ts = _parse_iso(finished)
            actual = max(0.0, (f_ts - s_ts) if (s_ts and f_ts) else 0.0)
            nc_file = meta.get("file") or ""
            job_id = meta.get("job_id") or None
            title = nc_file or mp4.stem
            self.db.create_run(
                job_id=job_id,
                title=title,
                nc_file=nc_file,
                started_at=started,
                finished_at=finished,
                outcome="completed",
                actual_sec=actual,
                timelapse_mp4=mp4.name,
                timelapse_json=sidecar.name if sidecar.exists() else "",
                notes="Imported from timelapse archive.",
            )

    def _attach_timelapses(self) -> None:
        if not self._pending_timelapse_runs or not self.timelapses_dir.exists():
            return
        now = time.time()
        still_waiting: list[tuple[str, str, float]] = []
        mp4s = sorted(self.timelapses_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        for run_id, job_id, finished_ts in self._pending_timelapse_runs:
            matched: Path | None = None
            for mp4 in mp4s:
                if self.db.has_run_with_timelapse(mp4.name):
                    continue
                sidecar = mp4.with_suffix(".json")
                meta: dict[str, Any] = {}
                if sidecar.exists():
                    try:
                        meta = json.loads(sidecar.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        meta = {}
                if job_id and meta.get("job_id") == job_id:
                    matched = mp4
                    break
                if abs(mp4.stat().st_mtime - finished_ts) < 120:
                    matched = mp4
                    break
            if matched is not None:
                sidecar = matched.with_suffix(".json")
                self.db.update_run(
                    run_id,
                    timelapse_mp4=matched.name,
                    timelapse_json=sidecar.name if sidecar.exists() else "",
                )
                logger.info("Linked timelapse %s to run %s", matched.name, run_id)
            elif now - finished_ts < 120:
                still_waiting.append((run_id, job_id, finished_ts))
        self._pending_timelapse_runs = still_waiting

    def _loop(self) -> None:
        last_sync = 0.0
        while not self._stop.is_set():
            try:
                state = self.read_state()
                playing = bool(state and state.get("playing"))
                if playing and self._active_run_id is None:
                    self._on_run_start(state or {})
                elif playing and self._active_run_id is not None:
                    self._on_run_tick(state or {})
                elif not playing and self._active_run_id is not None:
                    self._on_run_finish(state or {})
                self._attach_timelapses()
                if time.time() - last_sync > 30:
                    self.sync_historical_timelapses()
                    last_sync = time.time()
            except Exception:
                logger.error("run tracker tick error", exc_info=True)
            self._stop.wait(1.5)

    def _on_run_start(self, state: dict[str, Any]) -> None:
        job_id = str(state.get("job_id") or "")
        nc_file = str(state.get("file") or "")
        job = self.db.get_job(job_id) if job_id else self.db.find_loaded_job_for_file(nc_file)
        resolved_job_id = job["id"] if job else (job_id or None)
        title = job["title"] if job else (nc_file or "Manual Carvera Run")
        est = int(job["estimated_sec"]) if job else 0
        run = self.db.create_run(
            job_id=resolved_job_id,
            title=title,
            nc_file=nc_file,
            estimated_sec=est,
        )
        self._active_run_id = run["id"]
        self._active_job_id = resolved_job_id
        self._active_started_ts = time.time()
        if resolved_job_id:
            self.db.update_job(resolved_job_id, status="running")
        logger.info("Run started: %s (job=%s, file=%s)", run["id"], resolved_job_id, nc_file)

    def _on_run_tick(self, state: dict[str, Any]) -> None:
        if not self._active_run_id:
            return
        elapsed = max(float(state.get("played_seconds") or 0.0), time.time() - self._active_started_ts)
        self.db.update_run(
            self._active_run_id,
            actual_sec=round(elapsed, 1),
            lines_done=int(state.get("played_lines") or 0),
            lines_total=int(state.get("total_lines") or 0),
            nc_file=str(state.get("file") or ""),
        )

    def _on_run_finish(self, state: dict[str, Any]) -> None:
        run_id = self._active_run_id
        job_id = self._active_job_id
        started_ts = self._active_started_ts
        self._active_run_id = None
        self._active_job_id = None
        if not run_id:
            return
        now_ts = time.time()
        machine_state = str(state.get("state") or "")
        outcome = "aborted" if machine_state in {"Alarm", "stopped", "N/A"} else "completed"
        elapsed = max(float(state.get("played_seconds") or 0.0), now_ts - started_ts)
        self.db.update_run(
            run_id,
            finished_at=utcnow_iso(),
            outcome=outcome,
            actual_sec=round(elapsed, 1),
            lines_done=int(state.get("played_lines") or 0),
            lines_total=int(state.get("total_lines") or 0),
        )
        if job_id:
            self.db.update_job(job_id, status="completed" if outcome == "completed" else "aborted")
        self._pending_timelapse_runs.append((run_id, job_id or "", now_ts))
        logger.info("Run finished: %s outcome=%s elapsed=%.1fs", run_id, outcome, elapsed)
