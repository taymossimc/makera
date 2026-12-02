"""4th-axis toolpaths for the Carvera, on-axis rotary (Y = 0) plus a corner-clearing pass.

The Carvera rotary convention used by MakeraStudio: X along the stock, X = 0 at the left end,
Z = radial distance from the rotary axis, Y = 0 on the axis, A in degrees.  The rabbit STL is
Z-up with its base at Z = 0; that base is placed at machine X = BASE_X.

Aluminum parameters are taken from Makera's chart for a 3.175 mm metal flat, a 4 mm metal ball
and a 30 degree metal engraving bit, then eased off because the roughing bit sticks out 25 mm.
Nothing here has been run on the machine.
"""
from __future__ import annotations

import math
import sys
import time
from pathlib import Path

import numpy as np
import trimesh
from scipy import ndimage

ROOT = Path(__file__).resolve().parents[1]
STL = ROOT / "output_stl" / "knight_rabbit.stl"
OUT_DIR = ROOT / "gcode_files"

# Stock and placement.  100 mm bar, 35 mm square.  The model base sits 19.5 mm from the left end,
# which is the setup the earlier MakeraStudio files used.
BASE_X = 19.5
STOCK = (100.0, 35.0, 35.0)
SQUARE_HALF = 17.5
CORNER_R = SQUARE_HALF * math.sqrt(2.0)          # 24.749 mm, the square's corner
# Tool centre stays inside this so the 3.175 mm shank does not nick the stock left for the chuck
# and the tailstock.  The square corners outside this span are not machined.
X_CENTRE_MIN, X_CENTRE_MAX = 15.5, 88.5
RETRACT = 27.0
# Phase 0 stops here: 0.30 mm clear of the 17.50 mm base, so a slightly off-centre bar still misses it.
PHASE0_FLOOR = 17.80
RELIEF_R = 15.0                                  # cylinder left on the stock beyond the model
ROUGH_ALLOW = 0.30                               # mm of stock left for the later tools
FINISH_PROUD = 0.04                              # finish paths stay this far outside the mesh
HOLDER_R, HOLDER_L = 8.0, 16.0                   # engraving-bit collet: 16 mm diameter, 16 mm up the bit

RAPID = 3000.0                                   # mm/min, the MakeraStudio feed cap


class NcWriter:
    def __init__(self, path, header):
        self.fh = open(path, "w", newline="")
        self.fh.write(header)
        self.pos = {k: None for k in "XYZA"}
        self.g = None
        self.feed = None
        self.minutes = 0.0
        self.cut_mm = 0.0
        self.lines = header.count("\n")

    def close(self):
        self.fh.close()

    def raw(self, s):
        self.fh.write(s + "\r\n")
        self.lines += 1

    def move(self, g, feed=None, **axes):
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


def header(tool_number, tool_mkr, title):
    return (
        ";@MKR|BEGIN\r\n"
        ";@MKR|SCHEMA|v=1.0.0\r\n"
        ";@MKR|MACHINE|id=C1|name=Carvera\r\n"
        ";@MKR|MATERIAL|id=|name3=metal|name1=Metal|name2=Aluminum|uuid1=aluminum\r\n"
        f";@MKR|STOCK|id=cuboid|length={STOCK[0]:.0f}|width={STOCK[1]:.0f}|height={STOCK[2]:.0f}|diameter=35\r\n"
        ";@MKR|ORIGIN|id=11|type_name=leftCenter|x=-50|y=0|z=0\r\n"
        ";@MKR|CAM|id=rotary_cam|name=rotary_cam|v=1\r\n"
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


def load_cloud():
    """Model vertices as (machine X, ys, zs) plus the same offset 0.30 mm along the outward normal."""
    mesh = trimesh.load(STL, force="mesh")
    v = np.asarray(mesh.vertices, dtype=np.float64)
    n = np.array(mesh.vertex_normals, dtype=np.float64, copy=True)
    n /= np.linalg.norm(n, axis=1, keepdims=True).clip(1e-9)
    r = np.hypot(v[:, 0], v[:, 1])
    outer = r > np.quantile(r, 0.995)
    if np.median(np.sum(n[outer, :2] * v[outer, :2], axis=1)) < 0:
        n = -n
        print("  vertex normals were inward; flipped")
    off = v + n * ROUGH_ALLOW

    def pack(p):
        return np.column_stack([p[:, 2] + BASE_X, p[:, 1], p[:, 0]])     # X, ys, zs

    print(f"  mesh {len(mesh.faces)} tris, r {r.min():.2f}-{r.max():.2f}, "
          f"height {v[:, 2].min():.2f}-{v[:, 2].max():.2f}")
    return pack(v), pack(off)


def _bin(x, ys, zs, ang, xs, yts):
    """Max zt of the cloud in the tool frame, as an image[ix, iy].  -1e4 where empty."""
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
    yy, xx = np.ogrid[-r:r + 1, -r:r + 1]
    d = np.hypot(xx, yy) * pitch
    return d, d <= radius + 1e-9


def _dilate(img, kind, radius, pitch):
    """Drop-cutter: lowest tip Z that clears the binned surface.  -1e4 where the tool sees nothing."""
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
    """Tip Z that keeps a cylinder of `radius` whose face is `height` above the tip off the stock."""
    acc = np.full(img.shape[0], -1e4)
    dx = pitch
    for iy, yt in enumerate(yts):
        if abs(yt) >= radius:
            continue
        w = int(math.floor(math.sqrt(radius * radius - yt * yt) / dx))
        row = img[:, iy]
        m = row if w <= 0 else ndimage.maximum_filter1d(row, size=2 * w + 1, mode="constant", cval=-1e4)
        np.maximum(acc, m - height, out=acc)
    return acc


def _near(a):
    """Keep a real near-side surface; a far-side-only hit (negative) stops at the axis."""
    return np.where(a > -100.0, np.maximum(a, 0.0), a)


def build_maps(raw, offset, angles_deg, xs, yts):
    """contact / rough / ball / cone / holder arrays, each [angle, x]."""
    pitch = xs[1] - xs[0]
    assert abs(pitch - (yts[1] - yts[0])) < 1e-9
    nA, nX = len(angles_deg), len(xs)
    contact = np.full((nA, nX), -1e4)
    rough = np.full((nA, nX), -1e4)
    ball = np.full((nA, nX), -1e4)
    cone = np.full((nA, nX), -1e4)
    holder = np.full((nA, nX), -1e4)
    iy0 = int(np.argmin(np.abs(yts)))
    x, ys, zs = raw[:, 0], raw[:, 1], raw[:, 2]
    xo, yso, zso = offset[:, 0], offset[:, 1], offset[:, 2]
    t0 = time.time()
    for i, a in enumerate(angles_deg):
        ang = math.radians(a)
        img = _bin(x, ys, zs, ang, xs, yts)
        # Negative zt is the far side of the axis.  A full rotation brings that side to the tool,
        # so the tip stops at the axis instead of drilling through the part.
        contact[i] = _near(_dilate(img, "flat", 1.5875, pitch)[:, iy0])
        ball[i] = _near(_dilate(img, "ball", 2.0, pitch)[:, iy0])
        cone[i] = _near(_dilate(img, "cone", (0.25, 15.0, 1.5875), pitch)[:, iy0])
        holder[i] = _holder(img, yts, pitch, HOLDER_R, HOLDER_L)
        img_o = _bin(xo, yso, zso, ang, xs, yts)
        off = _near(_dilate(img_o, "flat", 1.5875, pitch)[:, iy0])
        rough[i] = np.maximum(contact[i] + ROUGH_ALLOW, off)
        if i and i % 30 == 0:
            print(f"    maps {i}/{nA} ({time.time() - t0:.0f}s)", flush=True)
    print(f"    maps done ({time.time() - t0:.0f}s)")
    return contact, rough, ball, cone, holder


def mask_x(xs, zrow, lo, hi):
    """False outside the tool-centre window and where the row has no real value."""
    m = (xs >= lo) & (xs <= hi) & (zrow < 40.0) & (zrow > -100.0)
    return m


def intervals(mask):
    m = np.r_[False, mask, False]
    d = np.diff(m.astype(np.int8))
    starts = np.flatnonzero(d == 1)
    ends = np.flatnonzero(d == -1) - 1
    return list(zip(starts, ends))


def write_t1(xs, angles, rough):
    path = OUT_DIR / "Rabbit Knight aluminum T1 rough.nc"
    mkr = ("name=3.175*25mm Flat End|type=Flat End|handlediameter=3.175|sticklength=0|"
           "shoulderlength=25|flutelength=25|diameter=3.175|tipdiameter=3.175|cornerradius=0|"
           "angle=0|halfAngle=0")
    w = NcWriter(path, header(1, mkr, "[T1]Aluminum rough"))
    for line in (
        "; Aluminum roughing for the rabbit knight.  Run this first, 3.175 mm collet.",
        "; Phase 0 strips the four corners of the 35 mm square down to Z17.80.",
        "; Phase 1 rotary-roughs the figure, leaving 0.30 mm of stock.",
        "; S12000  corner feed 500 mm/min  figure feed 400  plunge 100  depth 0.20 mm.",
        "; These feeds assume a carbide bit.  The 25 mm flat in Makera's library is not",
        "; the metal-rated one; a wood bit will snap at these settings.",
        "T1 M6",
        "G92.4 A0 R0",
        "S12000 M3",
        "G4 P2",
    ):
        w.raw(line)
    w.move(0, Z=RETRACT)

    # --- phase 0: mill the square corners off at the four diagonals -----------------
    stepover = 1.40
    for ai, A in enumerate((45.0, 135.0, 225.0, 315.0)):
        w.raw(f"; ---- corner {ai + 1}/4  A{A:.0f} ----")
        w.move(0, Z=RETRACT)
        w.move(0, A=A, Y=0, X=X_CENTRE_MIN)
        z = 24.60
        while z >= PHASE0_FLOOR - 1e-9:
            half = CORNER_R - z
            if half < 0.05:
                z = round(z - 0.20, 2)
                continue
            ys = np.arange(-half, half + 1e-9, stepover)
            if ys.size == 0 or abs(ys[-1] - half) > 0.3:
                ys = np.r_[ys, half]
            direction = 1
            w.move(0, Z=RETRACT)
            w.move(0, X=X_CENTRE_MIN, Y=float(ys[0]))
            w.move(0, Z=min(RETRACT, CORNER_R - abs(ys[0]) + 0.50))
            w.move(1, feed=100, Z=z)
            for y in ys:
                x_to = X_CENTRE_MAX if direction == 1 else X_CENTRE_MIN
                if abs(y - w.pos["Y"]) > 1e-4:
                    w.move(1, feed=500, Y=float(y))
                w.move(1, feed=500, X=x_to)
                direction = -direction
            z = round(z - 0.20, 2)
    w.move(0, Z=RETRACT)
    w.move(0, Y=0)

    # --- phase 1: rotary waterline, then one pass on the 0.30 mm offset surface ----
    w.raw("; ---- rotary roughing, tool on the axis ----")
    zmin = np.nanmin(np.where(rough < 40.0, rough, np.nan))
    layers = np.round(np.arange(17.60, zmin + 0.20, -0.20), 2)
    for ia, A in enumerate(angles):
        row = rough[ia]
        w.move(0, Z=RETRACT)
        w.move(0, A=float(A), Y=0)
        for layer in layers:
            spans = intervals(mask_x(xs, row, X_CENTRE_MIN, X_CENTRE_MAX) & (layer >= row))
            for s, e in spans:
                if xs[e] - xs[s] < 0.4:
                    continue
                w.move(0, Z=RETRACT)
                w.move(0, X=float(xs[s]))
                w.move(0, Z=float(layer + 0.40))
                w.move(1, feed=100, Z=float(layer))
                w.move(1, feed=400, X=float(xs[e]))
        for s, e in intervals(mask_x(xs, row, X_CENTRE_MIN, X_CENTRE_MAX)):
            w.move(0, Z=RETRACT)
            w.move(0, X=float(xs[s]))
            w.move(0, Z=float(min(RETRACT, row[s] + 0.50)))
            w.move(1, feed=100, Z=float(row[s]))
            for i in range(s + 1, e + 1):
                w.move(1, feed=400, X=float(xs[i]), Z=float(row[i]))
    w.move(0, Z=RETRACT)
    w.move(0, Y=0)
    w.raw("M5")
    w.raw("G28")
    w.raw("M02")
    w.close()
    print(f"  wrote {path.name}: {w.lines} lines, cutting {w.cut_mm / 1000:.1f} m, "
          f"about {w.minutes / 60:.1f} h at a 3000 mm/min rapid")
    return path


def write_surface(xs, angles, zmap, influence, spec):
    """One on-axis finishing file.  spec carries the tool, feeds and the per-angle Z rows to cut
    (highest first), already clamped to the tool-centre window."""
    path = OUT_DIR / spec["file"]
    w = NcWriter(path, header(spec["number"], spec["mkr"], spec["title"]))
    for line in spec["comments"]:
        w.raw(line)
    w.raw(f"T{spec['number']} M6")
    w.raw("G92.4 A0 R0")
    w.raw(f"S{spec['rpm']} M3")
    w.raw("G4 P2")
    w.move(0, Z=RETRACT)
    w.move(0, Y=0)
    for ia, A in enumerate(angles):
        spans = intervals(influence[ia])
        if not spans:
            continue
        w.move(0, Z=RETRACT)
        w.move(0, A=float(A))
        for row in spec["rows"]:
            z = row[ia]
            for s, e in spans:
                if xs[e] - xs[s] < 0.3:
                    continue
                w.move(0, Z=RETRACT)
                w.move(0, X=float(xs[s]))
                w.move(0, Z=float(min(RETRACT, z[s] + 0.80)))
                w.move(1, feed=spec["plunge"], Z=float(z[s]))
                for i in range(s + 1, e + 1):
                    w.move(1, feed=spec["feed"], X=float(xs[i]), Z=float(z[i]))
    w.move(0, Z=RETRACT)
    w.move(0, Y=0)
    w.raw("M5")
    w.raw("G28")
    w.raw("M02")
    w.close()
    print(f"  wrote {path.name}: {w.lines} lines, cutting {w.cut_mm / 1000:.1f} m, "
          f"about {w.minutes / 60:.1f} h at a 3000 mm/min rapid")
    return path


def gouge_report(name, xs, angles, z_cmd, contact, influence):
    """How far each commanded tip sits outside the tool's own contact surface."""
    err = []
    for ia in range(len(angles)):
        m = influence[ia]
        if not m.any():
            continue
        gap = z_cmd[ia, m] - contact[ia, m]
        err.append(gap)
    gap = np.concatenate(err)
    print(f"  {name}: tip is {gap.min():.3f} to {np.percentile(gap, 1):.3f} mm outside the model "
          f"(smallest 1%), median {np.median(gap):.3f}")
    return float(gap.min())


def main():
    t0 = time.time()
    print("loading mesh")
    raw, offset = load_cloud()
    pitch = 0.15
    xs = np.round(np.arange(X_CENTRE_MIN, X_CENTRE_MAX + 1e-9, pitch), 3)
    yts = np.round(np.arange(-9.0, 9.0 + 1e-9, pitch), 3)
    angles = np.round(np.arange(0.0, 360.0, 2.0), 3)
    print(f"grid {len(xs)} x {len(angles)} angles, {len(yts)} yt bins")
    contact, rough, ball, cone, holder = build_maps(raw, offset, angles, xs, yts)

    window = (xs >= X_CENTRE_MIN) & (xs <= X_CENTRE_MAX)
    for arr in (contact, rough, ball, cone, holder):
        arr[:, ~window] = -1e4

    # Finish only where the model itself (not the relief cylinder) is under the tool.
    influence = contact > -100.0
    print(f"  finish covers {influence.mean() * 100:.0f}% of the angle/X grid")

    # Roughing uses every third angle (6 degrees).  Cusps between them are under 0.03 mm.
    rough_angles = angles[::3]
    rough_map = rough[::3].copy()
    none = rough_map < -100.0
    rough_map[none] = RELIEF_R
    rough_map[:, ~window] = 80.0

    print("writing T1")
    write_t1(xs, rough_angles, rough_map)

    ball_z = np.where(influence, ball + FINISH_PROUD, 80.0)
    print("writing T2")
    write_surface(xs, angles, ball_z, influence, dict(
        file="Rabbit Knight aluminum T2 ball.nc", number=2,
        title="[T2]Aluminum ball finish",
        rpm=12000, feed=500, plunge=150,
        mkr=("name=4*12mm Ball Nose(Metal)|type=Ball Nose|handlediameter=4|sticklength=0|"
             "shoulderlength=12|flutelength=12|diameter=4|tipdiameter=4|cornerradius=2|"
             "angle=0|halfAngle=0"),
        comments=(
            "; SEMI-FINISH / FINISH with the 4 mm ball.  NOT for the 3.175 mm collet.",
            "; The bit is a 4 mm shank.  Fit the 4 mm collet and put this bit in slot 2",
            "; BEFORE starting.  The automatic tool change will grip whatever shank matches",
            "; the collet that is in the spindle.",
            "; S12000  feed 500  plunge 150, Makera's aluminum chart for this bit.",
            "; It leaves the surface 0.04 mm proud.  It cannot enter the ear gap (3.7 mm).",
        ),
        rows=(ball_z,),
    ))

    # Two engraving passes so neither one takes more than ~0.16 mm, whether or not the ball ran.
    z_hi = np.maximum(cone + 0.16, holder) 
    z_lo = np.maximum(cone + FINISH_PROUD, holder)
    z_hi = np.where(influence, z_hi, 80.0)
    z_lo = np.where(influence, z_lo, 80.0)
    lifted = influence & (holder > cone + 0.20)
    print(f"  engraving bit lifted >0.20 mm by the 16 mm collet clearance on "
          f"{lifted.sum() / max(influence.sum(), 1) * 100:.1f}% of the surface samples")
    print("writing T3")
    write_surface(xs, angles, z_lo, influence, dict(
        file="Rabbit Knight aluminum T3 engrave.nc", number=3,
        title="[T3]Aluminum engrave",
        rpm=12000, feed=300, plunge=80,
        mkr=("name=3.175*0.5mm*30 Engraving(Metal)|type=Engraving|handlediameter=3.175|"
             "sticklength=0|shoulderlength=0|flutelength=5|diameter=3.175|tipdiameter=0.5|"
             "cornerradius=0|angle=30|halfAngle=15"),
        comments=(
            "; FINISH with the 0.5 mm 30 degree engraving bit.  3.175 mm collet, tool slot 3.",
            "; Two passes, 0.16 mm then 0.04 mm outside the model, so the tip never takes",
            "; more than about 0.16 mm even if the ball-nose file was not run.",
            "; S12000  feed 300  plunge 80.  The bit is kept 16 mm clear of a 16 mm diameter",
            "; collet; where that is not possible the pass lifts and leaves that spot.",
            "; Put the 3.175 mm collet back in the spindle before starting this file.",
        ),
        rows=(z_hi, z_lo),
    ))

    print("clearance against the model")
    # T1 profile is the rough map; check it against the flat-end contact surface
    gouge_report("T1 offset surface", xs, rough_angles, rough_map, contact[::3], rough_map < 40)
    gouge_report("T2 ball", xs, angles, ball_z, ball, influence)
    gouge_report("T3 final pass", xs, angles, z_lo, cone, influence)
    reach = np.where(influence, (cone + FINISH_PROUD) - holder, np.nan)
    # holder array is the tip Z required by the collet; the reach it implies is HOLDER_L where it binds
    binds = holder[influence]
    tips = (cone + FINISH_PROUD)[influence]
    need = tips - (tips - binds)  # = binds, the required tip Z; reach = HOLDER_L only when equal
    # Actual needed reach = HOLDER_L - (tip_commanded - holder_requirement), reported directly:
    needed = HOLDER_L - (tips - binds)
    print(f"  engraving-bit reach the paths need, for an 8 mm radius collet: "
          f"max {np.nanmax(needed):.1f} mm (paths are lifted to stay within {HOLDER_L:.0f} mm)")
    print(f"done in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    sys.exit(main())
