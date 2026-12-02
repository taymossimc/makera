"""FastAPI backend for the unified Carvera Job Portal."""

from __future__ import annotations

import logging
import os
import re
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from portal.cam import fonts as font_lib
from portal.cam import gcode_sim, metal_safety, text_engrave, tool_library
from portal.db import PortalDB
from portal.tracker import RunTracker
from portal.worker import CamWorker, checklist_from_gcode_meta

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("portal")

JOBS_DIR = Path(os.environ.get("CARVERA_JOBS_DIR", "/jobs"))
CONFIG_DIR = Path(os.environ.get("CARVERA_CONFIG_DIR", "/config"))
STATE_PATH = Path(os.environ.get("CARVERA_JOB_STATE", str(CONFIG_DIR / "job-state.json")))
TOOL_LIB_PATH = Path(os.environ.get("CARVERA_TOOL_LIBRARY", str(CONFIG_DIR / "tool_library.csv")))
FONTS_DIR = Path(os.environ.get("CARVERA_FONTS_DIR", str(CONFIG_DIR / "fonts")))
PORTAL_DB_PATH = Path(os.environ.get("PORTAL_DB_PATH", str(JOBS_DIR / "portal.db")))
BRIDGE_URL = os.environ.get("CARVERA_CONTROLLER_BRIDGE", "http://controller:8082").rstrip("/")
TIMELAPSE_URL = os.environ.get("CARVERA_TIMELAPSE_URL", "http://timelapse:8081").rstrip("/")
WEB_DIR = Path(os.environ.get("PORTAL_WEB_DIR", "/app/web"))
PORTAL_JOBS_ROOT = JOBS_DIR / "portal"
TIMELAPSES_DIR = JOBS_DIR / "timelapses"

db = PortalDB(PORTAL_DB_PATH)
worker = CamWorker(db, JOBS_DIR, TOOL_LIB_PATH, FONTS_DIR)
tracker = RunTracker(db, STATE_PATH, TIMELAPSES_DIR)


def _safe_filename(name: str, fallback: str) -> str:
    base = Path(name or fallback).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned or fallback


def _access_mode(request: Request) -> str:
    hdr = (request.headers.get("x-carvera-access") or "").strip().lower()
    if hdr == "onsite":
        return "onsite"
    return "remote"


def _present_job(job: dict[str, Any]) -> dict[str, Any]:
    out = dict(job)
    artifacts = dict(job.get("artifacts") or {})
    urls: dict[str, str] = {}
    for k, raw in artifacts.items():
        if raw:
            urls[k] = f"/api/artifacts/{job['id']}/{Path(raw).name}"
    out["artifact_urls"] = urls
    out["nc_filename"] = Path(job["nc_path"]).name if job.get("nc_path") else ""
    return out


@asynccontextmanager
async def lifespan(_app: FastAPI):
    PORTAL_JOBS_ROOT.mkdir(parents=True, exist_ok=True)
    TIMELAPSES_DIR.mkdir(parents=True, exist_ok=True)
    tool_library.ensure_library(TOOL_LIB_PATH)
    tracker.start()
    try:
        yield
    finally:
        tracker.stop()
        worker.shutdown()


app = FastAPI(title="Carvera Job Portal", lifespan=lifespan)


@app.get("/api/context")
async def get_context(request: Request):
    access = _access_mode(request)
    machine: dict[str, Any] = {
        "connected": False,
        "state": "N/A",
        "playing": False,
        "uploading": False,
        "file": "",
        "played_lines": 0,
        "total_lines": 0,
        "played_seconds": 0,
        "tool": -1,
        "portal_job_id": "",
        "bridge_reachable": False,
    }
    camera: dict[str, Any] = {
        "mode": "auto",
        "recording": False,
        "camera": False,
        "frames": 0,
        "file": "",
        "job_id": "",
        "error": "",
    }
    async with httpx.AsyncClient(timeout=2.0) as client:
        try:
            r = await client.get(f"{BRIDGE_URL}/status")
            if r.status_code == 200:
                machine = {**r.json(), "bridge_reachable": True}
        except Exception:
            state = tracker.read_state()
            if state:
                machine.update(
                    {
                        "connected": state.get("state") not in ("", "N/A", "Not Connected", "stopped"),
                        "state": state.get("state", "N/A"),
                        "playing": bool(state.get("playing")),
                        "file": state.get("file", ""),
                        "played_lines": int(state.get("played_lines", 0) or 0),
                        "total_lines": int(state.get("total_lines", 0) or 0),
                        "played_seconds": float(state.get("played_seconds", 0) or 0),
                        "tool": int(state.get("tool", -1) if state.get("tool", -1) is not None else -1),
                        "portal_job_id": state.get("job_id", ""),
                    }
                )
        try:
            r = await client.get(f"{TIMELAPSE_URL}/api/status")
            if r.status_code == 200:
                camera = r.json()
        except Exception:
            pass
    return {"access": access, "onsite": access == "onsite", "machine": machine, "camera": camera}


# ---- Tool library ----


@app.get("/api/tools")
def get_tools():
    return {"tools": tool_library.list_tools(TOOL_LIB_PATH)}


class ToolsUpdate(BaseModel):
    tools: list[dict[str, Any]]


@app.put("/api/tools")
def put_tools(body: ToolsUpdate):
    try:
        saved = tool_library.save_library(TOOL_LIB_PATH, body.tools)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"tools": saved}


# ---- Jobs & Queue ----


@app.get("/api/jobs")
def list_jobs(status: str | None = None):
    return {"jobs": [_present_job(j) for j in db.list_jobs(status=status)]}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return _present_job(job)


@app.post("/api/jobs/coin")
async def create_coin_job(
    svg: UploadFile = File(...),
    title: str = Form(""),
    strategy: str = Form("dome"),
    diameter: float = Form(40.0),
    inset: float = Form(1.5),
    height: float = Form(0.30),
    pitch: float = Form(0.08),
    thickness: float = Form(2.5),
    leave: float = Form(0.6),
    peak_z: float = Form(-0.05),
    angle_deg: float = Form(45.0),
    bevel: float = Form(0.6),
    steps: int = Form(5),
    rough_tool: str = Form("flat_25"),
    finish_tool: str = Form("eng_05_30"),
):
    jid = f"job-{uuid.uuid4().hex[:8]}"
    job_dir = PORTAL_JOBS_ROOT / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    fname = _safe_filename(svg.filename or "design.svg", "design.svg")
    if not fname.lower().endswith(".svg"):
        fname += ".svg"
    svg_path = job_dir / fname
    svg_path.write_bytes(await svg.read())

    params = {
        "strategy": strategy,
        "diameter": diameter,
        "inset": inset,
        "height": height,
        "pitch": pitch,
        "thickness": thickness,
        "leave": leave,
        "peak_z": peak_z,
        "angle_deg": angle_deg,
        "bevel": bevel,
        "steps": steps,
        "rough_tool": rough_tool,
        "finish_tool": finish_tool,
    }
    job_title = title.strip() or f"Coin: {Path(fname).stem} ({strategy})"
    job = db.create_job(
        job_id=jid,
        title=job_title,
        kind="coin",
        status="building",
        params=params,
        artifacts={"source_svg": str(svg_path)},
        logs="Queued for coin relief + CAM generation...",
    )
    worker.submit_coin(jid, svg_path, params, job_dir)
    return _present_job(job)


@app.post("/api/jobs/rotary")
async def create_rotary_job(
    stl: UploadFile = File(...),
    title: str = Form(""),
    stock_length: float = Form(100.0),
    stock_width: float = Form(35.0),
    base_x: float = Form(19.5),
    x_min: float = Form(15.5),
    x_max: float = Form(88.5),
    pitch: float = Form(0.20),
    angle_step: float = Form(2.0),
    square_stock: bool = Form(True),
    holder_r: float = Form(8.0),
    holder_l: float = Form(16.0),
    rough_tool: str = Form("flat_25"),
    ball_tool: str = Form("ball_4_metal"),
    engrave_tool: str = Form("eng_05_30"),
):
    jid = f"job-{uuid.uuid4().hex[:8]}"
    job_dir = PORTAL_JOBS_ROOT / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    fname = _safe_filename(stl.filename or "model.stl", "model.stl")
    if not fname.lower().endswith(".stl"):
        fname += ".stl"
    stl_path = job_dir / fname
    stl_path.write_bytes(await stl.read())

    params = {
        "stock_length": stock_length,
        "stock_width": stock_width,
        "stock_height": stock_width,
        "base_x": base_x,
        "x_min": x_min,
        "x_max": x_max,
        "pitch": pitch,
        "angle_step": angle_step,
        "square_stock": square_stock,
        "holder_r": holder_r,
        "holder_l": holder_l,
        "rough_tool": rough_tool,
        "ball_tool": ball_tool,
        "engrave_tool": engrave_tool,
    }
    job_title = title.strip() or f"Rotary: {Path(fname).stem}"
    job = db.create_job(
        job_id=jid,
        title=job_title,
        kind="rotary",
        status="building",
        params=params,
        artifacts={"stl": str(stl_path)},
        logs="Queued for STL audit + 4th-axis rotary CAM...",
    )
    worker.submit_rotary(jid, job_title, stl_path, params, job_dir)
    return _present_job(job)


class EngraveRequest(BaseModel):
    title: str = ""
    width: float = 100.0
    height: float = 50.0
    material: str = text_engrave.DEFAULT_MATERIAL
    tool: str = "eng_05_30"
    font: str = ""
    size_mm: float = 5.0
    style: str = "fill"
    letter_spacing: float = 0.0
    line_spacing: float = 1.0
    h_align: str = "center"
    h_offset: float = 0.0
    v_align: str = "center"
    v_offset: float = 0.0
    text: str = ""
    depth: float | None = None
    origin: str = "corner"


@app.get("/api/engrave/options")
def engrave_options():
    """Materials, installed fonts (grouped by category and family) and the most-used families."""
    return text_engrave.options(FONTS_DIR, db.font_usage())


@app.post("/api/engrave/preview")
def engrave_preview(body: EngraveRequest):
    """Lay the text out and return the shapes for the live preview. Nothing is saved."""
    try:
        return text_engrave.preview(body.model_dump(), FONTS_DIR, TOOL_LIB_PATH)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/engrave")
def create_engrave_job(body: EngraveRequest):
    params = body.model_dump()
    try:
        check = text_engrave.preview(params, FONTS_DIR, TOOL_LIB_PATH)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not body.text.strip() or not check["has_ink"]:
        raise HTTPException(status_code=400, detail="Type the text to engrave first.")
    if not check["fits"]:
        raise HTTPException(status_code=400, detail=check["warnings"][0])
    params["depth"] = check["cutting"]["depth"]
    jid = f"job-{uuid.uuid4().hex[:8]}"
    job_dir = PORTAL_JOBS_ROOT / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    first_line = body.text.strip().split("\n")[0]
    snippet = first_line if len(first_line) <= 32 else first_line[:31] + "…"
    job_title = body.title.strip() or f"Engrave: {snippet}"
    job = db.create_job(
        job_id=jid,
        title=job_title,
        kind="engrave",
        status="building",
        params=params,
        logs="Queued for text engraving toolpath generation...",
    )
    db.bump_font_usage(font_lib.family_key_for(body.font))
    worker.submit_engrave(jid, params, job_dir)
    return _present_job(job)


@app.post("/api/jobs/gcode")
async def upload_gcode_job(
    gcode: UploadFile = File(...),
    stl: UploadFile | None = File(None),
    title: str = Form(""),
    run_sim: bool = Form(True),
    run_rough_check: bool = Form(False),
    holders: str = Form("8:15.5"),
    pitch: float = Form(0.25),
):
    jid = f"job-{uuid.uuid4().hex[:8]}"
    job_dir = PORTAL_JOBS_ROOT / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    fname = _safe_filename(gcode.filename or "program.nc", "program.nc")
    nc_path = job_dir / fname
    nc_path.write_bytes(await gcode.read())

    artifacts: dict[str, str] = {"nc": str(nc_path)}
    if stl is not None and stl.filename:
        stl_name = _safe_filename(stl.filename, "model.stl")
        stl_path = job_dir / stl_name
        stl_path.write_bytes(await stl.read())
        artifacts["stl"] = str(stl_path)

    meta = gcode_sim.parse_gcode_metadata(nc_path)
    safety_audit = metal_safety.audit_gcode_metal_safety(nc_path, TOOL_LIB_PATH)
    checklist = checklist_from_gcode_meta(meta, TOOL_LIB_PATH)
    for warn in safety_audit.get("warnings") or []:
        if warn not in checklist["warnings"]:
            checklist["warnings"].append(warn)
            checklist["items"].append({"label": warn, "critical": True})
    holder_list = [h.strip() for h in holders.split(",") if ":" in h] or ["8:15.5"]
    params = {
        "holders": holder_list,
        "pitch": pitch,
        "run_rough_check": run_rough_check,
        "rotary_simulatable": meta["rotary_simulatable"],
    }
    job_title = title.strip() or Path(fname).stem
    should_sim = bool(run_sim and meta["rotary_simulatable"])
    initial_summary = metal_safety.merge_metal_safety(
        {
            "status": "pending" if should_sim else "info",
            "kind": "gcode_header",
            "total_lines": meta["total_lines"],
            "move_count": meta["move_count"],
            "has_rotary": meta["has_rotary"],
            "rotary_simulatable": meta["rotary_simulatable"],
            "bbox": meta["bbox"],
        },
        safety_audit,
    )
    if should_sim and initial_summary["status"] != "fail":
        initial_summary["status"] = "pending"
    job = db.create_job(
        job_id=jid,
        title=job_title,
        kind="gcode",
        status="simulating" if should_sim else "queued",
        params=params,
        nc_path=str(nc_path),
        checklist=checklist,
        sim_summary=initial_summary,
        artifacts=artifacts,
        estimated_sec=meta["estimated_sec"],
        logs="Parsed G-code headers." + (" Starting rotary safety simulation..." if should_sim else ""),
    )
    if should_sim:
        worker.submit_gcode_sim(jid, nc_path, job_dir, params)
    return _present_job(job)


class SimRequest(BaseModel):
    holders: list[str] = ["8:15.5"]
    pitch: float = 0.25
    run_rough_check: bool = False


@app.post("/api/jobs/{job_id}/simulate")
def simulate_job(job_id: str, body: SimRequest):
    job = db.get_job(job_id)
    if not job or not job.get("nc_path"):
        raise HTTPException(status_code=404, detail="Job or G-code file not found.")
    nc_path = Path(job["nc_path"])
    worker.submit_gcode_sim(job_id, nc_path, nc_path.parent, body.model_dump())
    return _present_job(db.get_job(job_id) or job)


class SafeFixRequest(BaseModel):
    holders: list[str] = ["8:15.5"]
    pitch: float = 0.25
    gouge_tol: float = 0.15
    holder_margin: float = 0.3
    apply_shoulder_relief: bool = False
    x_edge_min: float = 80.15
    x_edge_max: float = 87.04
    turn: float = 13.5
    stock_half: float = 17.5


@app.post("/api/jobs/{job_id}/safe-fix")
def safe_fix_job(job_id: str, body: SafeFixRequest):
    job = db.get_job(job_id)
    if not job or not job.get("nc_path"):
        raise HTTPException(status_code=404, detail="Job or G-code file not found.")
    nc_path = Path(job["nc_path"])
    stl_raw = (job.get("artifacts") or {}).get("stl")
    stl_path = Path(stl_raw) if stl_raw and Path(stl_raw).exists() else None
    worker.submit_safe_fix(job_id, nc_path, stl_path, nc_path.parent, body.model_dump())
    return _present_job(db.get_job(job_id) or job)


@app.post("/api/jobs/{job_id}/queue")
def requeue_job(job_id: str):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    if not job.get("nc_path") or not Path(job["nc_path"]).exists():
        raise HTTPException(status_code=400, detail="Job has no G-code file to queue.")
    updated = db.update_job(job_id, status="queued", queue_order=db.next_queue_order())
    return _present_job(updated or job)


class ReorderRequest(BaseModel):
    job_ids: list[str]


@app.post("/api/queue/reorder")
def reorder_queue(body: ReorderRequest):
    db.reorder_queue(body.job_ids)
    return {"ok": True}


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    if job["status"] == "running":
        raise HTTPException(status_code=409, detail="Cannot delete a currently running job.")
    db.delete_job(job_id)
    job_dir = PORTAL_JOBS_ROOT / job_id
    if job_dir.exists() and job_dir.is_dir():
        shutil.rmtree(job_dir, ignore_errors=True)
    return {"ok": True}


@app.post("/api/queue/{job_id}/load")
async def load_job_onto_machine(job_id: str, request: Request):
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    nc_path = job.get("nc_path") or ""
    if not nc_path or not Path(nc_path).exists():
        raise HTTPException(status_code=400, detail="This job does not have a generated .nc file yet.")

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            resp = await client.post(f"{BRIDGE_URL}/load", json={"path": nc_path, "job_id": job_id})
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Controller bridge unreachable: {exc}") from exc

    if resp.status_code not in (200, 202):
        detail = resp.text
        try:
            detail = resp.json().get("error", detail)
        except Exception:
            pass
        raise HTTPException(status_code=resp.status_code, detail=detail)

    updated = db.update_job(job_id, status="loaded")
    return {"ok": True, "job": _present_job(updated or job)}


@app.post("/api/machine/margin-scan")
async def trigger_margin_scan(request: Request):
    return await _proxy_machine_post("/margin-scan", {})


class Anchor1Request(BaseModel):
    x_offset: float = 0.0
    y_offset: float = 0.0


@app.post("/api/machine/anchor1")
async def trigger_anchor1_origin(request: Request, body: Anchor1Request | None = None):
    payload = {"x_offset": body.x_offset, "y_offset": body.y_offset} if body else {"x_offset": 0.0, "y_offset": 0.0}
    return await _proxy_machine_post("/anchor1", payload)


@app.post("/api/machine/zprobe/prep")
async def trigger_zprobe_prep(request: Request):
    return await _proxy_machine_post("/zprobe-prep", {})


@app.post("/api/machine/zprobe/touch")
async def trigger_zprobe_touch(request: Request):
    return await _proxy_machine_post("/zprobe-touch", {})


async def _proxy_machine_post(bridge_path: str, payload: dict[str, Any]):
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            resp = await client.post(f"{BRIDGE_URL}{bridge_path}", json=payload)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Controller bridge unreachable: {exc}") from exc

    if resp.status_code not in (200, 202):
        detail = resp.text
        try:
            detail = resp.json().get("error", detail)
        except Exception:
            pass
        raise HTTPException(status_code=resp.status_code, detail=detail)

    return resp.json()


# ---- Artifacts ----


@app.get("/api/artifacts/{job_id}/{filename}")
def get_artifact(job_id: str, filename: str):
    safe = Path(filename).name
    job = db.get_job(job_id)
    # Check both job's own folder and explicit artifact paths (e.g. rotary sub-jobs sharing parent folder)
    candidates = [PORTAL_JOBS_ROOT / job_id / safe]
    if job:
        for p in (job.get("artifacts") or {}).values():
            if p and Path(p).name == safe:
                candidates.append(Path(p))
        if job.get("nc_path") and Path(job["nc_path"]).name == safe:
            candidates.append(Path(job["nc_path"]))
    for cand in candidates:
        try:
            resolved = cand.resolve(strict=True)
        except OSError:
            continue
        if PORTAL_JOBS_ROOT.resolve() in resolved.parents and resolved.is_file():
            return FileResponse(resolved)
    raise HTTPException(status_code=404, detail="Artifact not found.")


# ---- Reports & Timelapses ----


@app.get("/api/reports")
def list_reports():
    tracker.sync_historical_timelapses()
    runs = db.list_runs(limit=100)
    enriched = []
    for run in runs:
        item = dict(run)
        job = db.get_job(run["job_id"]) if run.get("job_id") else None
        if job:
            item["job"] = _present_job(job)
        if item.get("timelapse_mp4"):
            item["timelapse_url"] = f"/cam/videos/{item['timelapse_mp4']}"
        else:
            item["timelapse_url"] = ""
        enriched.append(item)
    return {"reports": enriched}


class ReportPatch(BaseModel):
    notes: str | None = None
    outcome: str | None = None


@app.patch("/api/reports/{run_id}")
def patch_report(run_id: str, body: ReportPatch):
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    updated = db.update_run(run_id, **fields)
    if not updated:
        raise HTTPException(status_code=404, detail="Run report not found.")
    return updated


class CameraOverride(BaseModel):
    mode: str


@app.post("/api/camera/override")
async def camera_override(body: CameraOverride):
    if body.mode not in {"auto", "on", "off"}:
        raise HTTPException(status_code=400, detail="Mode must be auto, on, or off.")
    async with httpx.AsyncClient(timeout=4.0) as client:
        try:
            r = await client.post(
                f"{TIMELAPSE_URL}/override",
                json={"mode": body.mode},
                headers={"Accept": "application/json"},
            )
            return JSONResponse(status_code=r.status_code, content=r.json())
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Timelapse service unreachable: {exc}") from exc


# ---- Static Portal Frontend ----

if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/")
@app.get("/panel.html")
def serve_index():
    index_path = WEB_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path, headers={"Cache-Control": "no-store"})
    fallback = WEB_DIR / "panel.html"
    if fallback.exists():
        return FileResponse(fallback, headers={"Cache-Control": "no-store"})
    raise HTTPException(status_code=404, detail="Portal UI not found.")
