"""Parameterized 4th-axis rotary CAM generator for the Makera Carvera.

Convention matches MakeraStudio rotary jobs: X along the stock (X=0 at chuck end),
Z = radial distance from rotary axis, Y=0 on axis, A in degrees.
Automatically separates operations that require different spindle collets
(for example, a 4 mm ball nose vs 3.175 mm flat/engraving bits).
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
import trimesh
from scipy import ndimage

from portal.cam.tool_library import build_tool_checklist, load_library, mkr_tool_string
from portal.cam.verify_stl import verify_stl

RAPID = 3000.0


class NcWriter:
    def __init__(self, path: Path, hdr: str):
        self.fh = open(path, "w", newline="", encoding="utf-8")
        self.fh.write(hdr)
        self.pos: dict[str, float | None] = {k: None for k in "XYZA"}
        self.g: int | None = None
        self.feed: float | None = None
        self.minutes = 0.0
        self.cut_mm = 0.0
        self.lines = hdr.count("\n")

    def close(self):
        self.fh.close()

    def raw(self, s: str):
        self.fh.write(s + "\r\n")
        self.lines += 1

    def move(self, g: int, feed: float | None = None, **axes):
        new = dict(self.pos)
        changed = {}
        for k, v in axes.items():
            v = round(float(v), 3)
            if self.pos[k] is None or abs(v - self.pos[k]) > 1e-4:
                changed[k] = v
            new[k] = v
        if not changed:
            return

        def delta(k):
            a, b = self.pos[k], new[k]
            return 0.0 if a is None or b is None else b - a

        dl = math.hypot(delta("X"), delta("Y"), delta("Z"))
        da = abs(delta("A"))
        if g == 0:
            self.minutes += max(dl / RAPID, da / 3600.0)
        else:
            f = feed or self.feed or 300.0
            self.minutes += (dl / f) if dl > 1e-6 else (da / max(f, 1.0))
            self.cut_mm += dl
            self.feed = f
        words = [f"G{g}"]
        for k in "XYZA":
            if k in changed:
                words.append(f"{k}{changed[k]:.3f}")
        if g == 1 and feed is not None:
            words.append(f"F{feed:.0f}")
        self.raw(" ".join(words))
        self.pos = new
        self.g = g


def make_header(tool_number: int, tool_mkr: str, title: str, stock: tuple[float, float, float]) -> str:
    return (
        ";@MKR|BEGIN\r\n"
        ";@MKR|SCHEMA|v=1.0.0\r\n"
        ";@MKR|MACHINE|id=C1|name=Carvera\r\n"
        ";@MKR|MATERIAL|id=|name3=metal|name1=Metal|name2=Aluminum|uuid1=aluminum\r\n"
        f";@MKR|STOCK|id=cuboid|length={stock[0]:.0f}|width={stock[1]:.0f}|height={stock[2]:.0f}|diameter={stock[1]:.0f}\r\n"
        f";@MKR|ORIGIN|id=11|type_name=leftCenter|x={-stock[0] / 2:.0f}|y=0|z=0\r\n"
        ";@MKR|CAM|id=rotary_cam|name=rotary_cam|v=2\r\n"
        ";@MKR|UNIT|value=mm\r\n"
        ";@MKR|MAXFEEDRATE|value=3000\r\n"
        f";@MKR|TOOL|number={tool_number}|{tool_mkr}\r\n"
        ";@MKR|TIME|seconds=0\r\n"
        f";@MKR|TOOLPATH|number=1|tool_number={tool_number}|name={title}\r\n"
        ";@MKR|END\r\n"
        "\r\n"
        "G90 G21\r\n"
        ";@MKR|TOOLPATH_START|toolpath_number=1\r\n"
        "\r\n"
    )


def _load_cloud(stl_path: Path, base_x: float, rough_allow: float, log: Callable[[str], None]):
    mesh = trimesh.load(stl_path, force="mesh")
    v = np.asarray(mesh.vertices, dtype=np.float64)
    # Seat Z=0 if mesh base is offset
    z_shift = float(v[:, 2].min())
    if abs(z_shift) > 1e-4:
        v = v.copy()
        v[:, 2] -= z_shift
    n = np.array(mesh.vertex_normals, dtype=np.float64, copy=True)
    n /= np.linalg.norm(n, axis=1, keepdims=True).clip(1e-9)
    r = np.hypot(v[:, 0], v[:, 1])
    outer = r > np.quantile(r, 0.995)
    if np.median(np.sum(n[outer, :2] * v[outer, :2], axis=1)) < 0:
        n = -n
        log("Vertex normals were inward; flipped outward.")
    off = v + n * rough_allow

    def pack(p):
        return np.column_stack([p[:, 2] + base_x, p[:, 1], p[:, 0]])

    log(f"Loaded {stl_path.name}: {len(mesh.faces)} tris, R {r.min():.2f}-{r.max():.2f} mm, H {v[:, 2].max():.2f} mm")
    return pack(v), pack(off)


def _bin(x, ys, zs, ang, xs, yts):
    c, s = math.cos(ang), math.sin(ang)
    yt = ys * c - zs * s
    zt = ys * s + zs * c
    dx = xs[1] - xs[0]
    dy = yts[1] - yts[0]
    ix = np.floor((x - xs[0]) / dx + 0.5).astype(np.int32)
    iy = np.floor((yt - yts[0]) / dy + 0.5).astype(np.int32)
    ok = (ix >= 0) & (ix < len(xs)) & (iy >= 0) & (iy < len(yts))
    ix, iy, zt = ix[ok], iy[ok], zt[ok]
    flat = ix * len(yts) + iy
    order = np.argsort(flat, kind="mergesort")
    flat, zt = flat[order], zt[order]
    uniq, start = np.unique(flat, return_index=True)
    img = np.full(len(xs) * len(yts), -1e4)
    img[uniq] = np.maximum.reduceat(zt, start)
    return img.reshape(len(xs), len(yts))


def _footprint(radius, pitch):
    r = int(math.ceil(radius / pitch))
    yy, xx = np.ogrid[-r : r + 1, -r : r + 1]
    d = np.hypot(xx, yy) * pitch
    return d, d <= radius + 1e-9


def _dilate(img, kind, radius, pitch):
    if kind == "flat":
        _d, fp = _footprint(radius, pitch)
        return ndimage.maximum_filter(img, footprint=fp, mode="constant", cval=-1e4)
    if kind == "ball":
        d, fp = _footprint(radius, pitch)
        se = np.zeros(d.shape)
        se[fp] = -radius + np.sqrt(np.maximum(radius * radius - d[fp] ** 2, 0.0))
    elif kind == "cone":
        tip_r, half_deg, shank_r = radius
        d, _fp = _footprint(shank_r, pitch)
        fp = d <= shank_r + 1e-9
        h = np.zeros(d.shape)
        h[d > tip_r] = (d[d > tip_r] - tip_r) / math.tan(math.radians(half_deg))
        se = np.zeros(d.shape)
        se[fp] = -h[fp]
    else:
        raise ValueError(kind)
    return ndimage.grey_dilation(img, footprint=fp, structure=se, mode="constant", cval=-1e4)


def _holder(img, yts, pitch, radius, height):
    acc = np.full(img.shape[0], -1e4)
    for iy, yt in enumerate(yts):
        if abs(yt) >= radius:
            continue
        w = int(math.floor(math.sqrt(radius * radius - yt * yt) / pitch))
        row = img[:, iy]
        m = row if w <= 0 else ndimage.maximum_filter1d(row, size=2 * w + 1, mode="constant", cval=-1e4)
        np.maximum(acc, m - height, out=acc)
    return acc


def _near(a):
    return np.where(a > -100.0, np.maximum(a, 0.0), a)


def _mask_x(xs, zrow, lo, hi):
    return (xs >= lo) & (xs <= hi) & (zrow < 40.0) & (zrow > -100.0)


def _intervals(mask):
    m = np.r_[False, mask, False]
    d = np.diff(m.astype(np.int8))
    starts = np.flatnonzero(d == 1)
    ends = np.flatnonzero(d == -1) - 1
    return list(zip(starts, ends))


def _gouge_min(z_cmd, contact, influence) -> float:
    err = []
    for ia in range(z_cmd.shape[0]):
        m = influence[ia]
        if not m.any():
            continue
        err.append(z_cmd[ia, m] - contact[ia, m])
    if not err:
        return 0.0
    gap = np.concatenate(err)
    return round(float(gap.min()), 4)


def build_rotary_job(
    stl_path: str | Path,
    params: dict[str, Any],
    out_dir: str | Path,
    library_path: str | Path,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Generate rotary 4th-axis .nc operation files from an STL and tool library."""
    t0 = time.time()
    stl = Path(stl_path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = stl.stem

    stock_len = float(params.get("stock_length", 100.0))
    stock_w = float(params.get("stock_width", 35.0))
    stock_h = float(params.get("stock_height", stock_w))
    stock = (stock_len, stock_w, stock_h)
    base_x = float(params.get("base_x", 19.5))
    x_min = float(params.get("x_min", 15.5))
    x_max = float(params.get("x_max", min(stock_len - 11.5, 88.5)))
    pitch = float(params.get("pitch", 0.20))
    angle_step = float(params.get("angle_step", 2.0))
    rough_allow = float(params.get("rough_allowance", 0.30))
    finish_proud = float(params.get("finish_proud", 0.04))
    relief_r = float(params.get("relief_radius", max(10.0, stock_w / 2.0 - 2.5)))
    holder_r = float(params.get("holder_r", 8.0))
    holder_l = float(params.get("holder_l", 16.0))
    square_stock = bool(params.get("square_stock", True))

    rough_id = params.get("rough_tool", "flat_25") or None
    ball_id = params.get("ball_tool", "ball_4_metal") or None
    engrave_id = params.get("engrave_tool", "eng_05_30") or None

    tools = load_library(library_path)
    for tid in (rough_id, ball_id, engrave_id):
        if tid and tid not in tools:
            raise ValueError(f"Unknown tool id: {tid}")
    if not any((rough_id, ball_id, engrave_id)):
        raise ValueError("Select at least one rotary operation (rough, ball, or engrave).")

    preview_path = out / f"{stem}_qa_preview.png"
    audit = verify_stl(stl, max_diameter_mm=stock_w, max_height_mm=stock_len - base_x, preview_path=preview_path)
    log(f"STL audit: watertight={audit['watertight']}, shells={audit['shells']}, "
        f"D={audit['max_diameter_mm']:.2f} mm, H={audit['height_mm']:.2f} mm")

    raw, offset = _load_cloud(stl, base_x, rough_allow, log)
    square_half = max(stock_w, stock_h) / 2.0
    corner_r = square_half * math.sqrt(2.0) if square_stock else square_half
    retract = round(corner_r + 2.25, 2)
    phase0_floor = round(square_half + 0.30, 2)

    xs = np.round(np.arange(x_min, x_max + 1e-9, pitch), 3)
    yts = np.round(np.arange(-max(9.0, holder_r + 1.0), max(9.0, holder_r + 1.0) + 1e-9, pitch), 3)
    angles = np.round(np.arange(0.0, 360.0, angle_step), 3)
    nA, nX = len(angles), len(xs)
    iy0 = int(np.argmin(np.abs(yts)))

    flat_r = (tools[rough_id]["diameter_mm"] / 2.0) if rough_id else 1.5875
    ball_r = (tools[ball_id]["diameter_mm"] / 2.0) if ball_id else 2.0
    if engrave_id:
        et = tools[engrave_id]
        cone_spec = (et["tip_diameter_mm"] / 2.0, max(et["included_angle_deg"] / 2.0, 1.0), et["diameter_mm"] / 2.0)
    else:
        cone_spec = (0.25, 15.0, 1.5875)

    log(f"Computing rotary drop-cutter maps ({nX} x {nA} angles, pitch {pitch} mm)...")
    contact = np.full((nA, nX), -1e4)
    rough_arr = np.full((nA, nX), -1e4)
    ball_arr = np.full((nA, nX), -1e4)
    cone_arr = np.full((nA, nX), -1e4)
    holder_arr = np.full((nA, nX), -1e4)
    x, ys, zs = raw[:, 0], raw[:, 1], raw[:, 2]
    xo, yso, zso = offset[:, 0], offset[:, 1], offset[:, 2]
    for i, a in enumerate(angles):
        ang = math.radians(a)
        img = _bin(x, ys, zs, ang, xs, yts)
        contact[i] = _near(_dilate(img, "flat", flat_r, pitch)[:, iy0])
        if ball_id:
            ball_arr[i] = _near(_dilate(img, "ball", ball_r, pitch)[:, iy0])
        if engrave_id:
            cone_arr[i] = _near(_dilate(img, "cone", cone_spec, pitch)[:, iy0])
            holder_arr[i] = _holder(img, yts, pitch, holder_r, holder_l)
        if rough_id:
            img_o = _bin(xo, yso, zso, ang, xs, yts)
            off_d = _near(_dilate(img_o, "flat", flat_r, pitch)[:, iy0])
            rough_arr[i] = np.maximum(contact[i] + rough_allow, off_d)
        if i and i % 45 == 0:
            log(f"  maps {i}/{nA} ({time.time() - t0:.0f}s)")

    window = (xs >= x_min) & (xs <= x_max)
    for arr in (contact, rough_arr, ball_arr, cone_arr, holder_arr):
        arr[:, ~window] = -1e4
    influence = contact > -100.0

    operations: list[dict[str, Any]] = []
    stock_desc = f"{stock_len:g} x {stock_w:g} x {stock_h:g} mm ({'square bar' if square_stock else 'round bar'})"
    origin_desc = f"4th-axis rotary left center (X=0 chuck end, model base at X={base_x:g} mm, Y=0 on axis)"
    fixture_desc = "Carvera 4th-axis rotary chuck + tailstock"

    prev_collet: float | None = None

    if rough_id:
        t = tools[rough_id]
        slot = t["slot"] or 1
        rough_angles = angles[::3]
        rough_map = rough_arr[::3].copy()
        rough_map[rough_map < -100.0] = relief_r
        rough_map[:, ~window] = 80.0
        nc_path = out / f"{stem}_T{slot}_rough.nc"
        w = NcWriter(nc_path, make_header(slot, mkr_tool_string(t), f"[T{slot}]Rotary rough", stock))
        for line in (
            f"; Rotary roughing: {t['name']} (collet {t['collet_mm']:g} mm)",
            f"T{slot} M6",
            "G92.4 A0 R0",
            f"S{t['rpm']:.0f} M3",
            "G4 P2",
        ):
            w.raw(line)
        w.move(0, Z=retract)

        stepdown = max(0.05, float(t["stepdown_mm"] or 0.20))
        stepover = max(0.2, float(t["stepover_rough_mm"] or 1.40))
        feed = float(t["feed_mm_min"] or 400.0)
        plunge = float(t["plunge_mm_min"] or 100.0)

        if square_stock:
            for ai, A in enumerate((45.0, 135.0, 225.0, 315.0)):
                w.raw(f"; ---- corner {ai + 1}/4  A{A:.0f} ----")
                w.move(0, Z=retract)
                w.move(0, A=A, Y=0, X=x_min)
                z = round(corner_r - 0.15, 2)
                while z >= phase0_floor - 1e-9:
                    half = corner_r - z
                    if half < 0.05:
                        z = round(z - stepdown, 2)
                        continue
                    ys_pass = np.arange(-half, half + 1e-9, stepover)
                    if ys_pass.size == 0 or abs(ys_pass[-1] - half) > 0.3:
                        ys_pass = np.r_[ys_pass, half]
                    direction = 1
                    w.move(0, Z=retract)
                    w.move(0, X=x_min, Y=float(ys_pass[0]))
                    w.move(0, Z=min(retract, corner_r - abs(ys_pass[0]) + 0.50))
                    w.move(1, feed=plunge, Z=z)
                    for y in ys_pass:
                        x_to = x_max if direction == 1 else x_min
                        if abs(y - (w.pos["Y"] or 0.0)) > 1e-4:
                            w.move(1, feed=min(feed * 1.25, 500.0), Y=float(y))
                        w.move(1, feed=min(feed * 1.25, 500.0), X=x_to)
                        direction = -direction
                    z = round(z - stepdown, 2)
            w.move(0, Z=retract)
            w.move(0, Y=0)

        w.raw("; ---- rotary roughing, tool on axis ----")
        valid_r = rough_map[rough_map < 40.0]
        zmin = float(valid_r.min()) if valid_r.size else relief_r
        layers = np.round(np.arange(square_half + 0.10, zmin + stepdown, -stepdown), 2)
        for ia, A in enumerate(rough_angles):
            row = rough_map[ia]
            w.move(0, Z=retract)
            w.move(0, A=float(A), Y=0)
            for layer in layers:
                spans = _intervals(_mask_x(xs, row, x_min, x_max) & (layer >= row))
                for s_i, e_i in spans:
                    if xs[e_i] - xs[s_i] < 0.4:
                        continue
                    w.move(0, Z=retract)
                    w.move(0, X=float(xs[s_i]))
                    w.move(0, Z=float(layer + 0.40))
                    w.move(1, feed=plunge, Z=float(layer))
                    w.move(1, feed=feed, X=float(xs[e_i]))
            for s_i, e_i in _intervals(_mask_x(xs, row, x_min, x_max)):
                w.move(0, Z=retract)
                w.move(0, X=float(xs[s_i]))
                w.move(0, Z=float(min(retract, row[s_i] + 0.50)))
                w.move(1, feed=plunge, Z=float(row[s_i]))
                for i in range(s_i + 1, e_i + 1):
                    w.move(1, feed=feed, X=float(xs[i]), Z=float(row[i]))
        w.move(0, Z=retract)
        w.move(0, Y=0)
        w.raw("M5")
        w.raw("G28")
        w.raw("M02")
        w.close()
        gouge = _gouge_min(rough_map, contact[::3], rough_map < 40.0)
        warnings = list(audit["issues"])
        if prev_collet is not None and abs(t["collet_mm"] - prev_collet) > 0.01:
            warnings.insert(0, f"COLLET CHANGE REQUIRED: swap from {prev_collet:g} mm to {t['collet_mm']:g} mm collet.")
        prev_collet = t["collet_mm"]
        operations.append(
            {
                "op": "rough",
                "title_suffix": f"T{slot} Rough ({t['collet_mm']:g} mm collet)",
                "nc_path": str(nc_path),
                "lines": w.lines,
                "cut_meters": round(w.cut_mm / 1000.0, 2),
                "estimated_sec": int(round(w.minutes * 60)),
                "collet_mm": t["collet_mm"],
                "min_clearance_mm": gouge,
                "checklist": build_tool_checklist(
                    [t], stock_desc=stock_desc, origin_desc=origin_desc, fixture_desc=fixture_desc, warnings=warnings
                ),
            }
        )
        log(f"Wrote {nc_path.name}: {w.lines} lines, ~{w.minutes:.0f} min, min clearance {gouge:.3f} mm")

    def _write_finish(op_name: str, tid: str, rows_tuple: tuple[np.ndarray, ...], contact_ref: np.ndarray, extra_warn: list[str]):
        nonlocal prev_collet
        t = tools[tid]
        slot = t["slot"] or (2 if op_name == "ball" else 3)
        nc_path = out / f"{stem}_T{slot}_{op_name}.nc"
        w = NcWriter(nc_path, make_header(slot, mkr_tool_string(t), f"[T{slot}]Rotary {op_name}", stock))
        w.raw(f"; Rotary {op_name}: {t['name']} (collet {t['collet_mm']:g} mm)")
        w.raw(f"T{slot} M6")
        w.raw("G92.4 A0 R0")
        w.raw(f"S{t['rpm']:.0f} M3")
        w.raw("G4 P2")
        w.move(0, Z=retract)
        w.move(0, Y=0)
        feed = float(t["feed_mm_min"] or 300.0)
        plunge = float(t["plunge_mm_min"] or 80.0)
        for ia, A in enumerate(angles):
            spans = _intervals(influence[ia])
            if not spans:
                continue
            w.move(0, Z=retract)
            w.move(0, A=float(A))
            for zrow_all in rows_tuple:
                z = zrow_all[ia]
                for s_i, e_i in spans:
                    if xs[e_i] - xs[s_i] < 0.3:
                        continue
                    w.move(0, Z=retract)
                    w.move(0, X=float(xs[s_i]))
                    w.move(0, Z=float(min(retract, z[s_i] + 0.80)))
                    w.move(1, feed=plunge, Z=float(z[s_i]))
                    for i in range(s_i + 1, e_i + 1):
                        w.move(1, feed=feed, X=float(xs[i]), Z=float(z[i]))
        w.move(0, Z=retract)
        w.move(0, Y=0)
        w.raw("M5")
        w.raw("G28")
        w.raw("M02")
        w.close()
        gouge = _gouge_min(rows_tuple[-1], contact_ref, influence)
        warnings = list(extra_warn) + list(audit["issues"])
        if prev_collet is not None and abs(t["collet_mm"] - prev_collet) > 0.01:
            warnings.insert(0, f"COLLET CHANGE REQUIRED: swap from {prev_collet:g} mm to {t['collet_mm']:g} mm collet before running.")
        prev_collet = t["collet_mm"]
        operations.append(
            {
                "op": op_name,
                "title_suffix": f"T{slot} {op_name.title()} ({t['collet_mm']:g} mm collet)",
                "nc_path": str(nc_path),
                "lines": w.lines,
                "cut_meters": round(w.cut_mm / 1000.0, 2),
                "estimated_sec": int(round(w.minutes * 60)),
                "collet_mm": t["collet_mm"],
                "min_clearance_mm": gouge,
                "checklist": build_tool_checklist(
                    [t], stock_desc=stock_desc, origin_desc=origin_desc, fixture_desc=fixture_desc, warnings=warnings
                ),
            }
        )
        log(f"Wrote {nc_path.name}: {w.lines} lines, ~{w.minutes:.0f} min, min clearance {gouge:.3f} mm")

    if ball_id:
        ball_z = np.where(influence, ball_arr + finish_proud, 80.0)
        _write_finish("ball", ball_id, (ball_z,), ball_arr, [])

    lifted_pct = 0.0
    if engrave_id:
        z_hi = np.where(influence, np.maximum(cone_arr + 0.16, holder_arr), 80.0)
        z_lo = np.where(influence, np.maximum(cone_arr + finish_proud, holder_arr), 80.0)
        lifted = influence & (holder_arr > cone_arr + 0.20)
        lifted_pct = round(float(lifted.sum() / max(int(influence.sum()), 1) * 100.0), 1)
        extra = [f"Engraving pass lifted >0.20 mm on {lifted_pct:.1f}% of surface for {holder_r * 2:g} mm collet clearance ({holder_l:g} mm stickout)."]
        _write_finish("engrave", engrave_id, (z_hi, z_lo), cone_arr, extra)

    status = "pass" if audit["pass"] else "warn"
    sim_summary = {
        "status": status,
        "kind": "rotary_4axis",
        "stl_audit": audit,
        "operations_count": len(operations),
        "engraving_lifted_pct": lifted_pct,
        "collet_changes_required": len({op["collet_mm"] for op in operations}) > 1,
    }
    log(f"Rotary CAM complete in {time.time() - t0:.0f}s ({len(operations)} operation file(s)).")
    return {
        "operations": operations,
        "audit": audit,
        "sim_summary": sim_summary,
        "artifacts": {
            "preview_png": str(preview_path),
            "stl": str(stl),
        },
    }
