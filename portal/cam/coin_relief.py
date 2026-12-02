"""Turn a black-and-white SVG into a round coin relief (heightfield, STL, preview PNG)."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import trimesh
from matplotlib.patches import PathPatch
from matplotlib.path import Path as MPath
from scipy import ndimage

_TOKEN = re.compile(r"[MmLlHhVvCcQqSsTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _mat(a=1, b=0, c=0, d=1, e=0, f=0):
    return np.array([[a, c, e], [b, d, f], [0, 0, 1]], dtype=float)


def _parse_transform(text):
    m = np.eye(3)
    if not text:
        return m
    for kind, args in re.findall(r"([a-zA-Z]+)\s*\(([^)]*)\)", text):
        v = [float(x) for x in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", args)]
        if kind == "matrix":
            t = _mat(*v[:6])
        elif kind == "translate":
            t = _mat(e=v[0], f=v[1] if len(v) > 1 else 0.0)
        elif kind == "scale":
            sx = v[0]
            sy = v[1] if len(v) > 1 else sx
            t = _mat(a=sx, d=sy)
        elif kind == "rotate":
            ang = math.radians(v[0])
            ca, sa = math.cos(ang), math.sin(ang)
            t = _mat(ca, sa, -sa, ca)
            if len(v) > 2:
                t = _mat(e=v[1], f=v[2]) @ t @ _mat(e=-v[1], f=-v[2])
        else:
            continue
        m = m @ t
    return m


def _apply(m, pts):
    p = np.atleast_2d(np.asarray(pts, dtype=float))
    h = np.c_[p, np.ones(len(p))]
    out = (m @ h.T).T
    return out[:, :2]


def _arc_points(x1, y1, rx, ry, phi, large, sweep, x2, y2, n=24):
    if abs(rx) < 1e-9 or abs(ry) < 1e-9 or (abs(x2 - x1) < 1e-9 and abs(y2 - y1) < 1e-9):
        return np.zeros((0, 2))
    rx, ry = abs(rx), abs(ry)
    ph = math.radians(phi)
    ca, sa = math.cos(ph), math.sin(ph)
    dx, dy = (x1 - x2) / 2, (y1 - y2) / 2
    x1p = ca * dx + sa * dy
    y1p = -sa * dx + ca * dy
    lam = (x1p / rx) ** 2 + (y1p / ry) ** 2
    if lam > 1:
        rx *= math.sqrt(lam)
        ry *= math.sqrt(lam)
    sign = 1 if (large != sweep) else -1
    coef = sign * math.sqrt(
        max(
            0.0,
            (rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p)
            / (rx * rx * y1p * y1p + ry * ry * x1p * x1p + 1e-15),
        )
    )
    cxp, cyp = coef * rx * y1p / ry, -coef * ry * x1p / rx
    cx = ca * cxp - sa * cyp + (x1 + x2) / 2
    cy = sa * cxp + ca * cyp + (y1 + y2) / 2

    def ang(ux, uy, vx, vy):
        dot = ux * vx + uy * vy
        nrm = math.hypot(ux, uy) * math.hypot(vx, vy) + 1e-15
        a = math.acos(min(1.0, max(-1.0, dot / nrm)))
        if ux * vy - uy * vx < 0:
            a = -a
        return a

    t1 = ang(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry)
    dt = ang((x1p - cxp) / rx, (y1p - cyp) / ry, (-x1p - cxp) / rx, (-y1p - cyp) / ry)
    if not sweep and dt > 0:
        dt -= 2 * math.pi
    elif sweep and dt < 0:
        dt += 2 * math.pi
    ts = np.linspace(0, 1, max(3, n), endpoint=False)
    pts = []
    for u in ts[1:]:
        th = t1 + dt * u
        xp, yp = rx * math.cos(th), ry * math.sin(th)
        pts.append((cx + ca * xp - sa * yp, cy + sa * xp + ca * yp))
    return np.asarray(pts) if pts else np.zeros((0, 2))


def _path_subpaths(d, samples=12):
    tokens = _TOKEN.findall(d)
    i, cmd, cx, cy, sx, sy = 0, None, 0.0, 0.0, 0.0, 0.0
    sub, subs = [], []

    def num():
        nonlocal i
        v = float(tokens[i])
        i += 1
        return v

    def end_sub():
        nonlocal sub
        if len(sub) > 1:
            subs.append(np.asarray(sub, float))
        sub = []

    while i < len(tokens):
        if tokens[i].isalpha():
            cmd = tokens[i]
            i += 1
        if cmd is None:
            break
        rel = cmd.islower()
        c = cmd.upper()
        if c == "M":
            end_sub()
            x, y = num(), num()
            if rel:
                x, y = cx + x, cy + y
            cx, cy, sx, sy = x, y, x, y
            sub = [(cx, cy)]
            cmd = "l" if rel else "L"
        elif c == "Z":
            if sub and (abs(sub[-1][0] - sx) > 1e-9 or abs(sub[-1][1] - sy) > 1e-9):
                sub.append((sx, sy))
            end_sub()
            cx, cy = sx, sy
        elif c == "L":
            x, y = num(), num()
            if rel:
                x, y = cx + x, cy + y
            cx, cy = x, y
            sub.append((cx, cy))
        elif c == "H":
            x = num()
            cx = cx + x if rel else x
            sub.append((cx, cy))
        elif c == "V":
            y = num()
            cy = cy + y if rel else y
            sub.append((cx, cy))
        elif c == "C":
            pts = [num() for _ in range(6)]
            if rel:
                pts = [pts[k] + (cx if k % 2 == 0 else cy) for k in range(6)]
            p0 = np.array([cx, cy])
            p1, p2, p3 = np.array(pts[0:2]), np.array(pts[2:4]), np.array(pts[4:6])
            for t in np.linspace(0, 1, samples)[1:]:
                u = 1 - t
                sub.append(tuple(u**3 * p0 + 3 * u * u * t * p1 + 3 * u * t * t * p2 + t**3 * p3))
            cx, cy = pts[4], pts[5]
        elif c == "Q":
            pts = [num() for _ in range(4)]
            if rel:
                pts = [pts[k] + (cx if k % 2 == 0 else cy) for k in range(4)]
            p0, p1, p2 = np.array([cx, cy]), np.array(pts[0:2]), np.array(pts[2:4])
            for t in np.linspace(0, 1, samples)[1:]:
                u = 1 - t
                sub.append(tuple(u * u * p0 + 2 * u * t * p1 + t * t * p2))
            cx, cy = pts[2], pts[3]
        elif c == "A":
            rx, ry, phi, large, sweep, x, y = num(), num(), num(), num(), num(), num(), num()
            if rel:
                x, y = cx + x, cy + y
            pts = _arc_points(cx, cy, rx, ry, phi, large > 0.5, sweep > 0.5, x, y)
            for p in pts:
                sub.append(tuple(p))
            sub.append((x, y))
            cx, cy = x, y
        else:
            raise ValueError(f"unsupported SVG path command {cmd}")
    end_sub()
    return subs


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _fill_is_black(el):
    style = el.get("style", "")
    fill = el.get("fill")
    m = re.search(r"fill:\s*([^;]+)", style)
    if m:
        fill = m.group(1).strip()
    if fill is None:
        return True
    fill = fill.strip().lower()
    if fill in ("none", "transparent"):
        return None
    if fill in ("#fff", "#ffffff", "white", "rgb(255,255,255)"):
        return False
    return True


def load_svg_mask(path, diameter, inset, pitch):
    root = ET.parse(path).getroot()
    vb = root.get("viewBox")
    if vb:
        vx, vy, vw, vh = (float(v) for v in vb.replace(",", " ").split())
    else:
        vx, vy = 0.0, 0.0
        vw = float(root.get("width", "100").replace("mm", "").replace("px", "") or 100)
        vh = float(root.get("height", "100").replace("mm", "").replace("px", "") or 100)
    radius = diameter / 2
    field = diameter - 2 * inset
    scale = field / max(vw, vh)
    ox = -vw * scale / 2
    oy = vh * scale / 2

    def to_mm(pts, m):
        p = _apply(m, pts)
        x = ox + (p[:, 0] - vx) * scale
        y = oy - (p[:, 1] - vy) * scale
        return np.c_[x, y]

    shapes = []

    def walk(el, parent):
        m = parent @ _parse_transform(el.get("transform"))
        tag = _local(el.tag)
        black = _fill_is_black(el)
        rule = (el.get("fill-rule") or "nonzero").lower()
        if tag == "path" and el.get("d") and black is not None:
            subs = [to_mm(s, m) for s in _path_subpaths(el.get("d"))]
            shapes.append((subs, black, rule))
        elif tag == "polygon" and black is not None:
            nums = [float(v) for v in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)", el.get("points", ""))]
            pts = np.array(list(zip(nums[0::2], nums[1::2])), float)
            shapes.append(([to_mm(pts, m)], black, rule))
        elif tag == "rect" and black is not None:
            x, y = float(el.get("x", 0)), float(el.get("y", 0))
            w, h = float(el.get("width", 0)), float(el.get("height", 0))
            pts = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
            shapes.append(([to_mm(pts, m)], black, rule))
        elif tag in ("circle", "ellipse") and black is not None:
            cx = float(el.get("cx", 0))
            cy = float(el.get("cy", 0))
            if tag == "circle":
                rx = ry = float(el.get("r", 0))
            else:
                rx, ry = float(el.get("rx", 0)), float(el.get("ry", 0))
            t = np.linspace(0, 2 * math.pi, 72, endpoint=False)
            pts = np.c_[cx + rx * np.cos(t), cy + ry * np.sin(t)]
            shapes.append(([to_mm(pts, m)], black, "nonzero"))
        for child in list(el):
            walk(child, m)

    walk(root, np.eye(3))
    n = int(round(diameter / pitch))
    xs = np.linspace(-radius, radius, n)
    ys = xs.copy()
    fig = plt.figure(figsize=(n / 100, n / 100), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(-radius, radius)
    ax.set_ylim(-radius, radius)
    ax.axis("off")
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")
    for subs, black, _rule in shapes:
        if not subs:
            continue
        verts, codes = [], []
        for s in subs:
            if len(s) < 3:
                continue
            verts.append(s)
            codes.append([MPath.MOVETO] + [MPath.LINETO] * (len(s) - 1) + [MPath.CLOSEPOLY])
            verts.append(s[:1])
        if not verts:
            continue
        path = MPath(np.vstack(verts), np.concatenate(codes))
        ax.add_patch(PathPatch(path, facecolor="black" if black else "white", edgecolor="none", lw=0))
    fig.canvas.draw()
    img = np.asarray(fig.canvas.buffer_rgba())
    plt.close(fig)
    mask = np.flipud(img[:, :, 0] < 128)
    if mask.shape != (n, n):
        mask = mask[:n, :n] if mask.shape[0] >= n else mask
        out = np.zeros((n, n), bool)
        out[: mask.shape[0], : mask.shape[1]] = mask[:n, :n]
        mask = out
    rr = ys[:, None] ** 2 + xs[None, :] ** 2
    mask &= rr <= (radius - inset) ** 2 + 1e-9
    return xs, ys, mask, radius


def height_from_mask(mask, pitch, strategy, height, angle_deg=45.0, bevel=0.6, steps=5, plateau_radius=0.0):
    dist = ndimage.distance_transform_edt(mask) * pitch
    h = np.zeros(mask.shape, dtype=np.float64)
    if strategy == "dome":
        if plateau_radius > 0:
            t = np.clip(dist / plateau_radius, 0, 1)
        else:
            labels, nlab = ndimage.label(mask)
            peak = ndimage.maximum(dist, labels, index=np.arange(0, nlab + 1))
            local = peak[labels]
            t = np.zeros_like(dist)
            ok = local > 1e-9
            t[ok] = np.clip(dist[ok] / local[ok], 0, 1)
        h[mask] = height * np.sqrt(np.clip(1.0 - (1.0 - t[mask]) ** 2, 0, 1))
    elif strategy == "square":
        slope = math.tan(math.radians(angle_deg))
        h[mask] = np.minimum(height, dist[mask] * slope)
    elif strategy == "bevel":
        t = np.clip(dist / max(bevel, 1e-6), 0, 1)
        s = t * t * (3 - 2 * t)
        h[mask] = height * s[mask]
    elif strategy == "terrace":
        labels, nlab = ndimage.label(mask)
        peak = ndimage.maximum(dist, labels, index=np.arange(0, nlab + 1))
        local = peak[labels]
        t = np.zeros_like(dist)
        ok = local > 1e-9
        t[ok] = dist[ok] / local[ok]
        level = np.ceil(np.clip(t, 0, 1) * steps) / steps
        h[mask] = height * level[mask]
    else:
        raise ValueError(f"unknown strategy {strategy}")
    return h


def _sample(xs, ys, top, xq, yq):
    pitch = float(xs[1] - xs[0])
    ix = np.clip(np.round((xq - xs[0]) / pitch).astype(int), 0, len(xs) - 1)
    iy = np.clip(np.round((yq - ys[0]) / pitch).astype(int), 0, len(ys) - 1)
    return top[iy, ix]


def _solid_from_height(xs, ys, top, radius):
    pitch = float(xs[1] - xs[0])
    n_ang = max(64, int(round(2 * math.pi * radius / max(pitch, 0.15))))
    n_ring = max(8, int(round(radius / max(pitch, 0.15))))
    ang = np.linspace(0, 2 * math.pi, n_ang, endpoint=False)
    rad = np.linspace(radius / n_ring, radius, n_ring)
    z_center = float(_sample(xs, ys, top, np.array([0.0]), np.array([0.0]))[0])
    back = -2.0
    rings_x = rad[:, None] * np.cos(ang)[None, :]
    rings_y = rad[:, None] * np.sin(ang)[None, :]
    rings_z = _sample(xs, ys, top, rings_x, rings_y)
    verts = [(0.0, 0.0, z_center), (0.0, 0.0, back)]
    for i in range(n_ring):
        for j in range(n_ang):
            verts.append((rings_x[i, j], rings_y[i, j], rings_z[i, j]))
        for j in range(n_ang):
            verts.append((rings_x[i, j], rings_y[i, j], back))
    verts = np.asarray(verts, float)
    base = 2

    def top_id(i, j):
        return base + i * (2 * n_ang) + (j % n_ang)

    def bot_id(i, j):
        return base + i * (2 * n_ang) + n_ang + (j % n_ang)

    faces = []
    for j in range(n_ang):
        faces.append((0, top_id(0, j), top_id(0, j + 1)))
        faces.append((1, bot_id(0, j + 1), bot_id(0, j)))
    for i in range(n_ring - 1):
        for j in range(n_ang):
            a, b = top_id(i, j), top_id(i, j + 1)
            d, c = top_id(i + 1, j), top_id(i + 1, j + 1)
            faces.append((a, d, b))
            faces.append((b, d, c))
            a, b = bot_id(i, j), bot_id(i, j + 1)
            d, c = bot_id(i + 1, j), bot_id(i + 1, j + 1)
            faces.append((a, b, d))
            faces.append((b, c, d))
    i = n_ring - 1
    for j in range(n_ang):
        a, b = top_id(i, j), top_id(i, j + 1)
        d, c = bot_id(i, j), bot_id(i, j + 1)
        faces.append((a, d, b))
        faces.append((b, d, c))
    mesh = trimesh.Trimesh(vertices=verts, faces=np.asarray(faces), process=False)
    mesh.fix_normals()
    return mesh


def build(
    svg: str | Path,
    strategy: str = "dome",
    diameter: float = 40.0,
    inset: float = 1.5,
    height: float = 0.30,
    pitch: float = 0.08,
    rim_stand: float = 0.12,
    angle_deg: float = 45.0,
    bevel: float = 0.6,
    steps: int = 5,
    plateau_radius: float = 0.0,
) -> dict:
    xs, ys, mask, radius = load_svg_mask(str(svg), diameter, inset, pitch)
    relief = height_from_mask(mask, pitch, strategy, height, angle_deg, bevel, steps, plateau_radius)
    top = relief.copy()
    rr = ys[:, None] ** 2 + xs[None, :] ** 2
    rim = (rr <= radius**2 + 1e-9) & (rr > (radius - inset) ** 2)
    top[rim] = height + rim_stand
    top[rr > radius**2 + 1e-9] = 0.0
    mesh = _solid_from_height(xs, ys, top, radius)
    return dict(
        xs=xs,
        ys=ys,
        relief=relief,
        top=top,
        mask=mask,
        mesh=mesh,
        diameter=diameter,
        inset=inset,
        height=height,
        strategy=strategy,
        radius=radius,
    )


def save_preview(built: dict, path: str | Path) -> Path:
    dest = Path(path)
    top = built["top"]
    fig, ax = plt.subplots(1, 2, figsize=(8, 3.6))
    im = ax[0].imshow(
        top,
        extent=[-built["radius"], built["radius"], -built["radius"], built["radius"]],
        origin="lower",
        cmap="copper",
        vmin=0,
        vmax=built["height"] + 0.12,
    )
    ax[0].set_aspect("equal")
    ax[0].set_title(built["strategy"])
    fig.colorbar(im, ax=ax[0], fraction=0.046, label="mm above the field")
    mid = top.shape[0] // 2
    ax[1].plot(built["xs"], top[mid], color="saddlebrown")
    ax[1].set_xlabel("x (mm)")
    ax[1].set_ylabel("height (mm)")
    ax[1].set_title("cross section through the center")
    ax[1].set_xlim(-built["radius"], built["radius"])
    fig.tight_layout()
    fig.savefig(dest, dpi=120)
    plt.close(fig)
    return dest
