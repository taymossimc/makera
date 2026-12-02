"""Verify watertightness, CNC bounds, and create turnaround QA contact sheets for STLs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import trimesh
import yaml

from src.mesh_utils import audit_mesh


def render_contact_sheet(stl_path: Path, qa_dir: Path, workspace_root: Path) -> Path:
    """12-view contact sheet (6 body views + 6 head close-ups) rendered locally with PyVista."""
    import sys
    sys.path.insert(0, str(workspace_root / "src"))
    from qa_render import render_sheet

    out_dir = qa_dir / "final"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_sheet = out_dir / f"{stl_path.stem}.png"
    render_sheet(stl_path, out_sheet)
    return out_sheet


def verify_one(stl_path: Path, expected_height: float | None, max_diameter: float, render: bool, qa_dir: Path, workspace_root: Path) -> dict:
    tm = trimesh.load_mesh(stl_path, force="mesh")
    stats = audit_mesh(tm)

    issues = []
    if not stats["watertight"]:
        issues.append("NOT_WATERTIGHT")
    if not stats["is_volume"]:
        issues.append("NOT_POSITIVE_VOLUME")
    if stats["shells"] != 1:
        issues.append(f"MULTIPLE_SHELLS({stats['shells']})")
    if abs(stats["max_diameter_mm"] - max_diameter) > 0.02:
        issues.append(f"DIAMETER_EXCEEDS_{max_diameter}mm({stats['max_diameter_mm']})")
    if abs(stats["min_xyz_mm"][2]) > 0.05:
        issues.append(f"Z_MIN_NOT_ZERO({stats['min_xyz_mm'][2]})")
    if expected_height is not None and abs(stats["height_mm"] - expected_height) > 0.05:
        issues.append(f"HEIGHT_MISMATCH(got={stats['height_mm']}, exp={expected_height})")

    stats["file"] = str(stl_path)
    stats["issues"] = issues
    stats["pass"] = len(issues) == 0

    if render:
        sheet = render_contact_sheet(stl_path, qa_dir, workspace_root)
        stats["qa_sheet"] = str(sheet)
    return stats


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config/pieces.yaml")
    parser.add_argument("--stl", nargs="*", help="Specific STL files to verify; defaults to output_stl/*.stl")
    parser.add_argument("--no-render", action="store_true")
    args = parser.parse_args()

    workspace_root = Path(".").resolve()
    cfg = yaml.safe_load(Path(args.config).read_text())
    expected = {f"{p['id']}.stl": p["target_height_mm"] for p in cfg["pieces"]}
    max_d = cfg["global"]["base_diameter_mm"]
    qa_dir = Path(cfg["global"]["qa_dir"])
    qa_dir.mkdir(parents=True, exist_ok=True)

    targets = [Path(p) for p in args.stl] if args.stl else sorted(Path(cfg["global"]["output_dir"]).glob("*.stl"))
    results = []
    for stl_path in targets:
        exp_h = expected.get(stl_path.name)
        res = verify_one(stl_path, exp_h, max_d, not args.no_render, qa_dir, workspace_root)
        results.append(res)
        print(json.dumps(res, indent=2))

    Path("logs").mkdir(exist_ok=True)
    Path("logs/verify_report.json").write_text(json.dumps(results, indent=2))
    print("\nSUMMARY")
    for r in results:
        print(f"  {'PASS' if r['pass'] else 'FAIL'}  {Path(r['file']).name:26s} dia {r['max_diameter_mm']:.3f} mm  "
              f"height {r['height_mm']:.3f} mm  {r['triangles']:>9,} tris  shells {r['shells']}  "
              f"vol {r['volume_mm3'] / 1000:.2f} cm3  {' '.join(r['issues'])}")
    if any(not r["pass"] for r in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
