"""Dry-metal / aluminum CAM safety auditor for Carvera G-code.

Catches physical machining failure modes before a job reaches the Carvera:
1. Multi-flute dry-aluminum chip welding (e.g. >=3-flute endmills without mist/flood coolant).
2. Excessive Material Removal Rate (MRR = ap * ae * F), axial DOC (ap), or radial WOC (ae)
   for the Carvera's 200 W spindle and small-shank (<=3.175 mm) cutters.
3. Chip load per tooth (fz) out of range (rubbing/heat buildup < 0.010 mm/tooth or snap risk).
4. Blind-wall 90-degree corner engagement spikes (raster passes running straight into an
   interior uncut stock boundary and making a 90-degree stepover along that wall at depth).
5. Flute-length (LOC) overrun (cutting deeper than flutelength -> shank rub/welding).
6. Sustained dry-metal thermal soak (>15 min uninterrupted cut at elevated MRR or >=3 flutes).
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from portal.cam import gcode_sim, tool_library

WORD_RE = re.compile(r"([A-Z])\s*(-?\d*\.?\d+)")
FLUTE_NAME_RE = re.compile(r"(\d+)\s*[- ]?flute", re.IGNORECASE)
ALUMINUM_HINTS = ("6061", "7075", "alum", "aluminum", "aluminium", "metal", "brass", "copper")
NON_METAL_HINTS = ("wood", "mdf", "plywood", "acrylic", "plastic", "wax", "foam", "pcb", "delrin", "non-metal")


def _infer_flutes(tool_kv: dict[str, str], lib_match: dict[str, Any] | None) -> int:
    if lib_match and float(lib_match.get("flutes") or 0) > 0:
        return int(round(float(lib_match["flutes"])))
    if tool_kv.get("flutes"):
        try:
            return max(1, int(round(float(tool_kv["flutes"]))))
        except ValueError:
            pass
    name = str(tool_kv.get("name") or "")
    m = FLUTE_NAME_RE.search(name)
    if m:
        return max(1, int(m.group(1)))
    low = name.lower()
    if "single" in low or "o-flute" in low or "'o'" in low or "engraving" in low:
        return 1
    if "ball" in low:
        return 2
    return 1


def _infer_is_metal(header_text: str, tools: dict[int, dict[str, str]], material: str | None) -> bool:
    if material is not None:
        m = material.strip().lower()
        if any(h in m for h in NON_METAL_HINTS):
            return False
        if any(h in m for h in ALUMINUM_HINTS):
            return True
    blob = header_text.lower() + " " + " ".join(str(kv.get("name", "")).lower() for kv in tools.values())
    if any(h in blob for h in NON_METAL_HINTS) and not any(h in blob for h in ("6061", "7075", "alum")):
        return False
    return any(h in blob for h in ALUMINUM_HINTS)


def _match_library_tool(tnum: int, kv: dict[str, str], lib: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    name = (kv.get("name") or "").strip().lower()
    if name:
        for t in lib.values():
            if t["name"].strip().lower() == name:
                return t
        for t in lib.values():
            tname = t["name"].strip().lower()
            # Match key model identifiers like AU3E-D1/8 or 3-Flute Upcut
            if ("au3e" in name and "au3e" in tname) or ("spetool" in name and "spetool" in tname):
                return t
    for t in lib.values():
        if t.get("slot") == tnum:
            return t
    return None


def _analyze_blind_wall_corners(
    segs: list[tuple[float, float, float, float, float, float, float]],
    stock_w: float | None,
    stock_l: float | None,
    tool_rad: float,
) -> dict[str, Any]:
    """Detect raster passes reversing with a 90-deg lateral stepover against an uncut interior stock wall."""
    if not segs or (stock_w is None and stock_l is None):
        return {"count": 0, "example_coords": []}

    count = 0
    examples: list[dict[str, float]] = []
    # Check consecutive XY cutting segments at the same cutting Z < -0.15 mm
    for idx in range(1, len(segs)):
        x0, y0, z0, x1, y1, z1, _f0 = segs[idx - 1]
        x2, y2, z2, x3, y3, z3, _f1 = segs[idx]
        if abs(z0 - z1) > 0.05 or abs(z1 - z2) > 0.05 or abs(z2 - z3) > 0.05:
            continue
        if z1 >= -0.15:
            continue
        if math.hypot(x2 - x1, y2 - y1) > 0.05:
            continue

        dx1, dy1 = x1 - x0, y1 - y0
        dx2, dy2 = x3 - x2, y3 - y2
        len1 = math.hypot(dx1, dy1)
        len2 = math.hypot(dx2, dy2)
        if len1 < 10.0 or len2 < 0.25 or len2 > 4.0:
            continue

        # Must be ~90-degree turn (long pass into short lateral stepover)
        dot = (dx1 * dx2 + dy1 * dy2) / (len1 * len2)
        if abs(dot) > 0.2:
            continue

        # Check if the long pass terminated inside stock with uncut material ahead of the stop line
        inside_x = (stock_w is not None) and (0.0 - tool_rad < x1 < stock_w + tool_rad)
        inside_y = (stock_l is not None) and (0.0 - tool_rad < y1 < stock_l + tool_rad)
        if not (inside_x and inside_y):
            continue

        blind_wall = False
        if abs(dy1) > abs(dx1) and stock_l is not None:
            # Running along Y; check if uncut stock continues past y1 in direction of travel
            if dy1 > 0 and (y1 + tool_rad) < (stock_l - 2.0) and y1 > 5.0:
                blind_wall = True
            elif dy1 < 0 and (y1 - tool_rad) > 2.0 and y1 < (stock_l - 5.0):
                blind_wall = True
        elif abs(dx1) > abs(dy1) and stock_w is not None:
            if dx1 > 0 and (x1 + tool_rad) < (stock_w - 2.0) and x1 > 5.0:
                blind_wall = True
            elif dx1 < 0 and (x1 - tool_rad) > 2.0 and x1 < (stock_w - 5.0):
                blind_wall = True

        if blind_wall:
            count += 1
            if len(examples) < 3:
                examples.append({"x": round(x1, 2), "y": round(y1, 2), "z": round(z1, 2)})

    return {"count": count, "example_coords": examples}


def audit_gcode_metal_safety(
    gcode_path: str | Path,
    tool_library_path: str | Path | None = None,
    *,
    material: str | None = None,
    coolant: str = "dry",
) -> dict[str, Any]:
    """Audit Carvera G-code for metal chip-welding, MRR overload, blind-wall spikes, and LOC overrun."""
    path = Path(gcode_path)
    lib = tool_library.load_library(tool_library_path) if tool_library_path and Path(tool_library_path).exists() else {}

    tools: dict[int, dict[str, str]] = {}
    stock: dict[str, str] = {}
    tp_tool: dict[int, int] = {}
    header_comments: list[str] = []

    cur_tool: int | None = None
    cur_rpm = 12000.0
    cur_feed = 400.0
    cur_g = 0
    x = y = 0.0
    z = 15.0
    a = 0.0
    has_x = has_y = has_z = False

    # Per-toolpath/tool metrics
    tool_stats: dict[int, dict[str, Any]] = {}

    def _slot_stat(tnum: int) -> dict[str, Any]:
        if tnum not in tool_stats:
            tool_stats[tnum] = {
                "z_levels": set(),
                "feeds": [],
                "rpms": [],
                "stepovers": [],
                "xy_cut_segs": [],
                "cut_sec": 0.0,
                "max_continuous_cut_sec": 0.0,
                "cur_continuous_cut_sec": 0.0,
                "min_z": 0.0,
            }
        return tool_stats[tnum]

    with open(path, encoding="utf-8", errors="replace") as fh:
        for idx, raw in enumerate(fh, 1):
            s = raw.strip()
            if not s or s.startswith(";(thumbnail"):
                if s.startswith(";(thumbnail"):
                    break
                continue
            if s.startswith(";"):
                if idx <= 60:
                    header_comments.append(s)
                parts = s.split("|")
                kv = dict(p.split("=", 1) for p in parts[2:] if "=" in p)
                if len(parts) > 1 and parts[1] == "TOOL":
                    tools[int(kv["number"])] = kv
                elif len(parts) > 1 and parts[1] == "STOCK":
                    stock = kv
                elif len(parts) > 1 and parts[1] == "TOOLPATH":
                    tp_tool[int(kv["number"])] = int(kv["tool_number"])
                elif len(parts) > 1 and parts[1] == "TOOLPATH_START":
                    tp_n = int(kv["toolpath_number"])
                    if tp_n in tp_tool:
                        cur_tool = tp_tool[tp_n]
                continue

            code = s.split(";", 1)[0].strip()
            if not code:
                continue

            nx, ny, nz, na = x, y, z, a
            moved = False
            for w, val_s in WORD_RE.findall(code):
                val = float(val_s)
                if w == "G":
                    gi = int(round(val))
                    if gi in (0, 1):
                        cur_g = gi
                elif w == "T":
                    cur_tool = int(round(val))
                elif w == "S":
                    if val > 0:
                        cur_rpm = val
                elif w == "F":
                    if val > 0:
                        cur_feed = val
                elif w == "X":
                    nx = val
                    has_x = True
                    moved = True
                elif w == "Y":
                    ny = val
                    has_y = True
                    moved = True
                elif w == "Z":
                    nz = val
                    has_z = True
                    moved = True
                elif w == "A":
                    na = val
                    moved = True

            if moved and cur_tool is not None and has_z:
                st = _slot_stat(cur_tool)
                dx, dy, dz = nx - x, ny - y, nz - z
                dxy = math.hypot(dx, dy)
                dist = math.sqrt(dx * dx + dy * dy + dz * dz)

                if cur_g == 0 and nz >= 1.0:
                    # Air-blast/chip-clearing retract resets continuous thermal streak
                    st["cur_continuous_cut_sec"] = 0.0
                elif cur_g == 1 and dist > 1e-6 and min(z, nz) < -0.01:
                    dt = dist / (max(cur_feed, 1.0) / 60.0)
                    st["cut_sec"] += dt
                    st["cur_continuous_cut_sec"] += dt
                    if st["cur_continuous_cut_sec"] > st["max_continuous_cut_sec"]:
                        st["max_continuous_cut_sec"] = st["cur_continuous_cut_sec"]
                    st["min_z"] = min(st["min_z"], z, nz)
                    st["rpms"].append(cur_rpm)
                    if dxy > 0.05:
                        st["feeds"].append(cur_feed)
                        if abs(dz) < 0.02:
                            st["z_levels"].add(round(nz, 3))
                            st["xy_cut_segs"].append((x, y, z, nx, ny, nz, cur_feed))

            x, y, z, a = nx, ny, nz, na

    is_metal = _infer_is_metal("\n".join(header_comments), tools, material)
    is_dry = coolant.strip().lower() in ("dry", "none", "air", "")
    stock_w = float(stock["width"]) if stock.get("width") else None
    stock_l = float(stock["length"]) if stock.get("length") else None

    findings: list[dict[str, Any]] = []
    tool_reports: dict[str, Any] = {}

    for tnum, st in sorted(tool_stats.items()):
        kv = tools.get(tnum, {})
        lib_match = _match_library_tool(tnum, kv, lib)
        tname = kv.get("name") or (lib_match["name"] if lib_match else f"T{tnum}")
        ttype = (kv.get("type") or (lib_match["type"] if lib_match else "flat")).lower()
        diam = float(kv.get("diameter") or (lib_match["diameter_mm"] if lib_match else 3.175))
        flute_len = float(kv.get("flutelength") or (lib_match["flute_length_mm"] if lib_match else 0.0))
        flutes = _infer_flutes(kv, lib_match)

        # Estimate axial DOC (ap) from sorted unique cutting Z levels
        zs = sorted(st["z_levels"], reverse=True)
        diffs = [round(zs[i] - zs[i + 1], 4) for i in range(len(zs) - 1) if 0.01 < (zs[i] - zs[i + 1]) <= 5.0]
        if diffs:
            # Use 90th percentile stepdown to ignore a single finish skim pass
            diffs_sorted = sorted(diffs)
            ap_est = diffs_sorted[min(len(diffs_sorted) - 1, int(len(diffs_sorted) * 0.9))]
        elif zs:
            ap_est = min(abs(zs[0]), 2.0)
        else:
            ap_est = 0.0

        # Estimate radial stepover (ae) from lateral turns between long parallel raster passes
        segs = st["xy_cut_segs"]
        stepovers: list[float] = []
        for idx in range(1, len(segs)):
            x0, y0, z0, x1, y1, z1, _ = segs[idx - 1]
            x2, y2, z2, x3, y3, z3, _ = segs[idx]
            if abs(z1 - z2) > 0.02 or math.hypot(x2 - x1, y2 - y1) > 0.05:
                continue
            l1 = math.hypot(x1 - x0, y1 - y0)
            l2 = math.hypot(x3 - x2, y3 - y2)
            if l1 >= 8.0 and 0.10 <= l2 <= diam * 1.1:
                dot = ((x1 - x0) * (x3 - x2) + (y1 - y0) * (y3 - y2)) / (l1 * l2)
                if abs(dot) <= 0.2:
                    stepovers.append(l2)
        if stepovers:
            stepovers_sorted = sorted(stepovers)
            ae_est = stepovers_sorted[min(len(stepovers_sorted) - 1, int(len(stepovers_sorted) * 0.9))]
        else:
            ae_est = min(diam, float(lib_match["stepover_rough_mm"]) if lib_match and lib_match.get("stepover_rough_mm") else diam * 0.5)

        peak_feed = max(st["feeds"]) if st["feeds"] else 0.0
        typ_rpm = sum(st["rpms"]) / len(st["rpms"]) if st["rpms"] else 12000.0
        fz = peak_feed / (typ_rpm * flutes) if (typ_rpm > 0 and flutes > 0) else 0.0
        mrr = ap_est * ae_est * peak_feed
        max_depth = abs(st["min_z"])
        cont_min = st["max_continuous_cut_sec"] / 60.0
        corners = _analyze_blind_wall_corners(segs, stock_w, stock_l, diam / 2.0)

        tool_reports[f"T{tnum}"] = {
            "name": tname,
            "flutes": flutes,
            "diameter_mm": round(diam, 3),
            "flute_length_mm": round(flute_len, 2),
            "max_depth_mm": round(max_depth, 3),
            "est_doc_mm": round(ap_est, 3),
            "est_woc_mm": round(ae_est, 3),
            "peak_feed_mm_min": round(peak_feed, 1),
            "rpm": round(typ_rpm, 0),
            "chipload_mm_tooth": round(fz, 4),
            "est_mrr_mm3_min": round(mrr, 1),
            "max_continuous_cut_min": round(cont_min, 1),
            "blind_wall_corners": corners["count"],
        }

        # Check 5: Flute length (LOC) overrun (applies to ALL materials!)
        if flute_len > 0 and max_depth > flute_len + 0.05 and "engrav" not in ttype:
            findings.append({
                "severity": "fail",
                "code": "over_flute_depth",
                "tool": f"T{tnum}",
                "message": (
                    f"T{tnum} ({tname}) cuts to {max_depth:.2f} mm depth, exceeding its "
                    f"{flute_len:.2f} mm flute length (LOC) by {max_depth - flute_len:.2f} mm — "
                    "unfluted shank will rub/weld against the wall."
                ),
            })

        if not is_metal:
            continue

        # Check 1: Multi-flute dry-aluminum chip welding
        if is_dry and flutes >= 3 and "engrav" not in ttype and "thread" not in ttype:
            sev = "fail" if (mrr > 180.0 or ap_est > 0.205 or cont_min > 10.0) else "warn"
            findings.append({
                "severity": sev,
                "code": "multi_flute_dry_aluminum",
                "tool": f"T{tnum}",
                "message": (
                    f"T{tnum} ({tname}) is a {flutes}-flute cutter running DRY in metal/aluminum "
                    f"(est. MRR {mrr:.0f} mm³/min, {cont_min:.0f} min continuous). "
                    "Narrow 3-flute gullets pack and weld aluminum when dry; switch to a single-flute "
                    "'O'-flute bit or add mist coolant + keep DOC <= 0.20 mm and MRR <= 180 mm³/min."
                ),
            })

        # Check 2: Excessive MRR / DOC / WOC for Carvera 200W spindle on dry aluminum
        if is_dry and diam <= 3.5 and "engrav" not in ttype:
            doc_limit = 0.205 if flutes >= 3 else 0.255
            mrr_limit = 180.0 if flutes >= 3 else 240.0
            if ap_est > doc_limit or mrr > mrr_limit or (ae_est > diam * 0.50 and ap_est > 0.205):
                findings.append({
                    "severity": "fail",
                    "code": "excessive_mrr_or_doc",
                    "tool": f"T{tnum}",
                    "message": (
                        f"T{tnum} ({tname}) exceeds safe dry-aluminum limits for Carvera: "
                        f"DOC={ap_est:.2f} mm (limit {doc_limit:.2f}), WOC={ae_est:.2f} mm ({ae_est/diam*100:.0f}% D), "
                        f"Feed={peak_feed:.0f} mm/min -> MRR={mrr:.0f} mm³/min (limit {mrr_limit:.0f}). "
                        "High risk of chip welding and tool breakage."
                    ),
                })

        # Check 3: Chip load rubbing / overload
        if peak_feed > 0 and "engrav" not in ttype and "drill" not in ttype and "thread" not in ttype:
            if fz < 0.009:
                findings.append({
                    "severity": "warn",
                    "code": "chipload_too_low_rubbing",
                    "tool": f"T{tnum}",
                    "message": (
                        f"T{tnum} chip load is very low ({fz:.4f} mm/tooth at {peak_feed:.0f} mm/min, "
                        f"{typ_rpm:.0f} RPM, {flutes} flutes) — rubbing builds heat and promotes aluminum welding."
                    ),
                })
            elif diam <= 3.5 and fz > 0.045:
                findings.append({
                    "severity": "warn",
                    "code": "chipload_too_high",
                    "tool": f"T{tnum}",
                    "message": (
                        f"T{tnum} chip load is aggressive ({fz:.4f} mm/tooth for {diam:.2f} mm bit in metal)."
                    ),
                })

        # Check 4: Blind-wall 90-degree corner engagement spikes
        if corners["count"] >= 4 and "engrav" not in ttype:
            sev = "fail" if (is_dry and (flutes >= 2 or ap_est > 0.205)) else "warn"
            ex = corners["example_coords"][0] if corners["example_coords"] else {}
            findings.append({
                "severity": sev,
                "code": "blind_wall_corner_spike",
                "tool": f"T{tnum}",
                "message": (
                    f"T{tnum} makes {corners['count']} sharp 90° stepovers directly against an uncut interior stock wall "
                    f"(e.g. X={ex.get('x')}, Y={ex.get('y')}, Z={ex.get('z')}). "
                    "Running straight into a blind wall traps chips and spikes cutter engagement; "
                    "sweep parallel to the wall with open-air lead-in/out or use arc/trochoidal corners."
                ),
            })

        # Check 6: Sustained dry-metal thermal soak
        if is_dry and cont_min > 15.0 and (flutes >= 3 or mrr > 180.0):
            findings.append({
                "severity": "warn",
                "code": "thermal_soak_risk",
                "tool": f"T{tnum}",
                "message": (
                    f"T{tnum} cuts continuously for {cont_min:.0f} min dry without a cooling/chip-clear retract; "
                    "heat accumulation in dry 6061 increases chip-welding risk."
                ),
            })

    has_fail = any(f["severity"] == "fail" for f in findings)
    has_warn = any(f["severity"] == "warn" for f in findings)
    status = "fail" if has_fail else ("warn" if has_warn else "pass")

    return {
        "status": status,
        "material_detected_metal": is_metal,
        "coolant": coolant,
        "findings": findings,
        "warnings": [f["message"] for f in findings],
        "tools": tool_reports,
    }


def merge_metal_safety(summary: dict[str, Any], audit: dict[str, Any]) -> dict[str, Any]:
    """Merge metal-safety audit into an existing job sim_summary dict."""
    merged = dict(summary or {})
    merged["metal_safety"] = audit
    existing_warnings = list(merged.get("warnings") or [])
    for w in audit.get("warnings") or []:
        if w not in existing_warnings:
            existing_warnings.append(w)
    merged["warnings"] = existing_warnings

    cur = str(merged.get("status") or "info")
    astat = audit.get("status", "pass")
    if astat == "fail":
        merged["status"] = "fail"
    elif astat == "warn" and cur in ("pass", "info", ""):
        merged["status"] = "warn"
    elif cur in ("info", "") and astat == "pass":
        merged["status"] = "pass"
    return merged
