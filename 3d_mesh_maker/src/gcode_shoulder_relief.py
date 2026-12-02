"""Add a shoulder-relief roughing block to a MakeraStudio rotary (4th-axis) job.

MakeraStudio leaves a full-radius "support" shoulder of stock just beyond the end of the model.
A short engraving bit that has to reach the rotary axis next to that shoulder puts the bit
collar / spindle nose into it.  This script inserts extra moves for the roughing tool (first
tool of the file) that mill the shoulder down to a small neck *before* the normal roughing
starts (while the bar is still solid), and leaves every original line untouched.

The neck is described in the stock frame by indexed flats and an optional turned radius:
    --face A:Z   at rotary angle A, face-mill the slot down to height Z above the axis
    --turn R --turn-range A0 A1   on-axis turning down to radius R between two angles

Usage (Rabbit Knight):
    python -m src.gcode_shoulder_relief "gcode_files/Rabbit Knight v1_MULT_191228.nc"
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np


def fmt(v):
    s = f"{v:.3f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def layers(top, bottom, step):
    zs = list(np.arange(top, bottom + 1e-6, -step))
    if zs[-1] - bottom > 1e-6:
        zs.append(bottom)
    return [round(float(z), 3) for z in zs]


def build(a):
    r = a.tool_diameter / 2.0
    x_lo, x_hi = a.x_edge_min + r, a.x_edge_max - r
    n_pass = max(2, int(np.ceil((x_hi - x_lo) / (a.stepover * a.tool_diameter))) + 1)
    xpass = [round(float(x), 2) for x in np.linspace(x_lo, x_hi, n_pass)]
    faces = [tuple(float(v) for v in f.split(":")) for f in a.face]
    out = []
    add = out.append
    add("; ---- added by gcode_shoulder_relief.py: shoulder relief (roughing tool) ----")
    add(f"; slot X {fmt(a.x_edge_min)}..{fmt(a.x_edge_max)}; faces (A:Z) "
        + " ".join(f"{fmt(A)}:{fmt(z)}" for A, z in faces)
        + (f"; turned to R{fmt(a.turn)} for A {fmt(a.turn_range[0])}..{fmt(a.turn_range[1])}" if a.turn else ""))
    half = a.stock_half                      # lateral half-width of what is still standing in the slot
    first = True
    side = -1.0
    for A, depth in faces:
        # lateral half-width at this index: narrower once both perpendicular faces are cut
        perp = [d2 for A2, d2 in faces[:faces.index((A, depth))] if abs(((A2 - A) % 180.0) - 90.0) < 1e-6]
        lat = half if len(perp) < 2 else max(perp)
        y_out = round(lat + r + a.side_clearance, 2)
        if first:
            add(f"G0 X{fmt(xpass[0])}")
            add(f"G0 Y{fmt(side * y_out)}")
            add(f"G0 A{fmt(A)}")
            add(f"G1 Z{fmt(a.clearance)} F{fmt(a.approach_feed)}")
            first = False
        else:
            add(f"G0 Z{fmt(a.clearance)}")
            add(f"G0 A{fmt(A)}")
            add(f"G0 X{fmt(xpass[0])}")
            add(f"G0 Y{fmt(side * y_out)}")
        zs = layers(a.stock_half, depth, a.stepdown)
        add(f"G0 Z{fmt(zs[0] + 1.0)}")
        order = list(xpass)
        for z in zs:
            add(f"G1 Z{fmt(z)} F{fmt(a.plunge_feed)}")
            for i, x in enumerate(order):
                if i:
                    add(f"G1 X{fmt(x)}")
                side = -side
                add(f"G1 Y{fmt(side * y_out)}" + (f" F{fmt(a.feed)}" if i == 0 else ""))
            order.reverse()
        # leave the tool where the next face expects it (X of the first pass is re-commanded)
    if a.turn:
        a0, a1 = a.turn_range
        corner = max(np.hypot(d1, d2) for (A1, d1) in faces for (A2, d2) in faces
                     if abs(((A2 - A1) % 180.0) - 90.0) < 1e-6)
        zs = layers(a.turn + a.stepdown * np.ceil((corner - a.turn) / a.stepdown - 1e-9), a.turn, a.stepdown)[1:] \
            if corner > a.turn else []
        angs = [round(float(v), 2) for v in np.arange(a0, a1 + 1e-6, a.turn_step)]
        add(f"G0 Z{fmt(a.clearance)}")
        add("G0 Y0")
        add(f"G0 X{fmt(xpass[0])}")
        add(f"G0 A{fmt(angs[0])}")
        x_ends = [xpass[0], xpass[-1]]
        k = 0
        for li, z in enumerate(zs):
            if li == 0:
                add(f"G0 Z{fmt(z + 1.5)}")
            add(f"G1 Z{fmt(z)} F{fmt(a.plunge_feed)}")
            seq = angs if li % 2 == 0 else angs[::-1]
            for j, ang in enumerate(seq):
                if j:
                    add(f"G1 A{fmt(ang)}")
                k ^= 1
                add(f"G1 X{fmt(x_ends[k])}" + (f" F{fmt(a.feed)}" if j == 0 else ""))
    add(f"G0 Z{fmt(a.clearance)}")
    add("; ---- end of shoulder relief; original roughing follows ----")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("gcode")
    ap.add_argument("--out", default=None)
    ap.add_argument("--x-edge-min", type=float, default=80.15, help="left wall of the relief slot (mm)")
    ap.add_argument("--x-edge-max", type=float, default=87.04, help="right wall of the relief slot (mm)")
    ap.add_argument("--face", action="append", default=None, metavar="A:Z")
    ap.add_argument("--turn", type=float, default=13.5, help="turned radius (0 = none)")
    ap.add_argument("--turn-range", type=float, nargs=2, default=[36.0, 144.0])
    ap.add_argument("--turn-step", type=float, default=4.0)
    ap.add_argument("--stock-half", type=float, default=17.5)
    ap.add_argument("--tool-diameter", type=float, default=3.175)
    ap.add_argument("--stepdown", type=float, default=0.99)
    ap.add_argument("--stepover", type=float, default=0.6, help="fraction of the tool diameter")
    ap.add_argument("--side-clearance", type=float, default=1.5)
    ap.add_argument("--clearance", type=float, default=27.75)
    ap.add_argument("--feed", type=float, default=1000)
    ap.add_argument("--plunge-feed", type=float, default=300)
    ap.add_argument("--approach-feed", type=float, default=500)
    a = ap.parse_args()
    if a.face is None:
        # Rabbit Knight: sides first, then the ear face (A=90) and the face opposite the ears
        a.face = ["0:8", "180:8", "90:12", "270:8"]

    src = Path(a.gcode)
    dst = Path(a.out) if a.out else src.with_name(src.stem + "_shoulder_relief" + src.suffix)
    raw = src.read_bytes()
    nl = b"\r\n" if b"\r\n" in raw[:4096] else b"\n"
    lines = raw.split(nl)
    # insert after the first spindle start that follows the first tool change
    i_tc = next(i for i, l in enumerate(lines) if l.strip().startswith(b"T") and b"M6" in l)
    i_ins = next(i for i in range(i_tc, len(lines)) if b"M3" in lines[i].split(b";")[0]) + 1
    block = [s.encode() for s in build(a)]
    new = lines[:i_ins] + block + lines[i_ins:]
    dst.write_bytes(nl.join(new))
    print(f"inserted {len(block)} lines after line {i_ins} ({lines[i_ins - 1].decode().strip()!r})")
    print(f"wrote {dst}")


if __name__ == "__main__":
    main()
