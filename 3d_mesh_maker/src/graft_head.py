"""Replace the head of a full-figure reconstruction with a separately reconstructed close-up bust.

A face that is ~9 mm tall on the finished piece occupies only ~140 px of the full-figure concept image, which is
not enough for the image-to-3D models to capture a likeness.  A second reconstruction from a head-and-shoulders
close-up (same character, same crown / collar) resolves the face ~5x better.  This script places that bust in the
frame of the full-figure mesh and performs an exact boolean head swap:

    result = (body - (D - K))  +  (bust' & H)

where D is a region enclosing the old head (down to the neck line), K are keep-out volumes protecting neighbouring
body features (the sceptre finial next to the cheek), H is the part of the bust to keep (head, crown and a neck
plug that ends inside the body's chest) and bust' is the bust after a similarity transform (uniform scale,
optional pitch / yaw / roll, translation) that maps a bust anchor point onto a body anchor point.  D, K and H are
unions of ellipsoids, spheres, boxes and vertical cylinders given in the body frame.

All coordinates are in the Hunyuan / UltraShape frame (Y up, front +Z, X to the viewer's right).

Config (per piece, in config/pieces.yaml):

    head_graft:
      body_suffix: refined            # intermediate_meshes/{id}_{body_suffix}.ply
      bust_suffix: bust_refined       # intermediate_meshes/{id}_{bust_suffix}.ply
      out_suffix: grafted
      scale: 0.42                     # bust units -> body units
      rotate_deg: [0, 0, 0]           # about x (pitch), y (yaw), z (roll), applied about the bust anchor
      bust_anchor: [x, y, z]
      body_anchor: [x, y, z]
      remove_region:                  # D, body frame
        - {cylinder: {center: [x, z], y: [y0, y1], radius: r}}           # optional radius_top
        - {ellipsoid: {center: [x, y, z], radii: [rx, ry, rz]}}
      keep_out:                       # K
        - {sphere: {center: [x, y, z], radius: r}}
      keep_region:                    # H
        - {box: {min: [x, y, z], max: [x, y, z]}}

Usage:  python src/graft_head.py --only king_tay
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np
import trimesh
import yaml
from manifold3d import Manifold

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.cnc_conditioner import keep_main_shells  # noqa: E402
from src.mesh_utils import manifold_to_trimesh, trimesh_to_manifold, union_all  # noqa: E402


def load_main_manifold(path: Path) -> Manifold:
    raw = trimesh.load(path, process=False, force="mesh")
    shells = keep_main_shells(np.asarray(raw.vertices), np.asarray(raw.faces))
    v, f = shells[0]
    m = trimesh_to_manifold(trimesh.Trimesh(v, f, process=False))
    if m.is_empty() or str(m.status()) != "Error.NoError":
        raise RuntimeError(f"{path.name}: not a valid manifold ({m.status()})")
    return m


def rot_matrix(deg_xyz) -> np.ndarray:
    rx, ry, rz = np.radians(np.asarray(deg_xyz, dtype=np.float64))
    cx, sx, cy, sy, cz, sz = np.cos(rx), np.sin(rx), np.cos(ry), np.sin(ry), np.cos(rz), np.sin(rz)
    mx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]])
    my = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
    mz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]])
    return mz @ my @ mx


def similarity(scale: float, deg_xyz, src_anchor, dst_anchor) -> np.ndarray:
    """3x4 affine: p -> scale * R (p - src_anchor) + dst_anchor."""
    r = rot_matrix(deg_xyz) * float(scale)
    t = np.asarray(dst_anchor, dtype=np.float64) - r @ np.asarray(src_anchor, dtype=np.float64)
    return np.concatenate([r, t[:, None]], axis=1)


def primitive(spec: dict, segments: int = 96) -> Manifold:
    if "ellipsoid" in spec:
        s = spec["ellipsoid"]
        return Manifold.sphere(1.0, segments).scale([float(x) for x in s["radii"]]).translate(
            [float(x) for x in s["center"]])
    if "sphere" in spec:
        s = spec["sphere"]
        return Manifold.sphere(float(s["radius"]), segments).translate([float(x) for x in s["center"]])
    if "cylinder" in spec:
        s = spec["cylinder"]
        y0, y1 = (float(x) for x in s["y"])
        r0 = float(s["radius"])
        r1 = float(s.get("radius_top", r0))
        cyl = Manifold.cylinder(y1 - y0, r0, r1, segments)      # axis +Z, base at z = 0
        cyl = cyl.rotate([-90.0, 0.0, 0.0])                      # axis -> +Y
        cx, cz = (float(x) for x in s["center"])
        return cyl.translate([cx, y0, cz])
    if "box" in spec:
        s = spec["box"]
        lo = np.asarray(s["min"], dtype=np.float64)
        hi = np.asarray(s["max"], dtype=np.float64)
        return Manifold.cube([float(x) for x in hi - lo]).translate([float(x) for x in lo])
    raise ValueError(f"unknown primitive {spec}")


def build_region(specs) -> Manifold:
    return union_all([primitive(s) for s in specs])


def graft(piece: dict, mid_dir: Path, log=print) -> Path:
    g = piece["head_graft"]
    pid = piece["id"]
    t0 = time.time()
    body = load_main_manifold(mid_dir / f"{pid}_{g.get('body_suffix', 'refined')}.ply")
    bust = load_main_manifold(mid_dir / f"{pid}_{g.get('bust_suffix', 'bust_refined')}.ply")
    log(f"[{pid}] body {body.num_tri():,} tris, bust {bust.num_tri():,} tris ({time.time() - t0:.0f}s)")

    xf = similarity(g["scale"], g.get("rotate_deg", [0, 0, 0]), g["bust_anchor"], g["body_anchor"])
    bust = bust.transform(xf)
    remove = build_region(g["remove_region"])
    if g.get("keep_out"):
        remove = remove - build_region(g["keep_out"])
    head = bust ^ build_region(g["keep_region"])
    rest = body - remove
    out = rest + head
    log(f"[{pid}] head part {head.num_tri():,} tris (vol {head.volume():.5f}), body rest {rest.num_tri():,} tris, "
        f"old head volume removed {body.volume() - rest.volume():.5f} ({time.time() - t0:.0f}s)")

    tm = manifold_to_trimesh(out)
    parts = out.decompose()
    if len(parts) > 1:
        vols = sorted((p.volume() for p in parts), reverse=True)
        log(f"[{pid}] WARNING: result has {len(parts)} separate solids (volumes {np.round(vols[:5], 6).tolist()})")
    out_path = mid_dir / f"{pid}_{g.get('out_suffix', 'grafted')}.ply"
    tm.export(out_path)
    b = tm.bounds
    log(f"[{pid}] grafted -> {out_path} ({len(tm.faces):,} tris, y {b[0, 1]:.4f} .. {b[1, 1]:.4f}) "
        f"in {time.time() - t0:.0f}s")
    return out_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/pieces.yaml")
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()
    cfg = yaml.safe_load(Path(args.config).read_text())
    mid_dir = Path(cfg["global"]["intermediate_dir"])
    for p in cfg["pieces"]:
        if "head_graft" not in p or (args.only and p["id"] not in set(args.only)):
            continue
        graft(p, mid_dir)


if __name__ == "__main__":
    main()
