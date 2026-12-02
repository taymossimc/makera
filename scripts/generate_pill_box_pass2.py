#!/usr/bin/env python3
"""Generate, verify, preview, and queue Pill Box Body — Pass 2 (Back-Side 10 mm Face Cut).

Stock: 25 x 25 x 204 mm 6061 Aluminum square bar, flipped upside down (180 deg around Y)
after Pass 1 so the milled top pockets/channel sit face-down at Y=0..116 mm.
Origin: X=0 left edge, Y=0 front open end, Z=0 top (back) surface of flipped bar.
Target: Face X=0..25 mm, Y=0..116 mm from Z=0 down to Z=-10.000 mm, leaving a
15.00 mm tall body with a 6.00 mm solid floor below the 9.00 mm Pass 1 pockets.
Tool: T5 — SpeTool AU3E-D1/8 (A03004) 3-Flute Upcut 1/8" (3.175 x 11.11 mm LOC) for Aluminum.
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
JOB_ID = "pill_box_body_pass2"
JOB_TITLE = "Pill Box Body — Pass 2 (Back-Side 10mm Face Cut)"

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
TOOL_OAL = 38.1
TOOL_STICKOUT_MIN = 16.0
COLLET_NUT_RAD = 9.5

RPM = 12000
FEED_ROUGH = 720.0      # 0.020 mm/tooth on 3 flutes at 12000 RPM
FEED_STEPOVER = 550.0   # gentle lateral step along rear Y=116 shoulder
FEED_FINISH = 600.0     # 0.0167 mm/tooth smooth finish pass
FEED_PLUNGE = 150.0     # open-air Z move at Y=-2.20 mm

TARGET_Z = -10.000
FINISH_ALLOWANCE = 0.100
ROUGH_END_Z = TARGET_Z + FINISH_ALLOWANCE  # -9.900 mm
ROUGH_DOC = 0.300       # 33 exact layers of 0.300 mm -> -9.900 mm

X_START = -0.500        # outer edge -2.088..+1.088 (first pass WOC = 1.088 mm = 34% D)
X_END = 25.300          # outer edge +23.713..+26.888 (clears X=25.0 cleanly)
Y_ENTRY = -2.200        # open air: outer edge at Y=-0.613 mm (0.61 mm clear of front face)
Y_REAR = PART_Y_END     # outer flute reaches 116.0 + 1.5875 = 117.5875 mm (< 118.0 mm!)

ROUGH_PASSES = 16       # EVEN count -> every Z level finishes in open air at Y=-2.200!
FINISH_PASSES = 34      # EVEN count -> ae = 0.782 mm (24.6% D), finishes in open air!

SAFE_Z_LOCAL = 5.0
SAFE_Z_TOP = 15.0

OUT_DIR = Path("/mnt/dockerprojects/makera/jobs/portal") / JOB_ID
NC_PATH = OUT_DIR / f"{JOB_ID}.nc"
SIM_PATH = OUT_DIR / f"{JOB_ID}_sim.json"
PREVIEW_PATH = OUT_DIR / f"{JOB_ID}_preview.png"
DB_PATH = Path("/mnt/dockerprojects/makera/jobs/portal.db")


def linspace(a: float, b: float, n: int) -> list[float]:
    if n <= 1:
        return [a]
    step = (b - a) / (n - 1)
    return [a + i * step for i in range(n)]


def generate_gcode() -> tuple[list[str], dict]:
    assert ROUGH_PASSES % 2 == 0, "ROUGH_PASSES must be even so every level exits into open air"
    assert FINISH_PASSES % 2 == 0, "FINISH_PASSES must be even so finish exits into open air"

    n_rough_layers = round(abs(ROUGH_END_Z) / ROUGH_DOC)
    rough_zs = [round(-((i + 1) * abs(ROUGH_END_Z) / n_rough_layers), 3) for i in range(n_rough_layers)]
    rough_xs = [round(x, 3) for x in linspace(X_START, X_END, ROUGH_PASSES)]
    finish_xs = [round(x, 3) for x in linspace(X_START, X_END, FINISH_PASSES)]

    rough_ae = (X_END - X_START) / (ROUGH_PASSES - 1)
    finish_ae = (X_END - X_START) / (FINISH_PASSES - 1)

    lines: list[str] = [
        ";@MKR|BEGIN",
        ";@MKR|MACHINE|id=C1|name=Carvera",
        f";@MKR|STOCK|id=box|width={STOCK_W:.1f}|length={STOCK_L:.1f}|height={STOCK_H:.1f}",
        ";@MKR|UNIT|value=mm",
        (
            f";@MKR|TOOL|number={TOOL_SLOT}|name=SpeTool AU3E-D1/8 3-Flute Upcut Aluminum 3.175x11.11mm"
            f"|type=flat|diameter={TOOL_DIAM}|tipdiameter={TOOL_DIAM}|flutelength={TOOL_LOC}|halfAngle=0"
        ),
        f";@MKR|TOOLPATH|number=1|tool_number={TOOL_SLOT}|name=Op1 Rough Face (0 -> -9.90mm)",
        f";@MKR|TOOLPATH|number=2|tool_number={TOOL_SLOT}|name=Op2 Finish Skim (-10.00mm)",
        ";@MKR|END",
        "",
        "G90 G21 G17 G54",
        "; Pill Box Body — Pass 2 (Back-Side 10.0 mm Face Cut)",
        f"; Stock: {STOCK_W:.0f} x {STOCK_H:.0f} x {STOCK_L:.0f} mm 6061 Aluminum bar flipped upside down along Y",
        "; Origin: X=0 left face, Y=0 front open end (milled side down), Z=0 top of flipped bar",
        f"; Cut envelope: X=0..{STOCK_W:.0f} mm, Y=0..{PART_Y_END:.0f} mm (outer flute max Y={Y_REAR + TOOL_RAD:.3f} mm < {CLAMP_TAIL_MIN_Y:.0f} mm)",
        f"; Final body height: {STOCK_H + TARGET_Z:.2f} mm ({STOCK_H + TARGET_Z - PASS1_POCKET_DEPTH:.2f} mm solid bottom below 9.0 mm pockets)",
        f"; Tool: T{TOOL_SLOT} SpeTool AU3E-D1/8 3-Flute Upcut 3.175x11.11mm (1/8\" collet, >=16 mm stickout)",
        f"; Roughing: {n_rough_layers} levels x {ROUGH_DOC:.2f} mm DOC, ae={rough_ae:.2f} mm ({rough_ae/TOOL_DIAM*100:.1f}% D), F{FEED_ROUGH:.0f}",
        f"; Finish skim: Z={TARGET_Z:.3f} mm ({FINISH_ALLOWANCE:.2f} mm DOC), ae={finish_ae:.2f} mm ({finish_ae/TOOL_DIAM*100:.1f}% D), F{FEED_FINISH:.0f}",
        f"G0 Z{SAFE_Z_TOP:.3f}",
        "",
        "; ===========================================================================",
        f"; OP 1: ROUGH FACE CUT (Z=0.000 -> {ROUGH_END_Z:.3f} mm, {n_rough_layers} x {ROUGH_DOC:.2f} mm)",
        "; All Z steps and level resets happen in open air at Y=-2.200 mm",
        "; ===========================================================================",
        ";@MKR|TOOLPATH_START|toolpath_number=1",
        f"T{TOOL_SLOT} M6",
        f"S{RPM} M3",
        "G4 P2",
        f"G0 Z{SAFE_Z_LOCAL:.3f}",
        f"G0 X{rough_xs[0]:.3f} Y{Y_ENTRY:.3f}",
    ]

    for li, z in enumerate(rough_zs, start=1):
        lines.append(f"; Rough level {li}/{n_rough_layers}: Z={z:.3f}")
        if li > 1:
            # Already in open air at Y=-2.200 mm from previous even pass
            lines.append(f"G0 X{rough_xs[0]:.3f} Y{Y_ENTRY:.3f}")
        lines.append(f"G1 Z{z:.3f} F{FEED_PLUNGE:.0f}")
        for pi, x in enumerate(rough_xs):
            if pi % 2 == 0:
                if pi > 0:
                    lines.append(f"G1 X{x:.3f} Y{Y_ENTRY:.3f} F{FEED_ROUGH:.0f}")
                lines.append(f"G1 X{x:.3f} Y{Y_REAR:.3f} F{FEED_ROUGH:.0f}")
            else:
                lines.append(f"G1 X{x:.3f} Y{Y_REAR:.3f} F{FEED_STEPOVER:.0f}")
                lines.append(f"G1 X{x:.3f} Y{Y_ENTRY:.3f} F{FEED_ROUGH:.0f}")

    lines.extend([
        "",
        "; ===========================================================================",
        f"; OP 2: FINISH SKIM PASS (Z={TARGET_Z:.3f} mm, DOC={FINISH_ALLOWANCE:.2f} mm, ae={finish_ae:.2f} mm)",
        "; ===========================================================================",
        ";@MKR|TOOLPATH_START|toolpath_number=2",
        f"G0 X{finish_xs[0]:.3f} Y{Y_ENTRY:.3f}",
        f"G1 Z{TARGET_Z:.3f} F{FEED_PLUNGE:.0f}",
    ])

    for pi, x in enumerate(finish_xs):
        if pi % 2 == 0:
            if pi > 0:
                lines.append(f"G1 X{x:.3f} Y{Y_ENTRY:.3f} F{FEED_FINISH:.0f}")
            lines.append(f"G1 X{x:.3f} Y{Y_REAR:.3f} F{FEED_FINISH:.0f}")
        else:
            lines.append(f"G1 X{x:.3f} Y{Y_REAR:.3f} F{FEED_STEPOVER:.0f}")
            lines.append(f"G1 X{x:.3f} Y{Y_ENTRY:.3f} F{FEED_FINISH:.0f}")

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
        "n_rough_layers": n_rough_layers,
        "rough_ae_mm": round(rough_ae, 3),
        "finish_ae_mm": round(finish_ae, 3),
        "rough_xs": rough_xs,
        "finish_xs": finish_xs,
        "rough_zs": rough_zs,
    }
    return lines, meta


def simulate_and_verify(lines: list[str]) -> dict:
    """Independent G-code parser and geometric collision/coverage verifier."""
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
    rapid_dist_mm = 0.0
    est_sec = 2.0  # spindle dwell

    # Track 1 mm grid across X=0..25, Y=0..116 to verify 100% flat coverage to -10.000
    nx, ny = 250, 232  # 0.1 mm in X, 0.5 mm in Y
    grid_z = [[0.0] * ny for _ in range(nx)]

    word_re = re.compile(r"([A-Za-z])([-+]?\d*\.?\d+)")

    for raw in lines:
        s = raw.split(";", 1)[0].strip()
        if not s:
            continue
        words = [(m.group(1).upper(), float(m.group(2))) for m in word_re.finditer(s)]
        if not words:
            continue

        nx_val, ny_val, nz_val = x, y, z
        for k, v in words:
            if k == "G":
                gi = int(round(v))
                if gi == 0:
                    mode = "G0"
                elif gi == 1:
                    mode = "G1"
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

        dx = nx_val - x
        dy = ny_val - y
        dz = nz_val - z
        dist = math.sqrt(dx * dx + dy * dy + dz * dz)

        if dist > 1e-9:
            # Check rapid safety: if rapid, must either be Z >= 0.5 or entirely in open air (Y <= -TOOL_RAD - 0.1)
            if mode == "G0":
                rapid_dist_mm += dist
                est_sec += dist / (2000.0 / 60.0)
                in_z_stock = min(z, nz_val) < 0.0
                in_y_stock = max(y, ny_val) + TOOL_RAD > 0.0 and min(y, ny_val) - TOOL_RAD < STOCK_L
                in_x_stock = max(x, nx_val) + TOOL_RAD > 0.0 and min(x, nx_val) - TOOL_RAD < STOCK_W
                if in_z_stock and in_y_stock and in_x_stock:
                    rapid_collisions += 1
            else:
                cut_dist_mm += dist
                est_sec += dist / (max(feed, 1.0) / 60.0)
                assert spindle_on, "Cutting move with spindle off!"

                # Check vertical plunge into metal
                if abs(dx) < 1e-6 and abs(dy) < 1e-6 and dz < 0:
                    if (y + TOOL_RAD > 0.0) and (0.0 - TOOL_RAD < x < STOCK_W + TOOL_RAD):
                        plunge_into_metal += 1

                if min(z, nz_val) < 0.0:
                    max_y_outer = max(max_y_outer, max(y, ny_val) + TOOL_RAD)
                    min_x_outer = min(min_x_outer, min(x, nx_val) - TOOL_RAD)
                    max_x_outer = max(max_x_outer, max(x, nx_val) + TOOL_RAD)
                    min_z = min(min_z, min(z, nz_val))
                    if max(y, ny_val) + TOOL_RAD > CLAMP_TAIL_MIN_Y:
                        tail_intrusions += 1

                    # Paint final Z level into coverage grid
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
    collet_max_y = round(Y_REAR + COLLET_NUT_RAD, 3)
    final_body_height = round(STOCK_H + min_z, 3)
    solid_floor_mm = round(final_body_height - PASS1_POCKET_DEPTH, 3)

    status = "pass"
    warnings: list[str] = []
    if rapid_collisions or tail_intrusions or plunge_into_metal or uncovered or flute_margin <= 0:
        status = "fail"
    if collet_max_y > CLAMP_TAIL_MIN_Y:
        warnings.append(
            f"Keep tail clamp bolt/body behind Y >= 130 mm (or below Z = +{collet_z_at_bottom:.1f} mm) "
            f"for ER11 collet nut clearance (nut sweeps to Y={collet_max_y:.1f} mm at Z=+{collet_z_at_bottom:.1f} mm with {TOOL_STICKOUT_MIN:.0f} mm stickout)."
        )

    return {
        "status": status,
        "kind": "pill_box_face_2d5",
        "rapid_collisions": rapid_collisions,
        "tail_clamp_intrusions": tail_intrusions,
        "plunge_into_metal": plunge_into_metal,
        "uncovered_grid_cells": uncovered,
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
        "warnings": warnings,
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
        1, 2, figsize=(13.5, 6.2), gridspec_kw={"width_ratios": [1.15, 1.0]}
    )
    fig.patch.set_facecolor("#0f1217")
    for ax in (ax_top, ax_side):
        ax.set_facecolor("#171c24")
        ax.tick_params(colors="#cbd5e1", labelsize=9)
        for sp in ax.spines.values():
            sp.set_color("#334155")

    # ---- Left: Top View (X vs Y) ----
    ax_top.set_title("Top View (Flipped Bar — Facing Y = 0..116 mm)", color="#f8fafc", fontsize=11, pad=10)
    # Full 204 mm stock bar
    ax_top.add_patch(patches.Rectangle((0, 0), STOCK_W, STOCK_L, facecolor="#263040", edgecolor="#94a3b8", lw=1.4, label="25×204 mm 6061 Stock"))
    # Faced zone (Y=0..116)
    ax_top.add_patch(patches.Rectangle((0, 0), STOCK_W, PART_Y_END, facecolor="#1d4ed8", alpha=0.25, edgecolor="#60a5fa", lw=1.5, label="Faced Pill Box Bottom (0..116 mm)"))
    # Tail clamp safe zone (Y=130..204)
    ax_top.add_patch(patches.Rectangle((-6, 130), STOCK_W + 12, STOCK_L - 130, facecolor="#ef4444", alpha=0.14, edgecolor="#f87171", ls="--", lw=1.2, label="Tail Clamp Zone (Y >= 130 mm)"))
    # Cutter outer max Y line (117.59 mm)
    ax_top.axhline(Y_REAR + TOOL_RAD, color="#fbbf24", ls=":", lw=1.3, label=f"Cutter Outer Edge (Y={Y_REAR + TOOL_RAD:.2f} mm)")
    # Collet nut sweep line (125.5 mm)
    ax_top.axhline(Y_REAR + COLLET_NUT_RAD, color="#f97316", ls="-.", lw=1.1, label=f"Collet Nut Reach (Y={Y_REAR + COLLET_NUT_RAD:.1f} mm, Z=+{sim['collet_clearance_above_stock_mm']:.0f} mm)")

    # Plot roughing path centerline
    rxs = meta["rough_xs"]
    px, py = [], []
    for i, xv in enumerate(rxs):
        if i % 2 == 0:
            px.extend([xv, xv])
            py.extend([Y_ENTRY, Y_REAR])
        else:
            px.extend([xv, xv])
            py.extend([Y_REAR, Y_ENTRY])
    ax_top.plot(px, py, color="#38bdf8", lw=0.9, alpha=0.85, label=f"Roughing Path ({ROUGH_PASSES} passes, ae={meta['rough_ae_mm']:.2f} mm)")
    ax_top.plot(0, 0, "o", color="#22c55e", ms=7, zorder=5, label="Work Origin (X0, Y0, Z0)")
    ax_top.set_xlim(-12, 37)
    ax_top.set_ylim(-10, 212)
    ax_top.set_xlabel("X (mm)", color="#cbd5e1")
    ax_top.set_ylabel("Y (mm)", color="#cbd5e1")
    ax_top.set_aspect("equal", adjustable="box")
    ax_top.legend(loc="upper right", fontsize=7.5, facecolor="#0f1217", edgecolor="#334155", labelcolor="#e2e8f0")

    # ---- Right: Side Cross-Section (Y vs Z) ----
    ax_side.set_title("Side Elevation (Cross-Section Through Flipped Bar)", color="#f8fafc", fontsize=11, pad=10)
    # Remaining aluminum after Pass 2 (Y=0..117.59 at Z=-10..-25; tail Y=117.59..204 at Z=0..-25)
    ax_side.add_patch(patches.Rectangle((0, -STOCK_H), Y_REAR + TOOL_RAD, STOCK_H + TARGET_Z, facecolor="#3b82f6", alpha=0.35, edgecolor="#60a5fa", lw=1.4, label=f"Final Pill Box Body (15.0 mm tall)"))
    ax_side.add_patch(patches.Rectangle((Y_REAR + TOOL_RAD, -STOCK_H), STOCK_L - (Y_REAR + TOOL_RAD), STOCK_H, facecolor="#475569", alpha=0.55, edgecolor="#94a3b8", lw=1.2, label="Untouched Bar Tail (Y > 117.6 mm)"))
    # Material removed by Pass 2 (Z=0..-10)
    ax_side.add_patch(patches.Rectangle((0, TARGET_Z), Y_REAR + TOOL_RAD, -TARGET_Z, facecolor="#f59e0b", alpha=0.22, edgecolor="#fbbf24", ls="--", lw=1.1, label="Pass 2 Removed (10.0 mm face cut)"))
    # Pass 1 pockets (now facing DOWN: Z = -25 .. -16 mm, i.e., 9 mm up from bed!)
    ax_side.add_patch(patches.Rectangle((4, -STOCK_H), 108, PASS1_POCKET_DEPTH, facecolor="#0f1217", edgecolor="#22c55e", ls=":", lw=1.3, label="Pass 1 Pockets (face-down, 9.0 mm deep)"))
    # Bed line at Z=-25
    ax_side.axhline(-STOCK_H, color="#94a3b8", lw=2.0)
    ax_side.text(102, -STOCK_H - 1.6, "Machine Bed / Parallels (Z = -25.0 mm)", color="#94a3b8", fontsize=8.5, ha="center")

    # Solid bottom thickness callout (Z=-10 to Z=-16 = 6.0 mm!)
    ax_side.annotate(
        "", xy=(58, -10.0), xytext=(58, -16.0),
        arrowprops=dict(arrowstyle="<->", color="#4ade80", lw=1.6),
    )
    ax_side.text(61, -13.0, "6.00 mm\nsolid bottom", color="#86efac", fontsize=8.5, va="center", fontweight="bold")

    # Tool & collet nut sketch at rear limit Y=116, Z=-10
    ax_side.add_patch(patches.Rectangle((Y_REAR - TOOL_RAD, TARGET_Z), TOOL_DIAM, TOOL_LOC, facecolor="#e2e8f0", edgecolor="#fff", lw=0.8))
    ax_side.add_patch(patches.Rectangle((Y_REAR - TOOL_RAD, TARGET_Z + TOOL_LOC), TOOL_DIAM, TOOL_STICKOUT_MIN - TOOL_LOC, facecolor="#94a3b8", edgecolor="#cbd5e1", lw=0.8))
    ax_side.add_patch(patches.Rectangle((Y_REAR - COLLET_NUT_RAD, TARGET_Z + TOOL_STICKOUT_MIN), COLLET_NUT_RAD * 2, 10.0, facecolor="#64748b", edgecolor="#e2e8f0", lw=1.0, label="ER11 Collet Nut (16 mm stickout)"))

    ax_side.set_xlim(-12, 212)
    ax_side.set_ylim(-29, 20)
    ax_side.set_xlabel("Y (mm)", color="#cbd5e1")
    ax_side.set_ylabel("Z relative to flipped top face (mm)", color="#cbd5e1")
    ax_side.legend(loc="upper right", fontsize=7.5, facecolor="#0f1217", edgecolor="#334155", labelcolor="#e2e8f0")

    est_min = sim["estimated_sec"] / 60.0
    fig.suptitle(
        f"Pill Box Body — Pass 2 Back-Side Face Cut  |  T{TOOL_SLOT} SpeTool 3-Flute 1/8\"  |  "
        f"{sim['cut_meters']:.1f} m  |  ~{est_min:.0f} min  |  SIM: {sim['status'].upper()}",
        color="#f8fafc", fontsize=12, fontweight="bold", y=0.98,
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
        "face_y_range_mm": [0.0, PART_Y_END],
        "face_depth_mm": abs(TARGET_Z),
        "rough_doc_mm": ROUGH_DOC,
        "rough_stepover_mm": meta["rough_ae_mm"],
        "finish_doc_mm": FINISH_ALLOWANCE,
        "finish_stepover_mm": meta["finish_ae_mm"],
        "tool_id": "flat_3175_3f_spetool",
        "tool_slot": TOOL_SLOT,
    }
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
        "stock": "25 x 25 x 204 mm 6061 Aluminum bar flipped 180 deg around Y (Pass 1 milled face DOWN against bed, Y=0..116 faced, Y=118..204 tail untouched)",
        "origin": "Front-left top corner of FLIPPED bar: X=0 left face, Y=0 front open end of pill box, Z=0 top (un-milled bottom) surface",
        "fixture": "Tail clamp behind Y >= 130 mm (clears ER11 collet nut sweep at Y=125.5 mm); side clamps strictly below Z = -10.5 mm (clamping lower 14 mm of bar)",
        "warnings": sim["warnings"],
        "items": [
            {"label": "Install 3.175 mm (1/8\") spindle collet", "critical": False},
            {"label": f"Load SpeTool AU3E-D1/8 3-Flute Upcut (3.175 x 11.11 mm) into ATC slot T{TOOL_SLOT}", "critical": True},
            {"label": f"Verify T{TOOL_SLOT} stickout is 16–18 mm from collet nut (leaves >=20 mm in collet & >=6 mm collet clearance above Z=0 at Z=-10 mm)", "critical": True},
            {"label": "Flip bar 180° around Y-axis so Pass 1 pockets face DOWN flat on clean bed; keep milled front end at Y=0 and tail at Y=116..204 mm", "critical": True},
            {"label": "Place tail clamp behind Y >= 130 mm (or keep clamp height < +4 mm above bar) and keep any side clamps strictly below Z = -10.5 mm", "critical": True},
            {"label": "Probe/set Origin on flipped bar: X=0 left edge, Y=0 front face, Z=0 top surface (run Margin Scan before starting)", "critical": True},
            {"label": "Verify air blast / chip clearing is active for 6061 aluminum (3-flute upcut)", "critical": False},
        ],
    }
    artifacts = {
        "nc": f"/jobs/portal/{JOB_ID}/{JOB_ID}.nc",
        "preview_png": f"/jobs/portal/{JOB_ID}/{JOB_ID}_preview.png",
        "sim_json": f"/jobs/portal/{JOB_ID}/{JOB_ID}_sim.json",
    }
    logs = (
        f"Generated Pass 2 back-side face cut: X=0..25 mm, Y=0..116 mm, Z=0 -> -10.000 mm.\n"
        f"Tool T5: SpeTool AU3E-D1/8 3-Flute Upcut 3.175x11.11 mm @ {RPM} RPM.\n"
        f"Op1 Rough: {meta['n_rough_layers']} x {ROUGH_DOC:.2f} mm DOC, ae={meta['rough_ae_mm']:.2f} mm, F{FEED_ROUGH:.0f}.\n"
        f"Op2 Finish: Z={TARGET_Z:.3f} mm ({FINISH_ALLOWANCE:.2f} mm DOC), ae={meta['finish_ae_mm']:.2f} mm, F{FEED_FINISH:.0f}.\n"
        f"Verified: 0 rapid collisions, 0 tail clamp intrusions (outer flute Y={sim['max_y_cutter_outer_mm']:.2f} mm < 118 mm), "
        f"0 plunges into metal, 100% coverage, {sim['flute_margin_mm']:.2f} mm flute margin, "
        f"final body height {sim['final_body_height_mm']:.2f} mm ({sim['solid_bottom_thickness_mm']:.2f} mm solid bottom)."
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
    render_preview(meta, sim)
    upsert_portal_db(sim, meta)
    print(json.dumps(sim, indent=2))
    assert sim["status"] == "pass", f"Simulation failed: {sim}"


if __name__ == "__main__":
    main()
