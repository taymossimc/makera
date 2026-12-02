"""Single-worker process pool for CPU CAM generation and G-code safety simulation."""

from __future__ import annotations

import logging
import multiprocessing
import traceback
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

from portal.cam import (
    coin_cam,
    gcode_rough_check,
    gcode_safe_finish,
    gcode_shoulder_relief,
    gcode_sim,
    metal_safety,
    rotary_cam,
    text_engrave,
)
from portal.cam.tool_library import build_tool_checklist, load_library
from portal.db import PortalDB

logger = logging.getLogger(__name__)


def _exec_coin(svg_path: str, params: dict[str, Any], out_dir: str, lib_path: str) -> dict[str, Any]:
    lines: list[str] = []
    res = coin_cam.build_coin_job(svg_path, params, out_dir, lib_path, log=lines.append)
    audit = metal_safety.audit_gcode_metal_safety(res["nc_path"], lib_path)
    res["sim_summary"] = metal_safety.merge_metal_safety(res.get("sim_summary") or {}, audit)
    if audit["warnings"]:
        lines.append("Metal safety audit: " + "; ".join(audit["warnings"]))
    res["logs"] = "\n".join(lines)
    return res


def _exec_rotary(stl_path: str, params: dict[str, Any], out_dir: str, lib_path: str) -> dict[str, Any]:
    lines: list[str] = []
    res = rotary_cam.build_rotary_job(stl_path, params, out_dir, lib_path, log=lines.append)
    for op in res.get("operations") or []:
        audit = metal_safety.audit_gcode_metal_safety(op["nc_path"], lib_path)
        res["sim_summary"] = metal_safety.merge_metal_safety(res.get("sim_summary") or {}, audit)
        if audit["warnings"]:
            lines.append(f"Metal safety ({op.get('op')}): " + "; ".join(audit["warnings"]))
    res["logs"] = "\n".join(lines)
    return res


def _exec_engrave(params: dict[str, Any], out_dir: str, lib_path: str, fonts_dir: str) -> dict[str, Any]:
    lines: list[str] = []
    res = text_engrave.build_engrave_job(params, out_dir, lib_path, fonts_dir, log=lines.append)
    material = text_engrave.MATERIALS[str(params.get("material") or text_engrave.DEFAULT_MATERIAL)]["stock"]
    audit = metal_safety.audit_gcode_metal_safety(res["nc_path"], lib_path, material=material)
    res["sim_summary"] = metal_safety.merge_metal_safety(res.get("sim_summary") or {}, audit)
    if audit["warnings"]:
        lines.append("Metal safety audit: " + "; ".join(audit["warnings"]))
    res["logs"] = "\n".join(lines)
    return res


def _exec_gcode_sim(nc_path: str, out_dir: str, params: dict[str, Any], lib_path: str | None = None) -> dict[str, Any]:
    lines: list[str] = []
    holders = params.get("holders") or ["8:15.5"]
    pitch = float(params.get("pitch", 0.25))
    meta = gcode_sim.parse_gcode_metadata(nc_path)
    if meta.get("rotary_simulatable"):
        sim_res = gcode_sim.run_gcode_sim(nc_path, out_dir, holders=holders, pitch=pitch, log=lines.append)
        if params.get("run_rough_check"):
            rc = gcode_rough_check.run_rough_check(nc_path, out_dir, pitch=pitch, log=lines.append)
            rough_summary = rc["summary"]
            sim_res["summary"]["rough_check"] = rough_summary
            if rough_summary["samples_over_flute"] > 0 or len(rough_summary["rapids_in_material"]) > 0:
                sim_res["summary"]["status"] = "fail"
    else:
        sim_res = {
            "summary": {"status": "pass", "kind": "gcode_2d5_audit", "total_lines": meta["total_lines"]},
            "report_json": "",
            "chart_png": "",
        }
    audit = metal_safety.audit_gcode_metal_safety(nc_path, lib_path)
    sim_res["summary"] = metal_safety.merge_metal_safety(sim_res["summary"], audit)
    if audit["warnings"]:
        lines.extend(f"[METAL SAFETY {f['severity'].upper()}] {f['message']}" for f in audit["findings"])
    else:
        lines.append("Metal safety audit passed.")
    sim_res["logs"] = "\n".join(lines)
    return sim_res


def _exec_gcode_safe_fix(
    nc_path: str,
    stl_path: str | None,
    out_dir: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    lines: list[str] = []
    out = Path(out_dir)
    current_nc = Path(nc_path)
    stem = current_nc.stem

    if params.get("apply_shoulder_relief"):
        relieved = out / f"{stem}_relief.nc"
        gcode_shoulder_relief.apply_shoulder_relief(
            current_nc,
            relieved,
            x_edge_min=float(params.get("x_edge_min", 80.15)),
            x_edge_max=float(params.get("x_edge_max", 87.04)),
            turn=float(params.get("turn", 13.5)),
            stock_half=float(params.get("stock_half", 17.5)),
            log=lines.append,
        )
        current_nc = relieved

    safe_nc = out / f"{stem}_safe.nc"
    holders = params.get("holders") or ["8:15.5"]
    pitch = float(params.get("pitch", 0.25))
    fix_res = gcode_safe_finish.apply_safe_finish(
        current_nc,
        safe_nc,
        stl_path=stl_path,
        holders=holders,
        gouge_tol=float(params.get("gouge_tol", 0.15)),
        holder_margin=float(params.get("holder_margin", 0.3)),
        pitch=pitch,
        log=lines.append,
    )
    sim_res = gcode_sim.run_gcode_sim(safe_nc, out_dir, holders=holders, pitch=pitch, log=lines.append)
    sim_res["summary"]["safe_fix"] = fix_res
    meta = gcode_sim.parse_gcode_metadata(safe_nc)
    return {
        "nc_path": str(safe_nc),
        "estimated_sec": meta["estimated_sec"],
        "summary": sim_res["summary"],
        "report_json": sim_res["report_json"],
        "chart_png": sim_res["chart_png"],
        "logs": "\n".join(lines),
    }


def checklist_from_gcode_meta(meta: dict[str, Any], lib_path: str | Path) -> dict[str, Any]:
    """Build a best-effort operator checklist for an uploaded .nc file."""
    tools_lib = load_library(lib_path)
    matched = []
    for tnum, kv in sorted(meta.get("tools", {}).items()):
        name = kv.get("name", f"Tool {tnum}")
        diam = float(kv.get("diameter", 3.175) or 3.175)
        collet = float(kv.get("handlediameter", diam) or diam)
        match = next((t for t in tools_lib.values() if t["name"] == name or t["slot"] == tnum), None)
        if match:
            matched.append(match)
        else:
            matched.append(
                {
                    "id": f"t{tnum}",
                    "slot": tnum,
                    "name": name,
                    "collet_mm": collet,
                    "stickout_min_mm": float(kv.get("flutelength", 14) or 14),
                    "rpm": 12000,
                    "feed_mm_min": 400,
                    "owned": True,
                }
            )
    stock = meta.get("stock") or {}
    if stock.get("length"):
        stock_desc = f"{stock.get('length')} x {stock.get('width', '?')} x {stock.get('height', '?')} mm"
    elif stock.get("diameter"):
        stock_desc = f"{stock.get('diameter')} mm diameter x {stock.get('thickness', '?')} mm"
    else:
        stock_desc = "Verify stock matches G-code bounds"
    fixture = "4th-axis rotary chuck" if meta.get("has_rotary") else "Flat vise / spoilboard"
    origin = "4th-axis left center (X=0 chuck)" if meta.get("has_rotary") else "Match CAM work origin (G54)"
    return build_tool_checklist(matched, stock_desc=stock_desc, origin_desc=origin, fixture_desc=fixture)


class CamWorker:
    """Runs one CPU-bound CAM or simulation job at a time in a worker process."""

    def __init__(self, db: PortalDB, jobs_dir: Path, tool_library_path: Path, fonts_dir: Path | None = None) -> None:
        self.db = db
        self.jobs_dir = jobs_dir
        self.tool_library_path = tool_library_path
        self.fonts_dir = fonts_dir or (tool_library_path.parent / "fonts")
        self._pool = ProcessPoolExecutor(
            max_workers=1,
            mp_context=multiprocessing.get_context("spawn"),
        )

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def submit_coin(self, job_id: str, svg_path: Path, params: dict[str, Any], out_dir: Path) -> None:
        fut = self._pool.submit(_exec_coin, str(svg_path), params, str(out_dir), str(self.tool_library_path))

        def _done(f):
            try:
                res = f.result()
                self.db.update_job(
                    job_id,
                    status="queued",
                    nc_path=res["nc_path"],
                    estimated_sec=res["estimated_sec"],
                    checklist=res["checklist"],
                    sim_summary=res["sim_summary"],
                    artifacts=res["artifacts"],
                    logs=res["logs"],
                    error="",
                )
            except Exception as exc:
                logger.error("coin job %s failed: %s", job_id, exc, exc_info=True)
                self.db.update_job(job_id, status="failed", error=str(exc), logs=traceback.format_exc())

        fut.add_done_callback(_done)

    def submit_engrave(self, job_id: str, params: dict[str, Any], out_dir: Path) -> None:
        fut = self._pool.submit(_exec_engrave, params, str(out_dir), str(self.tool_library_path), str(self.fonts_dir))

        def _done(f):
            try:
                res = f.result()
                self.db.update_job(
                    job_id,
                    status="queued",
                    nc_path=res["nc_path"],
                    estimated_sec=res["estimated_sec"],
                    checklist=res["checklist"],
                    sim_summary=res["sim_summary"],
                    artifacts=res["artifacts"],
                    logs=res["logs"],
                    error="",
                )
            except ValueError as exc:  # a problem the operator can fix, such as text that does not fit
                self.db.update_job(job_id, status="failed", error=str(exc), logs=str(exc))
            except Exception as exc:
                logger.error("engrave job %s failed: %s", job_id, exc, exc_info=True)
                self.db.update_job(job_id, status="failed", error=str(exc), logs=traceback.format_exc())

        fut.add_done_callback(_done)

    def submit_rotary(self, job_id: str, title: str, stl_path: Path, params: dict[str, Any], out_dir: Path) -> None:
        fut = self._pool.submit(_exec_rotary, str(stl_path), params, str(out_dir), str(self.tool_library_path))

        def _done(f):
            try:
                res = f.result()
                ops = res["operations"]
                if not ops:
                    raise RuntimeError("No rotary operations were generated.")
                first = ops[0]
                base_artifacts = dict(res["artifacts"])
                first_artifacts = {**base_artifacts, "nc": first["nc_path"]}
                first_title = f"{title} — {first['title_suffix']}" if len(ops) > 1 else title
                base_order = (self.db.get_job(job_id) or {}).get("queue_order", self.db.next_queue_order())
                self.db.update_job(
                    job_id,
                    title=first_title,
                    status="queued",
                    nc_path=first["nc_path"],
                    estimated_sec=first["estimated_sec"],
                    checklist=first["checklist"],
                    sim_summary={**res["sim_summary"], "op": first["op"], "min_clearance_mm": first["min_clearance_mm"]},
                    artifacts=first_artifacts,
                    logs=res["logs"],
                    error="",
                )
                for idx, op in enumerate(ops[1:], start=1):
                    self.db.create_job(
                        title=f"{title} — {op['title_suffix']}",
                        kind="rotary",
                        status="queued",
                        queue_order=base_order + idx,
                        params={**params, "parent_job_id": job_id, "op": op["op"]},
                        nc_path=op["nc_path"],
                        checklist=op["checklist"],
                        sim_summary={**res["sim_summary"], "op": op["op"], "min_clearance_mm": op["min_clearance_mm"]},
                        artifacts={**base_artifacts, "nc": op["nc_path"]},
                        estimated_sec=op["estimated_sec"],
                        logs=f"Generated as operation {idx + 1}/{len(ops)} of {job_id}.",
                    )
            except Exception as exc:
                logger.error("rotary job %s failed: %s", job_id, exc, exc_info=True)
                self.db.update_job(job_id, status="failed", error=str(exc), logs=traceback.format_exc())

        fut.add_done_callback(_done)

    def submit_gcode_sim(self, job_id: str, nc_path: Path, out_dir: Path, params: dict[str, Any]) -> None:
        self.db.update_job(job_id, status="simulating", error="")
        fut = self._pool.submit(_exec_gcode_sim, str(nc_path), str(out_dir), params, str(self.tool_library_path))

        def _done(f):
            try:
                res = f.result()
                job = self.db.get_job(job_id) or {}
                artifacts = dict(job.get("artifacts") or {})
                artifacts["sim_report_json"] = res["report_json"]
                if res.get("chart_png"):
                    artifacts["preview_png"] = res["chart_png"]
                self.db.update_job(
                    job_id,
                    status="queued",
                    sim_summary=res["summary"],
                    artifacts=artifacts,
                    logs=res["logs"],
                    error="",
                )
            except Exception as exc:
                logger.error("gcode sim %s failed: %s", job_id, exc, exc_info=True)
                self.db.update_job(job_id, status="queued", error=f"Simulation failed: {exc}", logs=traceback.format_exc())

        fut.add_done_callback(_done)

    def submit_safe_fix(self, job_id: str, nc_path: Path, stl_path: Path | None, out_dir: Path, params: dict[str, Any]) -> None:
        self.db.update_job(job_id, status="building", error="")
        fut = self._pool.submit(
            _exec_gcode_safe_fix,
            str(nc_path),
            str(stl_path) if stl_path else None,
            str(out_dir),
            params,
        )

        def _done(f):
            try:
                res = f.result()
                job = self.db.get_job(job_id) or {}
                artifacts = dict(job.get("artifacts") or {})
                artifacts["nc"] = res["nc_path"]
                artifacts["sim_report_json"] = res["report_json"]
                if res.get("chart_png"):
                    artifacts["preview_png"] = res["chart_png"]
                self.db.update_job(
                    job_id,
                    status="queued",
                    nc_path=res["nc_path"],
                    estimated_sec=res["estimated_sec"],
                    sim_summary=res["summary"],
                    artifacts=artifacts,
                    logs=res["logs"],
                    error="",
                )
            except Exception as exc:
                logger.error("safe fix %s failed: %s", job_id, exc, exc_info=True)
                self.db.update_job(job_id, status="queued", error=f"Safe-finish failed: {exc}", logs=traceback.format_exc())

        fut.add_done_callback(_done)
