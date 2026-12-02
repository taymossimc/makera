"""Time-ordered holder-clearance, flute-length, and rapid-collision check for rotary roughing."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
from scipy.ndimage import maximum_filter1d

from portal.cam.gcode_sim import Sim, Tool, parse, samples

RADII = [2.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 14.0]


def chunk_reach(sim: Sim, s, radii):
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


def run_rough_check(
    gcode_path: str | Path,
    out_dir: str | Path,
    *,
    toolpath: int = 1,
    pitch: float = 0.25,
    chunk: int = 8000,
    rapid_tol: float = 0.05,
    max_offaxis: float = 25.0,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    t0 = time.time()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    moves, meta = parse(gcode_path)
    sim = Sim(meta["stock"], pitch)
    for tp in sorted(set(moves[:, 1].astype(int))):
        if tp >= toolpath:
            break
        if tp in meta["tp_tool"] and meta["tp_tool"][tp] in meta["tools"]:
            sim.remove_binned(samples(moves[moves[:, 1] == tp]), Tool(meta["tools"][meta["tp_tool"][tp]]))
    tool = Tool(meta["tools"][meta["tp_tool"][toolpath]])
    s = samples(moves[moves[:, 1] == toolpath])
    s = s[np.abs(s[:, 2]) <= max_offaxis]
    g_of_line = dict(zip(moves[:, 0].astype(int), moves[:, 2].astype(int)))
    rapid = np.array([g_of_line[int(ln)] == 0 for ln in s[:, 0]])
    cut_v = np.zeros(len(s), dtype=np.float32)
    reach = np.empty((len(s), len(RADII)), dtype=np.float32)
    cut_h = np.zeros(len(s), dtype=np.float32)
    log(f"Rough check tp={toolpath} ({tool.name}), {len(s)} samples...")
    for c0 in range(0, len(s), chunk):
        ss = s[c0 : c0 + chunk]
        reach[c0 : c0 + chunk] = chunk_reach(sim, ss, RADII)
        on = np.abs(ss[:, 2]) < 1e-6
        cls = np.where(on, 0, np.where(rapid[c0 : c0 + chunk], 2, 1))
        cuts = np.r_[0, np.flatnonzero(np.diff(cls)) + 1, len(ss)]
        for r0, r1 in zip(cuts[:-1], cuts[1:]):
            sl = slice(c0 + r0, c0 + r1)
            if cls[r0] == 0:
                res = sim.replay(ss[r0:r1], tool, log=lambda *_: None)
                cut_h[sl] = res[:, 2]
                cut_v[sl] = (res[:, 0] + res[:, 1]) * pitch**3
            else:
                cut_h[sl] = np.maximum(chunk_reach(sim, ss[r0:r1], [tool.r])[:, 0], 0.0)
                n0 = int(sim.solid.sum())
                sim.remove_binned(ss[r0:r1], tool)
                cut_v[sl] = (n0 - int(sim.solid.sum())) * pitch**3 / max(r1 - r0, 1)
    reach = np.where(np.isfinite(reach), reach, -np.inf)
    i = int(np.argmax(cut_h)) if len(cut_h) else 0
    over_flute = int((cut_h > tool.flute).sum()) if tool.flute > 0 else 0
    rl = s[rapid, 0].astype(int)
    vol = np.bincount(rl, weights=cut_v[rapid]) if rapid.any() else np.zeros(1)
    bad = np.flatnonzero(vol > rapid_tol)
    rep = {
        "file": str(gcode_path),
        "toolpath": toolpath,
        "tool": tool.name,
        "flute_mm": tool.flute,
        "max_cut_height_mm": round(float(cut_h[i]), 2) if len(cut_h) else 0.0,
        "samples_over_flute": over_flute,
        "rapids_total": int(len(np.unique(rl))),
        "rapids_in_material": [dict(line=int(ln), mm3=round(float(vol[ln]), 2)) for ln in bad[:50]],
        "elapsed_sec": round(time.time() - t0, 1),
    }
    out_json = out / "rough_check.json"
    out_json.write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    return {"summary": rep, "report_json": str(out_json)}
