"""Post-processor that lifts rotary V-bit finishing moves clear of holder/model collisions."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
import trimesh
from scipy.ndimage import maximum_filter1d

from portal.cam.gcode_sim import RADII, Sim, Tool, parse, samples

F_WORD = re.compile(r"F\s*(-?\d*\.?\d+)")


def _fmt(v: float, nd: int = 3) -> str:
    s = f"{v:.{nd}f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _model_points(stl: str | Path, x0: float, pitch: float = 0.06):
    m = trimesh.load(stl, process=True, force="mesh")
    v = np.asarray(m.vertices, dtype=np.float64)
    v = np.concatenate([v, v * [-1.0, 1.0, 1.0]])
    v = np.unique(np.round(v / pitch).astype(np.int32), axis=0) * pitch
    v = v[np.argsort(v[:, 2])]
    return v[:, 2] + x0, v[:, 1], v[:, 0]


def _drop_cutter(tool: Tool, tol: float, px, pys, pzs, X, A):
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


def apply_safe_finish(
    src_gcode: str | Path,
    out_gcode: str | Path,
    *,
    stl_path: str | Path | None = None,
    holders: list[str] | None = None,
    finish_toolpath: int = 2,
    rough_toolpath: int = 1,
    gouge_tol: float = 0.15,
    holder_margin: float = 0.3,
    step_a: float = 0.5,
    z_tol: float = 0.01,
    prepass_min_mm3: float = 0.3,
    clearance: float = 27.75,
    feed: float = 1000.0,
    plunge_feed: float = 300.0,
    pitch: float = 0.25,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Lift finishing moves to clear holder (and optional STL model) and add roughing shank pre-pass."""
    t0 = time.time()
    holder_specs = list(holders or ["8:15.5"])
    raw = Path(src_gcode).read_bytes()
    nl = b"\r\n" if b"\r\n" in raw[:4096] else b"\n"
    lines = [ln.decode("utf-8", errors="replace") for ln in raw.split(nl)]
    moves, meta = parse(src_gcode)
    tool = Tool(meta["tools"][meta["tp_tool"][finish_toolpath]])
    rough = Tool(meta["tools"][meta["tp_tool"][rough_toolpath]])
    if not tool.vbit:
        raise ValueError("Finishing toolpath does not use a V-bit / engraving tool.")
    if abs(rough.r - tool.r) > 0.05 or rough.vbit:
        raise ValueError("Safe-finish pre-pass requires a flat roughing tool matching the engraving bit shank diameter.")

    m2 = moves[moves[:, 1] == finish_toolpath]
    x0 = float(np.nanmin(m2[:, 3]))

    sim = Sim(meta["stock"], pitch)
    sim.remove_binned(samples(moves[moves[:, 1] == rough_toolpath]), rough)
    parsed_holders = [tuple(float(v) for v in h.split(":")) for h in holder_specs]
    radii = sorted({R for R, _ in parsed_holders}) or [RADII[0]]
    M = sim.reach_tables(radii, log=lambda *_: None)
    M = np.maximum(M, np.roll(M, 1, axis=0))
    M = np.maximum(M, np.roll(M, -2, axis=0))
    M = maximum_filter1d(M, 3, axis=2, mode="nearest")
    log(f"Safe-finish: roughing simulated and clearance tables built ({time.time() - t0:.0f}s)")

    idx = np.flatnonzero(moves[:, 1] == finish_toolpath)
    seg, T_list, SX, SZ, SA = [], [], [], [], []
    for i in idx:
        if i == 0:
            continue
        p0, p1 = moves[i - 1], moves[i]
        if p1[2] != 1 or abs(p1[4]) > 1e-9 or abs(p0[4]) > 1e-9 or np.isnan(p0[[3, 5, 6]]).any():
            continue
        d = p1[[3, 5, 6]] - p0[[3, 5, 6]]
        n = int(max(1, np.ceil(abs(d[2]) / step_a), np.ceil(abs(d[0]) / 0.1), np.ceil(abs(d[1]) / 0.25)))
        t = np.arange(0, n + 1) / n
        seg.append((i, n + 1))
        T_list.append(t)
        SX.append(p0[3] + t * d[0])
        SZ.append(p0[5] + t * d[1])
        SA.append(p0[6] + t * d[2])

    starts = np.cumsum([0] + [len(t) for t in T_list])[:-1]
    X, Z, A = np.concatenate(SX), np.concatenate(SZ), np.concatenate(SA)

    if stl_path:
        px, pys, pzs = _model_points(stl_path, x0)
        zs_model = _drop_cutter(tool, gouge_tol, px, pys, pzs, X, A)
    else:
        zs_model = np.full(len(X), -np.inf)

    ab = np.round(A % 360.0).astype(int) % 360
    ix = np.clip(np.round(X / sim.P).astype(int), 0, sim.nx - 1)
    zs_hold = np.full(len(X), -np.inf)
    for R, L in parsed_holders:
        q = radii.index(R)
        zs_hold = np.maximum(zs_hold, M[ab, q, ix] - L + holder_margin)

    znew = np.maximum(Z, np.maximum(zs_model, zs_hold))
    lift = znew - Z
    lifted_count = int((lift > 1e-4).sum())
    max_lift = float(lift.max()) if len(lift) else 0.0

    repl: dict[int, list[str]] = {}
    poly = []
    n_changed = 0
    for (i, n), s0 in zip(seg, starts):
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
        out_idx, anchor = [], 0
        j = 2
        while j < n:
            k = np.arange(anchor + 1, j)
            interp = zz[anchor] + (zz[j] - zz[anchor]) * (t[k] - t[anchor]) / (t[j] - t[anchor])
            if np.abs(zz[k] - interp).max() > z_tol:
                out_idx.append(j - 1)
                anchor = j - 1
            j += 1
        out_idx.append(n - 1)
        fm = F_WORD.search(lines[ln - 1].split(";")[0])
        new = []
        for c, k in enumerate(out_idx):
            g = f"G1 X{_fmt(X[s0 + k])} Z{_fmt(zz[k])} A{_fmt(A[s0 + k])}"
            if c == 0 and fm:
                g += f" F{fm.group(1)}"
            new.append(g)
            poly.append((X[s0 + k], zz[k], A[s0 + k]))
        repl[ln] = new

    poly_arr = np.array(poly)
    pm = np.column_stack(
        [
            np.arange(len(poly_arr)),
            np.full(len(poly_arr), finish_toolpath),
            np.ones(len(poly_arr)),
            poly_arr[:, 0],
            np.zeros(len(poly_arr)),
            poly_arr[:, 1],
            poly_arr[:, 2],
            np.full(len(poly_arr), 1000.0),
        ]
    )
    ps = samples(pm)
    trial = Sim(meta["stock"], pitch)
    trial.solid = sim.solid.copy()
    res = trial.replay(ps, tool, log=lambda *_: None)
    rev = np.floor((ps[:, 4] - 1e-6) / 360.0).astype(int)
    vol = np.bincount(np.maximum(rev, 0), weights=res[:, 1] * sim.P**3)
    need = np.flatnonzero(vol >= prepass_min_mm3)
    groups: list[list[int]] = []
    for r in need:
        if groups and r - groups[-1][1] <= 3:
            groups[-1][1] = int(r)
        else:
            groups.append([int(r), int(r)])

    pv = [poly_arr[0]]
    for p, q in zip(poly_arr[:-1], poly_arr[1:]):
        k0, k1 = np.floor(p[2] / 360.0 + 1e-9), np.floor(q[2] / 360.0 + 1e-9)
        if q[2] > p[2] and k1 > k0:
            for kk in np.arange(k0 + 1, k1 + 1):
                ac = kk * 360.0
                if p[2] + 1e-9 < ac < q[2] - 1e-9:
                    f = (ac - p[2]) / (q[2] - p[2])
                    pv.append(p + f * (q - p))
        pv.append(q)
    pv_arr = np.array(pv)

    pre = [f"; ---- added by gcode_safe_finish: shank-clearance pre-pass ({len(groups)} zone(s)) ----"]
    n_rev = 0
    for r0, r1 in groups:
        forward = True
        last = None
        for r in range(r0, r1 + 1):
            sel = np.flatnonzero((pv_arr[:, 2] >= r * 360.0 - 1e-6) & (pv_arr[:, 2] <= (r + 1) * 360.0 + 1e-6))
            if len(sel) < 2:
                continue
            pts = np.column_stack([pv_arr[sel, 0], pv_arr[sel, 1] + tool.cone_h, pv_arr[sel, 2] - r * 360.0])
            if not forward:
                pts = pts[::-1]
            if last is None:
                pre.append(f"G0 Z{_fmt(clearance)}")
                pre.append(f"G0 X{_fmt(pts[0, 0])}")
                pre.append(f"G0 A{_fmt(pts[0, 2])}")
                pre.append(f"G1 Z{_fmt(pts[0, 1])} F{_fmt(plunge_feed)}")
            else:
                zc = max(last[1], pts[0, 1])
                if zc > last[1] + 1e-6:
                    pre.append(f"G1 Z{_fmt(zc)} F{_fmt(feed)}")
                if abs(pts[0, 0] - last[0]) > 1e-6:
                    pre.append(f"G1 X{_fmt(pts[0, 0])} F{_fmt(feed)}")
                if pts[0, 1] < zc - 1e-6:
                    pre.append(f"G1 Z{_fmt(pts[0, 1])} F{_fmt(plunge_feed)}")
            fcur = None
            for p, q in zip(pts[:-1], pts[1:]):
                if np.abs(q - p).max() < 1e-6:
                    continue
                f = plunge_feed if q[1] - p[1] < -0.3 else feed
                w = "G1"
                if abs(q[0] - p[0]) > 1e-6:
                    w += f" X{_fmt(q[0])}"
                if abs(q[1] - p[1]) > 1e-6:
                    w += f" Z{_fmt(q[1])}"
                if abs(q[2] - p[2]) > 1e-6:
                    w += f" A{_fmt(q[2])}"
                if f != fcur:
                    w += f" F{_fmt(f)}"
                    fcur = f
                pre.append(w)
            last = pts[-1]
            forward = not forward
            n_rev += 1
        pre.append(f"G0 Z{_fmt(clearance)}")
    if n_rev:
        pre.append("G0 A0")
        pre.append("; ---- end of shank-clearance pre-pass ----")
    else:
        pre = []

    i_tp2 = next(i for i, ln in enumerate(lines) if "TOOLPATH_START" in ln and f"toolpath_number={finish_toolpath}" in ln)
    i_park = max(i for i in range(i_tp2) if lines[i].strip().startswith("G0 Y"))
    out_lines = []
    for i, ln in enumerate(lines):
        if i == i_park and pre:
            out_lines.extend(pre)
        if (i + 1) in repl:
            out_lines.extend(repl[i + 1])
        else:
            out_lines.append(ln)
    Path(out_gcode).write_bytes(nl.join(s.encode("utf-8") for s in out_lines))
    log(f"Wrote {Path(out_gcode).name}: lifted {lifted_count} samples (max {max_lift:.2f} mm), pre-pass {n_rev} revs.")
    return {
        "out_path": str(out_gcode),
        "lifted_samples": lifted_count,
        "max_lift_mm": round(max_lift, 3),
        "rewritten_moves": n_changed,
        "prepass_revolutions": n_rev,
        "elapsed_sec": round(time.time() - t0, 1),
    }
