"""Editable Carvera tool library backed by CSV, plus operator checklist generation."""

from __future__ import annotations

import csv
import shutil
from pathlib import Path
from typing import Any

DEFAULT_SEED = Path(__file__).resolve().parents[1] / "default_tool_library.csv"

NUMERIC_FIELDS = (
    "shank_mm",
    "diameter_mm",
    "tip_diameter_mm",
    "flute_length_mm",
    "corner_radius_mm",
    "included_angle_deg",
    "flutes",
    "collet_mm",
    "stickout_min_mm",
    "rpm",
    "feed_mm_min",
    "plunge_mm_min",
    "stepdown_mm",
    "stepover_rough_mm",
    "stepover_finish_mm",
)

CSV_COLUMNS = [
    "id",
    "owned",
    "slot",
    "name",
    "type",
    *NUMERIC_FIELDS,
    "notes",
]


def ensure_library(path: str | Path) -> Path:
    """Create the runtime tool_library.csv from the bundled seed if missing."""
    dest = Path(path)
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(DEFAULT_SEED, dest)
    return dest


def load_library(path: str | Path) -> dict[str, dict[str, Any]]:
    """Load tools keyed by id with numeric fields parsed."""
    lib_path = ensure_library(path)
    with open(lib_path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    tools: dict[str, dict[str, Any]] = {}
    for row in rows:
        tid = (row.get("id") or "").strip()
        if not tid:
            continue
        parsed: dict[str, Any] = {
            "id": tid,
            "owned": str(row.get("owned", "no")).strip().lower() in {"yes", "true", "1"},
            "slot": int(row["slot"]) if str(row.get("slot", "")).strip() else 0,
            "name": (row.get("name") or tid).strip(),
            "type": (row.get("type") or "flat").strip().lower(),
            "notes": (row.get("notes") or "").strip(),
        }
        for field in NUMERIC_FIELDS:
            raw = str(row.get(field, "") or "").strip()
            parsed[field] = float(raw) if raw else 0.0
        tools[tid] = parsed
    return tools


def list_tools(path: str | Path) -> list[dict[str, Any]]:
    """Return tools as an ordered list."""
    return list(load_library(path).values())


def save_library(path: str | Path, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate and atomically save the tool library CSV."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    cleaned_rows: list[dict[str, str]] = []
    for item in tools:
        tid = str(item.get("id") or "").strip()
        if not tid:
            raise ValueError("Every tool must have a non-empty id.")
        if tid in seen:
            raise ValueError(f"Duplicate tool id: {tid}")
        seen.add(tid)
        ttype = str(item.get("type") or "flat").strip().lower()
        if ttype not in {"flat", "ball", "engraving", "drill", "chamfer", "thread", "corn"}:
            raise ValueError(
                f"Tool {tid}: type must be one of flat, ball, engraving, drill, chamfer, thread, or corn."
            )
        slot_val = item.get("slot")
        slot_str = "" if slot_val in ("", None, 0, "0") else str(int(slot_val))
        owned_val = item.get("owned", False)
        owned_str = "yes" if (owned_val is True or str(owned_val).strip().lower() in {"yes", "true", "1"}) else "no"
        row = {
            "id": tid,
            "owned": owned_str,
            "slot": slot_str,
            "name": str(item.get("name") or tid).strip(),
            "type": ttype,
            "notes": str(item.get("notes") or "").strip(),
        }
        for field in NUMERIC_FIELDS:
            val = item.get(field, 0.0)
            row[field] = "" if val in ("", None) else f"{float(val):g}"
        cleaned_rows.append(row)

    tmp = dest.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(cleaned_rows)
    tmp.replace(dest)
    return list_tools(dest)


def mkr_tool_string(tool: dict[str, Any]) -> str:
    """Format a tool dictionary into MakeraStudio's ;@MKR|TOOL descriptor."""
    ttype = tool["type"]
    mkr_type = {
        "flat": "Flat End",
        "ball": "Ball Nose",
        "engraving": "Engraving",
        "drill": "Drill",
        "chamfer": "Chamfer",
        "thread": "Thread Mill",
        "corn": "Corn",
    }.get(ttype, "Flat End")
    half = tool["included_angle_deg"] / 2.0
    return (
        f"name={tool['name']}|type={mkr_type}|handlediameter={tool['shank_mm']:g}|sticklength=0|"
        f"shoulderlength={tool['flute_length_mm']:g}|flutelength={tool['flute_length_mm']:g}|"
        f"diameter={tool['diameter_mm']:g}|tipdiameter={tool['tip_diameter_mm']:g}|"
        f"cornerradius={tool['corner_radius_mm']:g}|angle={tool['included_angle_deg']:g}|halfAngle={half:g}"
    )


def build_tool_checklist(
    tools: list[dict[str, Any]],
    *,
    stock_desc: str,
    origin_desc: str,
    fixture_desc: str,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Produce a structured pre-cut operator checklist for the touchscreen UI."""
    collets = sorted({round(float(t["collet_mm"]), 3) for t in tools if float(t.get("collet_mm", 0)) > 0})
    items: list[dict[str, Any]] = []
    if collets:
        collet_text = ", ".join(f"{c:g} mm" for c in collets)
        items.append({"label": f"Install {collet_text} spindle collet", "critical": len(collets) > 1 or collets[0] != 3.175})
    merged_warnings = list(warnings or [])
    for t in tools:
        slot = f"ATC slot T{t['slot']}" if t.get("slot") else "manual slot"
        items.append(
            {
                "label": f"Verify {t['name']} in {slot} (min stickout {t['stickout_min_mm']:g} mm)",
                "critical": not bool(t.get("owned", True)),
            }
        )
        flutes = int(round(float(t.get("flutes") or 0)))
        ttype = str(t.get("type") or "").lower()
        name_low = str(t.get("name") or "").lower()
        if flutes >= 3 and ttype in {"flat", "ball"} and any(k in name_low for k in ("alum", "metal")):
            w = (
                f"CHIP-WELDING RISK: {t['name']} is a {flutes}-flute bit — use mist/air cooling and "
                "gentle dry limits (DOC <= 0.20 mm, MRR <= 180 mm³/min) or prefer a single-flute 'O'-flute bit for dry 6061."
            )
            if w not in merged_warnings:
                merged_warnings.append(w)
    items.append({"label": f"Fixture: {fixture_desc}", "critical": False})
    items.append({"label": f"Stock: {stock_desc}", "critical": False})
    items.append({"label": f"Origin: {origin_desc}", "critical": True})
    for warn in merged_warnings:
        items.append({"label": warn, "critical": True})
    return {
        "collets_mm": collets,
        "tools": [
            {
                "id": t["id"],
                "slot": t.get("slot", 0),
                "name": t["name"],
                "collet_mm": t["collet_mm"],
                "stickout_min_mm": t["stickout_min_mm"],
                "rpm": t["rpm"],
                "feed_mm_min": t["feed_mm_min"],
            }
            for t in tools
        ],
        "stock": stock_desc,
        "origin": origin_desc,
        "fixture": fixture_desc,
        "warnings": merged_warnings,
        "items": items,
    }
