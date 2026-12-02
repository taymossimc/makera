"""Engrave text on a flat rectangular surface: layout, live-preview geometry, toolpaths and Carvera G-code.

Coordinates are millimetres on the surface: X to the right, Y away from the operator, origin at the
front-left corner, Z=0 on the top face. "Size" is the height of a capital letter.

Three engraving styles:

- ``stroke``  single-line (Hershey) fonts: the cutter follows each stroke once. Fastest.
- ``outline`` outline fonts: the cutter traces the edge of each letter, centred on the edge.
- ``fill``    outline fonts: the inside of each letter is cleared with passes that follow its shape, the
              outermost pass keeping the cutter's edge on the letter's edge. Strokes narrower than the
              cutter get a pass down their middle instead.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np

from portal.cam import fonts as font_lib
from portal.cam.tool_library import build_tool_checklist, load_library

SIZES_MM = [1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 30, 40, 50]
MAX_TEXT_CHARS = 2000
MAX_SURFACE_MM = 400.0
MAX_DEPTH_MM = 3.0
SAFE_Z_TOP = 15.0
SAFE_Z_LOCAL = 5.0
TRAVEL_Z = 2.0
APPROACH_Z = 0.5
MAX_FEED = 1200.0
MAX_PLUNGE = 400.0
MAX_MASK_PIXELS = 8_000_000

# Feed, plunge and depth-per-pass factors scale the selected tool's library values, which are set for aluminum.
MATERIALS: dict[str, dict[str, Any]] = {
    "aluminum_6061": dict(
        label="Aluminum 6061", metal=True, depth=0.15, feed=1.0, plunge=1.0, stepdown=1.0,
        swatch="#c7ccd4", cut="#5a626e", stock="6061 Aluminum",
    ),
    "aluminum_anodized": dict(
        label="Anodized aluminum (cut through the coating)", metal=True, depth=0.05, feed=1.0, plunge=1.0,
        stepdown=1.0, swatch="#27324a", cut="#d9dde4", stock="Anodized 6061 Aluminum",
    ),
    "brass": dict(
        label="Brass", metal=True, depth=0.15, feed=0.9, plunge=1.0, stepdown=1.0,
        swatch="#cdaa52", cut="#6d5620", stock="Brass",
    ),
    "copper": dict(
        label="Copper", metal=True, depth=0.12, feed=0.8, plunge=0.8, stepdown=0.8,
        swatch="#c9804f", cut="#6a3a1c", stock="Copper",
    ),
    "acrylic": dict(
        label="Acrylic", metal=False, depth=0.30, feed=2.0, plunge=2.0, stepdown=2.5,
        swatch="#e6edf5", cut="#8aa0b8", stock="Acrylic (non-metal plastic)",
    ),
    "plastic": dict(
        label="Plastic (ABS, Delrin, HDPE)", metal=False, depth=0.30, feed=2.0, plunge=2.0, stepdown=3.0,
        swatch="#2b2f36", cut="#c9ced6", stock="Plastic (non-metal)",
    ),
    "laminate": dict(
        label="Engraving laminate (two-colour plastic)", metal=False, depth=0.25, feed=2.0, plunge=2.0,
        stepdown=3.0, swatch="#1f2937", cut="#f1f5f9", stock="Engraving laminate (non-metal plastic)",
    ),
    "hardwood": dict(
        label="Hardwood", metal=False, depth=0.50, feed=2.5, plunge=2.5, stepdown=4.0,
        swatch="#b98556", cut="#5c3a1c", stock="Hardwood (non-metal wood)",
    ),
    "softwood": dict(
        label="Softwood / plywood", metal=False, depth=0.60, feed=3.0, plunge=3.0, stepdown=5.0,
        swatch="#dcc39a", cut="#7a5a30", stock="Softwood / plywood (non-metal wood)",
    ),
    "mdf": dict(
        label="MDF", metal=False, depth=0.50, feed=3.0, plunge=3.0, stepdown=5.0,
        swatch="#b59a78", cut="#5e4a33", stock="MDF (non-metal wood)",
    ),
}
DEFAULT_MATERIAL = "aluminum_6061"
ENGRAVE_TOOL_TYPES = {"engraving", "chamfer", "flat", "ball", "corn"}


@dataclass
class Spec:
    width: float
    height: float
    material: str
    tool_id: str
    font_id: str
    size_mm: float
    style: str  # fill | outline (ignored for single-line fonts)
    letter_spacing: float
    line_spacing: float
    h_align: str
    h_offset: float
    v_align: str
    v_offset: float
    text: str
    depth: float
    origin: str  # corner | center
    title: str = ""


def _num(params: dict[str, Any], key: str, default: float, label: str, lo: float, hi: float) -> float:
    raw = params.get(key, default)
    if raw in ("", None):
        raw = default
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number.") from None
    if not math.isfinite(val) or val < lo or val > hi:
        raise ValueError(f"{label} must be between {lo:g} and {hi:g}.")
    return val


def parse_spec(params: dict[str, Any]) -> Spec:
    """Validate raw form values. Raises ValueError with a message fit to show the operator."""
    material = str(params.get("material") or DEFAULT_MATERIAL)
    if material not in MATERIALS:
        raise ValueError(f"Unknown material: {material}")
    style = str(params.get("style") or "fill")
    if style not in ("fill", "outline"):
        raise ValueError("Engraving style must be fill or outline.")
    h_align = str(params.get("h_align") or "center")
    v_align = str(params.get("v_align") or "center")
    if h_align not in ("left", "center", "right"):
        raise ValueError("Horizontal alignment must be left, center or right.")
    if v_align not in ("top", "center", "bottom"):
        raise ValueError("Vertical alignment must be top, center or bottom.")
    origin = str(params.get("origin") or "corner")
    if origin not in ("corner", "center"):
        raise ValueError("Work origin must be corner or center.")
    text = str(params.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
    if len(text) > MAX_TEXT_CHARS:
        raise ValueError(f"Text is limited to {MAX_TEXT_CHARS} characters.")
    depth_default = MATERIALS[material]["depth"]
    return Spec(
        width=_num(params, "width", 100.0, "Surface width", 1.0, MAX_SURFACE_MM),
        height=_num(params, "height", 50.0, "Surface height", 1.0, MAX_SURFACE_MM),
        material=material,
        tool_id=str(params.get("tool") or ""),
        font_id=str(params.get("font") or ""),
        size_mm=_num(params, "size_mm", 5.0, "Letter height", 0.5, 200.0),
        style=style,
        letter_spacing=_num(params, "letter_spacing", 0.0, "Letter spacing", -5.0, 50.0),
        line_spacing=_num(params, "line_spacing", 1.0, "Line spacing", 0.5, 5.0),
        h_align=h_align,
        h_offset=_num(params, "h_offset", 0.0, "Horizontal offset", 0.0, MAX_SURFACE_MM),
        v_align=v_align,
        v_offset=_num(params, "v_offset", 0.0, "Vertical offset", 0.0, MAX_SURFACE_MM),
        text=text,
        depth=_num(params, "depth", depth_default, "Engraving depth", 0.01, MAX_DEPTH_MM),
        origin=origin,
        title=str(params.get("title") or "").strip(),
    )


# ---- cutter geometry and cutting data ----


def cut_radius(tool: dict[str, Any], depth: float) -> float:
    """Half the width of the groove the tool leaves at this depth."""
    ttype = tool["type"]
    if ttype in ("engraving", "chamfer") and tool["included_angle_deg"] > 0:
        half = math.radians(tool["included_angle_deg"] / 2.0)
        return min(tool["diameter_mm"] / 2.0, tool["tip_diameter_mm"] / 2.0 + depth * math.tan(half))
    if ttype == "ball":
        r = tool["diameter_mm"] / 2.0
        d = min(depth, r)
        return math.sqrt(max(0.0, r * r - (r - d) ** 2))
    return tool["diameter_mm"] / 2.0


def machining(tool: dict[str, Any], material_id: str, depth: float) -> dict[str, Any]:
    """Feeds, depth per pass and groove width for this tool, material and depth."""
    if tool["type"] not in ENGRAVE_TOOL_TYPES:
        raise ValueError(f"{tool['name']} is a {tool['type']} bit and cannot engrave text.")
    mat = MATERIALS[material_id]
    max_depth = MAX_DEPTH_MM
    if tool["flute_length_mm"] > 0:
        max_depth = min(max_depth, tool["flute_length_mm"])
    if depth > max_depth + 1e-9:
        raise ValueError(f"Depth {depth:g} mm is more than {tool['name']} can cut ({max_depth:g} mm).")
    per_pass = max(0.02, float(tool["stepdown_mm"] or 0.1) * mat["stepdown"])
    passes = max(1, int(math.ceil(depth / per_pass - 1e-9)))
    levels = [round(-depth * (i + 1) / passes, 4) for i in range(passes)]
    radius = cut_radius(tool, depth)
    if radius < 0.02:
        raise ValueError(f"{tool['name']} leaves almost no groove at {depth:g} mm depth.")
    tip = float(tool["tip_diameter_mm"] or tool["diameter_mm"])
    if tool["type"] in ("engraving", "chamfer") and tool["included_angle_deg"] > 0:
        # Keep the ridge left between neighbouring passes to about a quarter of the depth.
        half = math.radians(tool["included_angle_deg"] / 2.0)
        stepover = min(1.8 * radius, tip + 0.5 * depth * math.tan(half))
    elif tool["type"] == "ball":
        stepover = 1.2 * radius
    else:
        stepover = 0.9 * radius
    stepover = max(stepover, 0.05)
    return {
        "feed": round(min(MAX_FEED, max(30.0, float(tool["feed_mm_min"] or 300.0) * mat["feed"]))),
        "plunge": round(min(MAX_PLUNGE, max(20.0, float(tool["plunge_mm_min"] or 80.0) * mat["plunge"]))),
        "rpm": round(float(tool["rpm"] or 12000.0)),
        "passes": passes,
        "pass_depth": round(depth / passes, 4),
        "levels": levels,
        "radius": radius,
        "cut_width": round(2.0 * radius, 4),
        "stepover": stepover,
    }


# ---- layout ----


@dataclass
class Line:
    text: str
    baseline: float  # surface Y of the baseline
    x_origin: float  # surface X of the pen at the start of the line
    boundaries: list[float]  # surface X of the pen before each character and after the last
    chars: list[tuple[str, float]]  # (character, surface X of its pen origin) for characters that exist in the font
    ink: tuple[float, float, float, float] | None  # xmin, ymin, xmax, ymax in surface coordinates


@dataclass
class Layout:
    scale: float  # millimetres per font unit
    cap_mm: float
    pitch_mm: float
    lines: list[Line]
    bbox: tuple[float, float, float, float] | None  # extent of what gets cut, including the groove width
    missing: list[str] = field(default_factory=list)


def effective_mode(face, spec: Spec) -> str:
    return "stroke" if face.kind == "stroke" else spec.style


def layout_text(spec: Spec, face, pad: float) -> Layout:
    """Place every character. ``pad`` is how far the cut extends beyond the letter geometry."""
    scale = spec.size_mm / face.cap_units
    pitch = spec.line_spacing * face.line_units * scale
    raw_lines = spec.text.split("\n")
    missing: list[str] = []
    rel: list[dict[str, Any]] = []
    for idx, text in enumerate(raw_lines):
        pen = 0.0
        boundaries = [0.0]
        chars: list[tuple[str, float]] = []
        ink: list[float] | None = None
        for ch in text:
            glyph = face.glyph(ch)
            if glyph is None:
                if ch not in missing and ch != "\t":
                    missing.append(ch)
                boundaries.append(pen)
                continue
            if glyph.bounds is not None:
                gx0, gy0, gx1, gy1 = glyph.bounds
                box = [pen + gx0 * scale, gy0 * scale, pen + gx1 * scale, gy1 * scale]
                ink = box if ink is None else [min(ink[0], box[0]), min(ink[1], box[1]), max(ink[2], box[2]), max(ink[3], box[3])]
            chars.append((ch, pen))
            pen += glyph.advance * scale + spec.letter_spacing
            boundaries.append(pen)
        rel.append({"text": text, "y": -idx * pitch, "boundaries": boundaries, "chars": chars, "ink": ink})

    inked = [r for r in rel if r["ink"] is not None]
    if inked:
        top = max(r["y"] + r["ink"][3] for r in inked)
        bottom = min(r["y"] + r["ink"][1] for r in inked)
    else:  # nothing to cut yet: align the empty first line's capital-letter box so the caret has a place
        top, bottom = spec.size_mm, 0.0
    if spec.v_align == "top":
        y_shift = spec.height - spec.v_offset - pad - top
    elif spec.v_align == "bottom":
        y_shift = spec.v_offset + pad - bottom
    else:
        y_shift = spec.height / 2.0 - (top + bottom) / 2.0

    lines: list[Line] = []
    bbox: list[float] | None = None
    for r in rel:
        ix0, ix1 = (r["ink"][0], r["ink"][2]) if r["ink"] is not None else (0.0, 0.0)
        if spec.h_align == "left":
            x_shift = spec.h_offset + pad - ix0
        elif spec.h_align == "right":
            x_shift = spec.width - spec.h_offset - pad - ix1
        else:
            x_shift = spec.width / 2.0 - (ix0 + ix1) / 2.0
        base = r["y"] + y_shift
        ink = None
        if r["ink"] is not None:
            ink = (r["ink"][0] + x_shift, r["ink"][1] + base, r["ink"][2] + x_shift, r["ink"][3] + base)
            cut = [ink[0] - pad, ink[1] - pad, ink[2] + pad, ink[3] + pad]
            bbox = cut if bbox is None else [min(bbox[0], cut[0]), min(bbox[1], cut[1]), max(bbox[2], cut[2]), max(bbox[3], cut[3])]
        lines.append(
            Line(
                text=r["text"],
                baseline=base,
                x_origin=x_shift,
                boundaries=[b + x_shift for b in r["boundaries"]],
                chars=[(ch, x + x_shift) for ch, x in r["chars"]],
                ink=ink,
            )
        )
    return Layout(scale=scale, cap_mm=spec.size_mm, pitch_mm=pitch, lines=lines, bbox=tuple(bbox) if bbox else None, missing=missing)


def overflow(layout: Layout, spec: Spec, tol: float = 0.005) -> dict[str, float]:
    """How far the cut runs past each edge of the surface, in millimetres (only edges that are exceeded)."""
    if layout.bbox is None:
        return {}
    x0, y0, x1, y1 = layout.bbox
    out = {}
    if x0 < -tol:
        out["left"] = round(-x0, 2)
    if x1 > spec.width + tol:
        out["right"] = round(x1 - spec.width, 2)
    if y0 < -tol:
        out["bottom"] = round(-y0, 2)
    if y1 > spec.height + tol:
        out["top"] = round(y1 - spec.height, 2)
    return out


def _overflow_message(over: dict[str, float]) -> str:
    parts = [f"{edge} by {amount:g} mm" for edge, amount in over.items()]
    return "The text does not fit the surface: it runs past the " + ", ".join(parts) + "."


def _resolve(spec: Spec, fonts_dir: str | Path, library_path: str | Path):
    tools = load_library(library_path)
    if spec.tool_id not in tools:
        raise ValueError("Choose an engraving tool.")
    tool = tools[spec.tool_id]
    mach = machining(tool, spec.material, spec.depth)
    face = font_lib.load_face(fonts_dir, spec.font_id)
    mode = effective_mode(face, spec)
    pad = 0.0 if mode == "fill" else mach["radius"]
    layout = layout_text(spec, face, pad)
    return tool, mach, face, mode, layout


def preview(params: dict[str, Any], fonts_dir: str | Path, library_path: str | Path) -> dict[str, Any]:
    """Geometry for the live preview: glyph shapes, where each goes, caret positions and fit warnings."""
    spec = parse_spec(params)
    tool, mach, face, mode, layout = _resolve(spec, fonts_dir, library_path)
    glyph_keys: dict[str, str] = {}
    glyph_paths: dict[str, str] = {}
    placements: list[list[Any]] = []
    for line in layout.lines:
        for ch, x in line.chars:
            glyph = face.glyph(ch)
            if glyph is None or not glyph.svg:
                continue
            key = glyph_keys.get(ch)
            if key is None:
                key = f"g{len(glyph_keys)}"
                glyph_keys[ch] = key
                glyph_paths[key] = glyph.svg
            placements.append([key, round(x, 4), round(line.baseline, 4)])
    over = overflow(layout, spec)
    warnings: list[str] = []
    if over:
        warnings.append(_overflow_message(over))
    if layout.missing:
        shown = " ".join(layout.missing[:12])
        warnings.append(f"This font has no shape for: {shown}")
    stem_mm = float(getattr(face, "stem_units", 0.0)) * layout.scale
    if mode == "fill" and 0 < stem_mm < 0.95 * mach["cut_width"]:
        warnings.append(
            f"The letter strokes (about {stem_mm:.2f} mm) are narrower than the {mach['cut_width']:.2f} mm groove, "
            "so the text will engrave bolder than shown. Use a larger size, a finer tool or a single-line font."
        )
    mat = MATERIALS[spec.material]
    block = None
    if layout.bbox is not None:
        block = [round(v, 3) for v in layout.bbox]
    return {
        "surface": {"width": spec.width, "height": spec.height},
        "mode": mode,
        "scale": layout.scale,
        "cut_width_mm": mach["cut_width"],
        "glyphs": glyph_paths,
        "placements": placements,
        "lines": [
            {
                "baseline": round(line.baseline, 4),
                "boundaries": [round(b, 4) for b in line.boundaries],
            }
            for line in layout.lines
        ],
        "cap_mm": spec.size_mm,
        "bbox": block,
        "fits": not over,
        "overflow": over,
        "has_ink": layout.bbox is not None,
        "warnings": warnings,
        "material": {"swatch": mat["swatch"], "cut": mat["cut"], "label": mat["label"]},
        "cutting": {
            "tool": tool["name"],
            "slot": tool["slot"],
            "feed": mach["feed"],
            "plunge": mach["plunge"],
            "rpm": mach["rpm"],
            "passes": mach["passes"],
            "pass_depth": mach["pass_depth"],
            "depth": spec.depth,
        },
    }


# ---- toolpath geometry ----


@dataclass
class CutPath:
    pts: np.ndarray  # (n, 2) surface millimetres
    closed: bool
    group: int = 0  # letters are cut group by group to keep travel short
    rank: float = 0.0  # within a group, lower ranks are cut first


def _simplify(pts: np.ndarray, tol: float) -> np.ndarray:
    """Douglas-Peucker: drop points that lie within ``tol`` of the simplified line."""
    n = len(pts)
    if n < 3:
        return pts
    keep = np.zeros(n, dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        seg = pts[b] - pts[a]
        length = math.hypot(seg[0], seg[1])
        rel = pts[a + 1 : b] - pts[a]
        if length < 1e-12:
            d = np.hypot(rel[:, 0], rel[:, 1])
        else:
            d = np.abs(seg[0] * rel[:, 1] - seg[1] * rel[:, 0]) / length
        i = int(np.argmax(d))
        if d[i] > tol:
            k = a + 1 + i
            keep[k] = True
            stack.append((a, k))
            stack.append((k, b))
    return pts[keep]


def _contours(z: np.ndarray, level: float) -> list[np.ndarray]:
    from contourpy import LineType, contour_generator

    gen = contour_generator(z=z, line_type=LineType.Separate, corner_mask=False)
    return [np.asarray(line, dtype=float) for line in gen.lines(level) if len(line) >= 2]


def _stroke_paths(face, layout: Layout) -> list[CutPath]:
    paths: list[CutPath] = []
    group = 0
    for line in layout.lines:
        for ch, x in line.chars:
            glyph = face.glyph(ch)
            if glyph is None:
                continue
            for k, pl in enumerate(glyph.polylines):
                pts = pl * layout.scale + np.array([x, line.baseline])
                closed = len(pts) > 2 and bool(np.allclose(pts[0], pts[-1], atol=1e-6))
                paths.append(CutPath(pts, closed, group, float(k)))
            group += 1
    return paths


def render_mask(face, layout: Layout, pitch: float) -> tuple[np.ndarray, float, float]:
    """Rasterise the laid-out text. Returns (8-bit coverage image, surface X of column 0's left edge,
    surface Y of row 0's top edge)."""
    from PIL import Image, ImageDraw, ImageFont

    inks = [line.ink for line in layout.lines if line.ink is not None]
    x0 = min(i[0] for i in inks)
    y0 = min(i[1] for i in inks)
    x1 = max(i[2] for i in inks)
    y1 = max(i[3] for i in inks)
    margin = 4
    width = int(math.ceil((x1 - x0) / pitch)) + 2 * margin
    height = int(math.ceil((y1 - y0) / pitch)) + 2 * margin
    img = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(img)
    ppem = face.upm * layout.scale / pitch
    font = ImageFont.truetype(str(face.path), size=ppem, layout_engine=ImageFont.Layout.BASIC)
    left = x0 - margin * pitch
    top = y1 + margin * pitch
    for line in layout.lines:
        for ch, x in line.chars:
            draw.text(((x - left) / pitch, (top - line.baseline) / pitch), ch, font=font, fill=255, anchor="ls")
    return np.asarray(img), left, top


def _to_surface(line: np.ndarray, pitch: float, left: float, top: float) -> np.ndarray:
    # Contour coordinates put pixel centres on integers; the image's left/top edge is half a pixel before 0.
    out = np.empty_like(line)
    out[:, 0] = left + (line[:, 0] + 0.5) * pitch
    out[:, 1] = top - (line[:, 1] + 0.5) * pitch
    return out


def fill_loops(
    inside: np.ndarray, pitch: float, radius: float, stepover: float, stats: dict[str, Any] | None = None
) -> list[tuple[float, np.ndarray]]:
    """Passes that clear a binary shape with a cutter of the given radius.

    Returns (rank, loop) pairs in pixel coordinates. Passes follow the shape at ``radius``, ``radius+stepover``,
    ... inside its edge. Parts too narrow for the cutter to enter get a loop around their middle so they are
    still cut; these have negative rank.
    """
    from scipy import ndimage

    if not inside.any():
        return []
    dist = ndimage.distance_transform_edt(inside) * pitch - 0.5 * pitch
    dist[~inside] = -pitch
    out: list[tuple[float, np.ndarray]] = []
    dmax = float(dist.max())
    levels: list[float] = []
    level = radius
    while level < dmax:
        levels.append(level)
        level += stepover
    for k, level in enumerate(levels):
        for loop in _contours(dist, level):
            out.append((float(k), loop))

    # When passes are spaced wider than the cutter's radius, the middle of a part can be left standing where
    # the next pass inward does not exist (the part is too narrow for it). Give those middles their own pass.
    if stepover > 0.95 * radius:
        for k, level in enumerate(levels):
            zone = dist >= level + 0.95 * radius
            if not zone.any():
                continue
            next_core = dist >= level + stepover
            if next_core.any():
                zone &= ndimage.distance_transform_edt(~next_core) * pitch > radius - pitch
                if not zone.any():
                    continue
            labels, count = ndimage.label(zone)
            if not count:
                continue
            keep = np.zeros(count + 1, dtype=bool)
            for idx, sl in enumerate(ndimage.find_objects(labels), start=1):
                if sl is not None and max(sl[0].stop - sl[0].start, sl[1].stop - sl[1].start) >= 3:
                    keep[idx] = True
            field = np.where(keep[labels], dist, -pitch)
            for loop in _contours(field, level + 0.95 * radius):
                if len(loop) >= 3:
                    out.append((k + 0.5, loop))

    # Where can the cutter not reach? Everything outside the shape "opened" by the cutter's footprint.
    reachable_core = dist >= radius
    if reachable_core.any():
        reach = ndimage.distance_transform_edt(~reachable_core) * pitch
        unreached = inside & (reach > radius + 1.5 * pitch)
        reached = inside & ~unreached
    else:
        unreached = inside.copy()
        reached = np.zeros_like(inside)
    # Drop the rounded insides of corners, which no round cutter can reach and which are not worth a pass.
    labels, count = ndimage.label(unreached, structure=np.ones((3, 3), dtype=bool))
    thin = np.zeros_like(inside)
    for idx, sl in enumerate(ndimage.find_objects(labels), start=1):
        if sl is None:
            continue
        ys, xs = sl
        y_lo, y_hi = max(0, ys.start - 2), min(inside.shape[0], ys.stop + 2)
        x_lo, x_hi = max(0, xs.start - 2), min(inside.shape[1], xs.stop + 2)
        comp = labels[y_lo:y_hi, x_lo:x_hi] == idx
        extent = math.hypot(ys.stop - ys.start, xs.stop - xs.start) * pitch
        touches = bool((ndimage.binary_dilation(comp, iterations=2) & reached[y_lo:y_hi, x_lo:x_hi]).any())
        if touches and extent < 1.6 * radius:
            continue
        thin[y_lo:y_hi, x_lo:x_hi] |= comp
    if thin.any():
        _thin_passes(dist, thin, pitch, radius, out, 0, 0, 0)
    if stats is not None:
        stats["thin_fraction"] = float(thin.sum()) / float(inside.sum())
    return out


def _half_loop(loop: np.ndarray) -> np.ndarray:
    """A long thin loop is one stroke cut twice. Keep the longer of its two sides as a single open path."""
    ring = loop[:-1] if np.allclose(loop[0], loop[-1]) else loop
    if len(ring) < 4:
        return loop
    a = int(np.argmax(np.hypot(*(ring - ring[0]).T)))
    ring = np.roll(ring, -a, axis=0)
    b = int(np.argmax(np.hypot(*(ring - ring[0]).T)))
    side1 = ring[: b + 1]
    side2 = np.vstack([ring[b:], ring[:1]])

    def length(p: np.ndarray) -> float:
        return float(np.hypot(*np.diff(p, axis=0).T).sum()) if len(p) > 1 else 0.0

    return side1 if length(side1) >= length(side2) else side2[::-1]


def _thin_passes(
    dist: np.ndarray,
    region: np.ndarray,
    pitch: float,
    radius: float,
    out: list[tuple[float, np.ndarray]],
    off_x: int,
    off_y: int,
    depth: int,
) -> None:
    """Passes for parts narrower than the cutter. Each connected part gets a loop around its middle; whatever
    that loop does not cut (finer details hanging off it, such as hairlines between stems) is handled the same
    way in turn."""
    from scipy import ndimage

    labels, _count = ndimage.label(region, structure=np.ones((3, 3), dtype=bool))
    for idx, sl in enumerate(ndimage.find_objects(labels), start=1):
        if sl is None:
            continue
        ys, xs = sl
        if depth > 0 and math.hypot(ys.stop - ys.start, xs.stop - xs.start) * pitch < 0.5 * radius:
            continue
        y_lo, y_hi = max(0, ys.start - 2), min(region.shape[0], ys.stop + 2)
        x_lo, x_hi = max(0, xs.start - 2), min(region.shape[1], xs.stop + 2)
        comp = labels[y_lo:y_hi, x_lo:x_hi] == idx
        sub_dist = dist[y_lo:y_hi, x_lo:x_hi]
        field = np.where(comp, sub_dist, -pitch)
        peak = float(field.max())
        level = 0.5 * peak
        shift = np.array([x_lo + off_x, y_lo + off_y], dtype=float)
        loops = [lp for lp in _contours(field, level) if len(lp) >= 3] if peak > 0 else []
        if loops:
            for lp in loops:
                if peak < 0.3 * radius:
                    lp = _half_loop(lp)
                out.append((-1.0, lp + shift))
        else:  # a speck: one touch of the cutter
            py, px = np.unravel_index(int(np.argmax(field)), field.shape)
            out.append((-1.0, np.array([[px, py], [px, py]], dtype=float) + shift))
        if depth < 3 and loops:
            core = comp & (sub_dist >= level)
            if core.any():
                cut = ndimage.distance_transform_edt(~core) * pitch <= radius
                rest = comp & ~cut
                if rest.any():
                    _thin_passes(sub_dist, rest, pitch, radius, out, x_lo + off_x, y_lo + off_y, depth + 1)


def _raster_paths(
    face, layout: Layout, mode: str, mach: dict[str, Any], log: Callable[[str], None], stats: dict[str, Any]
) -> list[CutPath]:
    from scipy import ndimage

    inks = [line.ink for line in layout.lines if line.ink is not None]
    if not inks:
        return []
    area = (max(i[2] for i in inks) - min(i[0] for i in inks)) * (max(i[3] for i in inks) - min(i[1] for i in inks))
    pitch = min(0.03, max(0.008, mach["radius"] / 8.0))
    pitch = max(pitch, math.sqrt(max(area, 1e-6) / MAX_MASK_PIXELS))
    gray, left, top = render_mask(face, layout, pitch)
    inside = gray > 127
    log(f"Rendered text at {pitch * 1000:.0f} microns per pixel ({gray.shape[1]} x {gray.shape[0]}).")
    labels, _count = ndimage.label(inside)

    if mode == "outline":
        ranked = [(0.0, loop) for loop in _contours(gray.astype(np.float32), 127.5)]
    else:
        ranked = fill_loops(inside, pitch, mach["radius"], mach["stepover"], stats)

    tol = max(0.004, min(0.012, pitch * 0.5))
    first_base = layout.lines[0].baseline
    band_top = first_base + layout.pitch_mm - 0.35 * layout.cap_mm
    paths: list[CutPath] = []
    comp_key: dict[int, tuple[int, float]] = {}
    for rank, loop in ranked:
        # Which letter does this loop belong to? Look at the labelled shape around its first points.
        comp = 0
        for px, py in loop[:: max(1, len(loop) // 6)]:
            cx, cy = int(round(px)), int(round(py))
            window = labels[max(0, cy - 1) : cy + 2, max(0, cx - 1) : cx + 2]
            if window.size and window.max() > 0:
                comp = int(window.max())
                break
        pts = _simplify(_to_surface(loop, pitch, left, top), tol)
        if len(pts) < 2:
            continue
        closed = bool(np.allclose(pts[0], pts[-1], atol=1e-6))
        if comp not in comp_key:
            row = 0
            if layout.pitch_mm > 1e-9:
                row = max(0, int(math.floor((band_top - float(pts[:, 1].mean())) / layout.pitch_mm)))
            comp_key[comp] = (row, float(pts[:, 0].min()))
        else:
            row, xmin = comp_key[comp]
            comp_key[comp] = (row, min(xmin, float(pts[:, 0].min())))
        # Inner passes first, the pass along the letter's edge last.
        paths.append(CutPath(pts, closed, comp, -rank if rank >= 0 else -1e6))
    order = {comp: i for i, comp in enumerate(sorted(comp_key, key=lambda c: comp_key[c]))}
    for p in paths:
        p.group = order[p.group]
    return paths


def order_paths(paths: list[CutPath]) -> list[CutPath]:
    """Cut group by group; within a group respect rank, then take the nearest path next."""
    out: list[CutPath] = []
    pos = np.array([0.0, 0.0])
    groups: dict[int, list[CutPath]] = {}
    for p in paths:
        groups.setdefault(p.group, []).append(p)
    for g in sorted(groups):
        by_rank: dict[float, list[CutPath]] = {}
        for p in groups[g]:
            by_rank.setdefault(p.rank, []).append(p)
        for rank in sorted(by_rank):
            todo = by_rank[rank]
            while todo:
                best_i, best_d, best_pts = 0, float("inf"), None
                for i, p in enumerate(todo):
                    if p.closed:
                        d = np.hypot(p.pts[:-1, 0] - pos[0], p.pts[:-1, 1] - pos[1])
                        j = int(np.argmin(d))
                        if d[j] < best_d:
                            ring = p.pts[:-1]
                            best_i, best_d = i, float(d[j])
                            best_pts = np.vstack([ring[j:], ring[:j], ring[j : j + 1]])
                    else:
                        d0 = math.hypot(p.pts[0, 0] - pos[0], p.pts[0, 1] - pos[1])
                        d1 = math.hypot(p.pts[-1, 0] - pos[0], p.pts[-1, 1] - pos[1])
                        if min(d0, d1) < best_d:
                            best_i, best_d = i, min(d0, d1)
                            best_pts = p.pts if d0 <= d1 else p.pts[::-1]
                p = todo.pop(best_i)
                out.append(CutPath(best_pts, p.closed, p.group, p.rank))
                pos = best_pts[-1]
    return out


def build_paths(
    spec: Spec,
    face,
    layout: Layout,
    mode: str,
    mach: dict[str, Any],
    log: Callable[[str], None] = print,
    stats: dict[str, Any] | None = None,
) -> list[CutPath]:
    stats = stats if stats is not None else {}
    if mode == "stroke":
        paths = _stroke_paths(face, layout)
    else:
        paths = _raster_paths(face, layout, mode, mach, log, stats)
    return order_paths(paths)


# ---- G-code ----


def write_gcode(
    out: str | Path,
    spec: Spec,
    tool: dict[str, Any],
    mach: dict[str, Any],
    paths: list[CutPath],
    mode: str,
    font_label: str,
) -> dict[str, Any]:
    from portal.cam.coin_cam import Writer

    mat = MATERIALS[spec.material]
    slot = int(tool["slot"] or 1)
    dx, dy = (spec.width / 2.0, spec.height / 2.0) if spec.origin == "center" else (0.0, 0.0)
    # Comments stay plain ASCII without semicolons so no controller or firmware trips over them.
    def plain(s: str) -> str:
        return s.encode("ascii", "replace").decode("ascii").replace(";", ",").replace("\n", " ")

    first_line = plain(spec.text.strip().split("\n")[0][:60])
    font_label = plain(font_label)
    w = Writer(out)
    w.raw(";@MKR|BEGIN")
    w.raw(";@MKR|MACHINE|id=C1|name=Carvera")
    w.raw(f";@MKR|STOCK|id=box|width={spec.width:.1f}|length={spec.height:.1f}")
    w.raw(";@MKR|UNIT|value=mm")
    w.raw(
        f";@MKR|TOOL|number={slot}|name={tool['name']}|type={tool['type']}|"
        f"diameter={tool['diameter_mm']:g}|tipdiameter={tool['tip_diameter_mm']:g}|"
        f"flutelength={tool['flute_length_mm']:g}|flutes={int(round(tool['flutes'] or 1))}|"
        f"halfAngle={tool['included_angle_deg'] / 2:g}"
    )
    w.raw(f";@MKR|TOOLPATH|number=1|tool_number={slot}|name=Engrave text ({mode})")
    w.raw(";@MKR|END")
    w.raw("")
    w.raw("G90 G21 G17 G54")
    w.raw(f'; Engrave text: "{first_line}"')
    w.raw(f"; Stock: {mat['stock']}, flat surface {spec.width:g} x {spec.height:g} mm")
    if spec.origin == "center":
        w.raw("; Origin: centre of the surface. Z=0 is the top face.")
    else:
        w.raw("; Origin: front-left corner of the surface. Z=0 is the top face.")
    w.raw(f"; Font: {font_label}, capital height {spec.size_mm:g} mm, style {mode}")
    w.raw(
        f"; Depth {spec.depth:g} mm in {mach['passes']} pass(es) of {mach['pass_depth']:g} mm, "
        f"groove {mach['cut_width']:.2f} mm wide"
    )
    w.raw(f"; T{slot} {tool['name']}  S{mach['rpm']} F{mach['feed']} plunge F{mach['plunge']}")
    w.raw(f"G0 Z{SAFE_Z_TOP:.3f}")
    w.raw(";@MKR|TOOLPATH_START|toolpath_number=1")
    w.raw(f"T{slot} M6")
    w.raw(f"S{mach['rpm']} M3")
    w.raw("G4 P2")
    w.pos["Z"] = SAFE_Z_TOP
    w.move(0, Z=SAFE_Z_LOCAL)
    feed, plunge = float(mach["feed"]), float(mach["plunge"])
    for path in paths:
        pts = path.pts - np.array([dx, dy])
        w.move(0, Z=TRAVEL_Z)
        w.move(0, X=float(pts[0, 0]), Y=float(pts[0, 1]))
        w.move(0, Z=APPROACH_Z)
        forward = True
        for z in mach["levels"]:
            w.move(1, feed=plunge, Z=z)
            seq = pts if (path.closed or forward) else pts[::-1]
            for x, y in seq[1:]:
                w.move(1, feed=feed, X=float(x), Y=float(y))
            if not path.closed:
                forward = not forward
    w.move(0, Z=SAFE_Z_LOCAL)
    w.raw("M5")
    w.move(0, Z=SAFE_Z_TOP)
    w.raw("G28")
    w.raw("M02")
    w.close()
    return {
        "lines": w.lines,
        "cut_meters": round(w.cut_mm / 1000.0, 3),
        "estimated_sec": int(round(w.minutes * 60)) + 30,  # allow for the tool change and spindle start
        "deepest_z_mm": round(float(w.deepest), 3),
    }


def save_preview(path: str | Path, spec: Spec, paths: list[CutPath], mach: dict[str, Any]) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import patches
    from matplotlib.collections import LineCollection

    mat = MATERIALS[spec.material]
    fig_w = 8.0
    fig_h = min(8.0, max(1.6, fig_w * spec.height / spec.width))
    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=140)
    fig.patch.set_facecolor("#0b0d11")
    ax.set_facecolor("#0b0d11")
    ax.add_patch(patches.Rectangle((0, 0), spec.width, spec.height, facecolor=mat["swatch"], edgecolor="#e2e8f0", lw=0.8))
    ax.set_xlim(-0.03 * spec.width, 1.03 * spec.width)
    ax.set_ylim(-0.03 * spec.height, 1.03 * spec.height)
    ax.set_aspect("equal")
    ax.axis("off")
    fig.subplots_adjust(left=0, right=1, top=1, bottom=0)
    # Draw the groove at its true width.
    px_per_mm = fig.get_figwidth() * fig.dpi / (1.06 * spec.width)
    lw_pt = max(0.35, mach["cut_width"] * px_per_mm * 72.0 / fig.dpi)
    segs = [p.pts for p in paths if len(p.pts) >= 2]
    if segs:
        ax.add_collection(LineCollection(segs, colors=mat["cut"], linewidths=lw_pt, capstyle="round", joinstyle="round"))
    fig.savefig(path, facecolor=fig.get_facecolor())
    plt.close(fig)


def build_engrave_job(
    params: dict[str, Any],
    out_dir: str | Path,
    library_path: str | Path,
    fonts_dir: str | Path,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Text -> toolpaths -> Carvera .nc file, preview image and operator checklist."""
    spec = parse_spec(params)
    if not spec.text.strip():
        raise ValueError("Type the text to engrave first.")
    tool, mach, face, mode, layout = _resolve(spec, fonts_dir, library_path)
    if layout.bbox is None:
        raise ValueError("None of the characters typed exist in this font.")
    over = overflow(layout, spec)
    if over:
        raise ValueError(_overflow_message(over))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    family = font_lib.family_key_for(spec.font_id).split("/")[-1]
    font_label = f"{family} {Path(spec.font_id).stem}"
    mat = MATERIALS[spec.material]
    log(
        f"Engraving {len(spec.text)} characters in {font_label}, {spec.size_mm:g} mm capitals, style {mode}, "
        f"on {spec.width:g} x {spec.height:g} mm {mat['label']}."
    )
    path_stats: dict[str, Any] = {}
    paths = build_paths(spec, face, layout, mode, mach, log, path_stats)
    if not paths:
        raise ValueError("The text produced nothing to cut.")
    allp = np.concatenate([p.pts for p in paths])
    r = mach["radius"]
    slack = 0.06  # raster and simplification error
    lo_x, lo_y = float(allp[:, 0].min()) - r, float(allp[:, 1].min()) - r
    hi_x, hi_y = float(allp[:, 0].max()) + r, float(allp[:, 1].max()) + r
    past = max(-lo_x, -lo_y, hi_x - spec.width, hi_y - spec.height)
    if past > slack:
        raise ValueError(
            f"The {mach['cut_width']:.2f} mm groove is wider than some strokes of this font, so the cut would run "
            f"{past:.2f} mm past the edge of the surface. Add that much offset, use a larger size, or pick a finer tool."
        )
    nc_path = out / "engrave_text.nc"
    stats = write_gcode(nc_path, spec, tool, mach, paths, mode, font_label)
    preview_path = out / "engrave_text_preview.png"
    save_preview(preview_path, spec, paths, mach)
    log(
        f"Generated {nc_path.name}: {len(paths)} paths, {stats['lines']} lines, {stats['cut_meters']:.2f} m of cutting, "
        f"about {stats['estimated_sec'] / 60:.1f} min. Feed {mach['feed']} mm/min, {mach['passes']} pass(es)."
    )
    warnings: list[str] = []
    if layout.missing:
        warnings.append("Characters left out because the font lacks them: " + " ".join(layout.missing[:12]))
    thin = float(path_stats.get("thin_fraction", 0.0))
    if thin > 0.15:
        warnings.append(
            f"About {thin * 100:.0f}% of the lettering is finer than the {mach['cut_width']:.2f} mm groove and will "
            "engrave bolder than drawn. A larger size or a finer tool will hold the shapes better."
        )
        log(f"{thin * 100:.0f}% of the letter area is narrower than the groove; those parts get a centre pass.")
    if spec.origin == "center":
        origin_desc = "Centre of the surface (X=0, Y=0), Z=0 on the top face"
    else:
        origin_desc = "Front-left corner of the surface (X=0, Y=0), Z=0 on the top face"
    checklist = build_tool_checklist(
        [tool],
        stock_desc=f"{mat['label']}, flat surface {spec.width:g} x {spec.height:g} mm",
        origin_desc=origin_desc,
        fixture_desc="Hold the part flat and level; keep clamps outside the engraved area",
        warnings=warnings,
    )
    origin_idx = next((i for i, it in enumerate(checklist["items"]) if it["label"].startswith("Origin:")), len(checklist["items"]) - 1)
    checklist["items"].insert(
        origin_idx + 1,
        {"label": f"Probe Z on the surface itself: the engraving is only {spec.depth:g} mm deep", "critical": True},
    )
    sim_summary = {
        "status": "warn" if warnings else "pass",
        "kind": "engrave_text",
        "mode": mode,
        "font": font_label,
        "material": mat["label"],
        "depth_mm": spec.depth,
        "deepest_z_mm": stats["deepest_z_mm"],
        "passes": mach["passes"],
        "cut_width_mm": mach["cut_width"],
        "feed_mm_min": mach["feed"],
        "plunge_mm_min": mach["plunge"],
        "rpm": mach["rpm"],
        "cut_meters": stats["cut_meters"],
        "paths": len(paths),
        "lines": stats["lines"],
        "cut_extent_mm": {"x": [round(lo_x, 2), round(hi_x, 2)], "y": [round(lo_y, 2), round(hi_y, 2)]},
        "block_mm": [round(hi_x - lo_x, 2), round(hi_y - lo_y, 2)],
        "fits_surface": True,
        "warnings": warnings,
    }
    return {
        "nc_path": str(nc_path),
        "estimated_sec": stats["estimated_sec"],
        "checklist": checklist,
        "sim_summary": sim_summary,
        "artifacts": {"preview_png": str(preview_path), "nc": str(nc_path)},
        "font_family": font_lib.family_key_for(spec.font_id),
    }


def options(fonts_dir: str | Path, usage: dict[str, int] | None = None) -> dict[str, Any]:
    """Everything the form needs to fill its dropdowns."""
    usage = usage or {}
    cats = font_lib.scan_fonts(fonts_dir)
    for cat in cats:
        for fam in cat["families"]:
            fam["uses"] = int(usage.get(fam["key"], 0))
    ranked = sorted(
        (fam for cat in cats for fam in cat["families"] if fam["uses"] > 0),
        key=lambda f: (-f["uses"], f["name"].lower()),
    )
    return {
        "materials": [
            {"id": mid, "label": m["label"], "default_depth_mm": m["depth"], "metal": m["metal"], "swatch": m["swatch"], "cut": m["cut"]}
            for mid, m in MATERIALS.items()
        ],
        "fonts": cats,
        "most_used": [f["key"] for f in ranked[:5]],
        "sizes_mm": SIZES_MM,
        "default_material": DEFAULT_MATERIAL,
        "limits": {"max_surface_mm": MAX_SURFACE_MM, "max_depth_mm": MAX_DEPTH_MM, "max_chars": MAX_TEXT_CHARS},
    }
