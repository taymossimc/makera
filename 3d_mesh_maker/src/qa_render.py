"""Fast, bright QA contact sheets (full-body turnaround + head close-ups) using PyVista offscreen.

Mesh convention expected: Z-up, front faces -Y (use --raw for Hunyuan Y-up raw meshes).
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pyvista as pv
from PIL import Image, ImageDraw

pv.OFF_SCREEN = True

CLAY = "#d8d2c6"
BG = "#30343c"

# azimuth measured from the front (-Y) going counter-clockwise seen from above
BODY_VIEWS = [("front", 0), ("front-right 3/4", 40), ("right", 90), ("back", 180), ("left", 270), ("front-left 3/4", 320)]
HEAD_VIEWS = [("head front", 0), ("head 3/4 R", 40), ("head right", 90), ("head 3/4 L", 320), ("head left", 270), ("head top-front", 0)]


def _camera(center, dist, az_deg, elev_deg):
    az = np.radians(az_deg)
    el = np.radians(elev_deg)
    d = np.array([np.sin(az) * np.cos(el), -np.cos(az) * np.cos(el), np.sin(el)])
    pos = np.asarray(center) + d * dist
    return [tuple(pos), tuple(center), (0, 0, 1)]


def _render(mesh, center, height, az, elev, size, clip_box=None):
    p = pv.Plotter(off_screen=True, window_size=size, lighting="none")
    p.set_background(BG)
    m = mesh if clip_box is None else mesh.clip_box(clip_box, invert=False)
    p.add_mesh(m, color=CLAY, smooth_shading=False, ambient=0.16, diffuse=0.85, specular=0.25, specular_power=18)
    cam = _camera(center, 10.0 * height, az, elev)
    p.camera_position = cam
    p.camera.parallel_projection = True
    p.camera.parallel_scale = height * 0.54
    # key / fill / rim lights relative to the camera
    for daz, delv, inten in ((-38, 42, 1.0), (55, 12, 0.42), (175, 35, 0.35)):
        lp = _camera(center, 12.0 * height, az + daz, delv)[0]
        light = pv.Light(position=lp, focal_point=tuple(center), intensity=inten, light_type="scene light")
        light.positional = False
        p.add_light(light)
    try:
        p.enable_ssao(radius=height * 0.035, bias=height * 0.002, kernel_size=96, blur=True)
        p.enable_anti_aliasing("ssaa")
    except Exception:
        pass
    img = p.screenshot(return_img=True)
    p.close()
    return Image.fromarray(img)


def render_sheet(mesh_path: Path, out_path: Path, raw: bool = False, head_frac: float = 0.30, title: str | None = None,
                 cell=(640, 860)):
    mesh = pv.read(str(mesh_path))
    if raw:
        # Hunyuan raw: Y-up, front +Z  ->  Z-up, front -Y
        mesh = mesh.rotate_x(90, inplace=False)
    mesh = mesh.triangulate().clean()
    b = np.array(mesh.bounds).reshape(3, 2)
    size = b[:, 1] - b[:, 0]
    center = b.mean(axis=1)
    H = size[2]

    rows = []
    row = []
    for name, az in BODY_VIEWS:
        im = _render(mesh, center, H, az, 8, cell)
        ImageDraw.Draw(im).text((10, 8), name, fill=(255, 220, 140))
        row.append(im)
    rows.append(row)

    # head close-ups: top `head_frac` of the model
    z0 = b[2, 1] - head_frac * H
    head = mesh.clip_box([b[0, 0], b[0, 1], b[1, 0], b[1, 1], z0, b[2, 1] + 1e-3], invert=False)
    hb = np.array(head.bounds).reshape(3, 2)
    hcenter = hb.mean(axis=1)
    hH = max(hb[2, 1] - hb[2, 0], (hb[0, 1] - hb[0, 0]) * 1.25)
    row = []
    for i, (name, az) in enumerate(HEAD_VIEWS):
        elev = 38 if i == len(HEAD_VIEWS) - 1 else 6
        im = _render(mesh, hcenter, hH * 1.12, az, elev, cell)
        ImageDraw.Draw(im).text((10, 8), name, fill=(255, 220, 140))
        row.append(im)
    rows.append(row)

    W = cell[0] * len(rows[0])
    sheet = Image.new("RGB", (W, cell[1] * len(rows) + 28), (20, 22, 26))
    ImageDraw.Draw(sheet).text((10, 8), title or mesh_path.name, fill=(255, 255, 255))
    for r, row in enumerate(rows):
        for c, im in enumerate(row):
            sheet.paste(im, (c * cell[0], 28 + r * cell[1]))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path)
    return out_path


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("mesh")
    ap.add_argument("out")
    ap.add_argument("--raw", action="store_true")
    ap.add_argument("--head-frac", type=float, default=0.30)
    a = ap.parse_args()
    print(render_sheet(Path(a.mesh), Path(a.out), raw=a.raw, head_frac=a.head_frac))
