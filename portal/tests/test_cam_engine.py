"""Unit tests for the extracted CPU CAM, simulation, STL audit, and tool library engine."""

from __future__ import annotations

from pathlib import Path

from portal.cam import coin_cam, gcode_sim, metal_safety, rotary_cam, tool_library, verify_stl

SAMPLE_SVG = Path("/mnt/dockerprojects/makera/3d_mesh_maker/examples/coins/sample_mark.svg")


def test_tool_library_roundtrip_and_checklist(tmp_path):
    lib = tmp_path / "tool_library.csv"
    tools = tool_library.list_tools(lib)
    assert len(tools) >= 5
    by_id = {t["id"]: t for t in tools}
    assert by_id["flat_25"]["collet_mm"] == 3.175
    assert by_id["ball_4_metal"]["collet_mm"] == 4.0

    saved = tool_library.save_library(lib, tools)
    assert len(saved) == len(tools)

    cl = tool_library.build_tool_checklist(
        [by_id["flat_25"], by_id["eng_05_30"]],
        stock_desc="40 mm blank",
        origin_desc="center top",
        fixture_desc="flat",
    )
    assert cl["collets_mm"] == [3.175]
    assert len(cl["items"]) >= 4


def test_coin_pipeline_end_to_end(tmp_path):
    svg = tmp_path / "mark.svg"
    if SAMPLE_SVG.exists():
        svg.write_text(SAMPLE_SVG.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
            '<circle cx="50" cy="50" r="35" fill="#000"/>'
            '<circle cx="50" cy="50" r="14" fill="#fff"/>'
            "</svg>",
            encoding="utf-8",
        )
    lib = tmp_path / "tools.csv"
    res = coin_cam.build_coin_job(
        svg,
        {
            "strategy": "dome",
            "diameter": 40.0,
            "inset": 1.5,
            "height": 0.30,
            "pitch": 0.20,
            "rough_tool": "flat_25",
            "finish_tool": "eng_05_30",
        },
        tmp_path / "out",
        lib,
        log=lambda _m: None,
    )
    assert Path(res["nc_path"]).exists()
    assert Path(res["artifacts"]["preview_png"]).exists()
    assert Path(res["artifacts"]["stl"]).exists()
    assert res["sim_summary"]["status"] == "pass"
    assert res["estimated_sec"] > 0

    meta = gcode_sim.parse_gcode_metadata(res["nc_path"])
    assert meta["total_lines"] > 20
    assert meta["has_rotary"] is False


def test_rotary_cam_and_stl_audit_on_synthetic_cylinder(tmp_path):
    import trimesh

    cyl = trimesh.creation.cylinder(radius=10.0, height=30.0, sections=32)
    cyl.apply_translation([0.0, 0.0, 15.0])
    stl = tmp_path / "peg.stl"
    cyl.export(stl)

    audit = verify_stl.verify_stl(stl, max_diameter_mm=35.0, max_height_mm=70.0, preview_path=tmp_path / "qa.png")
    assert audit["pass"] is True
    assert (tmp_path / "qa.png").exists()

    res = rotary_cam.build_rotary_job(
        stl,
        {
            "stock_length": 70.0,
            "stock_width": 30.0,
            "base_x": 20.0,
            "x_min": 16.0,
            "x_max": 55.0,
            "pitch": 0.6,
            "angle_step": 15.0,
            "square_stock": False,
            "rough_tool": "flat_25",
            "ball_tool": "ball_4_metal",
            "engrave_tool": "eng_05_30",
        },
        tmp_path / "rotary_out",
        tmp_path / "tools.csv",
        log=lambda _m: None,
    )
    assert len(res["operations"]) == 3
    assert res["sim_summary"]["collet_changes_required"] is True
    assert any("COLLET CHANGE" in w for w in res["operations"][1]["checklist"]["warnings"])
    for op in res["operations"]:
        assert Path(op["nc_path"]).exists()
        meta = gcode_sim.parse_gcode_metadata(op["nc_path"])
        assert meta["has_rotary"] is True


def test_metal_safety_catches_dry_3flute_chip_welding_and_blind_wall(tmp_path):
    """Regression test for Pass 2 bit break: dry 3-flute high MRR + 90-deg blind wall."""
    nc = tmp_path / "bad_face.nc"
    lines = [
        ";@MKR|BEGIN",
        ";@MKR|STOCK|id=box|width=25.0|length=204.0|height=25.0",
        ";@MKR|TOOL|number=1|name=SpeTool AU3E-D1/8 3-Flute Upcut Aluminum 3.175x11.11mm|type=flat|diameter=3.175|tipdiameter=3.175|flutelength=11.11|halfAngle=0",
        ";@MKR|TOOLPATH|number=1|tool_number=1|name=Rough Face",
        ";@MKR|END",
        "; Stock: 6061 Aluminum",
        "T1 M6",
        "S12000 M3",
        "G0 Z5.0",
    ]
    for z in (-0.30, -0.60, -0.90, -1.20):
        lines += [
            "G0 X-0.5 Y-2.2",
            f"G1 Z{z:.3f} F150",
            "G1 X-0.5 Y116.0 F720",
            "G1 X1.22 Y116.0 F550",
            "G1 X1.22 Y-2.2 F720",
            "G1 X2.94 Y-2.2 F720",
            "G1 X2.94 Y116.0 F720",
            "G1 X4.66 Y116.0 F550",
            "G1 X4.66 Y-2.2 F720",
        ]
    nc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    audit = metal_safety.audit_gcode_metal_safety(nc)
    codes = {f["code"] for f in audit["findings"]}
    assert audit["status"] == "fail"
    assert "multi_flute_dry_aluminum" in codes
    assert "excessive_mrr_or_doc" in codes
    assert "blind_wall_corner_spike" in codes


def test_metal_safety_passes_safe_oflute_open_air_facing_and_catches_loc_overrun(tmp_path):
    """Safe 1-flute O-flute open-air X-sweeps pass; cutting deeper than LOC fails."""
    safe_nc = tmp_path / "safe_oflute.nc"
    lines = [
        ";@MKR|BEGIN",
        ";@MKR|STOCK|id=box|width=25.0|length=204.0|height=25.0",
        ";@MKR|TOOL|number=1|name=Spiral 'O' Single Flute Bit for Metal 1/8\" 12mm|type=flat|diameter=3.175|tipdiameter=3.175|flutelength=12|halfAngle=0",
        ";@MKR|TOOLPATH|number=1|tool_number=1|name=Safe X-Sweep Face",
        ";@MKR|END",
        "; Stock: 6061 Aluminum",
        "T1 M6",
        "S12000 M3",
        "G0 Z5.0",
    ]
    for z in (-0.20, -0.40, -0.60):
        lines += [
            "G0 X-2.2 Y0.0",
            f"G1 Z{z:.3f} F150",
            "G1 X27.2 Y0.0 F500",
            "G1 X27.2 Y1.4 F500",
            "G1 X-2.2 Y1.4 F500",
            "G1 X-2.2 Y2.8 F500",
            "G1 X27.2 Y2.8 F500",
        ]
    safe_nc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    safe_audit = metal_safety.audit_gcode_metal_safety(safe_nc)
    assert safe_audit["status"] == "pass", safe_audit

    deep_nc = tmp_path / "over_flute.nc"
    deep_nc.write_text(
        safe_nc.read_text(encoding="utf-8") + "G0 X-2.2 Y116.0\nG1 Z-13.000 F100\nG1 X27.2 Y116.0 F300\n",
        encoding="utf-8",
    )
    deep_audit = metal_safety.audit_gcode_metal_safety(deep_nc)
    assert deep_audit["status"] == "fail"
    assert any(f["code"] == "over_flute_depth" for f in deep_audit["findings"])

