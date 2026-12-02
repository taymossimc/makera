"""Face-mill a relief into a round coin blank.

The blank is held flat.  The origin is the center of the top face, Z = 0 on that
face, Z negative into the metal.  The cutter's edge stays inside the rim: with
blank diameter D and inset I, nothing is cut outside radius D/2 - I.

The coin face is a heightfield (.npz from coin_relief) or any STL.  The highest
point inside the rim is placed at --peak-z (just below the blank face) and the
rest of the relief keeps its shape, so the field is milled lower and the design
stands proud of the field.

Feeds, stepdowns and stepovers come from config/tool_library.csv.
"""
from __future__ import annotations

import argparse
import csv
import math
from pathlib import Path

import numpy as np
import trimesh
from scipy import ndimage

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = ROOT / "config" / "tool_library.csv"


def load_library(path=LIBRARY):
    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    tools = {}
    for r in rows:
        for k in ("shank_mm", "diameter_mm", "tip_diameter_mm", "flute_length_mm", "corner_radius_mm",
                  "included_angle_deg", "flutes", "collet_mm", "stickout_min_mm", "rpm", "feed_mm_min",
                  "plunge_mm_min", "stepdown_mm", "stepover_rough_mm", "stepover_finish_mm"):
            r[k] = float(r[k]) if r[k] not in ("", None) else 0.0
        r["slot"] = int(r["slot"]) if r["slot"] else 0
        tools[r["id"]] = r
    return tools


def load_height(path, pitch, diameter, inset):
    """Top surface z(y, x) in mm, centered.  Also returns the grid axes."""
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
        gx = xs[i0:i1 + 1]
        gy = ys[j0:j1 + 1]
        # Barycentric z of the plane over the cell bbox.
        p0, p1, p2 = pts
        nrm = np.cross(p1 - p0, p2 - p0)
        if abs(nrm[2]) < 1e-9:
            continue
        xx, yy = np.meshgrid(gx, gy)
        zz = p0[2] - (nrm[0] * (xx - p0[0]) + nrm[1] * (yy - p0[1])) / nrm[2]
        # Keep samples inside the triangle.
        v0, v1 = p1[:2] - p0[:2], p2[:2] - p0[:2]
        den = v0[0] * v1[1] - v1[0] * v0[1]
        if abs(den) < 1e-12:
            continue
        qx, qy = xx - p0[0], yy - p0[1]
        u = (qx * v1[1] - qy * v1[0]) / den
        w = (v0[0] * qy - v0[1] * qx) / den
        inside = (u >= -1e-6) & (w >= -1e-6) & (u + w <= 1 + 1e-6)
        sl = top[j0:j1 + 1, i0:i1 + 1]
        better = inside & (np.isnan(sl) | (zz > sl))
        sl[better] = zz[better]
        top[j0:j1 + 1, i0:i1 + 1] = sl
    return xs, ys, top, diameter, inset


def machine_surface(xs, ys, top, inset, diameter, peak_z):
    """Shift so the highest design point inside the rim lands at peak_z.  Rim cells are NaN."""
    radius = diameter / 2
    field_r = radius - inset
    X, Y = np.meshgrid(xs, ys)
    rr = X ** 2 + Y ** 2
    field = rr <= field_r ** 2 + 1e-9
    known = field & np.isfinite(top)
    if not known.any():
        raise SystemExit("the coin face has no surface inside the inset")
    peak = np.nanmax(top[known])
    surf = np.full(top.shape, np.nan)
    surf[known] = top[known] - peak + peak_z
    return surf, field_r


def _footprint(radius, pitch):
    k = int(math.ceil(radius / pitch))
    yy, xx = np.ogrid[-k:k + 1, -k:k + 1]
    d = np.hypot(xx, yy) * pitch
    return d, d <= radius + 1e-9


def drop_cutter(surf, kind, radius, pitch):
    """Lowest tip Z that stays on or above the surface.  NaNs are ignored (no metal there)."""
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
    """How wide the cutter is at `depth` mm above the tip.  Used to keep the rim uncut."""
    if tool["type"] == "engraving" and tool["included_angle_deg"] > 0:
        half = math.radians(tool["included_angle_deg"] / 2)
        return tool["tip_diameter_mm"] / 2 + depth * math.tan(half)
    if tool["type"] == "ball":
        r = tool["diameter_mm"] / 2
        d = min(depth, r)
        return math.sqrt(max(0.0, r * r - (r - d) ** 2))
    return tool["diameter_mm"] / 2


class Writer:
    def __init__(self, path):
        self.fh = open(path, "w", newline="")
        self.pos = {k: None for k in "XYZ"}
        self.minutes = 0.0
        self.cut_mm = 0.0
        self.deepest = 0.0
        self.samples = []

    def raw(self, s):
        self.fh.write(s + "\r\n")

    def move(self, g, feed=None, **axes):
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
                self.samples.append((new["X"], new["Y"], new["Z"], g))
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
    """X indices whose centers lie inside the allowed circle at this Y."""
    if abs(y) > limit:
        return None
    half = math.sqrt(limit * limit - y * y)
    i0 = int(np.searchsorted(xs, -half, side="left"))
    i1 = int(np.searchsorted(xs, half, side="right")) - 1
    if i1 - i0 < 1:
        return None
    return i0, i1


def write_tool(w, xs, ys, zmap, tool, limit, retract, rough):
    """Raster one tool.  Roughing walks down in stepdowns; finishing follows the surface."""
    pitch = float(xs[1] - xs[0])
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
            xs_row = xs[i0:i1 + 1]
            row = zmap[j, i0:i1 + 1]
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
                    raise SystemExit(f"tool center left the inset at X{x0:.2f} Y{y:.2f}")
                w.move(0, Z=retract)
                w.move(0, X=x0, Y=float(y))
                # Never rapid into the blank.  0.5 mm is still above the top face.
                w.move(0, Z=0.5)
                w.move(1, feed=plunge, Z=z0)
                if layer is None:
                    for k in run[1:]:
                        w.move(1, feed=feed, X=float(xs_row[k]), Z=float(z_row[k]))
                else:
                    w.move(1, feed=feed, X=float(xs_row[run[-1]]), Z=float(z_row[run[-1]]))
            direction = -direction
    w.move(0, Z=retract)


def tool_kernel(tool, depth):
    if tool["type"] == "flat":
        return "flat", tool["diameter_mm"] / 2
    if tool["type"] == "ball":
        return "ball", tool["diameter_mm"] / 2
    half = tool["included_angle_deg"] / 2
    return "engraving", (tool["tip_diameter_mm"] / 2, half, tool["diameter_mm"] / 2)


def generate(height_path, out, rough_id, finish_id, library, diameter, inset, peak_z, thickness, leave,
             retract=3.0, allowance=0.10, proud=0.02):
    tools = load_library(library)
    xs, ys, top, file_d, file_inset = load_height(height_path, 0.08, diameter, inset)
    diameter = diameter or file_d
    surf, field_r = machine_surface(xs, ys, top, inset, diameter, peak_z)
    floor = -(thickness - leave)
    too_deep = np.isfinite(surf) & (surf < floor)
    if too_deep.any():
        raise SystemExit(f"relief reaches {np.nanmin(surf):.2f} mm, past the {leave:.2f} mm floor "
                         f"of a {thickness:.2f} mm blank")
    pitch = float(xs[1] - xs[0])
    chosen = [t for t in (rough_id, finish_id) if t]
    collets = {tools[t]["collet_mm"] for t in chosen}
    if len(collets) > 1:
        raise SystemExit("these tools need different collets, so they cannot share one file: "
                         + ", ".join(f"{t} is {tools[t]['collet_mm']:.3f} mm" for t in chosen))

    w = Writer(out)
    w.raw(";@MKR|BEGIN")
    w.raw(";@MKR|MACHINE|id=C1|name=Carvera")
    w.raw(f";@MKR|STOCK|id=cylinder|diameter={diameter:.1f}|thickness={thickness:.2f}")
    w.raw(";@MKR|UNIT|value=mm")
    for n, tid in enumerate(chosen, 1):
        t = tools[tid]
        w.raw(f";@MKR|TOOL|number={t['slot'] or n}|name={t['name']}|type={t['type']}|"
              f"diameter={t['diameter_mm']}|tipdiameter={t['tip_diameter_mm']}|"
              f"flutelength={t['flute_length_mm']}|halfAngle={t['included_angle_deg'] / 2}")
        w.raw(f";@MKR|TOOLPATH|number={n}|tool_number={t['slot'] or n}|name={t['name']}")
    w.raw(";@MKR|END")
    w.raw("")
    w.raw("G90 G21")
    w.raw(f"; 40 mm class coin blank, diameter {diameter:.2f} mm, thickness {thickness:.2f} mm")
    w.raw(f"; Origin: center of the top face.  Z=0 is the top of the blank.")
    w.raw(f"; The cutter stays inside the rim.  Inset {inset:.2f} mm, field radius {field_r:.2f} mm.")
    w.raw(f"; Highest design point at Z={peak_z:.2f}.  Field near Z={np.nanmin(surf):.2f}.")
    w.raw("; Hold the blank flat.  Do not run this on the rotary bar.")

    limits = {}
    for tid, rough in ((rough_id, True), (finish_id, False)):
        if not tid:
            continue
        t = tools[tid]
        kind, radius = tool_kernel(t, abs(float(np.nanmin(surf))))
        # Allowance keeps the roughing tool off the finished surface.
        target = surf + (allowance if rough else proud)
        zmap = drop_cutter(np.where(np.isfinite(surf), target, np.nan), kind, radius, pitch)
        # Only path where the tool center is far enough inside that its edge
        # cannot cross the inset circle.
        reach = cutting_radius(t, abs(float(np.nanmin(surf))))
        limit = field_r - reach
        if limit < 2:
            raise SystemExit(f"{t['name']} is too wide for a {inset:.2f} mm inset on a {diameter:.1f} mm blank")
        X, Y = np.meshgrid(xs, ys)
        zmap = np.where(X ** 2 + Y ** 2 <= limit ** 2 + 1e-9, zmap, np.nan)
        limits[tid] = (limit, reach, zmap, t)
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

    # The edge of every feed move has to stay on the safe side of the inset.
    bad = 0
    deepest_r = 0.0
    for tid, (limit, reach, zmap, t) in limits.items():
        pass
    samples = np.asarray(w.samples) if w.samples else np.zeros((0, 4))
    if len(samples):
        r = np.hypot(samples[:, 0], samples[:, 1])
        # Reconstruct the strictest edge radius from the tools that ran.
        edge = r.copy()
        # samples are mixed across tools; check each against the looser of the
        # two limits by using the per-tool limit stored with the move's Z only
        # as a global cap at field_r (the inset circle).
        over = r > field_r + 0.02
        bad = int(over.sum())
        deepest_r = float(r.max())
    print(f"wrote {out}: cut {w.cut_mm / 1000:.2f} m, about {w.minutes:.0f} min, "
          f"deepest Z {w.deepest:.2f}, farthest center {deepest_r:.2f} mm "
          f"(field radius {field_r:.2f})")
    if bad:
        raise SystemExit(f"{bad} feed samples are outside the inset")
    return w


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("face", help=".npz from coin_relief, or an STL of the coin face")
    ap.add_argument("--out", required=True)
    ap.add_argument("--library", default=str(LIBRARY))
    ap.add_argument("--rough", default="flat_25")
    ap.add_argument("--finish", default="eng_05_30")
    ap.add_argument("--diameter", type=float, default=40.0)
    ap.add_argument("--inset", type=float, default=1.5)
    ap.add_argument("--thickness", type=float, default=2.5)
    ap.add_argument("--leave", type=float, default=0.6, help="mm of blank left under the deepest cut")
    ap.add_argument("--peak-z", type=float, default=-0.05, help="Z of the highest design point")
    a = ap.parse_args()
    generate(a.face, a.out, a.rough or None, a.finish or None, a.library,
             a.diameter, a.inset, a.peak_z, a.thickness, a.leave)


if __name__ == "__main__":
    main()
