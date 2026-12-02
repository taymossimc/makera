"""Time-ordered holder-clearance and flute-length check for a roughing toolpath (MakeraStudio rotary G-code).

`gcode_sim` checks a toolpath against the stock as the *previous* tools left it.  That is right for a
finishing tool, but useless for the first tool, which starts in a solid bar and clears its own way.  Here the
toolpath is cut into short chunks in time order; every chunk is checked against the stock as it is when the
chunk starts, then removed.  (Slightly pessimistic: material removed earlier in the same chunk still counts.)

Reported per radius r: the largest *needed reach* = (highest material within r of the tool axis) - (tip Z),
i.e. anything on the tool / spindle wider than 2 r and closer to the tip than that would touch the work piece.
Also reported: the tallest material the tool cuts in one pass (must not exceed the flute length), and every
rapid (G0) move that passes through material.

Usage
    python -m src.gcode_rough_check "gcode_files/job.nc" --tag job_rough
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
from scipy.ndimage import maximum_filter1d

from .gcode_sim import Sim, Tool, parse, samples

RADII = [2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 14.0]


def chunk_reach(sim, s, radii):
    """Needed reach of every sample (on- or off-axis) against the current stock -> (len(s), len(radii))."""
    P = sim.P
    out = np.full((len(s), len(radii)), -np.inf, dtype=np.float32)
    ab = np.round(s[:, 4] % 360.0).astype(int) % 360
    ix = np.clip(np.round(s[:, 1] / P).astype(int), 0, sim.nx - 1)
    iy = np.round(s[:, 2] / P).astype(int) + sim.i0
    ok = (iy >= 0) & (iy < sim.n)
    for b in np.unique(ab[ok]):
        w = np.flatnonzero(ok & (ab == b))
        T = sim.top_map(float(b))
        for j0 in np.unique(iy[w]):
            ww = w[iy[w] == j0]
            for q, r in enumerate(radii):
                kr = int(np.floor(r / P))
                acc = np.full(sim.nx, -np.inf, dtype=np.float32)
                for dj in range(max(-kr, -j0), min(kr, sim.n - 1 - j0) + 1):
                    col = T[:, j0 + dj]
                    if not np.isfinite(col).any():
                        continue
                    wd = int(np.floor(np.sqrt(max(r * r - (dj * P) ** 2, 0.0)) / P))
                    np.maximum(acc, maximum_filter1d(col, 2 * wd + 1, mode="constant", cval=-np.inf), out=acc)
                out[ww, q] = acc[ix[ww]] - s[ww, 3]
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("gcode")
    ap.add_argument("--toolpath", type=int, default=1)
    ap.add_argument("--tag", default=None)
    ap.add_argument("--out-dir", default="logs/gcode_sim")
    ap.add_argument("--chunk", type=int, default=8000, help="samples per chunk (0.1 mm / 1 deg each)")
    ap.add_argument("--pitch", type=float, default=0.2)
    ap.add_argument("--rapid-tol", type=float, default=0.05, help="mm3 a rapid may remove before it is reported")
    ap.add_argument("--max-offaxis", type=float, default=25.0, help="ignore moves further off-axis than this (parking)")
    a = ap.parse_args()
    t0 = time.time()
    out = Path(a.out_dir)
    tag = a.tag or Path(a.gcode).stem.replace(" ", "_") + f"_tp{a.toolpath}"
    moves, meta = parse(a.gcode)
    sim = Sim(meta["stock"], a.pitch)
    for tp in sorted(set(moves[:, 1].astype(int))):
        if tp >= a.toolpath:
            break
        sim.remove_binned(samples(moves[moves[:, 1] == tp]), Tool(meta["tools"][meta["tp_tool"][tp]]))
    tool = Tool(meta["tools"][meta["tp_tool"][a.toolpath]])
    s = samples(moves[moves[:, 1] == a.toolpath])
    s = s[np.abs(s[:, 2]) <= a.max_offaxis]
    g_of_line = dict(zip(moves[:, 0].astype(int), moves[:, 2].astype(int)))
    rapid = np.array([g_of_line[int(l)] == 0 for l in s[:, 0]])
    cut_v = np.zeros(len(s), dtype=np.float32)                   # mm3 removed by each sample
    print(f"{a.gcode}\n  toolpath {a.toolpath}: {tool.name} (flute {tool.flute:g} mm), {len(s)} samples, "
          f"{int(np.ceil(len(s) / a.chunk))} chunks")
    reach = np.empty((len(s), len(RADII)), dtype=np.float32)
    cut_h = np.zeros(len(s), dtype=np.float32)
    for c0 in range(0, len(s), a.chunk):
        ss = s[c0:c0 + a.chunk]
        reach[c0:c0 + a.chunk] = chunk_reach(sim, ss, RADII)
        on = np.abs(ss[:, 2]) < 1e-6
        # runs of on-axis / off-axis feed / off-axis rapid samples, processed in time order
        cls = np.where(on, 0, np.where(rapid[c0:c0 + a.chunk], 2, 1))
        cuts = np.r_[0, np.flatnonzero(np.diff(cls)) + 1, len(ss)]
        for r0, r1 in zip(cuts[:-1], cuts[1:]):
            sl = slice(c0 + r0, c0 + r1)
            if cls[r0] == 0:
                res = sim.replay(ss[r0:r1], tool, log=lambda *_: None)
                cut_h[sl] = res[:, 2]
                cut_v[sl] = (res[:, 0] + res[:, 1]) * a.pitch ** 3
            else:
                # off-axis sweeps: tallest material under the tool before it is removed
                cut_h[sl] = np.maximum(chunk_reach(sim, ss[r0:r1], [tool.r])[:, 0], 0.0)
                n0 = int(sim.solid.sum())
                sim.remove_binned(ss[r0:r1], tool)
                cut_v[sl] = (n0 - int(sim.solid.sum())) * a.pitch ** 3 / (r1 - r0)
        if (c0 // a.chunk) % 10 == 9:
            print(f"    {c0 + len(ss)}/{len(s)} samples ({time.time() - t0:.0f}s)", flush=True)
    reach = np.where(np.isfinite(reach), reach, -np.inf)
    rep = dict(file=a.gcode, toolpath=a.toolpath, tool=tool.name, flute=tool.flute, radii=RADII, worst=[], zones=[])
    print("  needed reach = (highest material within r of the tool axis) - (tip Z), stock as it is at that moment")
    print("     r(mm)  needed(mm)   at line        X       Y       Z        A")
    for q, r in enumerate(RADII):
        i = int(np.argmax(reach[:, q]))
        rep["worst"].append(dict(r=r, reach=float(reach[i, q]), line=int(s[i, 0]), X=float(s[i, 1]), Y=float(s[i, 2]),
                                 Z=float(s[i, 3]), A=float(s[i, 4])))
        print(f"    {r:5.1f}   {reach[i, q]:7.2f}    {int(s[i, 0]):7d}  {s[i, 1]:7.2f} {s[i, 2]:7.2f} {s[i, 3]:7.2f} {s[i, 4]:9.2f}")
    print("  needed reach by X zone (columns = r):")
    print("      X zone      " + "".join(f"{r:6.1f}" for r in RADII) + "   min tip Z   tallest cut")
    edges = np.arange(np.floor(s[:, 1].min() / 5) * 5, s[:, 1].max() + 5, 5)
    for lo, hi in zip(edges[:-1], edges[1:]):
        z = (s[:, 1] >= lo) & (s[:, 1] < hi)
        if z.any():
            mx = reach[z].max(axis=0)
            rep["zones"].append(dict(x=[float(lo), float(hi)], reach=[float(v) for v in mx], min_z=float(s[z, 3].min()),
                                     cut=float(cut_h[z].max())))
            print(f"    {lo:5.1f}-{hi:5.1f}   " + "".join(f"{v:6.1f}" for v in mx) + f"   {s[z, 3].min():6.2f}   {cut_h[z].max():8.2f}")
    i = int(np.argmax(cut_h))
    rep["max_cut"] = dict(height=float(cut_h[i]), line=int(s[i, 0]), X=float(s[i, 1]), Z=float(s[i, 3]), A=float(s[i, 4]))
    over = cut_h > tool.flute
    print(f"  tallest material cut in one pass: {cut_h[i]:.2f} mm above the tip (line {int(s[i, 0])}, X {s[i, 1]:.2f}, "
          f"Z {s[i, 3]:.2f}); flute length {tool.flute:g} mm; samples above the flutes: {int(over.sum())}")
    rep["samples_over_flute"] = int(over.sum())
    # rapids through material
    rl = s[rapid, 0].astype(int)
    vol = np.bincount(rl, weights=cut_v[rapid]) if rapid.any() else np.zeros(1)
    bad = np.flatnonzero(vol > a.rapid_tol)
    rep["rapids_total"] = int(len(np.unique(rl)))
    rep["rapids_in_material"] = [dict(line=int(l), mm3=float(vol[l])) for l in bad]
    print(f"  rapid (G0) moves: {rep['rapids_total']}; removing more than {a.rapid_tol} mm3 of material: {len(bad)}"
          f" (total {vol[bad].sum():.1f} mm3)")
    for l in bad[np.argsort(-vol[bad])][:25]:
        w = rapid & (s[:, 0] == l) & (cut_v > 0)
        print(f"      line {l}: {vol[l]:.2f} mm3, X {s[w, 1].min():.2f}..{s[w, 1].max():.2f}  Y {s[w, 2].min():.2f}..{s[w, 2].max():.2f}"
              f"  Z {s[w, 3].min():.2f}..{s[w, 3].max():.2f}  A {s[w, 4].min():.1f}..{s[w, 4].max():.1f}  tallest {cut_h[w].max():.2f} mm")
    (out / f"{tag}.json").write_text(json.dumps(rep, indent=1))
    np.savez_compressed(out / f"{tag}.npz", samples=s.astype(np.float32), reach=reach, cut=cut_h, cut_mm3=cut_v, rapid=rapid,
                        radii=np.array(RADII))
    print(f"  wrote {out / (tag + '.json')} ({time.time() - t0:.0f}s)")


if __name__ == "__main__":
    main()
