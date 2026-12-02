"""Material-removal, holder-clearance, and V-bit shank simulation for Carvera G-code."""

from __future__ import annotations

import json
import math
import re
import time
from pathlib import Path
from typing import Any, Callable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy.ndimage import maximum_filter1d

RADII = [2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 12.5, 15.0, 20.0]
WORD = re.compile(r"([A-Z])\s*(-?\d*\.?\d+)")


def parse(path: str | Path):
    """-> (moves[n, 8] = line, toolpath, g, X, Y, Z, A, F ; meta)"""
    tools: dict[int, dict[str, str]] = {}
    stock: dict[str, str] = {}
    tp_tool: dict[int, int] = {}
    rows = []
    st = dict(X=np.nan, Y=np.nan, Z=np.nan, A=np.nan, F=np.nan)
    g, tp = 0, 0
    total_lines = 0
    with open(path, encoding="utf-8", errors="replace", newline="") as fh:
        for i, raw in enumerate(fh, 1):
            total_lines = i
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
                    fv = float(val)
                    if fv in (0.0, 1.0):
                        g = int(fv)
                    if fv == 92.4:
                        break
                elif w in "XYZAF":
                    st[w] = float(val)
                    moved = moved or w in "XYZA"
            if moved:
                rows.append((i, tp, g, st["X"], st["Y"], st["Z"], st["A"], st["F"]))
    arr = np.array(rows, dtype=float) if rows else np.zeros((0, 8), dtype=float)
    return arr, dict(tools=tools, stock=stock, tp_tool=tp_tool, total_lines=total_lines)


def parse_gcode_metadata(path: str | Path) -> dict[str, Any]:
    """Quick header + bounding-box + runtime estimate for any uploaded .nc file."""
    moves, meta = parse(path)
    has_rotary = bool(len(moves) and np.isfinite(moves[:, 6]).any())
    est_min = 0.0
    if len(moves) > 1:
        prev = None
        for r in moves:
            cur = r[3:7]
            if prev is not None:
                d = np.where(np.isfinite(cur) & np.isfinite(prev), cur - prev, 0.0)
                dl = math.hypot(float(d[0]), float(d[1]), float(d[2]))
                da = abs(float(d[3]))
                if int(r[2]) == 0:
                    est_min += max(dl / 3000.0, da / 3600.0)
                else:
                    f = float(r[7]) if np.isfinite(r[7]) and r[7] > 0 else 400.0
                    est_min += (dl / f) if dl > 1e-6 else (da / max(f, 1.0))
            prev = cur
    bbox = {}
    for idx, axis in ((3, "X"), (4, "Y"), (5, "Z"), (6, "A")):
        vals = moves[:, idx][np.isfinite(moves[:, idx])] if len(moves) else np.array([])
        if len(vals):
            bbox[axis] = [round(float(vals.min()), 3), round(float(vals.max()), 3)]
    return {
        "total_lines": meta["total_lines"],
        "move_count": int(len(moves)),
        "has_rotary": has_rotary,
        "rotary_simulatable": bool(has_rotary and meta["stock"].get("length") and meta["tools"] and meta["tp_tool"]),
        "estimated_sec": int(round(est_min * 60)),
        "stock": meta["stock"],
        "tools": meta["tools"],
        "tp_tool": meta["tp_tool"],
        "bbox": bbox,
    }


def samples(m, step_a=1.0, step_l=0.1):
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
    return np.concatenate(out) if out else np.zeros((0, 5), dtype=float)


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
        if not self.vbit:
            return np.where(rho <= self.r, 0.0, np.inf)
        h = np.where(rho <= self.tip_r, 0.0, (rho - self.tip_r) / self.tan)
        return np.where(rho <= self.r, h, np.inf)


class Sim:
    def __init__(self, stock, pitch=0.25):
        self.P = pitch
        L, W, H = float(stock["length"]), float(stock["width"]), float(stock["height"])
        self.half = np.ceil(np.hypot(W, H) / 2.0) + 1.0
        self.xs = np.arange(0.0, L + 1e-9, pitch)
        self.c = np.arange(-self.half, self.half + 1e-9, pitch)
        self.nx, self.n = len(self.xs), len(self.c)
        self.i0 = int(round(self.half / pitch))
        self.YY, self.ZZ = np.meshgrid(self.c, self.c, indexing="ij")
        self.solid = np.zeros((self.nx, self.n, self.n), dtype=bool)
        self.solid[:] = ((np.abs(self.YY) <= W / 2) & (np.abs(self.ZZ) <= H / 2))[None]

    def frame(self, deg):
        th = np.radians(deg)
        return (self.YY * np.cos(th) - self.ZZ * np.sin(th), self.YY * np.sin(th) + self.ZZ * np.cos(th))

    def remove_binned(self, s, tool, bin_deg=1.0):
        if not len(s):
            return
        P, nx, n = self.P, self.nx, self.n
        nb = int(round(360 / bin_deg))
        ab = np.round((s[:, 4] % 360.0) / bin_deg).astype(int) % nb
        k = int(np.ceil(tool.r / P)) + 1
        off = np.arange(-k, k + 1) * P
        for b in np.unique(ab):
            ss = s[ab == b]
            D = np.full((nx + 2 * k, n + 2 * k), np.inf)
            ix = np.round(ss[:, 1] / P).astype(int)
            iy = np.round(ss[:, 2] / P).astype(int) + self.i0
            ok = (ix >= 0) & (ix < nx) & (iy >= 0) & (iy < n)
            if not ok.any():
                continue
            xq = np.round(ss[ok, 1] * 100).astype(np.int64)
            yq = np.round(ss[ok, 2] * 100).astype(np.int64)
            key = xq * 1000003 + yq
            order = np.lexsort((ss[ok, 3], key))
            first = np.r_[True, np.diff(key[order]) != 0]
            sel_s = ss[ok][order][first]
            for i, j, x, y, z in zip(ix[ok][order][first], iy[ok][order][first], sel_s[:, 1], sel_s[:, 2], sel_s[:, 3]):
                prof = tool.profile(np.hypot((off + (i * P - x))[:, None], (off + ((j - self.i0) * P - y))[None]))
                sl = D[i : i + 2 * k + 1, j : j + 2 * k + 1]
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
        th = np.radians(deg)
        yt, zt = self.YY, self.ZZ
        ys = yt * np.cos(th) + zt * np.sin(th)
        zs = -yt * np.sin(th) + zt * np.cos(th)
        iy = np.round(ys / self.P).astype(int) + self.i0
        iz = np.round(zs / self.P).astype(int) + self.i0
        inside = (iy >= 0) & (iy < self.n) & (iz >= 0) & (iz < self.n)
        R = self.solid[:, np.clip(iy, 0, self.n - 1), np.clip(iz, 0, self.n - 1)] & inside[None]
        kt = self.n - 1 - np.argmax(R[:, :, ::-1], axis=2)
        return np.where(R.any(axis=2), self.c[kt], -np.inf).astype(np.float32)

    def reach_tables(self, radii=RADII, bin_deg=1.0, log=print):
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
            if b % 90 == 89:
                log(f"  clearance tables {b + 1}/{nb} angles ({time.time() - t0:.0f}s)")
        return M

    def replay(self, s, tool, bin_deg=1.0, log=print):
        P, nx = self.P, self.nx
        nb = int(round(360 / bin_deg))
        k = int(np.ceil(tool.r / P))
        dx = np.arange(-k, k + 1) * P
        flute = min(tool.flute, tool.cone_h) if tool.vbit and tool.flute > 0 else np.inf
        if not hasattr(self, "_strips"):
            self._strips = {}
        cache = self._strips.setdefault((round(tool.r, 4), bin_deg), {})

        def strip(b):
            if b not in cache:
                yt, zt = self.frame(b * bin_deg)
                sel = np.abs(yt) <= tool.r + P / 2
                py, pz = np.nonzero(sel)
                o = np.argsort(-zt[sel])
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
            m = np.searchsorted(-ztb, -z, side="right")
            if m == 0:
                continue
            sub = self.solid[ix - k : ix + k + 1, py[:m], pz[:m]]
            if not sub.any():
                continue
            h = ztb[:m][None] - z
            prof = tool.profile(np.hypot((dx + (ix * P - s[q, 1]))[:, None], ytb[None, :m]))
            cut = sub & (h >= prof)
            if cut.any():
                shank = cut & (h > flute)
                res[q] = (cut.sum() - shank.sum(), shank.sum(), h[cut.any(axis=0)[None]].max())
                self.solid[ix - k : ix + k + 1, py[:m], pz[:m]] = sub & ~cut
            if q % 200000 == 199999:
                log(f"  replay {q + 1}/{len(s)} samples ({time.time() - t0:.0f}s)")
        return res


def spans(lines, gap=40):
    lines = np.unique(lines.astype(int))
    if not len(lines):
        return []
    cut = np.flatnonzero(np.diff(lines) > gap)
    return list(zip(lines[np.r_[0, cut + 1]], lines[np.r_[cut, len(lines) - 1]]))


def _plot_reach_chart(report: dict[str, Any], holders: list[str], out_png: Path) -> Path | None:
    checked = [(tp, rec) for tp, rec in report["toolpaths"].items() if rec.get("zones")]
    if not checked:
        return None
    radii = report["radii"]
    fig, ax = plt.subplots(figsize=(8.2, 3.6), facecolor="#181b20")
    ax.set_facecolor("#22262e")
    tp, rec = checked[-1]
    xs_mid = [0.5 * (z["x"][0] + z["x"][1]) for z in rec["zones"]]
    for r_pick, color in ((4.0, "#79c0ff"), (8.0, "#ffa657"), (12.5, "#ff7b72")):
        if r_pick in radii:
            qi = radii.index(r_pick)
            ys = [z["reach"][qi] for z in rec["zones"]]
            ax.plot(xs_mid, ys, marker="o", markersize=3, label=f"r={r_pick:g} mm", color=color)
    for spec in holders:
        try:
            R, H = (float(v) for v in spec.split(":"))
            ax.axhline(H, linestyle="--", linewidth=1.2, color="#f85149", label=f"Holder R={R:g} @ H={H:g} mm")
        except ValueError:
            pass
    ax.set_xlabel("Stock X (mm)", color="#c9d1d9")
    ax.set_ylabel("Needed Reach (mm)", color="#c9d1d9")
    ax.set_title(f"Toolpath {tp}: {rec['tool']} — Needed Reach by X Zone", color="#f0f4f8", fontsize=10)
    ax.tick_params(colors="#9aa4b2")
    ax.grid(True, alpha=0.2, color="#8b949e")
    ax.legend(fontsize=8, facecolor="#181b20", edgecolor="#3a414c", labelcolor="#e6edf3")
    fig.tight_layout()
    fig.savefig(out_png, dpi=120, facecolor=fig.get_facecolor())
    plt.close(fig)
    return out_png


def run_gcode_sim(
    gcode_path: str | Path,
    out_dir: str | Path,
    *,
    holders: list[str] | None = None,
    pitch: float = 0.25,
    check_toolpaths: list[int] | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Run rotary material-removal and holder-clearance simulation and return a structured summary."""
    t0 = time.time()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    holder_specs = list(holders or ["8:15.5"])
    moves, meta = parse(gcode_path)
    tps = sorted(set(moves[:, 1].astype(int))) if len(moves) else []
    tps = [tp for tp in tps if tp in meta["tp_tool"] and meta["tp_tool"][tp] in meta["tools"]]
    if not tps or not meta["stock"].get("length"):
        raise ValueError("G-code is missing MakeraStudio ;@MKR STOCK/TOOL/TOOLPATH rotary headers required for voxel simulation.")

    check = check_toolpaths if check_toolpaths is not None else (tps[1:] if len(tps) > 1 else tps)
    log(f"Simulating {Path(gcode_path).name}: {len(moves)} moves, toolpaths {tps}, pitch {pitch} mm")
    sim = Sim(meta["stock"], pitch)
    radii_all = sorted(set(RADII) | {float(h.split(":")[0]) for h in holder_specs})
    radii_arr = np.array(radii_all)
    report: dict[str, Any] = dict(file=str(gcode_path), radii=radii_all, toolpaths={})

    total_holder_hits = 0
    total_shank_mm3 = 0.0
    max_over_mm = 0.0
    max_cut_h = 0.0

    for tp in tps:
        tool = Tool(meta["tools"][meta["tp_tool"][tp]])
        m = moves[moves[:, 1] == tp]
        s = samples(m)
        if not len(s):
            continue
        on_axis = np.abs(s[:, 2]) < 1e-6
        log(f"Toolpath {tp}: {tool.name} ({len(s)} samples)")
        rec: dict[str, Any] = dict(tool=tool.name, lines=[int(m[0, 0]), int(m[-1, 0])])
        if tp in check and on_axis.any():
            M = sim.reach_tables(radii_all, log=log)
            sa = s[on_axis]
            ab = np.round(sa[:, 4] % 360.0).astype(int) % 360
            ix = np.clip(np.round(sa[:, 1] / sim.P).astype(int), 0, sim.nx - 1)
            reach = M[ab, :, ix] - sa[:, 3][:, None]
            reach = np.where(np.isfinite(reach), reach, -np.inf)
            worst = []
            for q, r in enumerate(radii_all):
                i = int(np.argmax(reach[:, q]))
                worst.append(
                    dict(r=r, reach=round(float(reach[i, q]), 2), line=int(sa[i, 0]), X=round(float(sa[i, 1]), 2), Z=round(float(sa[i, 3]), 2), A=round(float(sa[i, 4]), 1))
                )
            rec["worst"] = worst
            edges = np.arange(np.floor(sa[:, 1].min() / 5) * 5, sa[:, 1].max() + 5, 5)
            zones = []
            for lo, hi in zip(edges[:-1], edges[1:]):
                zsel = (sa[:, 1] >= lo) & (sa[:, 1] < hi)
                if zsel.any():
                    mx = reach[zsel].max(axis=0)
                    zones.append(dict(x=[float(lo), float(hi)], reach=[round(float(v), 2) for v in mx], min_z=round(float(sa[zsel, 3].min()), 2)))
            rec["zones"] = zones
            for spec in holder_specs:
                R, H = (float(v) for v in spec.split(":"))
                q = min(int(np.searchsorted(radii_arr, R - 1e-9)), len(radii_all) - 1)
                bad = reach[:, q] > H
                hits_count = int(bad.sum())
                total_holder_hits += hits_count
                hits = []
                for lo, hi in spans(sa[bad, 0]):
                    w = bad & (sa[:, 0] >= lo) & (sa[:, 0] <= hi)
                    over = float((reach[w, q] - H).max())
                    max_over_mm = max(max_over_mm, over)
                    hits.append(dict(lines=[int(lo), int(hi)], x=[round(float(sa[w, 1].min()), 2), round(float(sa[w, 1].max()), 2)], over=round(over, 2)))
                rec.setdefault("holder", {})[spec] = dict(samples=hits_count, runs=hits[:100])
                log(f"  holder {spec}: {hits_count} colliding samples")

        if tool.vbit:
            if not on_axis.all():
                sim.remove_binned(s[~on_axis], tool)
                s_on = s[on_axis]
            else:
                s_on = s
            res = sim.replay(s_on, tool, log=log)
            vox = sim.P**3
            sh = res[:, 1] * vox
            shank_sum = float(sh.sum())
            total_shank_mm3 += shank_sum
            mch = float(res[:, 2].max()) if len(res) else 0.0
            max_cut_h = max(max_cut_h, mch)
            rec["shank_mm3"] = round(shank_sum, 2)
            rec["max_cut_height"] = round(mch, 2)
            log(f"  V-bit replay: shank rub {shank_sum:.1f} mm3, max cut height {mch:.2f} mm")
        else:
            sim.remove_binned(s, tool)
        rec["solid_fraction_after"] = round(float(sim.solid.mean()), 4)
        report["toolpaths"][str(tp)] = rec

    report["grid"] = dict(pitch=sim.P, nx=sim.nx, n=sim.n, half=float(sim.half))
    json_path = out / "sim_report.json"
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    chart_path = _plot_reach_chart(report, holder_specs, out / "sim_reach_chart.png")

    if total_holder_hits > 0:
        status = "fail"
    elif total_shank_mm3 > 1.0:
        status = "warn"
    else:
        status = "pass"

    summary = {
        "status": status,
        "kind": "rotary_sim",
        "elapsed_sec": round(time.time() - t0, 1),
        "holder_specs": holder_specs,
        "holder_collisions": total_holder_hits,
        "max_holder_overlap_mm": round(max_over_mm, 2),
        "shank_mm3": round(total_shank_mm3, 2),
        "max_cut_height_mm": round(max_cut_h, 2),
        "toolpaths": {
            tp: {
                "tool": rec["tool"],
                "lines": rec["lines"],
                "shank_mm3": rec.get("shank_mm3", 0.0),
                "holder_collisions": sum(h["samples"] for h in rec.get("holder", {}).values()),
            }
            for tp, rec in report["toolpaths"].items()
        },
    }
    log(f"Simulation complete in {summary['elapsed_sec']}s: status={status}")
    return {
        "summary": summary,
        "report_json": str(json_path),
        "chart_png": str(chart_path) if chart_path else None,
    }
