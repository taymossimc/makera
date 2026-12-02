"""Make a MakeraStudio rotary finishing pass safe for a short engraving (V) bit.

MakeraStudio's rotary carving sends the engraving bit down narrow gaps without accounting for
the full width of the cone and of the smooth shank above it.  This post-processor

  (a) lifts the finishing tool wherever its cone or shank would enter the model by more than
      --gouge-tol (never lowers it, never changes X or A);
  (b) lifts it wherever a holder step (--holder R:L = nothing wider than 2R closer than L mm to
      the tip) would touch the stock the roughing tool leaves behind;
  (c) appends a pre-pass to the roughing toolpath: the roughing end mill (same diameter as the
      engraving bit's shank) follows the lifted finishing path one cone-height higher, so the
      smooth shank never has to push through leftover material.

Lines of the finishing toolpath that need no change are copied verbatim.

Usage (Rabbit Knight):
    python -m src.gcode_safe_finish "gcode_files/job_shoulder_relief.nc" \
        --stl output_stl/knight_rabbit.stl --holder 8:15.5 --out "gcode_files/job_safe.nc"
"""
from __future__ import annotations

import argparse
import re
import time
from pathlib import Path

import numpy as np
import trimesh
from scipy.ndimage import maximum_filter1d

from .gcode_sim import RADII, Sim, Tool, parse, samples

F_WORD = re.compile(r"F\s*(-?\d*\.?\d+)")


def fmt(v, nd=3):
    s = f"{v:.{nd}f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def model_points(stl, x0, pitch=0.06):
    """Model surface points in the stock frame, both mirror images (the rotation sense of A is
    not recoverable from the G-code; the model is checked under both).  Sorted by X."""
    m = trimesh.load(stl, process=True, force="mesh")
    v = m.vertices
    v = np.concatenate([v, v * [-1.0, 1.0, 1.0]])
    v = np.unique(np.round(v / pitch).astype(np.int32), axis=0) * pitch
    v = v[np.argsort(v[:, 2])]
    return v[:, 2] + x0, v[:, 1], v[:, 0]                    # X, Ys, Zs


def drop_cutter(tool, tol, px, pys, pzs, X, A):
    """Lowest tip Z at which the tool (shrunk radially by tol) does not enter the model."""
    out = np.full(len(X), -np.inf)
    reff = tool.r - tol
    th = np.radians(A % 360.0)
    c, s = np.cos(th), np.sin(th)
    lo = np.searchsorted(px, X - reff)
    hi = np.searchsorted(px, X + reff)
    for q in range(len(X)):
        a, b = lo[q], hi[q]
        if a == b:
            continue
        yt = pys[a:b] * c[q] - pzs[a:b] * s[q]
        n = np.abs(yt) < reff
        if not n.any():
            continue
        rho = np.hypot(px[a:b][n] - X[q], yt[n])
        k = rho < reff
        if not k.any():
            continue
        zt = pys[a:b][n][k] * s[q] + pzs[a:b][n][k] * c[q]
        if tool.vbit:
            zt = zt - np.maximum(rho[k] + tol - tool.tip_r, 0.0) / tool.tan
        out[q] = zt.max()
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("gcode")
    ap.add_argument("--stl", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--finish-toolpath", type=int, default=2)
    ap.add_argument("--rough-toolpath", type=int, default=1)
    ap.add_argument("--gouge-tol", type=float, default=0.15, help="radial intrusion into the model that is tolerated (mm)")
    ap.add_argument("--holder", action="append", default=[], metavar="R:L")
    ap.add_argument("--holder-margin", type=float, default=0.3)
    ap.add_argument("--step-a", type=float, default=0.5)
    ap.add_argument("--z-tol", type=float, default=0.01, help="polyline tolerance of rewritten moves (mm)")
    ap.add_argument("--prepass-min-mm3", type=float, default=0.3, help="shank contact per revolution that triggers the pre-pass")
    ap.add_argument("--clearance", type=float, default=27.75)
    ap.add_argument("--feed", type=float, default=1000)
    ap.add_argument("--plunge-feed", type=float, default=300)
    ap.add_argument("--pitch", type=float, default=0.2)
    a = ap.parse_args()
    t0 = time.time()

    raw = Path(a.gcode).read_bytes()
    nl = b"\r\n" if b"\r\n" in raw[:4096] else b"\n"
    lines = [l.decode("utf-8", errors="replace") for l in raw.split(nl)]
    moves, meta = parse(a.gcode)
    tool = Tool(meta["tools"][meta["tp_tool"][a.finish_toolpath]])
    rough = Tool(meta["tools"][meta["tp_tool"][a.rough_toolpath]])
    assert tool.vbit, "finishing tool is not a V bit"
    assert abs(rough.r - tool.r) < 1e-6 and not rough.vbit, "pre-pass needs a flat roughing tool of the shank diameter"
    m2 = moves[moves[:, 1] == a.finish_toolpath]
    x0 = float(np.nanmin(m2[:, 3]))                             # model base = lowest finishing X
    px, pys, pzs = model_points(a.stl, x0)
    print(f"{a.gcode}\n  finishing tool: {tool.name} (cone {tool.cone_h:.2f} mm); model base at X={x0}; {len(px)} model points")

    # ---- stock after roughing, clearance tables ------------------------------------------
    sim = Sim(meta["stock"], a.pitch)
    sim.remove_binned(samples(moves[moves[:, 1] == a.rough_toolpath]), rough)
    holders = [tuple(float(v) for v in h.split(":")) for h in a.holder]
    radii = sorted({R for R, _ in holders}) or [RADII[0]]
    M = sim.reach_tables(radii, log=lambda *_: None)
    M = np.maximum(M, np.roll(M, 1, axis=0))
    M = np.maximum(M, np.roll(M, -2, axis=0))                    # +-1 degree
    M = maximum_filter1d(M, 3, axis=2, mode="nearest")           # +-1 voxel in X
    print(f"  roughing simulated, clearance tables for r={radii} ({time.time() - t0:.0f}s)")

    # ---- sample every on-axis G1 move of the finishing toolpath ---------------------------
    idx = np.flatnonzero(moves[:, 1] == a.finish_toolpath)
    seg = []                                                     # (move row, start, n)
    T, SX, SZ, SA = [], [], [], []
    for i in idx:
        p0, p1 = moves[i - 1], moves[i]
        if p1[2] != 1 or abs(p1[4]) > 1e-9 or abs(p0[4]) > 1e-9 or np.isnan(p0[[3, 5, 6]]).any():
            continue
        d = p1[[3, 5, 6]] - p0[[3, 5, 6]]
        n = int(max(1, np.ceil(abs(d[2]) / a.step_a), np.ceil(abs(d[0]) / 0.1), np.ceil(abs(d[1]) / 0.25)))
        t = np.arange(0, n + 1) / n                              # includes the start point
        seg.append((i, None, n + 1))
        T.append(t)
        SX.append(p0[3] + t * d[0]); SZ.append(p0[5] + t * d[1]); SA.append(p0[6] + t * d[2])
    starts = np.cumsum([0] + [len(t) for t in T])[:-1]
    X, Z, A = np.concatenate(SX), np.concatenate(SZ), np.concatenate(SA)
    print(f"  {len(seg)} finishing moves, {len(X)} samples")

    zs_model = drop_cutter(tool, a.gouge_tol, px, pys, pzs, X, A)
    ab = np.round(A % 360.0).astype(int) % 360
    ix = np.clip(np.round(X / sim.P).astype(int), 0, sim.nx - 1)
    zs_hold = np.full(len(X), -np.inf)
    for R, L in holders:
        q = radii.index(R)
        zs_hold = np.maximum(zs_hold, M[ab, q, ix] - L + a.holder_margin)
    znew = np.maximum(Z, np.maximum(zs_model, zs_hold))
    lift = znew - Z
    by_model = (zs_model - Z > 1e-4) & (zs_model >= zs_hold)
    by_hold = (zs_hold - Z > 1e-4) & (zs_hold > zs_model)
    print(f"  drop-cutter done ({time.time() - t0:.0f}s): lifted samples {int((lift > 1e-4).sum())} "
          f"({(lift > 1e-4).mean() * 100:.1f}%), by model {int(by_model.sum())}, by holder {int(by_hold.sum())}; "
          f"max lift {lift.max():.2f} mm")

    # ---- rewrite the changed moves ---------------------------------------------------------
    repl = {}                                                    # line number -> list of new lines
    poly = []                                                    # final finishing polyline (X, Z, A)
    n_changed = 0
    for (i, _, n), s0 in zip(seg, starts):
        sl = slice(s0, s0 + n)
        ln = int(moves[i, 0])
        if not poly:
            poly.append((X[s0], znew[s0], A[s0]))
        if not (lift[sl] > 1e-4).any():
            poly.append((X[s0 + n - 1], znew[s0 + n - 1], A[s0 + n - 1]))
            continue
        n_changed += 1
        zz = znew[sl]
        t = np.arange(0, n) / (n - 1)
        out, anchor = [], 0
        j = 2
        while j < n:                                             # greedy: extend the chord while all inside tolerance
            k = np.arange(anchor + 1, j)
            interp = zz[anchor] + (zz[j] - zz[anchor]) * (t[k] - t[anchor]) / (t[j] - t[anchor])
            if np.abs(zz[k] - interp).max() > a.z_tol:
                out.append(j - 1)
                anchor = j - 1
            j += 1
        out.append(n - 1)
        fm = F_WORD.search(lines[ln - 1].split(";")[0])
        new = []
        for c, k in enumerate(out):
            g = f"G1 X{fmt(X[s0 + k])} Z{fmt(zz[k])} A{fmt(A[s0 + k])}"
            if c == 0 and fm:
                g += f" F{fm.group(1)}"
            new.append(g)
            poly.append((X[s0 + k], zz[k], A[s0 + k]))
        repl[ln] = new
    poly = np.array(poly)
    print(f"  rewrote {n_changed} of {len(seg)} finishing moves into {sum(len(v) for v in repl.values())} lines")

    # ---- which revolutions need the shank pre-pass? ----------------------------------------
    pm = np.column_stack([np.arange(len(poly)), np.full(len(poly), 2), np.ones(len(poly)), poly[:, 0],
                          np.zeros(len(poly)), poly[:, 1], poly[:, 2], np.full(len(poly), 1000.0)])
    ps = samples(pm)
    trial = Sim(meta["stock"], a.pitch)
    trial.solid = sim.solid.copy()
    res = trial.replay(ps, tool, log=lambda *_: None)
    rev = np.floor((ps[:, 4] - 1e-6) / 360.0).astype(int)
    vol = np.bincount(np.maximum(rev, 0), weights=res[:, 1] * sim.P ** 3)
    need = np.flatnonzero(vol >= a.prepass_min_mm3)
    print(f"  without a pre-pass the shank would push {vol.sum():.1f} mm3 in total; "
          f"{len(need)} revolutions above {a.prepass_min_mm3} mm3 ({vol[need].sum():.1f} mm3) ({time.time() - t0:.0f}s)")
    groups = []
    for r in need:                                               # merge revolutions closer than 3 apart
        if groups and r - groups[-1][1] <= 3:
            groups[-1][1] = r
        else:
            groups.append([r, r])

    # split the polyline at multiples of 360 degrees
    pv = [poly[0]]
    for p, q in zip(poly[:-1], poly[1:]):
        k0, k1 = np.floor(p[2] / 360.0 + 1e-9), np.floor(q[2] / 360.0 + 1e-9)
        if q[2] > p[2] and k1 > k0:
            for kk in np.arange(k0 + 1, k1 + 1):
                ac = kk * 360.0
                if p[2] + 1e-9 < ac < q[2] - 1e-9:
                    f = (ac - p[2]) / (q[2] - p[2])
                    pv.append(p + f * (q - p))
        pv.append(q)
    pv = np.array(pv)
    pre = [f"; ---- added by gcode_safe_finish.py: shank-clearance pre-pass ({len(groups)} zone(s)) ----"]
    n_rev, reach_t1 = 0, -np.inf
    for r0, r1 in groups:
        pre.append(f"; revolutions {r0}..{r1} of the finishing spiral, roughing tool {tool.cone_h:.2f} mm above the finishing tip")
        forward = True
        last = None
        for r in range(r0, r1 + 1):
            sel = np.flatnonzero((pv[:, 2] >= r * 360.0 - 1e-6) & (pv[:, 2] <= (r + 1) * 360.0 + 1e-6))
            if len(sel) < 2:
                continue
            pts = np.column_stack([pv[sel, 0], pv[sel, 1] + tool.cone_h, pv[sel, 2] - r * 360.0])
            if not forward:
                pts = pts[::-1]
            if last is None:                                     # approach from clearance height
                pre.append(f"G0 Z{fmt(a.clearance)}")
                pre.append(f"G0 X{fmt(pts[0, 0])}")
                pre.append(f"G0 A{fmt(pts[0, 2])}")
                pre.append(f"G1 Z{fmt(pts[0, 1])} F{fmt(a.plunge_feed)}")
            else:                                                # same angle, neighbouring revolution
                zc = max(last[1], pts[0, 1])
                if zc > last[1] + 1e-6:
                    pre.append(f"G1 Z{fmt(zc)} F{fmt(a.feed)}")
                if abs(pts[0, 0] - last[0]) > 1e-6:
                    pre.append(f"G1 X{fmt(pts[0, 0])} F{fmt(a.feed)}")
                if pts[0, 1] < zc - 1e-6:
                    pre.append(f"G1 Z{fmt(pts[0, 1])} F{fmt(a.plunge_feed)}")
            fcur = None
            for p, q in zip(pts[:-1], pts[1:]):
                if np.abs(q - p).max() < 1e-6:
                    continue
                f = a.plunge_feed if q[1] - p[1] < -0.3 else a.feed
                w = "G1"
                if abs(q[0] - p[0]) > 1e-6:
                    w += f" X{fmt(q[0])}"
                if abs(q[1] - p[1]) > 1e-6:
                    w += f" Z{fmt(q[1])}"
                if abs(q[2] - p[2]) > 1e-6:
                    w += f" A{fmt(q[2])}"
                if f != fcur:
                    w += f" F{fmt(f)}"
                    fcur = f
                pre.append(w)
            last = pts[-1]
            forward = not forward
            n_rev += 1
        pre.append(f"G0 Z{fmt(a.clearance)}")
    if n_rev:
        pre.append("G0 A0")
        pre.append("; ---- end of shank-clearance pre-pass ----")
    else:
        pre = []
    print(f"  pre-pass: {n_rev} revolutions in {len(groups)} zone(s), {len(pre)} lines")

    # ---- assemble ---------------------------------------------------------------------------
    i_tp2 = next(i for i, l in enumerate(lines) if "TOOLPATH_START" in l and f"toolpath_number={a.finish_toolpath}" in l)
    i_park = max(i for i in range(i_tp2) if lines[i].strip().startswith("G0 Y"))   # roughing park move
    out = []
    for i, l in enumerate(lines):
        if i == i_park and pre:
            out.extend(pre)
        if (i + 1) in repl:
            out.extend(repl[i + 1])
        else:
            out.append(l)
    Path(a.out).write_bytes(nl.join(s.encode("utf-8") for s in out))
    print(f"wrote {a.out}: {len(out)} lines (was {len(lines)}) ({time.time() - t0:.0f}s)")


if __name__ == "__main__":
    main()
