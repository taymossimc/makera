"""Material-removal and holder-clearance simulation for MakeraStudio rotary (4th-axis) G-code.

What it does
    1. Parses the .nc file (G0/G1, X Y Z A, tool changes, the ;@MKR tool table).
    2. Voxelises the stock bar (STOCK header: length x width x height, rotary axis through the
       centre, X=0 at the left end) and removes the volume swept by every tool.
    3. For every sample of the checked toolpaths it measures the *needed reach*: how far above
       the tool tip the highest remaining material is inside a cylinder of radius r around the
       tool axis.  Anything on the spindle (bit collar, collet nut, spindle nose) that is wider
       than r and closer to the tip than that number hits the work piece.
    4. For engraving (V) bits it also replays the toolpath in time order and records where the
       smooth shank above the flutes has to push through material.

Frames
    Z in the G-code is the radial distance from the rotary axis, Y=0 is on the axis.  A stock
    point (Ys, Zs) at rotation A is seen by the tool at
        yt = Ys cos A - Zs sin A,   zt = Ys sin A + Zs cos A.
    (The handedness of A only mirrors the picture; reach numbers do not depend on it.)

Usage
    python -m src.gcode_sim "gcode_files/job.nc" --tag original
    python -m src.gcode_sim "gcode_files/job.nc" --holder 4.75:16 --holder 12:22
        (--holder R:H = a part of radius R mm whose lower face is H mm above the tool tip)
"""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path

import numpy as np
from scipy.ndimage import maximum_filter1d

RADII = [2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 12.5, 15.0, 20.0]
WORD = re.compile(r"([A-Z])\s*(-?\d*\.?\d+)")


# ----------------------------------------------------------------------------- parsing
def parse(path):
    """-> (moves[n, 8] = line, toolpath, g, X, Y, Z, A, F ; meta)"""
    tools, stock, tp_tool = {}, {}, {}
    rows = []
    st = dict(X=np.nan, Y=np.nan, Z=np.nan, A=np.nan, F=np.nan)
    g, tp = 0, 0
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        for i, raw in enumerate(fh, 1):
            s = raw.strip()
            if s.startswith(";(thumbnail"):
                break
            if not s:
                continue
            if s.startswith(";"):
                f = s.split("|")
                kv = dict(p.split("=", 1) for p in f[2:] if "=" in p)
                if len(f) > 1 and f[1] == "TOOL":
                    tools[int(kv["number"])] = kv
                elif len(f) > 1 and f[1] == "STOCK":
                    stock = kv
                elif len(f) > 1 and f[1] == "TOOLPATH":
                    tp_tool[int(kv["number"])] = int(kv["tool_number"])
                elif len(f) > 1 and f[1] == "TOOLPATH_START":
                    tp = int(kv["toolpath_number"])
                continue
            s = s.split(";", 1)[0]
            moved = False
            for w, val in WORD.findall(s):
                if w == "G":
                    if float(val) in (0.0, 1.0):
                        g = int(float(val))
                    elif not float(val) in (90.0, 21.0, 28.0, 92.4):
                        print(f"  note: unhandled G{val} on line {i}")
                    if float(val) == 92.4:
                        break                      # G92.4 A0 R0: A re-zero, not a move
                elif w in "XYZAF":
                    st[w] = float(val)
                    moved = moved or w in "XYZA"
            if moved:
                rows.append((i, tp, g, st["X"], st["Y"], st["Z"], st["A"], st["F"]))
    return np.array(rows, dtype=float), dict(tools=tools, stock=stock, tp_tool=tp_tool)


def samples(m, step_a=1.0, step_l=0.1):
    """Linear interpolation of consecutive moves -> (line, X, Y, Z, A)."""
    out, prev = [], None
    for r in m:
        cur = np.array([r[3], r[4], r[5], r[6]])
        if np.isnan(cur).any():
            prev = None if np.isnan(cur[[0, 2]]).any() else prev
            continue
        if prev is None:
            prev = cur
            out.append(np.concatenate([[r[0]], cur])[None])
            continue
        d = cur - prev
        n = int(max(1, np.ceil(abs(d[3]) / step_a), np.ceil(np.abs(d[:3]).max() / step_l)))
        t = (np.arange(1, n + 1) / n)[:, None]
        out.append(np.column_stack([np.full(n, r[0]), prev + t * d]))
        prev = cur
    return np.concatenate(out)


class Tool:
    def __init__(self, kv):
        self.name = kv.get("name", "?")
        self.r = float(kv["diameter"]) / 2.0
        self.tip_r = float(kv.get("tipdiameter", kv["diameter"])) / 2.0
        ha = float(kv.get("halfAngle", 0) or 0)
        self.vbit = ha > 0 and self.tip_r < self.r - 1e-6
        self.tan = np.tan(np.radians(ha)) if self.vbit else 0.0
        self.cone_h = (self.r - self.tip_r) / self.tan if self.vbit else 0.0
        self.flute = float(kv.get("flutelength", 0) or 0)

    def profile(self, rho):
        """height of the tool surface above the tip at radial distance rho (inf outside)."""
        if not self.vbit:
            return np.where(rho <= self.r, 0.0, np.inf)
        h = np.where(rho <= self.tip_r, 0.0, (rho - self.tip_r) / self.tan)
        return np.where(rho <= self.r, h, np.inf)


# ----------------------------------------------------------------------------- simulation
class Sim:
    def __init__(self, stock, pitch=0.2):
        self.P = pitch
        L, W, H = float(stock["length"]), float(stock["width"]), float(stock["height"])
        self.half = np.ceil(np.hypot(W, H) / 2.0) + 1.0
        self.xs = np.arange(0.0, L + 1e-9, pitch)
        self.c = np.arange(-self.half, self.half + 1e-9, pitch)
        self.nx, self.n = len(self.xs), len(self.c)
        self.i0 = int(round(self.half / pitch))                      # index of 0 on the c axis
        self.YY, self.ZZ = np.meshgrid(self.c, self.c, indexing="ij")
        self.solid = np.zeros((self.nx, self.n, self.n), dtype=bool)
        self.solid[:] = ((np.abs(self.YY) <= W / 2) & (np.abs(self.ZZ) <= H / 2))[None]

    def frame(self, deg):
        th = np.radians(deg)
        return (self.YY * np.cos(th) - self.ZZ * np.sin(th),
                self.YY * np.sin(th) + self.ZZ * np.cos(th))

    def remove_binned(self, s, tool, bin_deg=1.0):
        """Order-independent removal of the swept volume (samples grouped per A bin)."""
        P, nx, n = self.P, self.nx, self.n
        nb = int(round(360 / bin_deg))
        ab = np.round((s[:, 4] % 360.0) / bin_deg).astype(int) % nb
        k = int(np.ceil(tool.r / P)) + 1
        off = np.arange(-k, k + 1) * P
        for b in np.unique(ab):
            ss = s[ab == b]
            D = np.full((nx + 2 * k, n + 2 * k), np.inf)             # lowest tool surface (x, yt)
            ix = np.round(ss[:, 1] / P).astype(int)
            iy = np.round(ss[:, 2] / P).astype(int) + self.i0
            ok = (ix >= 0) & (ix < nx) & (iy >= 0) & (iy < n)
            xq = np.round(ss[ok, 1] * 100).astype(np.int64)          # exact tool centre (0.01 mm)
            yq = np.round(ss[ok, 2] * 100).astype(np.int64)
            key = xq * 1000003 + yq                                  # keep the lowest Z per position
            order = np.lexsort((ss[ok, 3], key))
            first = np.r_[True, np.diff(key[order]) != 0]
            sel_s = ss[ok][order][first]
            for i, j, x, y, z in zip(ix[ok][order][first], iy[ok][order][first], sel_s[:, 1], sel_s[:, 2], sel_s[:, 3]):
                # voxel centres relative to the exact tool axis
                prof = tool.profile(np.hypot((off + (i * P - x))[:, None], (off + ((j - self.i0) * P - y))[None]))
                sl = D[i:i + 2 * k + 1, j:j + 2 * k + 1]
                np.minimum(sl, z + prof, out=sl)
            D = D[k:-k, k:-k]
            cols = np.flatnonzero(np.isfinite(D).any(axis=0))
            if not len(cols):
                continue
            yt, zt = self.frame(b * bin_deg)
            j = np.clip(np.round(yt / P).astype(int) + self.i0, 0, n - 1)
            sel = (j >= cols.min()) & (j <= cols.max())
            jj, zz = j[sel], zt[sel]
            for i in np.flatnonzero(np.isfinite(D).any(axis=1)):
                cut = zz >= D[i, jj]
                if cut.any():
                    v = self.solid[i]
                    v[sel] &= ~cut

    def top_map(self, deg):
        """Highest remaining material in the tool frame: top[x, yt] (-inf where none)."""
        th = np.radians(deg)
        yt, zt = self.YY, self.ZZ                                    # tool-frame sample grid
        ys = yt * np.cos(th) + zt * np.sin(th)
        zs = -yt * np.sin(th) + zt * np.cos(th)
        iy = np.round(ys / self.P).astype(int) + self.i0
        iz = np.round(zs / self.P).astype(int) + self.i0
        inside = (iy >= 0) & (iy < self.n) & (iz >= 0) & (iz < self.n)
        R = self.solid[:, np.clip(iy, 0, self.n - 1), np.clip(iz, 0, self.n - 1)] & inside[None]
        kt = self.n - 1 - np.argmax(R[:, :, ::-1], axis=2)
        return np.where(R.any(axis=2), self.c[kt], -np.inf).astype(np.float32)

    def reach_tables(self, radii=RADII, bin_deg=1.0, log=print):
        """M[bin, r, ix] = highest material within radius r of an on-axis tool at X index ix."""
        nb = int(round(360 / bin_deg))
        M = np.full((nb, len(radii), self.nx), -np.inf, dtype=np.float32)
        t0 = time.time()
        for b in range(nb):
            T = self.top_map(b * bin_deg)
            for q, r in enumerate(radii):
                kr = int(np.floor(r / self.P))
                acc = M[b, q]
                for dj in range(-kr, kr + 1):
                    col = T[:, self.i0 + dj]
                    if not np.isfinite(col).any():
                        continue
                    w = int(np.floor(np.sqrt(max(r * r - (dj * self.P) ** 2, 0.0)) / self.P))
                    np.maximum(acc, maximum_filter1d(col, 2 * w + 1, mode="constant", cval=-np.inf), out=acc)
            if b % 60 == 59:
                log(f"    clearance tables {b + 1}/{nb} angles ({time.time() - t0:.0f}s)")
        return M

    def replay(self, s, tool, bin_deg=1.0, log=print):
        """Time-ordered removal for an on-axis tool.  Returns per-sample
        (voxels cut by the fluted part, voxels pushed by the shank, cut height above the tip)."""
        P, nx = self.P, self.nx
        nb = int(round(360 / bin_deg))
        k = int(np.ceil(tool.r / P))
        dx = np.arange(-k, k + 1) * P
        flute = min(tool.flute, tool.cone_h) if tool.vbit and tool.flute > 0 else np.inf
        if not hasattr(self, "_strips"):
            self._strips = {}                                         # kept between calls (geometry only)
        cache = self._strips.setdefault((round(tool.r, 4), bin_deg), {})

        def strip(b):
            if b not in cache:
                yt, zt = self.frame(b * bin_deg)
                sel = np.abs(yt) <= tool.r + P / 2
                py, pz = np.nonzero(sel)
                o = np.argsort(-zt[sel])                              # highest first
                cache[b] = (py[o], pz[o], zt[sel][o], yt[sel][o])
            return cache[b]

        ab = np.round((s[:, 4] % 360.0) / bin_deg).astype(int) % nb
        ixs = np.round(s[:, 1] / P).astype(int)
        res = np.zeros((len(s), 3), dtype=np.float32)
        t0 = time.time()
        for q in range(len(s)):
            ix, z = ixs[q], s[q, 3]
            if ix - k < 0 or ix + k >= nx:
                continue
            py, pz, ztb, ytb = strip(ab[q])
            m = np.searchsorted(-ztb, -z, side="right")               # pixels with zt >= z
            if m == 0:
                continue
            sub = self.solid[ix - k:ix + k + 1, py[:m], pz[:m]]
            if not sub.any():
                continue
            h = ztb[:m][None] - z                                     # height above the tip
            prof = tool.profile(np.hypot((dx + (ix * P - s[q, 1]))[:, None], ytb[None, :m]))
            cut = sub & (h >= prof)
            if cut.any():
                shank = cut & (h > flute)
                res[q] = (cut.sum() - shank.sum(), shank.sum(), h[cut.any(axis=0)[None]].max())
                self.solid[ix - k:ix + k + 1, py[:m], pz[:m]] = sub & ~cut
            if q % 200000 == 199999:
                log(f"    replay {q + 1}/{len(s)} samples ({time.time() - t0:.0f}s)")
        return res


# ----------------------------------------------------------------------------- reporting
def spans(lines, gap=40):
    """Group sorted line numbers into (first, last) runs."""
    lines = np.unique(lines.astype(int))
    if not len(lines):
        return []
    cut = np.flatnonzero(np.diff(lines) > gap)
    return list(zip(lines[np.r_[0, cut + 1]], lines[np.r_[cut, len(lines) - 1]]))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("gcode")
    ap.add_argument("--tag", default=None, help="name for the output files (default: file stem)")
    ap.add_argument("--out-dir", default="logs/gcode_sim")
    ap.add_argument("--pitch", type=float, default=0.2)
    ap.add_argument("--check", type=int, nargs="*", default=None,
                    help="toolpath numbers to clearance-check (default: every toolpath after the first)")
    ap.add_argument("--holder", action="append", default=[], metavar="R:H",
                    help="holder step: radius R mm whose lower face is H mm above the tool tip")
    ap.add_argument("--save-solid", action="store_true")
    a = ap.parse_args()

    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tag = a.tag or Path(a.gcode).stem.replace(" ", "_")
    t0 = time.time()
    moves, meta = parse(a.gcode)
    tps = sorted(set(moves[:, 1].astype(int)))
    check = a.check if a.check is not None else tps[1:]
    print(f"{a.gcode}\n  {len(moves)} moves, toolpaths {tps}, stock {meta['stock']}")
    sim = Sim(meta["stock"], a.pitch)
    RADII_ALL = sorted(set(RADII) | {float(h.split(':')[0]) for h in a.holder})
    radii = np.array(RADII_ALL)
    report = dict(file=a.gcode, radii=RADII_ALL, toolpaths={})
    arrays = {}

    for tp in tps:
        tool = Tool(meta["tools"][meta["tp_tool"][tp]])
        m = moves[moves[:, 1] == tp]
        s = samples(m)
        on_axis = np.abs(s[:, 2]) < 1e-6
        print(f"\ntoolpath {tp}: {tool.name}  lines {int(m[0, 0])}-{int(m[-1, 0])}  {len(s)} samples"
              f"  X[{np.nanmin(m[:, 3]):.2f}, {np.nanmax(m[:, 3]):.2f}] Y[{np.nanmin(m[:, 4]):.2f}, {np.nanmax(m[:, 4]):.2f}]"
              f" Z[{np.nanmin(m[:, 5]):.2f}, {np.nanmax(m[:, 5]):.2f}]")
        rec = dict(tool=tool.name, lines=[int(m[0, 0]), int(m[-1, 0])])
        if tp in check:
            # clearance against the stock as the previous tools left it (this tool only removes more)
            M = sim.reach_tables(RADII_ALL)
            sa = s[on_axis]
            ab = np.round(sa[:, 4] % 360.0).astype(int) % 360
            ix = np.clip(np.round(sa[:, 1] / sim.P).astype(int), 0, sim.nx - 1)
            reach = M[ab, :, ix] - sa[:, 3][:, None]                  # (samples, radii)
            reach = np.where(np.isfinite(reach), reach, -np.inf)
            arrays[f"tp{tp}_samples"] = sa.astype(np.float32)
            arrays[f"tp{tp}_reach"] = reach.astype(np.float32)
            worst = []
            print("  needed reach = (highest material within r of the tool axis) - (tip Z)")
            print("     r(mm)  needed(mm)   at line        X       Z        A")
            for q, r in enumerate(RADII_ALL):
                i = int(np.argmax(reach[:, q]))
                worst.append(dict(r=r, reach=float(reach[i, q]), line=int(sa[i, 0]), X=float(sa[i, 1]),
                                  Z=float(sa[i, 3]), A=float(sa[i, 4])))
                print(f"    {r:5.1f}   {reach[i, q]:7.2f}    {int(sa[i, 0]):7d}  {sa[i, 1]:7.2f} {sa[i, 3]:7.2f} {sa[i, 4]:9.2f}")
            rec["worst"] = worst
            # by X zone
            edges = np.arange(np.floor(sa[:, 1].min() / 5) * 5, sa[:, 1].max() + 5, 5)
            zone = []
            print("  needed reach by X zone (columns = r):")
            print("      X zone      " + "".join(f"{r:6.1f}" for r in RADII_ALL) + "   min tip Z")
            for lo, hi in zip(edges[:-1], edges[1:]):
                zsel = (sa[:, 1] >= lo) & (sa[:, 1] < hi)
                if zsel.any():
                    mx = reach[zsel].max(axis=0)
                    zone.append(dict(x=[float(lo), float(hi)], reach=[float(v) for v in mx], min_z=float(sa[zsel, 3].min())))
                    print(f"    {lo:5.1f}-{hi:5.1f}   " + "".join(f"{v:6.1f}" for v in mx) + f"   {sa[zsel, 3].min():6.2f}")
            rec["zones"] = zone
            for spec in a.holder:
                R, H = (float(v) for v in spec.split(":"))
                q = int(np.searchsorted(radii, R - 1e-9))
                q = min(q, len(RADII_ALL) - 1)
                bad = reach[:, q] > H
                print(f"  holder R={R} mm at {H} mm above the tip (evaluated at r={RADII_ALL[q]}): "
                      f"{int(bad.sum())} colliding samples")
                hits = []
                for lo, hi in spans(sa[bad, 0]):
                    w = bad & (sa[:, 0] >= lo) & (sa[:, 0] <= hi)
                    hits.append(dict(lines=[int(lo), int(hi)], x=[float(sa[w, 1].min()), float(sa[w, 1].max())],
                                     over=float((reach[w, q] - H).max())))
                for hrec in hits[:40]:
                    print(f"      lines {hrec['lines'][0]}-{hrec['lines'][1]}  X {hrec['x'][0]:.2f}-{hrec['x'][1]:.2f}"
                          f"  overlap up to {hrec['over']:.1f} mm")
                if len(hits) > 40:
                    print(f"      ... {len(hits) - 40} more runs")
                rec.setdefault("holder", {})[spec] = dict(samples=int(bad.sum()), runs=hits)
        if tool.vbit:
            if not on_axis.all():
                sim.remove_binned(s[~on_axis], tool)                  # approach / park moves
                s = s[on_axis]
            res = sim.replay(s, tool)
            vox = sim.P ** 3
            arrays[f"tp{tp}_replay"] = res
            arrays[f"tp{tp}_replay_samples"] = s.astype(np.float32)
            sh = res[:, 1] * vox
            print(f"  replay: fluted part removed {res[:, 0].sum() * vox / 1000:.2f} cm3, smooth shank had to push "
                  f"{sh.sum():.1f} mm3; deepest single-pass cut {res[:, 2].max():.2f} mm above the tip")
            ev = []
            bad = sh > 0.05
            for lo, hi in spans(s[bad, 0]):
                w = bad & (s[:, 0] >= lo) & (s[:, 0] <= hi)
                ev.append(dict(lines=[int(lo), int(hi)], x=[float(s[w, 1].min()), float(s[w, 1].max())],
                               mm3=float(sh[w].sum()), a=[float(s[w, 4].min() % 360), float(s[w, 4].max() % 360)]))
            ev.sort(key=lambda e: -e["mm3"])
            for e in ev[:15]:
                print(f"      shank contact lines {e['lines'][0]}-{e['lines'][1]}  X {e['x'][0]:.2f}-{e['x'][1]:.2f}  {e['mm3']:.1f} mm3")
            rec["shank_mm3"] = float(sh.sum())
            rec["shank_events"] = ev[:200]
            rec["max_cut_height"] = float(res[:, 2].max())
        else:
            sim.remove_binned(s, tool)
        rec["solid_fraction_after"] = float(sim.solid.mean())
        print(f"  done ({time.time() - t0:.0f}s); stock remaining {sim.solid.mean() * 100:.1f}% of the grid")
        if a.save_solid:
            np.save(out / f"{tag}_solid_after_tp{tp}.npy", np.packbits(sim.solid, axis=None))
        report["toolpaths"][str(tp)] = rec

    report["grid"] = dict(pitch=sim.P, nx=sim.nx, n=sim.n, half=float(sim.half))
    (out / f"{tag}.json").write_text(json.dumps(report, indent=1))
    np.savez_compressed(out / f"{tag}.npz", radii=radii, **arrays)
    print(f"\nwrote {out / (tag + '.json')} and .npz ({time.time() - t0:.0f}s)")


if __name__ == "__main__":
    main()
