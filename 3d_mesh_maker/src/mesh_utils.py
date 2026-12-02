"""Shared mesh conversion, manifold verification, and STL I/O utilities."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable
import numpy as np
import trimesh
from manifold3d import Manifold, Mesh, OpType


def manifold_to_trimesh(m: Manifold) -> trimesh.Trimesh:
    """Convert a manifold3d.Manifold into a clean trimesh.Trimesh."""
    mesh = m.to_mesh()
    verts = np.asarray(mesh.vert_properties[:, :3], dtype=np.float64)
    faces = np.asarray(mesh.tri_verts, dtype=np.int64)
    tm = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
    tm.fix_normals()
    return tm


def trimesh_to_manifold(tm: trimesh.Trimesh) -> Manifold:
    """Convert a watertight trimesh.Trimesh into a manifold3d.Manifold."""
    verts = np.asarray(tm.vertices, dtype=np.float32)
    faces = np.asarray(tm.faces, dtype=np.uint32)
    m = Manifold(Mesh(vert_properties=verts, tri_verts=faces))
    return m


def union_all(manifolds: Iterable[Manifold]) -> Manifold:
    """Exact manifold Boolean union of a sequence of Manifolds."""
    items = [m for m in manifolds if not m.is_empty()]
    if not items:
        return Manifold()
    if len(items) == 1:
        return items[0]
    return Manifold.batch_boolean(items, OpType.Add)


def subtract_all(base: Manifold, cutters: Iterable[Manifold]) -> Manifold:
    """Exact manifold Boolean subtraction of cutters from base."""
    items = [base] + [c for c in cutters if not c.is_empty()]
    if len(items) == 1:
        return base
    return Manifold.batch_boolean(items, OpType.Subtract)


def intersect_all(manifolds: Iterable[Manifold]) -> Manifold:
    """Exact manifold Boolean intersection."""
    items = [m for m in manifolds if not m.is_empty()]
    if not items:
        return Manifold()
    if len(items) == 1:
        return items[0]
    return Manifold.batch_boolean(items, OpType.Intersect)


def ensure_single_solid_z0(tm: trimesh.Trimesh) -> trimesh.Trimesh:
    """Keep largest connected component (by face count / bbox extent) and seat min Z at 0.0."""
    components = tm.split(only_watertight=False)
    if len(components) > 1:
        components.sort(key=lambda c: (len(c.faces), float(np.prod(c.extents))), reverse=True)
        tm = components[0]
    tm = tm.copy()
    tm.vertices[:, 2] -= tm.bounds[0, 2]
    # Center XY bounding box midpoint at 0,0
    cx = 0.5 * (tm.bounds[0, 0] + tm.bounds[1, 0])
    cy = 0.5 * (tm.bounds[0, 1] + tm.bounds[1, 1])
    tm.vertices[:, 0] -= cx
    tm.vertices[:, 1] -= cy
    if not tm.is_volume:
        trimesh.repair.fix_normals(tm)
    return tm


def export_binary_stl(tm: trimesh.Trimesh, out_path: str | Path) -> Path:
    """Export a binary STL in mm."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    data = trimesh.exchange.stl.export_stl(tm)
    out_path.write_bytes(data)
    return out_path


def audit_mesh(tm: trimesh.Trimesh) -> dict:
    """Return geometric and CNC readiness metrics for a mesh."""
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
        "min_xyz_mm": [round(float(x), 3) for x in bounds[0]],
        "max_xyz_mm": [round(float(x), 3) for x in bounds[1]],
        "size_xyz_mm": [round(float(x), 3) for x in dims],
        "max_diameter_mm": round(float(2.0 * radii_xy.max()), 3),
        "height_mm": round(float(dims[2]), 3),
    }
