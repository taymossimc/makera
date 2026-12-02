"""STL audit (watertightness, bounds, diameter) and matplotlib orthographic QA preview."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import trimesh


def audit_mesh(tm: trimesh.Trimesh) -> dict[str, Any]:
    bounds = tm.bounds
    dims = bounds[1] - bounds[0]
    radii_xy = np.linalg.norm(tm.vertices[:, :2], axis=1)
    shells = len(tm.split(only_watertight=False))
    return {
        "watertight": bool(tm.is_watertight),
        "is_volume": bool(tm.is_volume),
        "euler_number": int(tm.euler_number),
        "shells": int(shells),
        "triangles": int(len(tm.faces)),
        "vertices": int(len(tm.vertices)),
        "volume_mm3": float(tm.volume) if tm.is_volume else 0.0,
        "min_xyz_mm": [round(float(v), 3) for v in bounds[0]],
        "max_xyz_mm": [round(float(v), 3) for v in bounds[1]],
        "size_xyz_mm": [round(float(v), 3) for v in dims],
        "max_diameter_mm": round(float(radii_xy.max() * 2.0), 3) if len(radii_xy) else 0.0,
        "height_mm": round(float(dims[2]), 3),
    }


def render_orthographic_preview(tm: trimesh.Trimesh, out_png: str | Path, title: str = "") -> Path:
    """Fast 4-view orthographic depth-shaded preview rendered with matplotlib (no VTK/PyVista)."""
    dest = Path(out_png)
    dest.parent.mkdir(parents=True, exist_ok=True)
    verts = np.asarray(tm.vertices, dtype=np.float64)
    if len(verts) > 120000:
        idx = np.linspace(0, len(verts) - 1, 120000).astype(int)
        verts = verts[idx]

    views = [
        ("Front (-Y)", verts[:, 0], verts[:, 2], -verts[:, 1]),
        ("Right (+X)", verts[:, 1], verts[:, 2], verts[:, 0]),
        ("Back (+Y)", -verts[:, 0], verts[:, 2], verts[:, 1]),
        ("Top (+Z)", verts[:, 0], verts[:, 1], verts[:, 2]),
    ]
    fig, axes = plt.subplots(1, 4, figsize=(10.5, 3.2), facecolor="#181b20")
    for ax, (label, u, v, depth) in zip(axes, views):
        ax.set_facecolor("#22262e")
        order = np.argsort(depth)
        ax.scatter(u[order], v[order], c=depth[order], s=0.6, cmap="bone", linewidths=0, rasterized=True)
        ax.set_aspect("equal", adjustable="box")
        ax.set_title(label, color="#e6edf3", fontsize=9)
        ax.tick_params(colors="#9aa4b2", labelsize=7)
        for spine in ax.spines.values():
            spine.set_color("#3a414c")
    if title:
        fig.suptitle(title, color="#f0f4f8", fontsize=11)
    fig.tight_layout()
    fig.savefig(dest, dpi=120, facecolor=fig.get_facecolor())
    plt.close(fig)
    return dest


def verify_stl(
    stl_path: str | Path,
    *,
    max_diameter_mm: float | None = None,
    max_height_mm: float | None = None,
    preview_path: str | Path | None = None,
) -> dict[str, Any]:
    path = Path(stl_path)
    tm = trimesh.load(path, force="mesh")
    stats = audit_mesh(tm)
    issues: list[str] = []
    if not stats["watertight"]:
        issues.append("Mesh is not watertight.")
    if not stats["is_volume"]:
        issues.append("Mesh does not enclose positive volume.")
    if stats["shells"] != 1:
        issues.append(f"Mesh has {stats['shells']} disconnected shells (expected 1).")
    if max_diameter_mm is not None and stats["max_diameter_mm"] > max_diameter_mm + 0.05:
        issues.append(f"Max diameter {stats['max_diameter_mm']:.2f} mm exceeds stock {max_diameter_mm:.2f} mm.")
    if max_height_mm is not None and stats["height_mm"] > max_height_mm + 0.05:
        issues.append(f"Height {stats['height_mm']:.2f} mm exceeds limit {max_height_mm:.2f} mm.")
    if abs(stats["min_xyz_mm"][2]) > 0.2:
        issues.append(f"Base Z sits at {stats['min_xyz_mm'][2]:.2f} mm (expected near Z=0).")

    if preview_path is not None:
        render_orthographic_preview(tm, preview_path, title=path.name)

    stats["file"] = path.name
    stats["issues"] = issues
    stats["pass"] = len(issues) == 0
    return stats
