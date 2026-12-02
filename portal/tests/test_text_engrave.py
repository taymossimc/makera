"""Unit tests for the Engrave Text job type: fonts, layout, toolpath geometry and generated G-code."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import numpy as np
import pytest

from portal.cam import fonts as font_lib
from portal.cam import gcode_sim, text_engrave
from portal.cam.tool_library import load_library

WORD = re.compile(r"([A-Z])\s*(-?\d*\.?\d+)")


def _jhf_glyph(left: int, right: int, strokes: list[list[tuple[int, int]]]) -> str:
    """Encode one Hershey glyph. Coordinates use Hershey's convention: Y grows downward, baseline at +9."""
    enc = lambda v: chr(v + 82)
    body = enc(left) + enc(right)
    for i, stroke in enumerate(strokes):
        if i:
            body += " R"
        body += "".join(enc(x) + enc(y) for x, y in stroke)
    return f"12345{len(body) // 2:3d}{body}"


@pytest.fixture()
def fonts_dir(tmp_path: Path) -> Path:
    """A small font folder: one outline family (DejaVu Sans, shipped with matplotlib) and one single-line family
    whose letters are all an 'L' shape 21 units tall and 8 wide inside a 16-unit advance."""
    import matplotlib

    root = tmp_path / "fonts"
    outline = root / "Sans serif" / "DejaVu Sans"
    outline.mkdir(parents=True)
    shutil.copyfile(Path(matplotlib.get_data_path()) / "fonts" / "ttf" / "DejaVuSans.ttf", outline / "Regular.ttf")
    stroke = root / "Single-line" / "Test Stroke"
    stroke.mkdir(parents=True)
    lines = [_jhf_glyph(-8, 8, [])]  # space
    for _code in range(33, 127):
        lines.append(_jhf_glyph(-8, 8, [[(-4, -12), (-4, 9), (4, 9)]]))
    (stroke / "Regular.jhf").write_text("\n".join(lines) + "\n", encoding="latin-1")
    return root


STROKE = "Single-line/Test Stroke/Regular.jhf"
OUTLINE = "Sans serif/DejaVu Sans/Regular.ttf"


def _params(**over):
    base = dict(
        width=100, height=40, material="aluminum_6061", tool="eng_05_30", font=STROKE, size_mm=5,
        h_align="center", v_align="center", text="AB",
    )
    base.update(over)
    return base


def _replay(nc: Path):
    """-> (feed moves as (x, y, z), lowest Z seen on a rapid move)."""
    x = y = 0.0
    z = 99.0
    g = 0
    feeds, rapid_low = [], 99.0
    for raw in nc.read_text().splitlines():
        code = raw.split(";", 1)[0]
        moved = False
        for w, v in WORD.findall(code):
            v = float(v)
            if w == "G" and v in (0.0, 1.0):
                g = int(v)
            elif w == "X":
                x, moved = v, True
            elif w == "Y":
                y, moved = v, True
            elif w == "Z":
                z, moved = v, True
        if moved and g == 1:
            feeds.append((x, y, z))
        elif moved and g == 0:
            rapid_low = min(rapid_low, z)
    return np.asarray(feeds), rapid_low


def test_font_catalogue_groups_by_category_and_family(fonts_dir):
    cats = font_lib.scan_fonts(fonts_dir)
    assert [c["category"] for c in cats] == ["Single-line", "Sans serif"]
    stroke_family = cats[0]["families"][0]
    assert stroke_family == {
        "key": "Single-line/Test Stroke",
        "name": "Test Stroke",
        "kind": "stroke",
        "styles": [{"name": "Regular", "id": STROKE}],
    }
    assert cats[1]["families"][0]["kind"] == "outline"
    assert font_lib.family_key_for(OUTLINE) == "Sans serif/DejaVu Sans"

    usage = {"Sans serif/DejaVu Sans": 3}
    opts = text_engrave.options(fonts_dir, usage)
    assert opts["most_used"] == ["Sans serif/DejaVu Sans"]
    assert {m["id"] for m in opts["materials"]} >= {"aluminum_6061", "brass", "hardwood", "acrylic"}


def test_faces_measure_capitals_and_refuse_paths_outside_the_folder(fonts_dir):
    stroke = font_lib.load_face(fonts_dir, STROKE)
    assert stroke.kind == "stroke" and stroke.cap_units == pytest.approx(21.0)
    glyph = stroke.glyph("A")
    assert glyph.advance == 16 and glyph.bounds == (4.0, 0.0, 12.0, 21.0)
    assert stroke.glyph(" ").polylines == []

    outline = font_lib.load_face(fonts_dir, OUTLINE)
    assert outline.kind == "outline"
    h = outline.glyph("H")
    assert h.bounds[1] == pytest.approx(0.0, abs=2) and h.bounds[3] == pytest.approx(outline.cap_units, rel=0.02)
    assert outline.stem_units > 0
    assert outline.glyph("\u2603") is None or outline.glyph("\u2603").advance > 0

    for bad in ("../secrets.ttf", "Sans serif/../../x.ttf", "", "Sans serif/DejaVu Sans/Missing.ttf"):
        with pytest.raises(ValueError):
            font_lib.load_face(fonts_dir, bad)


def test_alignment_and_offsets_measure_from_the_edge_of_the_cut(fonts_dir, tmp_path):
    lib = tmp_path / "tools.csv"
    groove = text_engrave.preview(_params(), fonts_dir, lib)["cut_width_mm"]

    left_bottom = text_engrave.preview(
        _params(h_align="left", h_offset=4, v_align="bottom", v_offset=3), fonts_dir, lib
    )
    x0, y0, x1, y1 = left_bottom["bbox"]
    assert (x0, y0) == pytest.approx((4.0, 3.0), abs=1e-3)
    # Two letters, each an L 5 mm tall whose ink is 8/21 of that wide, 16/21 apart, plus the groove all round.
    assert x1 - x0 == pytest.approx(5 * (16 + 8) / 21 + groove, abs=1e-3)
    assert y1 - y0 == pytest.approx(5 + groove, abs=1e-3)

    right_top = text_engrave.preview(_params(h_align="right", h_offset=4, v_align="top", v_offset=3), fonts_dir, lib)
    assert right_top["bbox"][2] == pytest.approx(96.0, abs=1e-3)
    assert right_top["bbox"][3] == pytest.approx(37.0, abs=1e-3)

    centered = text_engrave.preview(_params(), fonts_dir, lib)
    cx0, cy0, cx1, cy1 = centered["bbox"]
    assert (cx0 + cx1) / 2 == pytest.approx(50.0, abs=1e-3)
    assert (cy0 + cy1) / 2 == pytest.approx(20.0, abs=1e-3)
    assert centered["fits"] and centered["mode"] == "stroke" and not centered["warnings"]


def test_each_line_break_starts_a_new_line_aligned_on_its_own(fonts_dir, tmp_path):
    lib = tmp_path / "tools.csv"
    pv = text_engrave.preview(_params(text="ABCD\nAB\n\nA", h_align="right", h_offset=2), fonts_dir, lib)
    assert len(pv["lines"]) == 4
    baselines = [ln["baseline"] for ln in pv["lines"]]
    assert all(a > b for a, b in zip(baselines, baselines[1:]))  # later lines sit lower on the surface
    assert baselines[0] - baselines[1] == pytest.approx(5 * 1.6, abs=1e-3)
    # Right-justified: every line with letters ends its ink at the same place, 2 mm in from the right edge.
    spec = text_engrave.parse_spec(_params(text="ABCD\nAB\n\nA", h_align="right", h_offset=2))
    face = font_lib.load_face(fonts_dir, STROKE)
    groove_r = pv["cut_width_mm"] / 2
    layout = text_engrave.layout_text(spec, face, groove_r)
    inked = [ln for ln in layout.lines if ln.ink is not None]
    assert len(inked) == 3
    for ln in inked:
        assert ln.ink[2] + groove_r == pytest.approx(98.0, abs=1e-3)
    # Caret positions: one before each character and one after the last.
    assert [len(ln["boundaries"]) for ln in pv["lines"]] == [5, 3, 1, 2]

    wide = text_engrave.preview(_params(text="AB", line_spacing=2.0, letter_spacing=1.5), fonts_dir, lib)
    assert wide["bbox"][2] - wide["bbox"][0] == pytest.approx(5 * 24 / 21 + 1.5 + wide["cut_width_mm"], abs=1e-3)


def test_text_that_does_not_fit_is_flagged_and_refused(fonts_dir, tmp_path):
    lib = tmp_path / "tools.csv"
    params = _params(text="ABCDEFGHIJ", size_mm=30)
    pv = text_engrave.preview(params, fonts_dir, lib)
    assert pv["fits"] is False
    assert set(pv["overflow"]) >= {"left", "right"}
    assert "does not fit" in pv["warnings"][0]
    with pytest.raises(ValueError, match="does not fit"):
        text_engrave.build_engrave_job(params, tmp_path / "job", lib, fonts_dir, log=lambda _m: None)
    with pytest.raises(ValueError, match="Type the text"):
        text_engrave.build_engrave_job(_params(text="  \n "), tmp_path / "job", lib, fonts_dir, log=lambda _m: None)
    with pytest.raises(ValueError):
        text_engrave.preview(_params(material="unobtainium"), fonts_dir, lib)
    with pytest.raises(ValueError):
        text_engrave.preview(_params(tool="ball_4_metal", depth=50), fonts_dir, lib)


def test_material_sets_default_depth_feeds_and_pass_count(tmp_path):
    lib = tmp_path / "tools.csv"
    tool = load_library(lib)["eng_05_30"]
    alu = text_engrave.machining(tool, "aluminum_6061", 0.15)
    assert (alu["passes"], alu["feed"], alu["plunge"]) == (1, 300, 80)
    assert alu["cut_width"] == pytest.approx(0.5 + 2 * 0.15 * np.tan(np.radians(15)), abs=1e-3)
    deep = text_engrave.machining(tool, "aluminum_6061", 0.45)
    assert deep["passes"] == 3 and deep["levels"] == [-0.15, -0.3, -0.45]
    wood = text_engrave.machining(tool, "hardwood", 0.5)
    assert wood["passes"] == 1 and wood["feed"] == 750
    assert text_engrave.parse_spec(_params(material="hardwood")).depth == 0.5
    assert text_engrave.parse_spec(_params(material="hardwood", depth=0.8)).depth == 0.8
    drill = load_library(lib)
    with pytest.raises(ValueError):
        text_engrave.machining({**tool, "type": "drill"}, "aluminum_6061", 0.1)
    assert drill  # library still loads after the checks above


def test_single_line_job_writes_safe_gcode_inside_the_surface(fonts_dir, tmp_path):
    lib = tmp_path / "tools.csv"
    params = _params(text="AB\nA", depth=0.3, h_align="left", h_offset=5, v_align="top", v_offset=5)
    res = text_engrave.build_engrave_job(params, tmp_path / "job", lib, fonts_dir, log=lambda _m: None)
    nc = Path(res["nc_path"])
    text = nc.read_text()
    assert text.startswith(";@MKR|BEGIN")
    assert "; Stock: 6061 Aluminum" in text and "G90 G21 G17 G54" in text
    assert "T3 M6" in text and "S12000 M3" in text  # eng_05_30 sits in slot 3 of the seed library
    assert text.rstrip().endswith("M02") and "M5" in text and "G28" in text

    feeds, rapid_low = _replay(nc)
    assert rapid_low >= 0.5  # rapids never go below the approach height
    assert feeds[:, 2].min() == pytest.approx(-0.3)
    assert set(np.round(feeds[feeds[:, 2] < 0][:, 2], 3)) == {-0.15, -0.3}  # two passes of 0.15 mm
    r = res["sim_summary"]["cut_width_mm"] / 2
    cutting = feeds[feeds[:, 2] < 0]
    assert cutting[:, 0].min() - r == pytest.approx(5.0, abs=0.01)  # left offset, measured to the groove's edge
    assert cutting[:, 1].max() + r == pytest.approx(35.0, abs=0.01)  # top offset
    assert cutting[:, 0].max() + r <= 100 and cutting[:, 1].min() - r >= 0

    s = res["sim_summary"]
    assert s["kind"] == "engrave_text" and s["mode"] == "stroke" and s["status"] == "pass"
    assert s["paths"] == 3 and s["passes"] == 2
    assert Path(res["artifacts"]["preview_png"]).exists()
    assert res["estimated_sec"] > 30
    labels = [it["label"] for it in res["checklist"]["items"]]
    assert any(lb.startswith("Origin: Front-left corner") for lb in labels)
    assert any("Probe Z on the surface" in lb for lb in labels)
    meta = gcode_sim.parse_gcode_metadata(nc)
    assert meta["has_rotary"] is False and meta["stock"]["width"] == "100.0"

    centred = text_engrave.build_engrave_job(
        {**params, "origin": "center"}, tmp_path / "job2", lib, fonts_dir, log=lambda _m: None
    )
    feeds2, _ = _replay(Path(centred["nc_path"]))
    cut2 = feeds2[feeds2[:, 2] < 0]
    assert cut2[:, 0].min() == pytest.approx(cutting[:, 0].min() - 50.0, abs=1e-3)
    assert cut2[:, 1].max() == pytest.approx(cutting[:, 1].max() - 20.0, abs=1e-3)


def _coverage(inside: np.ndarray, loops, pitch: float, radius: float):
    """Fraction of the shape removed by a cutter of this radius following the loops, and how far (mm) any
    cutter position strays outside the legal zone (centre at least one radius inside the shape)."""
    from PIL import Image, ImageDraw
    from scipy import ndimage

    img = Image.new("L", (inside.shape[1], inside.shape[0]), 0)
    draw = ImageDraw.Draw(img)
    rp = radius / pitch
    for _rank, loop in loops:
        pts = [(float(x) + 0.5, float(y) + 0.5) for x, y in loop]
        if len(pts) > 1:
            draw.line(pts, fill=255, width=max(1, int(round(2 * rp))))
        for cx, cy in pts:
            draw.ellipse([cx - rp, cy - rp, cx + rp, cy + rp], fill=255)
    cut = np.asarray(img) > 127
    removed = (cut & inside).sum() / inside.sum()
    spill = ndimage.distance_transform_edt(~inside) * pitch
    return removed, float(spill[cut].max()) if cut.any() else 0.0


def test_fill_passes_clear_a_wide_shape_without_leaving_it():
    pitch, radius, stepover = 0.02, 0.29, 0.52
    inside = np.zeros((300, 700), dtype=bool)
    inside[50:250, 50:650] = True  # a 12 x 4 mm bar
    stats: dict = {}
    loops = text_engrave.fill_loops(inside, pitch, radius, stepover, stats)
    assert stats["thin_fraction"] == 0.0
    outer = max((lp for rank, lp in loops if rank == 0), key=len)
    # The outermost pass keeps the cutter's edge on the shape's edge: one radius inside it.
    assert outer[:, 0].min() * pitch == pytest.approx(49.5 * pitch + radius, abs=0.03)
    assert outer[:, 1].max() * pitch == pytest.approx(249.5 * pitch - radius, abs=0.03)
    removed, spill = _coverage(inside, loops, pitch, radius)
    assert removed > 0.985  # everything but the four square corners a round cutter cannot reach
    assert spill < 0.05


def test_fill_passes_reach_the_middle_when_the_next_pass_inward_does_not_fit():
    # 1.6 mm wide: one pass each side at 0.29 mm leaves a strip down the middle unless it gets its own pass.
    pitch, radius, stepover = 0.02, 0.29, 0.52
    inside = np.zeros((180, 600), dtype=bool)
    inside[50:130, 50:550] = True
    loops = text_engrave.fill_loops(inside, pitch, radius, stepover)
    removed, spill = _coverage(inside, loops, pitch, radius)
    assert removed > 0.985 and spill < 0.05
    assert any(rank == 0.5 for rank, _lp in loops)


def test_strokes_narrower_than_the_cutter_still_get_cut_down_the_middle():
    pitch, radius = 0.02, 0.29
    inside = np.zeros((120, 500), dtype=bool)
    inside[55:65, 50:450] = True  # a hairline 0.2 mm wide and 8 mm long
    stats: dict = {}
    loops = text_engrave.fill_loops(inside, pitch, radius, 0.52, stats)
    assert stats["thin_fraction"] == pytest.approx(1.0)
    assert loops and all(rank < 0 for rank, _lp in loops)
    removed, _spill = _coverage(inside, loops, pitch, radius)
    assert removed > 0.99
    for _rank, lp in loops:  # the passes run along the hairline itself
        assert lp[:, 1].min() >= 54 and lp[:, 1].max() <= 66


def test_outline_font_can_be_filled_or_traced(fonts_dir, tmp_path):
    lib = tmp_path / "tools.csv"
    base = _params(font=OUTLINE, text="OK 8", size_mm=12, width=80, height=30)
    fill_pv = text_engrave.preview({**base, "style": "fill"}, fonts_dir, lib)
    line_pv = text_engrave.preview({**base, "style": "outline"}, fonts_dir, lib)
    assert fill_pv["mode"] == "fill" and line_pv["mode"] == "outline"
    assert len(fill_pv["placements"]) == 3 and len(fill_pv["glyphs"]) == 3  # the space has no shape
    assert fill_pv["bbox"][3] - fill_pv["bbox"][1] == pytest.approx(12.0, abs=0.6)
    # Tracing the outline adds half a groove beyond the letter on every side.
    grow = (line_pv["bbox"][2] - line_pv["bbox"][0]) - (fill_pv["bbox"][2] - fill_pv["bbox"][0])
    assert grow == pytest.approx(line_pv["cut_width_mm"], abs=1e-3)

    filled = text_engrave.build_engrave_job({**base, "style": "fill"}, tmp_path / "fill", lib, fonts_dir, log=lambda _m: None)
    traced = text_engrave.build_engrave_job({**base, "style": "outline"}, tmp_path / "line", lib, fonts_dir, log=lambda _m: None)
    assert filled["sim_summary"]["cut_meters"] > traced["sim_summary"]["cut_meters"] > 0
    for res, pv in ((filled, fill_pv), (traced, line_pv)):
        ext = res["sim_summary"]["cut_extent_mm"]
        # What gets cut matches what the preview promised, within raster accuracy.
        assert ext["x"][0] == pytest.approx(pv["bbox"][0], abs=0.08) and ext["x"][1] == pytest.approx(pv["bbox"][2], abs=0.08)
        assert ext["y"][0] == pytest.approx(pv["bbox"][1], abs=0.08) and ext["y"][1] == pytest.approx(pv["bbox"][3], abs=0.08)
        feeds, rapid_low = _replay(Path(res["nc_path"]))
        assert rapid_low >= 0.5 and feeds[:, 2].min() == pytest.approx(-0.15)


def test_missing_characters_and_fine_lettering_are_reported(fonts_dir, tmp_path):
    lib = tmp_path / "tools.csv"
    pv = text_engrave.preview(_params(text="A\u2603B"), fonts_dir, lib)
    assert any("no shape for" in w and "\u2603" in w for w in pv["warnings"])
    assert len(pv["placements"]) == 2

    tiny = text_engrave.preview(_params(font=OUTLINE, style="fill", text="tiny", size_mm=2), fonts_dir, lib)
    assert any("narrower than" in w for w in tiny["warnings"])
    res = text_engrave.build_engrave_job(
        _params(font=OUTLINE, style="fill", text="tiny", size_mm=2), tmp_path / "tiny", lib, fonts_dir, log=lambda _m: None
    )
    assert res["sim_summary"]["status"] == "warn"
    assert any("finer than" in w for w in res["sim_summary"]["warnings"])
