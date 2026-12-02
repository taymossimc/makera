"""Parametric 35.00 mm turned chess piece pedestal with CNC-drafted relief emblems."""

from __future__ import annotations

import math
from manifold3d import CrossSection, JoinType, Manifold, OpType

from src.mesh_utils import union_all


def _smooth_arc(r0: float, z0: float, r1: float, z1: float, bulge: float, steps: int = 12) -> list[tuple[float, float]]:
    """Quadratic Bezier arc in (r, z) profile space."""
    rm = 0.5 * (r0 + r1) + bulge
    zm = 0.5 * (z0 + z1)
    pts = []
    for i in range(1, steps + 1):
        t = i / steps
        u = 1.0 - t
        r = u * u * r0 + 2 * u * t * rm + t * t * r1
        z = u * u * z0 + 2 * u * t * zm + t * t * z1
        pts.append((r, z))
    return pts


def build_turned_pedestal(
    base_diameter_mm: float = 35.0,
    base_height_mm: float = 10.5,
    bottom_chamfer_mm: float = 0.4,
    circular_segments: int = 180,
) -> tuple[Manifold, dict]:
    """
    Create the revolved 35.00 mm base pedestal resting at Z=0.
    Returns (Manifold, band_metadata) where band_metadata describes emblem placement.
    """
    r_max = base_diameter_mm * 0.5  # 17.50 mm
    h = base_height_mm
    s = h / 10.5

    pts: list[tuple[float, float]] = [
        (0.0, 0.0),
        (r_max - bottom_chamfer_mm, 0.0),
        (r_max, bottom_chamfer_mm),
        (r_max, 1.50 * s),
    ]
    # Lower rounded foot torus tapering into lower cove
    pts.extend(_smooth_arc(r_max, 1.50 * s, 15.85, 2.70 * s, bulge=0.72, steps=12))
    # Subtle lower fillet bead
    pts.extend(_smooth_arc(15.85, 2.70 * s, 15.30, 3.15 * s, bulge=-0.16, steps=6))

    # Tapered emblem band
    z_band_bot = 3.15 * s
    z_band_top = 7.40 * s
    r_band_bot = 15.30
    r_band_top = 14.50
    pts.append((r_band_top, z_band_top))

    # Upper prominent torus moulding (max R = 16.40 mm)
    pts.extend(_smooth_arc(r_band_top, z_band_top, 16.40, 8.20 * s, bulge=0.25, steps=10))
    pts.extend(_smooth_arc(16.40, 8.20 * s, 14.70, 9.05 * s, bulge=0.40, steps=10))

    # Stepped upper plinth deck
    pts.append((14.25, 9.20 * s))
    pts.append((14.25, 9.75 * s))
    pts.append((13.45, 9.95 * s))
    pts.append((13.30, h))
    pts.append((0.0, h))

    cs = CrossSection([pts])
    pedestal = cs.revolve(circular_segments=circular_segments)

    band_info = {
        "z_center": 0.5 * (z_band_bot + z_band_top),
        "z_bot": z_band_bot,
        "z_top": z_band_top,
        "r_mid": 0.5 * (r_band_bot + r_band_top),
        "tilt_deg": math.degrees(math.atan2(r_band_bot - r_band_top, z_band_top - z_band_bot)),
        "deck_radius_mm": 13.30,
        "deck_z_mm": h,
    }
    return pedestal, band_info


def make_quatrefoil_relief(
    radius_petal: float = 0.92,
    offset: float = 0.96,
    depth: float = 1.65,
    draft_scale: float = 0.78,
) -> Manifold:
    """
    Create a CNC-drafted 4-petal quatrefoil relief lying in XY, extruded along +Z.
    Pinched clefts between the 4 petals give a crisp Gothic floral silhouette.
    """
    petal_circles = []
    for angle_deg in (0.0, 90.0, 180.0, 270.0):
        rad = math.radians(angle_deg)
        cx = offset * math.cos(rad)
        cy = offset * math.sin(rad)
        petal_circles.append(CrossSection.circle(radius_petal, circular_segments=32).translate((cx, cy)))

    core = CrossSection.circle(offset * 0.62, circular_segments=28)
    quat_2d = CrossSection.batch_boolean(petal_circles + [core], OpType.Add)
    body = quat_2d.extrude(depth, n_divisions=4, scale_top=(draft_scale, draft_scale))

    boss = (
        Manifold.sphere(0.46, circular_segments=24)
        .scale((1.0, 1.0, 0.55))
        .translate((0.0, 0.0, depth * 0.88))
    )
    return union_all([body, boss])


def make_crown_relief(depth: float = 1.65, draft_scale: float = 0.80) -> Manifold:
    """Create a CNC-drafted 3-point crown relief (for Sam King front emblem)."""
    pts = [
        (-1.60, -1.05),
        (1.60, -1.05),
        (1.85, 0.90),
        (0.95, 0.05),
        (0.0, 1.35),
        (-0.95, 0.05),
        (-1.85, 0.90),
    ]
    cs = CrossSection([pts])
    cs = cs.offset(0.14, join_type=JoinType.Round).offset(-0.10, join_type=JoinType.Round)
    crown_body = cs.extrude(depth, n_divisions=4, scale_top=(draft_scale, draft_scale))

    bar = (
        CrossSection.square((3.35, 0.44), center=True)
        .translate((0.0, -1.32))
        .extrude(depth * 1.05, n_divisions=2, scale_top=(0.82, 0.82))
    )
    pearls = [
        Manifold.sphere(0.28, circular_segments=16).translate((x, y, depth * 0.90))
        for x, y in [(-1.80, 1.02), (0.0, 1.45), (1.80, 1.02)]
    ]
    return union_all([crown_body, bar] + pearls)


def build_base(
    base_diameter_mm: float = 35.0,
    base_height_mm: float = 10.5,
    emblem_style: str = "quatrefoil",
    emblem_count: int = 8,
    bottom_chamfer_mm: float = 0.4,
) -> tuple[Manifold, dict]:
    """
    Build the complete 35.00 mm base with radial drafted relief emblems.
    Convention: Front faces -Y (azimuth -90 deg in XY).
    """
    pedestal, band_info = build_turned_pedestal(
        base_diameter_mm=base_diameter_mm,
        base_height_mm=base_height_mm,
        bottom_chamfer_mm=bottom_chamfer_mm,
    )

    embed = 0.65
    r_place = band_info["r_mid"] - embed
    z_place = band_info["z_center"]
    tilt_deg = band_info["tilt_deg"]

    emblems: list[Manifold] = []
    for i in range(emblem_count):
        az_deg = -90.0 + i * (360.0 / emblem_count)
        use_crown = (emblem_style == "crown") or (emblem_style == "crown_front_quatrefoil" and i == 0)
        relief = make_crown_relief() if use_crown else make_quatrefoil_relief()

        positioned = (
            relief
            .rotate((0.0, 90.0, 0.0))
            .rotate((0.0, -tilt_deg, 0.0))
            .translate((r_place, 0.0, z_place))
            .rotate((0.0, 0.0, az_deg))
        )
        emblems.append(positioned)

    full_base = union_all([pedestal] + emblems)
    return full_base, band_info


if __name__ == "__main__":
    from pathlib import Path
    from src.mesh_utils import audit_mesh, export_binary_stl, manifold_to_trimesh

    base_m, info = build_base(base_diameter_mm=35.0, base_height_mm=10.5, emblem_style="quatrefoil")
    tm = manifold_to_trimesh(base_m)
    out = export_binary_stl(tm, Path("intermediate_meshes/test_shared_base.stl"))
    print("Exported:", out)
    print("Audit:", audit_mesh(tm))
