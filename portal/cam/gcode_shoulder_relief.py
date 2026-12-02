"""Inject a shoulder-relief roughing pass into a MakeraStudio rotary G-code file."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import numpy as np


def _fmt(v: float) -> str:
    s = f"{v:.3f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _layers(top: float, bottom: float, step: float) -> list[float]:
    zs = list(np.arange(top, bottom + 1e-6, -step))
    if zs[-1] - bottom > 1e-6:
        zs.append(bottom)
    return [round(float(z), 3) for z in zs]


def apply_shoulder_relief(
    src_gcode: str | Path,
    out_gcode: str | Path,
    *,
    x_edge_min: float = 80.15,
    x_edge_max: float = 87.04,
    faces: list[str] | None = None,
    turn: float = 13.5,
    turn_range: tuple[float, float] = (36.0, 144.0),
    turn_step: float = 4.0,
    stock_half: float = 17.5,
    tool_diameter: float = 3.175,
    stepdown: float = 0.99,
    stepover: float = 0.6,
    side_clearance: float = 1.5,
    clearance: float = 27.75,
    feed: float = 1000.0,
    plunge_feed: float = 300.0,
    approach_feed: float = 500.0,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    face_specs = faces or ["0:8", "180:8", "90:12", "270:8"]
    parsed_faces = [tuple(float(v) for v in f.split(":")) for f in face_specs]
    r = tool_diameter / 2.0
    x_lo, x_hi = x_edge_min + r, x_edge_max - r
    n_pass = max(2, int(np.ceil((x_hi - x_lo) / (stepover * tool_diameter))) + 1)
    xpass = [round(float(x), 2) for x in np.linspace(x_lo, x_hi, n_pass)]

    block: list[str] = []
    add = block.append
    add("; ---- added by gcode_shoulder_relief: shoulder relief (roughing tool) ----")
    add(f"; slot X {_fmt(x_edge_min)}..{_fmt(x_edge_max)}")
    first = True
    side = -1.0
    for idx_f, (A, depth) in enumerate(parsed_faces):
        perp = [d2 for A2, d2 in parsed_faces[:idx_f] if abs(((A2 - A) % 180.0) - 90.0) < 1e-6]
        lat = stock_half if len(perp) < 2 else max(perp)
        y_out = round(lat + r + side_clearance, 2)
        if first:
            add(f"G0 X{_fmt(xpass[0])}")
            add(f"G0 Y{_fmt(side * y_out)}")
            add(f"G0 A{_fmt(A)}")
            add(f"G1 Z{_fmt(clearance)} F{_fmt(approach_feed)}")
            first = False
        else:
            add(f"G0 Z{_fmt(clearance)}")
            add(f"G0 A{_fmt(A)}")
            add(f"G0 X{_fmt(xpass[0])}")
            add(f"G0 Y{_fmt(side * y_out)}")
        zs = _layers(stock_half, depth, stepdown)
        add(f"G0 Z{_fmt(zs[0] + 1.0)}")
        order = list(xpass)
        for z in zs:
            add(f"G1 Z{_fmt(z)} F{_fmt(plunge_feed)}")
            for i, x in enumerate(order):
                if i:
                    add(f"G1 X{_fmt(x)}")
                side = -side
                add(f"G1 Y{_fmt(side * y_out)}" + (f" F{_fmt(feed)}" if i == 0 else ""))
            order.reverse()
    if turn:
        a0, a1 = turn_range
        corner = max(
            np.hypot(d1, d2)
            for (A1, d1) in parsed_faces
            for (A2, d2) in parsed_faces
            if abs(((A2 - A1) % 180.0) - 90.0) < 1e-6
        )
        zs = _layers(turn + stepdown * np.ceil((corner - turn) / stepdown - 1e-9), turn, stepdown)[1:] if corner > turn else []
        angs = [round(float(v), 2) for v in np.arange(a0, a1 + 1e-6, turn_step)]
        add(f"G0 Z{_fmt(clearance)}")
        add("G0 Y0")
        add(f"G0 X{_fmt(xpass[0])}")
        add(f"G0 A{_fmt(angs[0])}")
        x_ends = [xpass[0], xpass[-1]]
        k = 0
        for li, z in enumerate(zs):
            if li == 0:
                add(f"G0 Z{_fmt(z + 1.5)}")
            add(f"G1 Z{_fmt(z)} F{_fmt(plunge_feed)}")
            seq = angs if li % 2 == 0 else angs[::-1]
            for j, ang in enumerate(seq):
                if j:
                    add(f"G1 A{_fmt(ang)}")
                k ^= 1
                add(f"G1 X{_fmt(x_ends[k])}" + (f" F{_fmt(feed)}" if j == 0 else ""))
    add(f"G0 Z{_fmt(clearance)}")
    add("; ---- end of shoulder relief ----")

    src = Path(src_gcode)
    dst = Path(out_gcode)
    raw = src.read_bytes()
    nl = b"\r\n" if b"\r\n" in raw[:4096] else b"\n"
    lines = raw.split(nl)
    i_tc = next(i for i, ln in enumerate(lines) if ln.strip().startswith(b"T") and b"M6" in ln)
    i_ins = next(i for i in range(i_tc, len(lines)) if b"M3" in lines[i].split(b";")[0]) + 1
    new = lines[:i_ins] + [s.encode("utf-8") for s in block] + lines[i_ins:]
    dst.write_bytes(nl.join(new))
    log(f"Shoulder relief inserted {len(block)} lines into {dst.name}")
    return {"out_path": str(dst), "inserted_lines": len(block)}
