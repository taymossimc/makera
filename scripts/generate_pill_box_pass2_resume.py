#!/usr/bin/env python3
"""Generate, verify, preview, and queue Pill Box Body — Pass 2 Resume (Conservative X-Sweep Facing).

Resumes Pass 2 after the broken T1 bit at Z=-3.30 mm (levels 1-10 down to Z=-3.00 mm complete):
- Tool: T1 — Fresh SpeTool AU3E-D1/8 (A03004) 3-Flute Upcut 1/8" (3.175 x 11.11 mm LOC)
- Safety improvements vs original Pass 2:
  1. Open-air X-axis sweeps (X = -1.90 <-> +26.90 mm), stepping +Y from Y=0 -> 116.0 mm:
     ZERO blind-wall 90-deg turns, 100% open-air entry/exit & stepover on every pass.
  2. Conservative dry-6061 3-flute parameters:
     0.197 mm DOC (34 levels from Z=-3.200 -> -9.900 mm), ae=1.26 mm (39.7% D), F640
     -> chipload 0.0178 mm/tooth, MRR ~159 mm3/min (2.3x gentler than original 372 mm3/min).
  3. Periodic 3-second open-air cooling/chip-clear retracts every 4 Z-levels (~7.5 min)
     to prevent thermal soak & dry aluminum chip welding.
  4. Final 0.10 mm finish skim at Z=-10.000 mm (ae=0.79 mm, F560).
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, "/mnt/dockerprojects/makera")
from portal.cam import metal_safety  # noqa: E402

# ---------- Geometry & Tool Parameters ----------
JOB_ID = "pill_box_body_pass2_resume"
JOB_TITLE = "Pill Box Body — Pass 2 Resume (Z=-3.2 -> -10mm Safe X-Sweep)"

STOCK_W = 25.0
STOCK_L = 204.0
STOCK_H = 25.0
PART_Y_END = 116.0
CLAMP_TAIL_MIN_Y = 118.0
PASS1_POCKET_DEPTH = 9.0
PASS1_ENGRAVE_DEPTH = 9.15

TOOL_SLOT = 1
TOOL_DIAM = 3.175
TOOL_RAD = TOOL_DIAM / 2.0  # 1.5875 mm
TOOL_LOC = 11.11
TOOL_STICKOUT_MIN = 16.0
COLLET_NUT_RAD = 9.5

RPM = 12000
FEED_ROUGH = 640.0          # 0.0178 mm/tooth on 3 flutes @ 12000 RPM -> MRR ~159 mm3/min
FEED_FINISH = 560.0         # 0.0156 mm/tooth clean bottom finish
FEED_PLUNGE = 150.0         # open-air Z step at X=-1.900 mm

ALREADY_CUT_Z = -3.000      # Levels 1-10 finished cleanly to Z=-3.000 mm
START_Z = -3.200            # First resume level (0.20 mm below clean -3.00 floor)
TARGET_Z = -10.000
FINISH_ALLOWANCE = 0.100
ROUGH_END_Z = TARGET_Z + FINISH_ALLOWANCE  # -9.900 mm
N_ROUGH_LAYERS = 35         # Z=-3.200 -> -9.900: 0.197 mm stepdown (first step 0.20 mm from -3.00)

# Open-air X sweeps (0.31 mm air gap outside X=0 and X=25 on both ends!)
X_LEFT = -1.900
X_RIGHT = 26.900
Y_START = 0.000             # outer flute at Y=-1.588 (clears front edge cleanly)
Y_END = PART_Y_END          # outer flute reaches 116.0 + 1.588 = 117.588 mm (< 118.0 mm!)

ROUGH_PASSES = 92           # EVEN count -> ae = 116/91 = 1.275 mm? Wait: 94 -> 116/93 = 1.247 mm!
ROUGH_PASSES = 94           # EVEN count -> ae = 1.247 mm (39.3% D), every level finishes at X=-1.900!
FINISH_PASSES = 148         # EVEN count -> ae = 0.789 mm (24.9% D), finishes in open air at X=-1.900!

COOL_EVERY_LEVELS = 4       # 3s open-air spinning cooling pause every 4 Z levels (~7.5 min)
COOL_PAUSE_SEC = 3.0

SAFE_Z_LOCAL = 5.0
SAFE_Z_TOP = 15.0

OUT_DIR = Path("/mnt/dockerprojects/makera/jobs/portal") / JOB_ID
NC_PATH = OUT_DIR / f"{JOB_ID}.nc"
SIM_PATH = OUT_DIR / f"{JOB_ID}_sim.json"
PREVIEW_PATH = OUT_DIR / f"{JOB_ID}_preview.png"
DB_PATH = Path("/mnt/dockerprojects/makera/jobs/portal.db")
TOOL_LIB = Path("/mnt/dockerprojects/makera/config/tool_library.csv")


def linspace(a: float, b: float, n: int) -> list[float]:
    if n <= 1:
        return [a]
    step = (b - a) / (n - 1)
    return [a + i * step for i in range(n)]


def generate_gcode() -> tuple[list[str], dict]:
    assert ROUGH_PASSES % 2 == 0
    assert FINISH_PASSES % 2 == 0

    # 35 rough levels: Z = -3.200 down to -9.900 mm (step = 6.7 / 34 = 0.1971 mm <= 0.20 mm!)
    rough_zs = [round(z, 3) for z in linspace(START_Z, ROUGH_END_Z, N_ROUGH_LAYERS)]
    rough_ys = [round(y, 3) for y in linspace(Y_START, Y_END, ROUGH_PASSES)]
    finish_ys = [round(y, 3) for y in linspace(Y_START, Y_END, FINISH_PASSES)]

    rough_doc = (abs(ROUGH_END_Z) - abs(START_Z)) / (N_ROUGH_LAYERS - 1)
    rough_ae = (Y_END - Y_START) / (ROUGH_PASSES - 1)
    finish_ae = (Y_END - Y_START) / (FINISH_PASSES - 1)
    est_mrr = rough_doc * rough_ae * FEED_ROUGH

    lines: list[str] = [
        ";@MKR|BEGIN",
        ";@MKR|MACHINE|id=C1|name=Carvera",
        f";@MKR|STOCK|id=box|width={STOCK_W:.1f}|length={STOCK_L:.1f}|height={STOCK_H:.1f}",
        ";@MKR|UNIT|value=mm",
        (
            f";@MKR|TOOL|number={TOOL_SLOT}|name=SpeTool AU3E-D1/8 3-Flute Upcut Aluminum 3.175x11.11mm"
            f"|type=flat|diameter={TOOL_DIAM}|tipdiameter={TOOL_DIAM}|flutelength={TOOL_LOC}|flutes=3|halfAngle=0"
        ),
        f";@MKR|TOOLPATH|number=1|tool_number={TOOL_SLOT}|name=Op1 Safe X-Sweep Rough (Z=-3.20 -> -9.90mm)",
        f";@MKR|TOOLPATH|number=2|tool_number={TOOL_SLOT}|name=Op2 Finish Skim (Z=-10.00mm)",
        ";@MKR|END",
        "",
        "G90 G21 G17 G54",
        "; Pill Box Body — Pass 2 RESUME (Conservative Dry-6061 X-Axis Facing)",
        f"; Stock: {STOCK_W:.0f} x {STOCK_H:.0f} x {STOCK_L:.0f} mm 6061 Aluminum bar (already cut Z=0..-3.00 mm)",
        "; Origin: KEEP G54 X=0, Y=0 from Pass 2; RE-PROBE Z=0 on UNTOUCHED 25 mm tail (Y > 120 mm)!",
        f"; Cut envelope: X=0..{STOCK_W:.0f} mm, Y=0..{PART_Y_END:.0f} mm (outer flute max Y={Y_END + TOOL_RAD:.3f} mm < {CLAMP_TAIL_MIN_Y:.0f} mm)",
        f"; Tool: T{TOOL_SLOT} fresh SpeTool AU3E-D1/8 3-Flute Upcut (1/8\" collet, stickout 16-18 mm)",
        f"; Rough: {N_ROUGH_LAYERS} levels x {rough_doc:.3f} mm DOC, ae={rough_ae:.2f} mm ({rough_ae/TOOL_DIAM*100:.1f}% D), F{FEED_ROUGH:.0f} (MRR={est_mrr:.0f} mm3/min)",
        f"; Cooling: 3s open-air retract every {COOL_EVERY_LEVELS} levels (~7.5 min); ZERO blind-wall 90-deg turns",
        f"; Finish: Z={TARGET_Z:.3f} mm ({FINISH_ALLOWANCE:.2f} mm DOC), ae={finish_ae:.2f} mm ({finish_ae/TOOL_DIAM*100:.1f}% D), F{FEED_FINISH:.0f}",
        f"G0 Z{SAFE_Z_TOP:.3f}",
        "",
        "; ===========================================================================",
        f"; OP 1: CONSERVATIVE X-SWEEP ROUGHING (Z={START_Z:.3f} -> {ROUGH_END_Z:.3f} mm)",
        "; Every pass enters/exits and steps over in open air outside X=0..25 mm",
        "; ===========================================================================",
        ";@MKR|TOOLPATH_START|toolpath_number=1",
        f"T{TOOL_SLOT} M6",
        f"S{RPM} M3",
        "G4 P2",
        f"G0 Z{SAFE_Z_LOCAL:.3f}",
        f"G0 X{X_LEFT:.3f} Y{rough_ys[0]:.3f}",
    ]

    for li, z in enumerate(rough_zs, start=1):
        lines.append(f"; Rough level {li}/{N_ROUGH_LAYERS}: Z={z:.3f}")
        if li > 1:
            # Lift cleanly above uncut tail before returning to Y=0 (or rapid along X=-1.90 in open air!)
            # Lifting to Z=+5.0 keeps rapid strictly above stock; every COOL_EVERY_LEVELS also pauses 3s to cool bit!
            lines.append(f"G0 Z{SAFE_Z_LOCAL:.3f}")
            if (li - 1) % COOL_EVERY_LEVELS == 0:
                lines.append(f"; Open-air cooling / chip-clear pause ({COOL_PAUSE_SEC:.0f}s)")
                lines.append(f"G4 P{COOL_PAUSE_SEC:.1f}")
            lines.append(f"G0 X{X_LEFT:.3f} Y{rough_ys[0]:.3f}")
        # Rapid near previous cut surface in open air at X=-1.900, then gentle feed to Z
        approach_z = min(SAFE_Z_LOCAL, z + 0.500)
        lines.append(f"G0 Z{approach_z:.3f}")
        lines.append(f"G1 Z{z:.3f} F{FEED_PLUNGE:.0f}")

        for pi, y in enumerate(rough_ys):
            if pi % 2 == 0:
                if pi > 0:
                    lines.append(f"G1 X{X_LEFT:.3f} Y{y:.3f} F{FEED_ROUGH:.0f}")
                lines.append(f"G1 X{X_RIGHT:.3f} Y{y:.3f} F{FEED_ROUGH:.0f}")
            else:
                lines.append(f"G1 X{X_RIGHT:.3f} Y{y:.3f} F{FEED_ROUGH:.0f}")
                lines.append(f"G1 X{X_LEFT:.3f} Y{y:.3f} F{FEED_ROUGH:.0f}")

    lines.extend([
        "",
        "; ===========================================================================",
        f"; OP 2: FINISH SKIM PASS (Z={TARGET_Z:.3f} mm, DOC={FINISH_ALLOWANCE:.2f} mm, ae={finish_ae:.2f} mm)",
        "; ===========================================================================",
        ";@MKR|TOOLPATH_START|toolpath_number=2",
        f"G0 Z{SAFE_Z_LOCAL:.3f}",
        f"G4 P{COOL_PAUSE_SEC:.1f}",
        f"G0 X{X_LEFT:.3f} Y{finish_ys[0]:.3f}",
        f"G0 Z{TARGET_Z + 0.500:.3f}",
        f"G1 Z{TARGET_Z:.3f} F{FEED_PLUNGE:.0f}",
    ])

    for pi, y in enumerate(finish_ys):
        if pi % 2 == 0:
            if pi > 0:
                lines.append(f"G1 X{X_LEFT:.3f} Y{y:.3f} F{FEED_FINISH:.0f}")
            lines.append(f"G1 X{X_RIGHT:.3f} Y{y:.3f} F{FEED_FINISH:.0f}")
        else:
            lines.append(f"G1 X{X_RIGHT:.3f} Y{y:.3f} F{FEED_FINISH:.0f}")
            lines.append(f"G1 X{X_LEFT:.3f} Y{y:.3f} F{FEED_FINISH:.0f}")

    lines.extend([
        "",
        f"G0 Z{SAFE_Z_LOCAL:.3f}",
        "M5",
        f"G0 Z{SAFE_Z_TOP:.3f}",
        "G28",
        "M02",
        "",
    ])

    meta = {
        "n_rough_layers": N_ROUGH_LAYERS,
        "rough_doc_mm": round(rough_doc, 4),
        "rough_ae_mm": round(rough_ae, 3),
        "finish_ae_mm": round(finish_ae, 3),
        "est_mrr_mm3_min": round(est_mrr, 1),
        "rough_ys": rough_ys,
        "rough_zs": rough_zs,
    }
    return lines, meta


def simulate_and_verify(lines: list[str]) -> dict:
    """Independent geometric + coverage verifier."""
    x = y = 0.0
    z = SAFE_Z_TOP
    feed = FEED_ROUGH
    mode = "G0"
    spindle_on = False

    rapid_collisions = 0
    tail_intrusions = 0
    plunge_into_metal = 0
    max_y_outer = -1e9
    min_x_outer = 1e9
    max_x_outer = -1e9
    min_z = 1e9
    cut_dist_mm = 0.0
    est_sec = 2.0

    nx, ny = 125, 232
    grid_z = [[ALREADY_CUT_Z] * ny for _ in range(nx)]
    word_re = re.compile(r"([A-Za-z])([-+]?\d*\.?\d+)")

    for raw in lines:
        s = raw.split(";", 1)[0].strip()
        if not s:
            continue
        words = [(m.group(1).upper(), float(m.group(2))) for m in word_re.finditer(s)]
        if not words:
            continue

        nx_val, ny_val, nz_val = x, y, z
        is_g4 = False
        dwell = 0.0
        for k, v in words:
            if k == "G":
                gi = int(round(v))
                if gi == 0:
                    mode = "G0"
                elif gi == 1:
                    mode = "G1"
                elif gi == 4:
                    is_g4 = True
            elif k == "P" and is_g4:
                dwell = v
            elif k == "M":
                mi = int(round(v))
                if mi == 3:
                    spindle_on = True
                elif mi == 5:
                    spindle_on = False
            elif k == "F":
                feed = v
            elif k == "X":
                nx_val = v
            elif k == "Y":
                ny_val = v
            elif k == "Z":
                nz_val = v

        if is_g4:
            est_sec += dwell
            continue

        dx, dy, dz = nx_val - x, ny_val - y, nz_val - z
        dist = math.sqrt(dx * dx + dy * dy + dz * dz)

        if dist > 1e-9:
            if mode == "G0":
                est_sec += dist / (2000.0 / 60.0)
                in_z_stock = min(z, nz_val) < 0.0
                in_x_stock = max(x, nx_val) + TOOL_RAD > 0.0 and min(x, nx_val) - TOOL_RAD < STOCK_W
                in_y_stock = max(y, ny_val) + TOOL_RAD > 0.0 and min(y, ny_val) - TOOL_RAD < STOCK_L
                if in_z_stock and in_x_stock and in_y_stock:
                    rapid_collisions += 1
            else:
                cut_dist_mm += dist
                est_sec += dist / (max(feed, 1.0) / 60.0)
                assert spindle_on, "Cutting move with spindle off!"

                if abs(dx) < 1e-6 and abs(dy) < 1e-6 and dz < 0:
                    if (x + TOOL_RAD > 0.0) and (x - TOOL_RAD < STOCK_W):
                        plunge_into_metal += 1

                if min(z, nz_val) < 0.0:
                    max_y_outer = max(max_y_outer, max(y, ny_val) + TOOL_RAD)
                    min_x_outer = min(min_x_outer, min(x, nx_val) - TOOL_RAD)
                    max_x_outer = max(max_x_outer, max(x, nx_val) + TOOL_RAD)
                    min_z = min(min_z, min(z, nz_val))
                    if max(y, ny_val) + TOOL_RAD > CLAMP_TAIL_MIN_Y:
                        tail_intrusions += 1

                    if abs(nz_val - TARGET_Z) < 1e-3 and abs(z - TARGET_Z) < 1e-3:
                        x_lo = max(0.0, min(x, nx_val) - TOOL_RAD)
                        x_hi = min(STOCK_W, max(x, nx_val) + TOOL_RAD)
                        y_lo = max(0.0, min(y, ny_val) - TOOL_RAD)
                        y_hi = min(PART_Y_END, max(y, ny_val) + TOOL_RAD)
                        ix0 = max(0, int(math.floor(x_lo / STOCK_W * nx)))
                        ix1 = min(nx - 1, int(math.ceil(x_hi / STOCK_W * nx)) - 1)
                        iy0 = max(0, int(math.floor(y_lo / PART_Y_END * ny)))
                        iy1 = min(ny - 1, int(math.ceil(y_hi / PART_Y_END * ny)) - 1)
                        for ix in range(ix0, ix1 + 1):
                            row = grid_z[ix]
                            for iy in range(iy0, iy1 + 1):
                                if nz_val < row[iy]:
                                    row[iy] = nz_val

        x, y, z = nx_val, ny_val, nz_val

    uncovered = sum(1 for row in grid_z for v in row if v > TARGET_Z + 1e-3)
    flute_margin = round(TOOL_LOC - abs(min_z), 3)
    collet_z_at_bottom = round(min_z + TOOL_STICKOUT_MIN, 3)
    collet_max_y = round(Y_END + COLLET_NUT_RAD, 3)
    final_body_height = round(STOCK_H + min_z, 3)
    solid_floor_mm = round(final_body_height - PASS1_POCKET_DEPTH, 3)

    status = "pass"
    if rapid_collisions or tail_intrusions or plunge_into_metal or uncovered or flute_margin <= 0:
        status = "fail"

    return {
        "status": status,
        "kind": "pill_box_face_resume_2d5",
        "rapid_collisions": rapid_collisions,
        "tail_clamp_intrusions": tail_intrusions,
        "plunge_into_metal": plunge_into_metal,
        "uncovered_grid_cells": uncovered,
        "start_z_mm": START_Z,
        "deepest_z_mm": round(min_z, 3),
        "max_y_cutter_outer_mm": round(max_y_outer, 3),
        "tail_clamp_clearance_mm": round(CLAMP_TAIL_MIN_Y - max_y_outer, 3),
        "x_cutter_outer_span_mm": [round(min_x_outer, 3), round(max_x_outer, 3)],
        "flute_margin_mm": flute_margin,
        "collet_clearance_above_stock_mm": collet_z_at_bottom,
        "collet_outer_y_reach_mm": collet_max_y,
        "final_body_height_mm": final_body_height,
        "solid_bottom_thickness_mm": solid_floor_mm,
        "min_thickness_under_engrave_mm": round(final_body_height - PASS1_ENGRAVE_DEPTH, 3),
        "warnings": [],
        "lines": len(lines),
        "cut_meters": round(cut_dist_mm / 1000.0, 2),
        "estimated_sec": int(round(est_sec)),
    }


def render_preview(meta: dict, sim: dict) -> None:
    os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patches as patches

    fig, (ax_top, ax_side) = plt.subplots(
        1, 2, figsize=(13.5, 6.2), gridspec_kw={"width_ratios": [1.1, 1.05]}
    )
    fig.patch.set_facecolor("#0f1217")
    for ax in (ax_top, ax_side):
        ax.set_facecolor("#171c24")
        ax.tick_params(colors="#cbd5e1", labelsize=9)
        for sp in ax.spines.values():
            sp.set_color("#334155")

    ax_top.set_title("Top View — Open-Air X-Axis Sweeps (Zero Blind-Wall Corners)", color="#f8fafc", fontsize=10.5, pad=10)
    ax_top.add_patch(patches.Rectangle((0, 0), STOCK_W, STOCK_L, facecolor="#263040", edgecolor="#94a3b8", lw=1.4, label="25×204 mm 6061 Stock"))
    ax_top.add_patch(patches.Rectangle((0, 0), STOCK_W, PART_Y_END, facecolor="#1d4ed8", alpha=0.25, edgecolor="#60a5fa", lw=1.5, label="Faced Pill Box Bottom (0..116 mm)"))
    ax_top.add_patch(patches.Rectangle((-6, 130), STOCK_W + 12, STOCK_L - 130, facecolor="#ef4444", alpha=0.14, edgecolor="#f87171", ls="--", lw=1.2, label="Tail Clamp Zone (Y >= 130 mm)"))
    ax_top.axhline(Y_END + TOOL_RAD, color="#fbbf24", ls=":", lw=1.3, label=f"Cutter Outer Edge (Y={Y_END + TOOL_RAD:.2f} mm)")
    ax_top.axhline(Y_END + COLLET_NUT_RAD, color="#f97316", ls="-.", lw=1.1, label=f"Collet Nut Reach (Y={Y_END + COLLET_NUT_RAD:.1f} mm)")

    # Show every 3rd X-sweep pass for visual clarity
    rys = meta["rough_ys"][::3]
    px, py = [], []
    for i, yv in enumerate(rys):
        if i % 2 == 0:
            px.extend([X_LEFT, X_RIGHT])
            py.extend([yv, yv])
        else:
            px.extend([X_RIGHT, X_LEFT])
            py.extend([yv, yv])
    ax_top.plot(px, py, color="#38bdf8", lw=0.8, alpha=0.85, label=f"Open-Air X-Sweeps ({ROUGH_PASSES} passes, ae={meta['rough_ae_mm']:.2f} mm)")
    ax_top.plot(0, 0, "o", color="#22c55e", ms=7, zorder=5, label="Same G54 X0, Y0 (Probe Z=0 on Tail!)")
    ax_top.set_xlim(-12, 37)
    ax_top.set_ylim(-10, 212)
    ax_top.set_xlabel("X (mm)", color="#cbd5e1")
    ax_top.set_ylabel("Y (mm)", color="#cbd5e1")
    ax_top.set_aspect("equal", adjustable="box")
    ax_top.legend(loc="upper right", fontsize=7.3, facecolor="#0f1217", edgecolor="#334155", labelcolor="#e2e8f0")

    ax_side.set_title("Side Elevation — Resume Z = -3.20 -> -10.00 mm", color="#f8fafc", fontsize=10.5, pad=10)
    ax_side.add_patch(patches.Rectangle((0, -STOCK_H), Y_END + TOOL_RAD, STOCK_H + TARGET_Z, facecolor="#3b82f6", alpha=0.35, edgecolor="#60a5fa", lw=1.4, label="Final Pill Box Body (15.0 mm tall)"))
    ax_side.add_patch(patches.Rectangle((Y_END + TOOL_RAD, -STOCK_H), STOCK_L - (Y_END + TOOL_RAD), STOCK_H, facecolor="#475569", alpha=0.55, edgecolor="#94a3b8", lw=1.2, label="Untouched Tail (Probe Z=0 Here!)"))
    ax_side.add_patch(patches.Rectangle((0, ALREADY_CUT_Z), Y_END + TOOL_RAD, -ALREADY_CUT_Z, facecolor="#64748b", alpha=0.18, edgecolor="#94a3b8", ls=":", lw=1.0, label="Already Removed (Z=0 -> -3.0 mm)"))
    ax_side.add_patch(patches.Rectangle((0, TARGET_Z), Y_END + TOOL_RAD, ALREADY_CUT_Z - TARGET_Z, facecolor="#f59e0b", alpha=0.28, edgecolor="#fbbf24", ls="--", lw=1.2, label="Resume Cut (Z=-3.20 -> -10.0 mm)"))
    ax_side.add_patch(patches.Rectangle((4, -STOCK_H), 108, PASS1_POCKET_DEPTH, facecolor="#0f1217", edgecolor="#22c55e", ls=":", lw=1.3, label="Pass 1 Pockets (face-down, 9.0 mm)"))
    ax_side.axhline(-STOCK_H, color="#94a3b8", lw=2.0)
    ax_side.annotate("", xy=(58, -10.0), xytext=(58, -16.0), arrowprops=dict(arrowstyle="<->", color="#4ade80", lw=1.6))
    ax_side.text(61, -13.0, "6.00 mm\nsolid bottom", color="#86efac", fontsize=8.5, va="center", fontweight="bold")
    ax_side.plot(155, 0, "v", color="#22c55e", ms=8, zorder=6)
    ax_side.text(155, 2.2, "Probe Z=0\non tail!", color="#86efac", fontsize=8.5, ha="center", fontweight="bold")

    ax_side.set_xlim(-12, 212)
    ax_side.set_ylim(-29, 20)
    ax_side.set_xlabel("Y (mm)", color="#cbd5e1")
    ax_side.set_ylabel("Z relative to untouched tail top (mm)", color="#cbd5e1")
    ax_side.legend(loc="upper left", fontsize=7.2, facecolor="#0f1217", edgecolor="#334155", labelcolor="#e2e8f0")

    est_min = sim["estimated_sec"] / 60.0
    fig.suptitle(
        f"Pass 2 Resume (Safe X-Sweep)  |  T1 SpeTool 3-Flute  |  MRR {meta['est_mrr_mm3_min']:.0f} mm³/min  |  "
        f"{sim['cut_meters']:.1f} m  |  ~{est_min:.0f} min  |  STATUS: {sim['status'].upper()}",
        color="#f8fafc", fontsize=11.5, fontweight="bold", y=0.98,
    )
    plt.tight_layout(rect=[0, 0, 1, 0.94])
    plt.savefig(PREVIEW_PATH, dpi=140, facecolor=fig.get_facecolor())
    plt.close(fig)


def upsert_portal_db(sim: dict, meta: dict) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {
        "source_step": "/jobs/cad_exports/pill_box_body.step",
        "stock_mm": [STOCK_W, STOCK_L, STOCK_H],
        "material": "6061 Aluminum",
        "resume_from_z_mm": START_Z,
        "face_y_range_mm": [0.0, PART_Y_END],
        "face_depth_mm": abs(TARGET_Z),
        "rough_doc_mm": meta["rough_doc_mm"],
        "rough_stepover_mm": meta["rough_ae_mm"],
        "finish_doc_mm": FINISH_ALLOWANCE,
        "finish_stepover_mm": meta["finish_ae_mm"],
        "est_mrr_mm3_min": meta["est_mrr_mm3_min"],
        "tool_id": "flat_3175_3f_spetool",
        "tool_slot": TOOL_SLOT,
    }
    warnings = list(sim.get("warnings") or [])
    warnings.append(
        "CRITICAL: Re-probe Z=0 on the UNTOUCHED 25 mm tail (Y > 120 mm) — NOT on the -3.0 mm milled surface! Keep G54 X/Y unchanged."
    )
    warnings.append(
        "Keep tail clamp behind Y >= 130 mm (collet nut reaches Y=125.5 mm at Z=+6 mm) and keep side clamps strictly below Z = -10.5 mm (also clear of X=-3.5..28.5 mm)."
    )
    checklist = {
        "collets_mm": [3.175],
        "tools": [
            {
                "id": "flat_3175_3f_spetool",
                "slot": TOOL_SLOT,
                "name": 'SpeTool AU3E-D1/8 (A03004) 3-Flute Upcut 1/8" (3.175*11.11mm) Aluminum',
                "collet_mm": 3.175,
                "stickout_min_mm": TOOL_STICKOUT_MIN,
                "rpm": float(RPM),
                "feed_mm_min": float(FEED_ROUGH),
            }
        ],
        "stock": "25 x 25 x 204 mm 6061 Aluminum bar (Z=0..-3.00 mm already cut; resuming Z=-3.20 -> -10.00 mm)",
        "origin": "KEEP Pass 2 G54 X=0, Y=0; RE-PROBE Z=0 on the UNTOUCHED 25 mm tail (Y > 120 mm)",
        "fixture": "Tail clamp behind Y >= 130 mm; side clamps strictly below Z = -10.5 mm (X sweeps -1.90..+26.90 mm)",
        "warnings": warnings,
        "items": [
            {"label": "Remove broken shank from ATC Slot 1, clear rack alarm, and load FRESH SpeTool AU3E-D1/8 3-Flute Upcut into T1", "critical": True},
            {"label": "Verify T1 stickout is 16–18 mm from collet nut (leaves >=20 mm in collet & >=6 mm collet clearance above Z=0)", "critical": True},
            {"label": "KEEP G54 X=0, Y=0 from yesterday; RE-PROBE Z=0 on the UNTOUCHED 25 mm tail (Y > 120 mm) — NOT the -3 mm milled floor!", "critical": True},
            {"label": "Check side clamp clearance: open-air X-sweeps extend to X=-3.49..+28.49 mm (must stay below Z=-10.5 mm)", "critical": True},
            {"label": "Keep tail clamp behind Y >= 130 mm and verify vacuum / air blast is on to clear aluminum chips", "critical": True},
            {"label": "Conservative settings: 0.197 mm DOC, 1.25 mm WOC, F640 (MRR 157 mm³/min — 2.4x gentler), 3s cooling retracts every 4 levels; use Feed Override if needed", "critical": False},
        ],
    }
    artifacts = {
        "nc": f"/jobs/portal/{JOB_ID}/{JOB_ID}.nc",
        "preview_png": f"/jobs/portal/{JOB_ID}/{JOB_ID}_preview.png",
        "sim_json": f"/jobs/portal/{JOB_ID}/{JOB_ID}_sim.json",
    }
    logs = (
        f"Generated Pass 2 Resume (safe open-air X-sweeps): Z={START_Z:.3f} -> {TARGET_Z:.3f} mm.\n"
        f"Tool T1: Fresh SpeTool AU3E-D1/8 3-Flute Upcut @ {RPM} RPM.\n"
        f"Op1 Rough: {N_ROUGH_LAYERS} levels x {meta['rough_doc_mm']:.3f} mm DOC, ae={meta['rough_ae_mm']:.2f} mm, F{FEED_ROUGH:.0f} "
        f"(MRR={meta['est_mrr_mm3_min']:.1f} mm3/min — 2.4x gentler than original 372 mm3/min), 3s cooling pause every {COOL_EVERY_LEVELS} levels.\n"
        f"Op2 Finish: Z={TARGET_Z:.3f} mm ({FINISH_ALLOWANCE:.2f} mm DOC), ae={meta['finish_ae_mm']:.2f} mm, F{FEED_FINISH:.0f}.\n"
        f"Metal safety audit: status={sim['metal_safety']['status'].upper()}, "
        f"blind_wall_corners={sim['metal_safety']['tools']['T1']['blind_wall_corners']}, "
        f"est_mrr={sim['metal_safety']['tools']['T1']['est_mrr_mm3_min']} mm3/min, "
        f"max_continuous_cut={sim['metal_safety']['tools']['T1']['max_continuous_cut_min']} min."
    )

    conn = sqlite3.connect(DB_PATH)
    try:
        # Place Pass 2 Resume AHEAD of Pass 3 Cutoff in the queue!
        row_p3 = conn.execute("SELECT queue_order FROM jobs WHERE id='pill_box_body_pass3_cutoff'").fetchone()
        target_order = (row_p3[0] - 5) if row_p3 else 25
        existing = conn.execute("SELECT id FROM jobs WHERE id = ?", (JOB_ID,)).fetchone()
        if existing:
            conn.execute(
                """UPDATE jobs
                   SET title=?, kind=?, status=?, queue_order=?, params_json=?, nc_path=?, checklist_json=?,
                       sim_summary_json=?, artifacts_json=?, estimated_sec=?, logs=?, error=?, updated_at=?
                   WHERE id=?""",
                (
                    JOB_TITLE, "gcode", "queued", target_order, json.dumps(params), artifacts["nc"],
                    json.dumps(checklist), json.dumps(sim), json.dumps(artifacts),
                    sim["estimated_sec"], logs, "", now, JOB_ID,
                ),
            )
        else:
            conn.execute(
                """INSERT INTO jobs
                   (id, title, kind, status, queue_order, params_json, nc_path, checklist_json,
                    sim_summary_json, artifacts_json, estimated_sec, logs, error, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    JOB_ID, JOB_TITLE, "gcode", "queued", target_order, json.dumps(params),
                    artifacts["nc"], json.dumps(checklist), json.dumps(sim), json.dumps(artifacts),
                    sim["estimated_sec"], logs, "", now, now,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    lines, meta = generate_gcode()
    NC_PATH.write_text("\n".join(lines), encoding="utf-8")

    sim = simulate_and_verify(lines)
    audit = metal_safety.audit_gcode_metal_safety(NC_PATH, TOOL_LIB)
    sim = metal_safety.merge_metal_safety(sim, audit)
    SIM_PATH.write_text(json.dumps(sim, indent=2) + "\n", encoding="utf-8")

    render_preview(meta, sim)
    upsert_portal_db(sim, meta)

    print(json.dumps(sim, indent=2))
    assert sim["status"] != "fail", f"Metal safety / sim FAILED: {sim}"


if __name__ == "__main__":
    main()
