"""Shrink (or enlarge) a figure's head relative to its body with a smooth spatial warp.

Every vertex is pulled toward a pivot point by a factor that ramps from 0 below the neck to (1 - factor) at and
above chin level:

    p' = c + (p - c) * (1 - (1 - factor) * w(y)),     w = smoothstep((y - y0) / (y1 - y0))

Above y1 the head, crown, hair and glasses are scaled rigidly about the pivot; below y0 the body is untouched; in
between the neck / collar is stretched smoothly, so the mesh stays one continuous watertight surface.  Choose the
pivot where the head must stay put relative to the body (e.g. where a hand touches the chin).

All coordinates are in the Hunyuan / UltraShape frame (Y up, front +Z).

Config (per piece, in config/pieces.yaml):

    head_scale:
      source_suffix: refined        # intermediate_meshes/{id}_{source_suffix}.ply
      out_suffix: headfit
      factor: 0.90
      pivot: [x, y, z]
      ramp_y: [y0, y1]

Usage:  python src/scale_head.py --only king_sam
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import trimesh
import yaml


def warp(v: np.ndarray, factor: float, pivot, ramp_y) -> np.ndarray:
    c = np.asarray(pivot, dtype=np.float64)
    y0, y1 = (float(x) for x in ramp_y)
    t = np.clip((v[:, 1] - y0) / (y1 - y0), 0.0, 1.0)
    w = t * t * (3.0 - 2.0 * t)
    k = 1.0 - (1.0 - float(factor)) * w
    return c + (v - c) * k[:, None]


def scale_head(piece: dict, mid_dir: Path, log=print) -> Path:
    g = piece["head_scale"]
    pid = piece["id"]
    src = mid_dir / f"{pid}_{g.get('source_suffix', 'refined')}.ply"
    out = mid_dir / f"{pid}_{g.get('out_suffix', 'headfit')}.ply"
    m = trimesh.load(src, process=False, force="mesh")
    v = np.asarray(m.vertices, dtype=np.float64)
    v2 = warp(v, g["factor"], g["pivot"], g["ramp_y"])
    trimesh.Trimesh(vertices=v2, faces=np.asarray(m.faces), process=False).export(out)
    log(f"[{pid}] head x{float(g['factor']):.3f} about {list(g['pivot'])}: top y {v[:, 1].max():.4f} -> "
        f"{v2[:, 1].max():.4f}, bottom y {v[:, 1].min():.4f} -> {v2[:, 1].min():.4f} -> {out}")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/pieces.yaml")
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()
    cfg = yaml.safe_load(Path(args.config).read_text())
    mid_dir = Path(cfg["global"]["intermediate_dir"])
    for p in cfg["pieces"]:
        if "head_scale" not in p or (args.only and p["id"] not in set(args.only)):
            continue
        scale_head(p, mid_dir)


if __name__ == "__main__":
    main()
