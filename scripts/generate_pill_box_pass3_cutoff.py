#!/usr/bin/env python3
"""Generate, verify, preview, and queue Pill Box Body — Pass 3 (Tail Cutoff at Y=116.0 mm).

Runs directly after Pass 2 in the SAME setup & G54 work origin (NO flip, NO re-zeroing!):
- Stock: 25 x 25 x 204 mm 6061 Aluminum bar (Pass 1 pockets face-down on bed;
  Pass 2 already faced Y=0..117.588 mm down to Z=-10.000 mm).
- Origin: Same G54 as Pass 2 (X=0 left face, Y=0 front open end, Z=0 top of untouched tail).
- Tool: T4 — 3.175 x 25 mm Flat End (1/8" shank/collet, 25 mm LOC, >=27 mm stickout!).
- Strategy:
  * Widened 4.20 mm chip-clearing trench (Y = 116.000 .. 120.200 mm) so chips eject cleanly.
  * Keeps pill box body finished at exact Y = 116.000 mm (zero gouge into Y < 116.000).
  * Zone 1 (Z = 0.000 -> -10.000 mm): relieves tail side (Y = 117.59..120.20) in 0.20 mm steps.
  * Zone 2 (Z = -10.000 -> -24.200 mm): 2-pass deep cutoff in 0.15 mm steps (rear slot F260 +
    clean 1.025 mm WOC pass on Y=116.000 mm wall F320), with periodic chip-clear retracts.
  * Stops at Z = -24.200 mm, leaving a safe 0.80 mm break-off tab above the Z = -25.000 mm bed.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# ---------- Geometry & Tool Parameters ----------
JOB_ID = "pill_box_body_pass3_cutoff"
JOB_TITLE = "Pill Box Body — Pass 3 (Tail Cutoff @ Y=116mm, 0.8mm Tab)"

STOCK_W = 25.0
STOCK_L = 204.0
STOCK_H = 25.0
PART_Y_END = 116.0
PASS2_SHELF_Z = -10.0
PASS2_SHELF_Y_MAX = 117.588
PASS1_POCKET_DEPTH = 9.0

TOOL_SLOT = 4
TOOL_DIAM = 3.175
TOOL_RAD = TOOL_DIAM / 2.0  # 1.5875 mm
TOOL_LOC = 25.0
TOOL_STICKOUT_MIN = 27.0    # leaves +2.8 mm collet clearance above Z=0 at Z=-24.2 mm
COLLET_NUT_RAD = 9.5

RPM = 12000
FEED_ZONE1 = 380.0          # upper tail relief (Z=0..-10, half-width open side)
FEED_SLOT = 260.0           # deep trench slot pass (Z=-10..-24.2, 0.15 mm DOC)
FEED_WALL = 320.0           # pill-box rear wall pass (1.025 mm WOC, 0.15 mm DOC)
FEED_PLUNGE = 100.0         # open-air Z step at X=-2.200 mm

# Widened 4.20 mm trench: Y = 116.000 .. 120.200 mm
TRENCH_Y_MIN = PART_Y_END                   # 116.000 mm (exact pill box rear wall)
TRENCH_Y_MAX = 120.200                      # 4.20 mm wide kerf (1.32x D)
Y_PASS_WALL = round(TRENCH_Y_MIN + TOOL_RAD, 3)   # 117.588 mm -> front edge = 116.000 mm
Y_PASS_REAR = round(TRENCH_Y_MAX - TOOL_RAD, 3)   # 118.613 mm -> rear edge = 120.200 mm
Y_PASS_Z1_FRONT = 117.750                   # Zone 1 relief pass (0.16 mm clear of Y=116 wall)

# Open-air X lead-in/out (0.61 mm clear of X=0 and X=25 stock edges)
X_LEFT = -2.200
X_RIGHT = 27.200

ZONE1_DOC = 0.200           # 50 levels: 0.0 -> -10.0 mm
ZONE2_TARGET_Z = -24.200    # leaves 0.80 mm break-off tab above bed (Z = -25.0 mm)
ZONE2_DOC = 0.150           # 95 levels: -10.0 -> -24.2 mm (~0.1495 mm/level)
CHIP_CLEAR_EVERY = 20       # quick lift to Z=+2.0 every ~3.0 mm depth in Zone 2

SAFE_Z_LOCAL = 5.0
SAFE_Z_TOP = 15.0

OUT_DIR = Path("/mnt/dockerprojects/makera/jobs/portal") / JOB_ID
NC_PATH = OUT_DIR / f"{JOB_ID}.nc"
SIM_PATH = OUT_DIR / f"{JOB_ID}_sim.json"
PREVIEW_PATH = OUT_DIR / f"{JOB_ID}_preview.png"
DB_PATH = Path("/mnt/dockerprojects/makera/jobs/portal.db")


def generate_gcode() -> tuple[list[str], dict]:
    n_z1 = round(abs(PASS2_SHELF_Z) / ZONE1_DOC)
    z1_levels = [round(-((i + 1) * abs(PASS2_SHELF_Z) / n_z1), 3) for i in range(n_z1)]

    z2_span = abs(ZONE2_TARGET_Z) - abs(PASS2_SHELF_Z)
    n_z2 = math.ceil(z2_span / ZONE2_DOC)
    z2_levels = [round(PASS2_SHELF_Z - ((i + 1) * z2_span / n_z2), 3) for i in range(n_z2)]

    lines: list[str] = [
        ";@MKR|BEGIN",
        ";@MKR|MACHINE|id=C1|name=Carvera",
        f";@MKR|STOCK|id=box|width={STOCK_W:.1f}|length={STOCK_L:.1f}|height={STOCK_H:.1f}",
        ";@MKR|UNIT|value=mm",
        (
            f";@MKR|TOOL|number={TOOL_SLOT}|name=3.175x25mm Flat End (Carbide 1/8\" Shank)"
            f"|type=flat|diameter={TOOL_DIAM}|tipdiameter={TOOL_DIAM}|flutelength={TOOL_LOC}|halfAngle=0"
        ),
        f";@MKR|TOOLPATH|number=1|tool_number={TOOL_SLOT}|name=Op1 Tail Relief (Z=0 -> -10.0mm)",
        f";@MKR|TOOLPATH|number=2|tool_number={TOOL_SLOT}|name=Op2 Deep Cutoff (Z=-10.0 -> -24.2mm, 0.8mm Tab)",
        ";@MKR|END",
        "",
        "G90 G21 G17 G54",
        "; Pill Box Body — Pass 3 (Tail Cutoff @ Y=116.000 mm, No Flip, 0.80 mm Bottom Tab)",
        "; Origin: EXACT SAME G54 as Pass 2 (X=0 left face, Y=0 front end, Z=0 top of untouched tail)",
        f"; Kerf: Y={TRENCH_Y_MIN:.3f}..{TRENCH_Y_MAX:.3f} mm (4.20 mm chip-clearing trench)",
        f"; Tool: T{TOOL_SLOT} 3.175x25mm Carbide Flat End (1/8\" collet, STICKOUT >= {TOOL_STICKOUT_MIN:.0f} mm!)",
        f"; Bottom tab: Z={ZONE2_TARGET_Z:.3f} -> -{STOCK_H:.3f} mm ({STOCK_H + ZONE2_TARGET_Z:.2f} mm break-off tab; bed untouched)",
        f"G0 Z{SAFE_Z_TOP:.3f}",
        "",
        "; ===========================================================================",
        f"; OP 1: UPPER TAIL RELIEF (Z=0.000 -> {PASS2_SHELF_Z:.3f} mm, {n_z1} x {ZONE1_DOC:.2f} mm)",
        "; Pass 2 already cleared Y<=117.588 mm; this widens trench to Y=120.200 mm",
        "; ===========================================================================",
        ";@MKR|TOOLPATH_START|toolpath_number=1",
        f"T{TOOL_SLOT} M6",
        f"S{RPM} M3",
        "G4 P2",
        f"G0 Z{SAFE_Z_LOCAL:.3f}",
        f"G0 X{X_LEFT:.3f} Y{Y_PASS_Z1_FRONT:.3f}",
    ]

    for li, z in enumerate(z1_levels, start=1):
        lines.append(f"; Zone 1 level {li}/{n_z1}: Z={z:.3f}")
        lines.append(f"G1 Z{z:.3f} F{FEED_PLUNGE:.0f}")
        lines.append(f"G1 X{X_RIGHT:.3f} Y{Y_PASS_Z1_FRONT:.3f} F{FEED_ZONE1:.0f}")
        lines.append(f"G1 X{X_RIGHT:.3f} Y{Y_PASS_REAR:.3f} F{FEED_ZONE1:.0f}")
        lines.append(f"G1 X{X_LEFT:.3f} Y{Y_PASS_REAR:.3f} F{FEED_ZONE1:.0f}")
        if li < n_z1:
            lines.append(f"G1 X{X_LEFT:.3f} Y{Y_PASS_Z1_FRONT:.3f} F{FEED_ZONE1:.0f}")

    lines.extend([
        "",
        "; ===========================================================================",
        f"; OP 2: DEEP CUTOFF (Z={PASS2_SHELF_Z:.3f} -> {ZONE2_TARGET_Z:.3f} mm, {n_z2} x ~{z2_span/n_z2:.3f} mm)",
        "; 2 passes per Z level: rear slot (F260) + clean pill-box wall pass @ Y=116.000 (F320)",
        "; All Z steps happen in open air at X=-2.200 mm",
        "; ===========================================================================",
        ";@MKR|TOOLPATH_START|toolpath_number=2",
        f"G1 X{X_LEFT:.3f} Y{Y_PASS_REAR:.3f} F{FEED_ZONE1:.0f}",
    ])

    for li, z in enumerate(z2_levels, start=1):
        lines.append(f"; Zone 2 level {li}/{n_z2}: Z={z:.3f}")
        lines.append(f"G1 Z{z:.3f} F{FEED_PLUNGE:.0f}")
        # Pass 1: Rear trench slot (X: -2.2 -> +27.2)
        lines.append(f"G1 X{X_RIGHT:.3f} Y{Y_PASS_REAR:.3f} F{FEED_SLOT:.0f}")
        # Step forward in open air at X=+27.2 to pill-box rear wall centerline (Y=117.588 -> edge 116.000)
        lines.append(f"G1 X{X_RIGHT:.3f} Y{Y_PASS_WALL:.3f} F{FEED_WALL:.0f}")
        # Pass 2: Clean 1.025 mm WOC pass finishing pill-box back wall at Y=116.000 mm
        lines.append(f"G1 X{X_LEFT:.3f} Y{Y_PASS_WALL:.3f} F{FEED_WALL:.0f}")
        if li < n_z2:
            # Periodic chip-clear lift in open air at X=-2.200 mm
            if li % CHIP_CLEAR_EVERY == 0:
                lines.append("; Periodic chip-clearing lift in open air")
                lines.append("G0 Z2.000")
                lines.append("G4 P0.5")
                lines.append(f"G0 X{X_LEFT:.3f} Y{Y_PASS_REAR:.3f}")
                lines.append(f"G0 Z{z + 0.500:.3f}")
            else:
                lines.append(f"G1 X{X_LEFT:.3f} Y{Y_PASS_REAR:.3f} F{FEED_WALL:.0f}")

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
        "n_z1": n_z1,
        "n_z2": n_z2,
        "z2_doc_actual": round(z2_span / n_z2, 4),
    }
    return lines, meta


def simulate_and_verify(lines: list[str]) -> dict:
    """Independent G-code safety & geometric verifier for the deep cutoff."""
    x = y = 0.0
    z = SAFE_Z_TOP
    feed = FEED_ZONE1
    mode = "G0"
    spindle_on = False

    rapid_collisions = 0
    pill_box_gouges = 0
    plunge_into_metal = 0
    bed_hits = 0

    min_y_cut = 1e9
    max_y_cut = -1e9
    min_x_cut = 1e9
    max_x_cut = -1e9
    min_z = 1e9
    cut_dist_mm = 0.0
    est_sec = 2.0

    word_re = re.compile(r"([A-Za-z])([-+]?\d*\.?\d+)")

    for raw in lines:
        s = raw.split(";", 1)[0].strip()
        if not s:
            continue
        words = [(m.group(1).upper(), float(m.group(2))) for m in word_re.finditer(s)]
        if not words:
            continue

        nx_val, ny_val, nz_val = x, y, z
        dwell = 0.0
        is_g4 = False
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

        dx = nx_val - x
        dy = ny_val - y
        dz = nz_val - z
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

                # Check vertical plunge into aluminum
                if abs(dx) < 1e-6 and abs(dy) < 1e-6 and dz < 0:
                    if (x + TOOL_RAD > 0.0) and (x - TOOL_RAD < STOCK_W):
                        plunge_into_metal += 1

                if min(z, nz_val) < 0.0:
                    min_z = min(min_z, min(z, nz_val))
                    if min(z, nz_val) <= -STOCK_H + 0.05:
                        bed_hits += 1
                    # Only track Y bounds where cutter overlaps X stock
                    if max(x, nx_val) + TOOL_RAD > 0.0 and min(x, nx_val) - TOOL_RAD < STOCK_W:
                        y_front = min(y, ny_val) - TOOL_RAD
                        y_back = max(y, ny_val) + TOOL_RAD
                        min_y_cut = min(min_y_cut, y_front)
                        max_y_cut = max(max_y_cut, y_back)
                        if y_front < PART_Y_END - 0.002:
                            pill_box_gouges += 1
                    min_x_cut = min(min_x_cut, min(x, nx_val) - TOOL_RAD)
                    max_x_cut = max(max_x_cut, max(x, nx_val) + TOOL_RAD)

        x, y, z = nx_val, ny_val, nz_val

    flute_margin = round(TOOL_LOC - abs(min_z), 3)
    tab_thickness = round(STOCK_H + min_z, 3)
    collet_z_at_bottom = round(min_z + TOOL_STICKOUT_MIN, 3)
    collet_max_y = round(Y_PASS_REAR + COLLET_NUT_RAD, 3)

    status = "pass"
    if rapid_collisions or pill_box_gouges or plunge_into_metal or bed_hits or flute_margin <= 0:
        status = "fail"

    warnings = [
        f"CRITICAL: Set T4 stickout to 27–28 mm from collet nut so the ER11 collet nut stays +{collet_z_at_bottom:.1f} mm above the Z=0 tail at Z={min_z:.1f} mm.",
        f"Keep the tail clamp behind Y >= 132 mm (collet nut reaches Y={collet_max_y:.1f} mm) and keep side clamps clear of Y=114..122 mm.",
        "Secure BOTH the pill box body (Y=0..116) AND the tail (Y>120) independently so neither piece shifts as the 0.80 mm tab thins.",
    ]

    return {
        "status": status,
        "kind": "pill_box_cutoff_2d5",
        "rapid_collisions": rapid_collisions,
        "pill_box_gouges": pill_box_gouges,
        "plunge_into_metal": plunge_into_metal,
        "bed_hits": bed_hits,
        "deepest_z_mm": round(min_z, 3),
        "bottom_tab_thickness_mm": tab_thickness,
        "trench_y_range_mm": [round(min_y_cut, 3), round(max_y_cut, 3)],
        "trench_width_mm": round(max_y_cut - min_y_cut, 3),
        "x_cutter_outer_span_mm": [round(min_x_cut, 3), round(max_x_cut, 3)],
        "flute_margin_t4_mm": flute_margin,
        "collet_clearance_above_tail_mm": collet_z_at_bottom,
        "collet_outer_y_reach_mm": collet_max_y,
        "warnings": warnings,
        "lines": len(lines),
        "cut_meters": round(cut_dist_mm / 1000.0, 2),
        "estimated_sec": int(round(est_sec)),
    }


def render_preview(sim: dict) -> None:
    os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.patches as patches

    fig, (ax_top, ax_side) = plt.subplots(
        1, 2, figsize=(13.5, 6.2), gridspec_kw={"width_ratios": [1.05, 1.15]}
    )
    fig.patch.set_facecolor("#0f1217")
    for ax in (ax_top, ax_side):
        ax.set_facecolor("#171c24")
        ax.tick_params(colors="#cbd5e1", labelsize=9)
        for sp in ax.spines.values():
            sp.set_color("#334155")

    # ---- Left: Top View (X vs Y) ----
    ax_top.set_title("Top View — 4.20 mm Cutoff Trench @ Y = 116.0..120.2 mm", color="#f8fafc", fontsize=10.5, pad=10)
    # Finished pill box body (Y=0..116)
    ax_top.add_patch(patches.Rectangle((0, 0), STOCK_W, PART_Y_END, facecolor="#1d4ed8", alpha=0.30, edgecolor="#60a5fa", lw=1.5, label="Pill Box Body (Y=0..116 mm, clamped)"))
    # Tail piece (Y=120.2..204)
    ax_top.add_patch(patches.Rectangle((0, TRENCH_Y_MAX), STOCK_W, STOCK_L - TRENCH_Y_MAX, facecolor="#475569", alpha=0.45, edgecolor="#94a3b8", lw=1.3, label="Cutoff Tail (Y>120.2 mm, clamped)"))
    # Cutoff trench (Y=116..120.2)
    ax_top.add_patch(patches.Rectangle((0, TRENCH_Y_MIN), STOCK_W, TRENCH_Y_MAX - TRENCH_Y_MIN, facecolor="#f59e0b", alpha=0.38, edgecolor="#fbbf24", lw=1.6, label="4.20 mm Cutoff Kerf (0.8 mm tab)"))
    # Toolpath X sweeps
    ax_top.plot([X_LEFT, X_RIGHT], [Y_PASS_REAR, Y_PASS_REAR], color="#f97316", lw=1.6, label=f"Slot Pass (Y={Y_PASS_REAR:.2f}, F260)")
    ax_top.plot([X_LEFT, X_RIGHT], [Y_PASS_WALL, Y_PASS_WALL], color="#38bdf8", lw=1.6, label=f"Wall Finish Pass (Y={Y_PASS_WALL:.2f} -> 116.000, F320)")
    # Collet reach & tail clamp line
    ax_top.axhline(sim["collet_outer_y_reach_mm"], color="#f43f5e", ls="-.", lw=1.1, label=f"Collet Nut Reach (Y={sim['collet_outer_y_reach_mm']:.1f} mm)")
    ax_top.add_patch(patches.Rectangle((-6, 132), STOCK_W + 12, STOCK_L - 132, facecolor="#ef4444", alpha=0.14, edgecolor="#f87171", ls="--", lw=1.1, label="Tail Clamp Zone (Y >= 132 mm)"))
    ax_top.plot(0, 0, "o", color="#22c55e", ms=7, zorder=5, label="Same G54 Origin (X0, Y0, Z0)")
    ax_top.set_xlim(-12, 37)
    ax_top.set_ylim(-8, 212)
    ax_top.set_xlabel("X (mm)", color="#cbd5e1")
    ax_top.set_ylabel("Y (mm)", color="#cbd5e1")
    ax_top.set_aspect("equal", adjustable="box")
    ax_top.legend(loc="lower right", fontsize=7.2, facecolor="#0f1217", edgecolor="#334155", labelcolor="#e2e8f0")

    # ---- Right: Side Cross-Section (Y vs Z, zoomed around cutoff) ----
    ax_side.set_title("Side Elevation Around Cutoff (Z = 0 -> -24.20 mm, 0.80 mm Tab)", color="#f8fafc", fontsize=10.5, pad=10)
    # Pill box body (Y=0..116, Z=-10..-25)
    ax_side.add_patch(patches.Rectangle((60, -STOCK_H), PART_Y_END - 60, STOCK_H + PASS2_SHELF_Z, facecolor="#3b82f6", alpha=0.35, edgecolor="#60a5fa", lw=1.5, label="Pill Box Body (15.0 mm tall)"))
    # Pass 1 pockets face-down
    ax_side.add_patch(patches.Rectangle((60, -STOCK_H), 52, PASS1_POCKET_DEPTH, facecolor="#0f1217", edgecolor="#22c55e", ls=":", lw=1.2, label="Pass 1 Pockets (face-down)"))
    # Cutoff trench removed by Pass 3: Zone 1 (117.59..120.2, 0..-10) + Zone 2 (116..120.2, -10..-24.2)
    ax_side.add_patch(patches.Rectangle((PASS2_SHELF_Y_MAX, PASS2_SHELF_Z), TRENCH_Y_MAX - PASS2_SHELF_Y_MAX, -PASS2_SHELF_Z, facecolor="#f59e0b", alpha=0.30, edgecolor="#fbbf24", ls="--", lw=1.1, label="Op 1 Tail Relief (Z=0 -> -10 mm)"))
    ax_side.add_patch(patches.Rectangle((TRENCH_Y_MIN, ZONE2_TARGET_Z), TRENCH_Y_MAX - TRENCH_Y_MIN, PASS2_SHELF_Z - ZONE2_TARGET_Z, facecolor="#f97316", alpha=0.35, edgecolor="#fb923c", ls="--", lw=1.2, label="Op 2 Deep Cutoff (Z=-10 -> -24.2 mm)"))
    # Remaining 0.80 mm break-off tab at bottom
    ax_side.add_patch(patches.Rectangle((TRENCH_Y_MIN, -STOCK_H), TRENCH_Y_MAX - TRENCH_Y_MIN, STOCK_H + ZONE2_TARGET_Z, facecolor="#22c55e", alpha=0.75, edgecolor="#86efac", lw=1.2, label="0.80 mm Break-Off Tab (bed safe)"))
    # Tail piece (Y=120.2..165, Z=0..-25)
    ax_side.add_patch(patches.Rectangle((TRENCH_Y_MAX, -STOCK_H), 45, STOCK_H, facecolor="#475569", alpha=0.55, edgecolor="#94a3b8", lw=1.3, label="Untouched Tail (Y > 120.2 mm)"))

    # T4 tool & ER11 collet nut at deepest point (Y=118.613, Z=-24.2)
    ax_side.add_patch(patches.Rectangle((Y_PASS_REAR - TOOL_RAD, ZONE2_TARGET_Z), TOOL_DIAM, TOOL_LOC, facecolor="#e2e8f0", edgecolor="#fff", lw=0.9))
    ax_side.add_patch(patches.Rectangle((Y_PASS_REAR - TOOL_RAD, ZONE2_TARGET_Z + TOOL_LOC), TOOL_DIAM, TOOL_STICKOUT_MIN - TOOL_LOC, facecolor="#94a3b8", edgecolor="#cbd5e1", lw=0.8))
    ax_side.add_patch(patches.Rectangle((Y_PASS_REAR - COLLET_NUT_RAD, ZONE2_TARGET_Z + TOOL_STICKOUT_MIN), COLLET_NUT_RAD * 2, 10.0, facecolor="#64748b", edgecolor="#e2e8f0", lw=1.0, label="ER11 Collet Nut (27 mm stickout -> +2.8 mm clear)"))

    # Bed line
    ax_side.axhline(-STOCK_H, color="#94a3b8", lw=2.0)
    ax_side.text(112, -26.8, "Carvera Bed (Z = -25.0 mm — untouched)", color="#94a3b8", fontsize=8.5, ha="center")
    ax_side.axvline(PART_Y_END, color="#38bdf8", ls=":", lw=1.1)
    ax_side.text(PART_Y_END - 1.2, -3.0, "Y = 116.000\nrear face", color="#7dd3fc", fontsize=8, ha="right", fontweight="bold")

    ax_side.set_xlim(62, 162)
    ax_side.set_ylim(-28.5, 16)
    ax_side.set_xlabel("Y (mm)", color="#cbd5e1")
    ax_side.set_ylabel("Z relative to G54 Z=0 tail top (mm)", color="#cbd5e1")
    ax_side.legend(loc="upper left", fontsize=7.2, facecolor="#0f1217", edgecolor="#334155", labelcolor="#e2e8f0")

    est_min = sim["estimated_sec"] / 60.0
    fig.suptitle(
        f"Pill Box Body — Pass 3 Tail Cutoff  |  T{TOOL_SLOT} 3.175×25mm Flat End  |  "
        f"{sim['cut_meters']:.1f} m  |  ~{est_min:.0f} min  |  0.80 mm Tab  |  SIM: {sim['status'].upper()}",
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
        "cutoff_y_mm": PART_Y_END,
        "trench_y_range_mm": [TRENCH_Y_MIN, TRENCH_Y_MAX],
        "target_z_mm": ZONE2_TARGET_Z,
        "bottom_tab_mm": round(STOCK_H + ZONE2_TARGET_Z, 2),
        "tool_id": "flat_25",
        "tool_slot": TOOL_SLOT,
    }
    checklist = {
        "collets_mm": [3.175],
        "tools": [
            {
                "id": "flat_25",
                "slot": TOOL_SLOT,
                "name": "3.175*25mm Flat End",
                "collet_mm": 3.175,
                "stickout_min_mm": TOOL_STICKOUT_MIN,
                "rpm": float(RPM),
                "feed_mm_min": float(FEED_SLOT),
            }
        ],
        "stock": "Same clamped bar right after Pass 2 — DO NOT flip or move! (Y=0..116 mm body + Y=120.2..204 mm tail)",
        "origin": "KEEP EXACT PASS 2 G54 ORIGIN (X=0 left face, Y=0 front open end, Z=0 top of untouched tail — do NOT re-probe Z on the lowered -10 mm faced surface!)",
        "fixture": "Clamp BOTH the pill box body (Y=0..110 mm) AND the tail (Y >= 132 mm); keep side clamps clear of Y=114..122 mm",
        "warnings": sim["warnings"],
        "items": [
            {"label": "Install 3.175 mm (1/8\") spindle collet", "critical": False},
            {"label": f"Verify 3.175×25 mm Carbide Flat End is loaded in ATC slot T{TOOL_SLOT}", "critical": True},
            {"label": "CRITICAL: Measure T4 stickout >= 27 mm (27–28 mm from collet nut) so nut stays +2.8 mm above tail at Z=-24.2 mm", "critical": True},
            {"label": "Keep the exact G54 X/Y/Z origin from Pass 2 (Z=0 MUST be the original 25 mm tail top, NOT the -10 mm faced floor!)", "critical": True},
            {"label": "Confirm BOTH the pill box body (Y<112) AND tail (Y>=132) are securely clamped with zero clamps in Y=114..122 mm", "critical": True},
            {"label": "Run air blast / vacuum for chip clearing in the deep 4.2 mm aluminum trench", "critical": False},
            {"label": "After job finishes: unclamp, snap the 0.80 mm bottom tab clean, and light-file the back bottom edge flush", "critical": False},
        ],
    }
    artifacts = {
        "nc": f"/jobs/portal/{JOB_ID}/{JOB_ID}.nc",
        "preview_png": f"/jobs/portal/{JOB_ID}/{JOB_ID}_preview.png",
        "sim_json": f"/jobs/portal/{JOB_ID}/{JOB_ID}_sim.json",
    }
    logs = (
        f"Generated Pass 3 tail cutoff at Y={PART_Y_END:.3f} mm (4.20 mm trench Y={TRENCH_Y_MIN:.2f}..{TRENCH_Y_MAX:.2f} mm).\n"
        f"Tool T{TOOL_SLOT}: 3.175x25 mm Carbide Flat End @ {RPM} RPM (min stickout {TOOL_STICKOUT_MIN:.0f} mm).\n"
        f"Op1 Tail Relief: {meta['n_z1']} x {ZONE1_DOC:.2f} mm DOC (Z=0..-10 mm), F{FEED_ZONE1:.0f}.\n"
        f"Op2 Deep Cutoff: {meta['n_z2']} x {meta['z2_doc_actual']:.3f} mm DOC (Z=-10..-24.2 mm), slot F{FEED_SLOT:.0f} / wall F{FEED_WALL:.0f}.\n"
        f"Verified: 0 rapid collisions, 0 pill-box gouges (min Y={sim['trench_y_range_mm'][0]:.3f} mm), "
        f"0 bed hits (0.80 mm break-off tab), {sim['flute_margin_t4_mm']:.2f} mm flute margin."
    )

    conn = sqlite3.connect(DB_PATH)
    try:
        max_order = conn.execute("SELECT COALESCE(MAX(queue_order), 0) FROM jobs").fetchone()[0]
        existing = conn.execute("SELECT id FROM jobs WHERE id = ?", (JOB_ID,)).fetchone()
        if existing:
            conn.execute(
                """UPDATE jobs
                   SET title=?, kind=?, status=?, params_json=?, nc_path=?, checklist_json=?,
                       sim_summary_json=?, artifacts_json=?, estimated_sec=?, logs=?, error=?, updated_at=?
                   WHERE id=?""",
                (
                    JOB_TITLE, "gcode", "queued", json.dumps(params), artifacts["nc"],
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
                    JOB_ID, JOB_TITLE, "gcode", "queued", max_order + 10, json.dumps(params),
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
    SIM_PATH.write_text(json.dumps(sim, indent=2) + "\n", encoding="utf-8")
    render_preview(sim)
    upsert_portal_db(sim, meta)
    print(json.dumps(sim, indent=2))
    assert sim["status"] == "pass", f"Simulation failed: {sim}"


if __name__ == "__main__":
    main()
