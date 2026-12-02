"""Face-mill a relief into a round coin blank and package a portal job."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Callable

import numpy as np
import trimesh
from scipy import ndimage

from portal.cam import coin_relief
from portal.cam.tool_library import build_tool_checklist, load_library


def load_height(path: str | Path, pitch: float, diameter: float, inset: float):
    path = Path(path)
    radius = diameter / 2
    if path.suffix == ".npz":
        z = np.load(path)
        return z["xs"], z["ys"], z["top"].astype(float), float(z["diameter"]), float(z["inset"])
    mesh = trimesh.load(path, force="mesh")
    n = int(round(diameter / pitch))
    xs = np.linspace(-radius, radius, n)
    ys = xs.copy()
    top = np.full((n, n), np.nan)
    v = np.asarray(mesh.vertices, float)
    faces = np.asarray(mesh.faces)
    p = float(xs[1] - xs[0])
    for tri in faces:
        pts = v[tri]
        if pts[:, 2].max() < -1.5:
            continue
        x0, x1 = pts[:, 0].min(), pts[:, 0].max()
        y0, y1 = pts[:, 1].min(), pts[:, 1].max()
        i0 = max(0, int((x0 - xs[0]) / p))
        i1 = min(n - 1, int(math.ceil((x1 - xs[0]) / p)))
        j0 = max(0, int((y0 - ys[0]) / p))
        j1 = min(n - 1, int(math.ceil((y1 - ys[0]) / p)))
        if i1 < i0 or j1 < j0:
            continue
        gx = xs[i0 : i1 + 1]
        gy = ys[j0 : j1 + 1]
        p0, p1, p2 = pts
        nrm = np.cross(p1 - p0, p2 - p0)
        if abs(nrm[2]) < 1e-9:
            continue
        xx, yy = np.meshgrid(gx, gy)
        zz = p0[2] - (nrm[0] * (xx - p0[0]) + nrm[1] * (yy - p0[1])) / nrm[2]
        v0, v1 = p1[:2] - p0[:2], p2[:2] - p0[:2]
        den = v0[0] * v1[1] - v1[0] * v0[1]
        if abs(den) < 1e-12:
            continue
        qx, qy = xx - p0[0], yy - p0[1]
        u = (qx * v1[1] - qy * v1[0]) / den
        w = (v0[0] * qy - v0[1] * qx) / den
        inside = (u >= -1e-6) & (w >= -1e-6) & (u + w <= 1 + 1e-6)
        sl = top[j0 : j1 + 1, i0 : i1 + 1]
        better = inside & (np.isnan(sl) | (zz > sl))
        sl[better] = zz[better]
        top[j0 : j1 + 1, i0 : i1 + 1] = sl
    return xs, ys, top, diameter, inset


def machine_surface(xs, ys, top, inset, diameter, peak_z):
    radius = diameter / 2
    field_r = radius - inset
    X, Y = np.meshgrid(xs, ys)
    rr = X**2 + Y**2
    field = rr <= field_r**2 + 1e-9
    known = field & np.isfinite(top)
    if not known.any():
        raise ValueError("The coin face has no surface inside the inset.")
    peak = np.nanmax(top[known])
    surf = np.full(top.shape, np.nan)
    surf[known] = top[known] - peak + peak_z
    return surf, field_r


def _footprint(radius, pitch):
    k = int(math.ceil(radius / pitch))
    yy, xx = np.ogrid[-k : k + 1, -k : k + 1]
    d = np.hypot(xx, yy) * pitch
    return d, d <= radius + 1e-9


def drop_cutter(surf, kind, radius, pitch):
    filled = np.where(np.isfinite(surf), surf, -1e4)
    if kind == "flat":
        _d, fp = _footprint(radius, pitch)
        out = ndimage.maximum_filter(filled, footprint=fp, mode="constant", cval=-1e4)
    elif kind == "ball":
        d, fp = _footprint(radius, pitch)
        se = np.zeros(d.shape)
        se[fp] = -radius + np.sqrt(np.maximum(radius * radius - d[fp] ** 2, 0.0))
        out = ndimage.grey_dilation(filled, footprint=fp, structure=se, mode="constant", cval=-1e4)
    elif kind == "engraving":
        tip_r, half_deg, shank_r = radius
        d, _fp = _footprint(shank_r, pitch)
        fp = d <= shank_r + 1e-9
        h = np.zeros(d.shape)
        h[d > tip_r] = (d[d > tip_r] - tip_r) / math.tan(math.radians(half_deg))
        se = np.zeros(d.shape)
        se[fp] = -h[fp]
        out = ndimage.grey_dilation(filled, footprint=fp, structure=se, mode="constant", cval=-1e4)
    else:
        raise ValueError(kind)
    out = out.astype(float)
    out[out < -1e3] = np.nan
    return out


def cutting_radius(tool, depth):
    if tool["type"] == "engraving" and tool["included_angle_deg"] > 0:
        half = math.radians(tool["included_angle_deg"] / 2)
        return tool["tip_diameter_mm"] / 2 + depth * math.tan(half)
    if tool["type"] == "ball":
        r = tool["diameter_mm"] / 2
        d = min(depth, r)
        return math.sqrt(max(0.0, r * r - (r - d) ** 2))
    return tool["diameter_mm"] / 2


class Writer:
    def __init__(self, path: str | Path):
        self.fh = open(path, "w", newline="", encoding="utf-8")
        self.pos: dict[str, float | None] = {k: None for k in "XYZ"}
        self.minutes = 0.0
        self.cut_mm = 0.0
        self.deepest = 0.0
        self.lines = 0
        self.samples: list[tuple[float, float, float, int]] = []

    def raw(self, s: str):
        self.fh.write(s + "\r\n")
        self.lines += 1

    def move(self, g: int, feed: float | None = None, **axes):
        new = dict(self.pos)
        changed = {}
        for k, v in axes.items():
            v = round(float(v), 3)
            if self.pos[k] is None or abs(self.pos[k] - v) > 1e-4:
                changed[k] = v
            new[k] = v
        if not changed:
            return

        def delta(k):
            a, b = self.pos[k], new[k]
            return 0.0 if a is None or b is None else b - a

        dl = math.hypot(delta("X"), delta("Y"), delta("Z"))
        if g == 0:
            self.minutes += dl / 3000.0
        else:
            self.minutes += dl / max(feed or 300.0, 1.0)
            self.cut_mm += dl
            if new["Z"] is not None:
                self.deepest = min(self.deepest, new["Z"])
            if new["X"] is not None and new["Y"] is not None:
                self.samples.append((new["X"], new["Y"], new["Z"] or 0.0, g))
        words = [f"G{g}"]
        for k in "XYZ":
            if k in changed:
                words.append(f"{k}{changed[k]:.3f}")
        if g == 1 and feed is not None:
            words.append(f"F{feed:.0f}")
        self.raw(" ".join(words))
        self.pos = new

    def close(self):
        self.fh.close()


def _chord(xs, y, limit):
    if abs(y) > limit:
        return None
    half = math.sqrt(limit * limit - y * y)
    i0 = int(np.searchsorted(xs, -half, side="left"))
    i1 = int(np.searchsorted(xs, half, side="right")) - 1
    if i1 - i0 < 1:
        return None
    return i0, i1


def write_tool(w: Writer, xs, ys, zmap, tool, limit, retract, rough):
    step = tool["stepover_rough_mm"] if rough else tool["stepover_finish_mm"]
    feed = tool["feed_mm_min"]
    plunge = tool["plunge_mm_min"]
    stepdown = tool["stepdown_mm"]
    finite = zmap[np.isfinite(zmap)]
    if finite.size == 0:
        return
    zmin = float(finite.min())
    if rough:
        layers, z = [], -stepdown
        while z > zmin + 1e-6:
            layers.append(round(float(z), 3))
            z -= stepdown
        layers.append(round(zmin, 3))
    else:
        layers = [None]
    w.raw(f"; ---- {'rough' if rough else 'finish'} {tool['name']} ----")
    ys_pass = np.arange(-limit, limit + 1e-9, step)
    for layer in layers:
        direction = 1
        for y in ys_pass:
            span = _chord(xs, float(y), limit)
            if span is None:
                continue
            i0, i1 = span
            j = int(np.argmin(np.abs(ys - y)))
            xs_row = xs[i0 : i1 + 1]
            row = zmap[j, i0 : i1 + 1]
            if layer is None:
                z_row = row.copy()
            else:
                z_row = np.where(np.isfinite(row) & (row <= layer + 1e-6), layer, np.nan)
            good = np.isfinite(z_row)
            idx = np.flatnonzero(good)
            if idx.size < 2:
                continue
            if direction < 0:
                idx = idx[::-1]
            splits = np.flatnonzero(np.diff(idx) != (-1 if direction < 0 else 1)) + 1
            runs = np.split(idx, splits)
            for run in runs:
                if run.size < 2:
                    continue
                x0, z0 = float(xs_row[run[0]]), float(z_row[run[0]])
                if math.hypot(x0, float(y)) > limit + 0.05:
                    raise ValueError(f"Tool center left the inset at X{x0:.2f} Y{y:.2f}")
                w.move(0, Z=retract)
                w.move(0, X=x0, Y=float(y))
                w.move(0, Z=0.5)
                w.move(1, feed=plunge, Z=z0)
                if layer is None:
                    for k in run[1:]:
                        w.move(1, feed=feed, X=float(xs_row[k]), Z=float(z_row[k]))
                else:
                    w.move(1, feed=feed, X=float(xs_row[run[-1]]), Z=float(z_row[run[-1]]))
            direction = -direction
    w.move(0, Z=retract)


def tool_kernel(tool):
    if tool["type"] == "flat":
        return "flat", tool["diameter_mm"] / 2
    if tool["type"] == "ball":
        return "ball", tool["diameter_mm"] / 2
    half = tool["included_angle_deg"] / 2
    return "engraving", (tool["tip_diameter_mm"] / 2, half, tool["diameter_mm"] / 2)


def generate(
    height_path: str | Path,
    out: str | Path,
    rough_id: str | None,
    finish_id: str | None,
    library: str | Path,
    diameter: float = 40.0,
    inset: float = 1.5,
    peak_z: float = -0.05,
    thickness: float = 2.5,
    leave: float = 0.6,
    retract: float = 3.0,
    allowance: float = 0.10,
    proud: float = 0.02,
) -> dict[str, Any]:
    tools = load_library(library)
    xs, ys, top, file_d, _file_inset = load_height(height_path, 0.08, diameter, inset)
    diameter = diameter or file_d
    surf, field_r = machine_surface(xs, ys, top, inset, diameter, peak_z)
    floor = -(thickness - leave)
    too_deep = np.isfinite(surf) & (surf < floor)
    if too_deep.any():
        raise ValueError(
            f"Relief reaches {np.nanmin(surf):.2f} mm, past the {leave:.2f} mm floor of a {thickness:.2f} mm blank."
        )
    pitch = float(xs[1] - xs[0])
    chosen = [t for t in (rough_id, finish_id) if t]
    if not chosen:
        raise ValueError("Select at least one roughing or finishing tool.")
    for tid in chosen:
        if tid not in tools:
            raise ValueError(f"Unknown tool id: {tid}")
    collets = {tools[t]["collet_mm"] for t in chosen}
    if len(collets) > 1:
        detail = ", ".join(f"{t} ({tools[t]['collet_mm']:.3f} mm)" for t in chosen)
        raise ValueError(f"Selected tools require different collets and cannot share one file: {detail}")

    w = Writer(out)
    w.raw(";@MKR|BEGIN")
    w.raw(";@MKR|MACHINE|id=C1|name=Carvera")
    w.raw(f";@MKR|STOCK|id=cylinder|diameter={diameter:.1f}|thickness={thickness:.2f}")
    w.raw(";@MKR|UNIT|value=mm")
    for n, tid in enumerate(chosen, 1):
        t = tools[tid]
        w.raw(
            f";@MKR|TOOL|number={t['slot'] or n}|name={t['name']}|type={t['type']}|"
            f"diameter={t['diameter_mm']}|tipdiameter={t['tip_diameter_mm']}|"
            f"flutelength={t['flute_length_mm']}|halfAngle={t['included_angle_deg'] / 2}"
        )
        w.raw(f";@MKR|TOOLPATH|number={n}|tool_number={t['slot'] or n}|name={t['name']}")
    w.raw(";@MKR|END")
    w.raw("")
    w.raw("G90 G21")
    w.raw(f"; {diameter:.1f} mm coin blank, thickness {thickness:.2f} mm")
    w.raw("; Origin: center of the top face. Z=0 is the top of the blank.")
    w.raw(f"; Inset {inset:.2f} mm, field radius {field_r:.2f} mm. Peak Z={peak_z:.2f}, field Z={np.nanmin(surf):.2f}.")
    w.raw("; Hold the blank flat. Do not run on the 4th-axis rotary.")

    for tid, rough in ((rough_id, True), (finish_id, False)):
        if not tid:
            continue
        t = tools[tid]
        kind, radius = tool_kernel(t)
        target = surf + (allowance if rough else proud)
        zmap = drop_cutter(np.where(np.isfinite(surf), target, np.nan), kind, radius, pitch)
        reach = cutting_radius(t, abs(float(np.nanmin(surf))))
        limit = field_r - reach
        if limit < 2:
            raise ValueError(f"{t['name']} is too wide for a {inset:.2f} mm inset on a {diameter:.1f} mm blank.")
        X, Y = np.meshgrid(xs, ys)
        zmap = np.where(X**2 + Y**2 <= limit**2 + 1e-9, zmap, np.nan)
        slot = t["slot"] or (1 if rough else 2)
        w.raw(f";@MKR|TOOLPATH_START|toolpath_number={1 if rough else 2}")
        w.raw(f"; T{slot} {t['name']}  S{t['rpm']:.0f} F{t['feed_mm_min']:.0f}  collet {t['collet_mm']:.3f} mm")
        w.raw(f"T{slot} M6")
        w.raw(f"S{t['rpm']:.0f} M3")
        w.raw("G4 P2")
        w.move(0, Z=retract)
        write_tool(w, xs, ys, zmap, t, limit, retract, rough)
        w.raw("M5")
    w.move(0, Z=retract)
    w.raw("G28")
    w.raw("M02")
    w.close()

    samples = np.asarray(w.samples) if w.samples else np.zeros((0, 4))
    bad = 0
    deepest_r = 0.0
    if len(samples):
        r = np.hypot(samples[:, 0], samples[:, 1])
        bad = int((r > field_r + 0.02).sum())
        deepest_r = float(r.max())
    if bad:
        raise ValueError(f"{bad} feed samples exceeded the inset radius ({field_r:.2f} mm).")

    used_tools = [tools[tid] for tid in chosen]
    checklist = build_tool_checklist(
        used_tools,
        stock_desc=f"{diameter:g} mm diameter x {thickness:g} mm round blank",
        origin_desc="Center of blank top face (X=0, Y=0, Z=0 on top face)",
        fixture_desc="Flat vise / double-sided tape on spoilboard (do NOT use rotary)",
    )
    return {
        "nc_path": str(out),
        "lines": w.lines,
        "cut_meters": round(w.cut_mm / 1000.0, 2),
        "estimated_sec": int(round(w.minutes * 60)),
        "deepest_z_mm": round(float(w.deepest), 3),
        "farthest_center_mm": round(deepest_r, 3),
        "field_radius_mm": round(float(field_r), 3),
        "inset_ok": bad == 0,
        "checklist": checklist,
    }


def build_coin_job(
    svg_path: str | Path,
    params: dict[str, Any],
    out_dir: str | Path,
    library_path: str | Path,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """End-to-end SVG -> relief heightfield/STL/preview -> Carvera .nc G-code."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = Path(svg_path).stem
    strategy = str(params.get("strategy", "dome"))
    diameter = float(params.get("diameter", 40.0))
    inset = float(params.get("inset", 1.5))
    height = float(params.get("height", 0.30))
    pitch = float(params.get("pitch", 0.08))
    thickness = float(params.get("thickness", 2.5))
    leave = float(params.get("leave", 0.6))
    peak_z = float(params.get("peak_z", -0.05))
    angle_deg = float(params.get("angle_deg", 45.0))
    bevel = float(params.get("bevel", 0.6))
    steps = int(params.get("steps", 5))
    plateau_radius = float(params.get("plateau_radius", 0.0))
    rough_id = params.get("rough_tool") or None
    finish_id = params.get("finish_tool") or None

    log(f"Building {strategy} coin relief ({diameter:g} mm, inset {inset:g} mm, height {height:g} mm)...")
    built = coin_relief.build(
        svg_path,
        strategy=strategy,
        diameter=diameter,
        inset=inset,
        height=height,
        pitch=pitch,
        angle_deg=angle_deg,
        bevel=bevel,
        steps=steps,
        plateau_radius=plateau_radius,
    )
    stl_path = out / f"{stem}_{strategy}.stl"
    npz_path = out / f"{stem}_{strategy}.npz"
    preview_path = out / f"{stem}_{strategy}_preview.png"
    nc_path = out / f"{stem}_{strategy}.nc"

    built["mesh"].export(stl_path)
    np.savez(
        npz_path,
        xs=built["xs"],
        ys=built["ys"],
        top=built["top"],
        relief=built["relief"],
        diameter=built["diameter"],
        inset=built["inset"],
        height=built["height"],
        strategy=strategy,
    )
    coin_relief.save_preview(built, preview_path)
    log(f"Saved relief STL ({stl_path.name}) and preview ({preview_path.name}). Generating toolpaths...")

    cam_stats = generate(
        npz_path,
        nc_path,
        rough_id=rough_id,
        finish_id=finish_id,
        library=library_path,
        diameter=diameter,
        inset=inset,
        peak_z=peak_z,
        thickness=thickness,
        leave=leave,
    )
    log(
        f"Generated {nc_path.name}: {cam_stats['lines']} lines, "
        f"{cam_stats['cut_meters']:.2f} m cut, ~{cam_stats['estimated_sec'] / 60:.1f} min."
    )
    sim_summary = {
        "status": "pass" if cam_stats["inset_ok"] else "fail",
        "kind": "coin_2d5",
        "deepest_z_mm": cam_stats["deepest_z_mm"],
        "farthest_center_mm": cam_stats["farthest_center_mm"],
        "field_radius_mm": cam_stats["field_radius_mm"],
        "cut_meters": cam_stats["cut_meters"],
        "lines": cam_stats["lines"],
        "watertight": bool(built["mesh"].is_watertight),
        "relief_max_mm": round(float(built["relief"].max()), 3),
    }
    return {
        "nc_path": str(nc_path),
        "estimated_sec": cam_stats["estimated_sec"],
        "checklist": cam_stats["checklist"],
        "sim_summary": sim_summary,
        "artifacts": {
            "preview_png": str(preview_path),
            "stl": str(stl_path),
            "heightfield_npz": str(npz_path),
            "nc": str(nc_path),
        },
    }
