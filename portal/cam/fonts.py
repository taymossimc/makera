"""Engraving font catalogue: outline (TrueType/OpenType) and single-line (Hershey .jhf) faces.

Fonts live outside git in ``<config>/fonts/<Category>/<Family>/<Style>.<ext>`` (see scripts/fetch-fonts.py).
Both kinds expose the same small interface: per-character advance width, flattened polylines for geometry,
and an SVG path for the live preview, all in font units with Y pointing up and the baseline at Y=0.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

OUTLINE_EXT = {".ttf", ".otf"}
STROKE_EXT = {".jhf"}
FONT_EXT = OUTLINE_EXT | STROKE_EXT

CATEGORY_ORDER = [
    "Single-line",
    "Sans serif",
    "Serif",
    "Slab serif",
    "Monospace",
    "Script",
    "Display",
    "Stencil",
    "Blackletter",
]
STYLE_ORDER = [
    "Light",
    "Simplex",
    "Regular",
    "English",
    "Medium",
    "Duplex",
    "Italic",
    "German",
    "Bold",
    "Triplex",
    "Complex",
    "Italian",
    "Bold Italic",
]


@dataclass
class Glyph:
    advance: float
    polylines: list[np.ndarray]  # each (n, 2), font units, Y up
    svg: str  # path data in font units, Y up
    bounds: tuple[float, float, float, float] | None  # xmin, ymin, xmax, ymax of the ink


def _bounds(polylines: list[np.ndarray]) -> tuple[float, float, float, float] | None:
    pts = [p for p in polylines if len(p)]
    if not pts:
        return None
    allp = np.concatenate(pts)
    return float(allp[:, 0].min()), float(allp[:, 1].min()), float(allp[:, 0].max()), float(allp[:, 1].max())


class OutlineFace:
    """A TrueType/OpenType face read with fontTools. Glyphs are closed outlines to be filled or traced."""

    kind = "outline"

    def __init__(self, path: Path) -> None:
        from fontTools.ttLib import TTFont

        self.path = Path(path)
        self._lock = threading.Lock()
        self._tt = TTFont(str(self.path), fontNumber=0, lazy=True)
        self._cmap = self._tt.getBestCmap() or {}
        self._glyphset = self._tt.getGlyphSet()
        self.upm = float(self._tt["head"].unitsPerEm)
        hhea = self._tt["hhea"]
        self.line_units = float(hhea.ascent - hhea.descent + hhea.lineGap)
        self._cache: dict[str, Glyph | None] = {}
        # Flatten curves finely enough for any practical engraving size (1/4000 em).
        self._tol = self.upm / 4000.0
        cap = 0.0
        os2 = self._tt["OS/2"] if "OS/2" in self._tt else None
        if os2 is not None and getattr(os2, "sCapHeight", 0):
            cap = float(os2.sCapHeight)
        if cap <= 0:
            ref = self.glyph("H") or self.glyph("X") or self.glyph("E")
            cap = ref.bounds[3] if ref and ref.bounds else 0.7 * self.upm
        self.cap_units = cap
        self.stem_units = self._measure_stem()

    def _measure_stem(self) -> float:
        """Width of a typical upright stroke, measured across the left leg of 'H' (or a similar letter)."""
        for ch in ("H", "I", "l", "1", "E"):
            glyph = self.glyph(ch)
            if glyph is None or glyph.bounds is None:
                continue
            y = glyph.bounds[1] + 0.3 * (glyph.bounds[3] - glyph.bounds[1])
            xs: list[float] = []
            for pl in glyph.polylines:
                y0, y1 = pl[:-1, 1], pl[1:, 1]
                hit = (y0 - y) * (y1 - y) < 0
                if hit.any():
                    t = (y - y0[hit]) / (y1[hit] - y0[hit])
                    xs.extend((pl[:-1, 0][hit] + t * (pl[1:, 0][hit] - pl[:-1, 0][hit])).tolist())
            xs.sort()
            if len(xs) >= 2 and xs[1] - xs[0] > 0:
                return float(xs[1] - xs[0])
        return 0.0

    def glyph(self, ch: str) -> Glyph | None:
        with self._lock:
            if ch in self._cache:
                return self._cache[ch]
            name = self._cmap.get(ord(ch))
            if name is None or name not in self._glyphset:
                self._cache[ch] = None
                return None
            from fontTools.pens.svgPathPen import SVGPathPen

            g = self._glyphset[name]
            flat = _FlattenPen(self._glyphset, self._tol)
            g.draw(flat)
            svg_pen = SVGPathPen(self._glyphset, ntos=lambda v: f"{v:.6g}")
            g.draw(svg_pen)
            polylines = flat.result()
            glyph = Glyph(float(g.width), polylines, svg_pen.getCommands(), _bounds(polylines))
            self._cache[ch] = glyph
            return glyph


def _make_flatten_pen():
    from fontTools.pens.basePen import BasePen

    class FlattenPen(BasePen):
        """Turn glyph outlines into closed polylines, subdividing curves to a chord tolerance."""

        def __init__(self, glyphset, tol: float) -> None:
            super().__init__(glyphset)
            self.tol = max(tol, 1e-6)
            self.contours: list[list[tuple[float, float]]] = []
            self._cur: list[tuple[float, float]] | None = None

        def _flush(self) -> None:
            if self._cur and len(self._cur) > 1:
                self.contours.append(self._cur)
            self._cur = None

        def _moveTo(self, pt):
            self._flush()
            self._cur = [(float(pt[0]), float(pt[1]))]

        def _lineTo(self, pt):
            if self._cur is None:
                self._cur = []
            self._cur.append((float(pt[0]), float(pt[1])))

        def _qCurveToOne(self, p1, p2):
            p0 = self._cur[-1]
            dev = math.hypot(p0[0] - 2 * p1[0] + p2[0], p0[1] - 2 * p1[1] + p2[1])
            n = int(min(32, max(1, math.ceil(math.sqrt(dev / (4 * self.tol))))))
            for i in range(1, n + 1):
                t = i / n
                a, b, c = (1 - t) ** 2, 2 * (1 - t) * t, t * t
                self._cur.append((a * p0[0] + b * p1[0] + c * p2[0], a * p0[1] + b * p1[1] + c * p2[1]))

        def _curveToOne(self, p1, p2, p3):
            p0 = self._cur[-1]
            dev = max(
                math.hypot(p0[0] - 2 * p1[0] + p2[0], p0[1] - 2 * p1[1] + p2[1]),
                math.hypot(p1[0] - 2 * p2[0] + p3[0], p1[1] - 2 * p2[1] + p3[1]),
            )
            n = int(min(48, max(1, math.ceil(math.sqrt(3 * dev / (4 * self.tol))))))
            for i in range(1, n + 1):
                t = i / n
                a, b, c, d = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t * t, t**3
                self._cur.append(
                    (
                        a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0],
                        a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1],
                    )
                )

        def _closePath(self):
            if self._cur and self._cur[0] != self._cur[-1]:
                self._cur.append(self._cur[0])
            self._flush()

        def _endPath(self):
            self._flush()

        def result(self) -> list[np.ndarray]:
            self._flush()
            return [np.asarray(c, dtype=float) for c in self.contours]

    return FlattenPen


_FLATTEN_CLS = None


def _FlattenPen(glyphset, tol: float):
    global _FLATTEN_CLS
    if _FLATTEN_CLS is None:
        _FLATTEN_CLS = _make_flatten_pen()
    return _FLATTEN_CLS(glyphset, tol)


class StrokeFace:
    """A Hershey single-line font (.jhf): every glyph is a set of open strokes, one cutter pass wide."""

    kind = "stroke"

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        raw = _parse_jhf(self.path.read_text(encoding="latin-1"))
        uppers = [raw[ord(c) - 32] for c in "ABCDEFGHIKLMNOPRSTUVWXYZ0123456789" if ord(c) - 32 < len(raw)]
        bottoms = [min(p[1] for s in strokes for p in s) for _adv, strokes in uppers if strokes]
        tops = [max(p[1] for s in strokes for p in s) for _adv, strokes in uppers if strokes]
        baseline = float(np.median(bottoms)) if bottoms else -9.0
        top = float(np.median(tops)) if tops else baseline + 21.0
        self.cap_units = max(top - baseline, 1.0)
        self.line_units = self.cap_units * 1.6
        self.upm = self.cap_units / 0.7
        self.stem_units = 0.0
        self._glyphs: dict[str, Glyph] = {}
        for idx, (adv, strokes) in enumerate(raw):
            polylines = [np.asarray([(x, y - baseline) for x, y in s], dtype=float) for s in strokes if len(s) > 1]
            svg = " ".join(
                "M" + " L".join(f"{x:.6g} {y:.6g}" for x, y in pl) for pl in polylines
            )
            self._glyphs[chr(32 + idx)] = Glyph(float(adv), polylines, svg, _bounds(polylines))

    def glyph(self, ch: str) -> Glyph | None:
        return self._glyphs.get(ch)


def _parse_jhf(text: str) -> list[tuple[int, list[list[tuple[int, int]]]]]:
    """Parse Hershey .jhf data into [(advance, strokes)], in file order (ASCII 32 upward). Y is flipped to point up."""
    lines = text.splitlines()
    out: list[tuple[int, list[list[tuple[int, int]]]]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if len(line) < 8 or not line[5:8].strip():
            continue
        try:
            count = int(line[5:8])
        except ValueError:
            continue
        data = line[8:]
        while len(data) < 2 * count and i < len(lines):  # long glyphs wrap onto following lines
            data += lines[i]
            i += 1
        data = data.ljust(2 * count)
        left, right = ord(data[0]) - 82, ord(data[1]) - 82
        strokes: list[list[tuple[int, int]]] = []
        cur: list[tuple[int, int]] = []
        for k in range(1, count):
            a, b = data[2 * k], data[2 * k + 1]
            if a == " " and b == "R":
                if cur:
                    strokes.append(cur)
                cur = []
                continue
            cur.append((ord(a) - 82 - left, -(ord(b) - 82)))
        if cur:
            strokes.append(cur)
        out.append((right - left, strokes))
    return out


# ---- catalogue ----


def _style_key(name: str) -> tuple[int, str]:
    return (STYLE_ORDER.index(name) if name in STYLE_ORDER else len(STYLE_ORDER), name.lower())


def _category_key(name: str) -> tuple[int, str]:
    return (CATEGORY_ORDER.index(name) if name in CATEGORY_ORDER else len(CATEGORY_ORDER), name.lower())


def scan_fonts(fonts_dir: str | Path) -> list[dict[str, Any]]:
    """List installed fonts as [{category, families: [{key, name, kind, styles: [{name, id}]}]}]."""
    root = Path(fonts_dir)
    if not root.is_dir():
        return []
    categories: list[dict[str, Any]] = []
    for cat in sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: _category_key(d.name)):
        fams: dict[str, list[dict[str, str]]] = {}
        for entry in sorted(cat.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_dir():
                for f in entry.iterdir():
                    if f.is_file() and f.suffix.lower() in FONT_EXT:
                        fams.setdefault(entry.name, []).append({"name": f.stem, "id": f"{cat.name}/{entry.name}/{f.name}"})
            elif entry.is_file() and entry.suffix.lower() in FONT_EXT:
                # A loose file such as "MyFont-Bold.ttf" in the category folder.
                family, _, style = entry.stem.rpartition("-")
                if not family:
                    family, style = entry.stem, "Regular"
                fams.setdefault(family, []).append({"name": style or "Regular", "id": f"{cat.name}/{entry.name}"})
        families = []
        for name in sorted(fams, key=str.lower):
            styles = sorted(fams[name], key=lambda s: _style_key(s["name"]))
            kind = "stroke" if Path(styles[0]["id"]).suffix.lower() in STROKE_EXT else "outline"
            families.append({"key": f"{cat.name}/{name}", "name": name, "kind": kind, "styles": styles})
        if families:
            categories.append({"category": cat.name, "families": families})
    return categories


def family_key_for(font_id: str) -> str:
    """'Sans serif/Roboto/Bold.ttf' -> 'Sans serif/Roboto' (loose files map to their file-name family)."""
    parts = font_id.split("/")
    if len(parts) >= 3:
        return "/".join(parts[:2])
    stem = Path(parts[-1]).stem
    family = stem.rpartition("-")[0] or stem
    return f"{parts[0]}/{family}" if len(parts) == 2 else family


_FACES: dict[tuple[str, float, int], OutlineFace | StrokeFace] = {}
_FACES_LOCK = threading.Lock()


def load_face(fonts_dir: str | Path, font_id: str) -> OutlineFace | StrokeFace:
    """Open a font by its catalogue id, refusing anything outside the fonts folder. Faces are cached."""
    root = Path(fonts_dir).resolve()
    if not font_id or "\\" in font_id:
        raise ValueError("Choose a font.")
    path = (root / font_id).resolve()
    if root not in path.parents or not path.is_file() or path.suffix.lower() not in FONT_EXT:
        raise ValueError(f"Font not found: {font_id}")
    st = path.stat()
    key = (str(path), st.st_mtime, st.st_size)
    with _FACES_LOCK:
        face = _FACES.get(key)
        if face is None:
            try:
                face = StrokeFace(path) if path.suffix.lower() in STROKE_EXT else OutlineFace(path)
            except Exception as exc:
                raise ValueError(f"Could not read font {font_id}: {exc}") from exc
            if len(_FACES) > 64:
                _FACES.clear()
            _FACES[key] = face
        return face
