"""Procedural CAD generators for Gothic Floral Pawn and St Johns Rook."""

from __future__ import annotations

import math
from pathlib import Path
from manifold3d import CrossSection, JoinType, Manifold, OpType

from src.cad_base import build_base, make_quatrefoil_relief
from src.mesh_utils import audit_mesh, export_binary_stl, manifold_to_trimesh, subtract_all, union_all


def _pointed_arch_2d(half_w: float, straight_h: float, arch_h: float, steps: int = 12) -> CrossSection:
    """Create a 2D pointed Gothic arch centered in X, resting at Y=0."""
    pts = [(-half_w, 0.0), (half_w, 0.0), (half_w, straight_h)]
    # Right side of pointed arch curving up to (0, straight_h + arch_h)
    for i in range(1, steps + 1):
        t = i / steps
        x = half_w * math.cos(t * math.pi * 0.5)
        y = straight_h + arch_h * math.sin(t * math.pi * 0.5) ** 0.82
        pts.append((x, y))
    for i in range(1, steps + 1):
        t = i / steps
        x = -half_w * math.sin(t * math.pi * 0.5)
        y = straight_h + arch_h * math.cos(t * math.pi * 0.5) ** 0.82
        pts.append((x, y))
    return CrossSection([pts])


def _round_arch_2d(half_w: float, straight_h: float, steps: int = 16) -> CrossSection:
    """Create a 2D Romanesque round-topped arch resting at Y=0."""
    pts = [(-half_w, 0.0), (half_w, 0.0), (half_w, straight_h)]
    for i in range(1, steps):
        ang = math.pi * (i / steps)
        pts.append((half_w * math.cos(ang), straight_h + half_w * math.sin(ang)))
    pts.append((-half_w, straight_h))
    return CrossSection([pts])


def build_gothic_floral_pawn(target_height_mm: float = 50.0, base_height_mm: float = 10.5) -> Manifold:
    """
    Build Pawn - Gothic floral (50.0 mm tall, 35.0 mm base).
    All reliefs and grooves are drafted/sized for 4-axis Carvera CNC milling.
    """
    base_m, _ = build_base(
        base_diameter_mm=35.0,
        base_height_mm=base_height_mm,
        emblem_style="quatrefoil",
        emblem_count=8,
    )

    # 1. Concave flared Gothic pedestal shaft (Z = 10.3 to 29.0 mm)
    z0 = base_height_mm - 0.2
    z_neck_bot = 28.8
    shaft_pts = [(0.0, z0), (11.2, z0)]
    for i in range(1, 21):
        t = i / 20.0
        # Smooth concave inward flare from R=11.2 down to R=6.6
        r = 6.6 + 4.6 * ((1.0 - t) ** 1.45)
        z = z0 + t * (z_neck_bot - z0)
        shaft_pts.append((r, z))
    shaft_pts.append((0.0, z_neck_bot))
    shaft = CrossSection([shaft_pts]).revolve(circular_segments=140)

    # 2. Subtle CNC-friendly horizontal masonry grooves along the shaft
    grooves: list[Manifold] = []
    for k in range(1, 9):
        zg = z0 + k * 2.0
        if zg > z_neck_bot - 1.2:
            continue
        t = (zg - z0) / (z_neck_bot - z0)
        rg = 6.6 + 4.6 * ((1.0 - t) ** 1.45)
        # V-groove torus ring cutter
        ring = CrossSection([[(rg - 0.28, zg), (rg + 0.50, zg + 0.30), (rg + 0.50, zg - 0.30)]]).revolve(120)
        grooves.append(ring)

    # 3. Four cardinal Gothic arched windows (0, 90, 180, 270 deg)
    win_outer = _pointed_arch_2d(half_w=3.25, straight_h=6.8, arch_h=5.2)
    win_inner = _pointed_arch_2d(half_w=2.35, straight_h=6.3, arch_h=4.3)
    # Build window frame and recessed niche, tilted to match shaft slope (~13 deg)
    frame_3d = win_outer.extrude(2.2, n_divisions=2, scale_top=(0.94, 0.97))
    recess_3d = win_inner.extrude(1.5, n_divisions=2, scale_top=(0.96, 0.98)).translate((0.0, 0.0, 1.35))

    # Central vertical mullion + twin lancet mullions + top tracery ring inside niche
    mullion_center = CrossSection.square((0.70, 8.2), center=True).translate((0.0, 4.1)).extrude(1.3, scale_top=(0.85, 0.95)).translate((0.0, 0.0, 0.7))
    arch_bar_l = _pointed_arch_2d(1.05, 5.2, 2.2)
    arch_bar_l_cut = _pointed_arch_2d(0.62, 5.0, 1.6).translate((0.0, 0.2))
    lancet_frame = (arch_bar_l - arch_bar_l_cut).extrude(1.2, scale_top=(0.88, 0.88)).translate((0.0, 0.0, 0.75))
    lancet_l = lancet_frame.translate((-1.08, 0.0, 0.0))
    lancet_r = lancet_frame.translate((1.08, 0.0, 0.0))

    # Top trefoil/rosette ring in apex
    rosette_outer = CrossSection.circle(1.15, circular_segments=24).translate((0.0, 8.6))
    rosette_inner = CrossSection.circle(0.58, circular_segments=20).translate((0.0, 8.6))
    rosette = (rosette_outer - rosette_inner).extrude(1.2, scale_top=(0.85, 0.85)).translate((0.0, 0.0, 0.78))

    win_assembly = subtract_all(frame_3d, [recess_3d])
    win_assembly = union_all([win_assembly, mullion_center, lancet_l, lancet_r, rosette])
    # Orient window so local +Y (height) -> +Z, local +Z (extrude) -> radial outward (-Y),
    # pitched INWARD (-14 deg around X) so the top hugs the tapering shaft cleanly.
    win_oriented = (
        win_assembly
        .rotate((90.0, 0.0, 0.0))   # local +Y -> +Z, local +Z -> -Y
        .rotate((-14.0, 0.0, 0.0))  # tilt top INWARD (+Y) to hug flared shaft
        .translate((0.0, -9.4, z0 + 0.05))
    )

    windows = [win_oriented.rotate((0.0, 0.0, a)) for a in (0.0, 90.0, 180.0, 270.0)]

    # 4. Four diagonal stepped buttresses (45, 135, 225, 315 deg)
    # Profile in XZ extruded symmetrically in Y (width 2.8 mm)
    but_pts = [
        (5.5, z0),
        (12.2, z0),
        (12.2, z0 + 5.8),
        (11.1, z0 + 7.2),
        (10.6, z0 + 11.4),
        (8.7, z0 + 14.2),
        (7.7, z_neck_bot),
        (5.5, z_neck_bot),
    ]
    buttress_raw = CrossSection([but_pts]).extrude(2.8, n_divisions=2, scale_top=(1.0, 1.0)).translate((0.0, 0.0, -1.4))
    # Rotate so X->radial, Y->Z, Z->Y width
    buttress_one = buttress_raw.rotate((90.0, 0.0, 0.0))
    # Wait: CrossSection([but_pts]) has but_pts=(r, z) in XY plane! Rotating +90 around X maps Y->Z, Z->-Y.
    # Let's add slight side draft via tapering two halves or beveling edges:
    buttress_cap = Manifold.cube((1.6, 3.0, 1.4), center=True).rotate((0.0, 35.0, 0.0)).translate((11.4, 0.0, z0 + 6.4))
    buttress_one = union_all([buttress_one, buttress_cap])
    buttresses = [buttress_one.rotate((0.0, 0.0, a)) for a in (45.0, 135.0, 225.0, 315.0)]

    # 5. Turned Neck Collar & Spherical Finial (Z = 28.5 to 50.0 mm)
    neck_pts = [
        (0.0, 28.2),
        (7.4, 28.2),
        (7.4, 29.0),
        (9.3, 29.8),
        (9.5, 30.8),
        (9.0, 31.6),
        (7.3, 32.1),
        (7.3, 32.8),
        (6.4, 33.4),
        (0.0, 33.4),
    ]
    neck = CrossSection([neck_pts]).revolve(circular_segments=140)

    r_sphere = 9.15
    z_sphere = target_height_mm - r_sphere  # 40.85 mm -> top at exactly 50.00 mm
    finial = Manifold.sphere(r_sphere, circular_segments=140).translate((0.0, 0.0, z_sphere))

    # 4 cardinal raised quatrefoils on the finial sphere
    q_sphere = make_quatrefoil_relief(radius_petal=1.36, offset=1.42, depth=2.3, draft_scale=0.72)
    q_sphere_placed = [
        q_sphere.rotate((0.0, 90.0, 0.0)).translate((r_sphere - 1.45, 0.0, z_sphere)).rotate((0.0, 0.0, a))
        for a in (-90.0, 0.0, 90.0, 180.0)
    ]

    shaft_with_grooves = subtract_all(shaft, grooves)
    full_pawn = union_all([base_m, shaft_with_grooves, neck, finial] + windows + buttresses + q_sphere_placed)
    return full_pawn


def build_st_johns_rook(target_height_mm: float = 56.0, base_height_mm: float = 10.5) -> Manifold:
    """
    Build Rook - St Johns (56.0 mm tall, 35.0 mm base).
    Architectural representation of St. Johns brick bell tower with stepped stone plinth,
    side nave wings with lancets, front Romanesque doorway & CNC-safe stepped cheek-wall stairs,
    corner buttresses, upper 3-bay louvered belfry, and crenellated parapet with corner turrets.
    """
    base_m, _ = build_base(
        base_diameter_mm=35.0,
        base_height_mm=base_height_mm,
        emblem_style="quatrefoil",
        emblem_count=8,
    )

    z0 = base_height_mm - 0.25  # overlap slightly into deck for clean union

    # 1. Stepped lower plinth (19.6 x 17.6 mm, comfortably inside R=13.3 mm deck)
    plinth1 = CrossSection.square((19.6, 17.6), center=True).offset(-0.35, join_type=JoinType.Round).offset(0.35, join_type=JoinType.Round).extrude(2.2).translate((0.0, 0.0, z0))
    plinth2 = CrossSection.square((18.6, 16.6), center=True).extrude(1.6).translate((0.0, 0.0, z0 + 2.0))

    # 2. Main square brick tower core (Z = z0 to 50.8 mm)
    # Lower tower 12.6 x 12.6 up to Z=38.5, upper belfry 12.1 x 12.1 from Z=38.5 to 50.8
    tower_low = Manifold.cube((12.6, 12.6, 28.5), center=True).translate((0.0, 0.0, z0 + 14.25))
    tower_belt = Manifold.cube((13.3, 13.3, 1.0), center=True).translate((0.0, 0.0, 38.2))
    tower_high = Manifold.cube((12.2, 12.2, 13.0), center=True).translate((0.0, 0.0, 44.3))

    # 3. Side nave wings (-X and +X) with pitched roofs and 3 lancet windows per side
    nave_box = Manifold.cube((19.0, 11.4, 10.6), center=True).translate((0.0, 0.4, z0 + 5.3))
    # Pitched roof prism across X (slope down away from center tower)
    roof_profile = CrossSection([[(5.8, 0.0), (9.9, 0.0), (9.9, 0.55), (5.8, 3.0)]])
    roof_r = roof_profile.extrude(11.8).rotate((90.0, 0.0, 0.0)).translate((0.0, 6.3, z0 + 10.4))
    roof_l = roof_r.mirror((1.0, 0.0, 0.0))

    # 3 lancet window cutters on each side nave wall (X = ±9.5)
    nave_win_cutters: list[Manifold] = []
    nave_win_sills: list[Manifold] = []
    lancet_2d = _round_arch_2d(half_w=0.68, straight_h=3.2)
    # Center extrusion on origin so it cuts symmetrically regardless of ±X side
    lancet_plug = lancet_2d.extrude(2.6).translate((0.0, 0.0, -1.3)).rotate((90.0, 0.0, 0.0)).rotate((0.0, 0.0, 90.0))
    for dy in (-2.5, 0.4, 3.3):
        for side in (-1.0, 1.0):
            wx = side * 9.5
            nave_win_cutters.append(lancet_plug.translate((wx, dy, z0 + 4.4)))
            nave_win_sills.append(Manifold.cube((1.4, 1.7, 0.55), center=True).translate((wx - side * 0.15, dy, z0 + 4.2)))

    # 4. Stepped buttresses (front pair flanking doorway, rear pair, outer side pair)
    but_pts = [(0.0, 0.0), (2.2, 0.0), (2.2, 6.8), (1.3, 8.2), (1.3, 14.5), (0.0, 16.2)]
    but_proto = CrossSection([but_pts]).extrude(1.7).translate((0.0, 0.0, -0.85)).rotate((90.0, 0.0, 0.0))
    buttresses = [
        # Front flanking buttresses pointing -Y
        but_proto.rotate((0.0, 0.0, -90.0)).translate((-3.9, -6.0, z0)),
        but_proto.rotate((0.0, 0.0, -90.0)).translate((3.9, -6.0, z0)),
        # Rear flanking buttresses pointing +Y
        but_proto.rotate((0.0, 0.0, 90.0)).translate((-3.9, 6.0, z0)),
        but_proto.rotate((0.0, 0.0, 90.0)).translate((3.9, 6.0, z0)),
        # Side buttresses on nave ends
        but_proto.scale((0.8, 0.85, 0.65)).translate((8.8, -4.6, z0)),
        but_proto.scale((0.8, 0.85, 0.65)).translate((8.8, 5.2, z0)),
        but_proto.scale((0.8, 0.85, 0.65)).rotate((0.0, 0.0, 180.0)).translate((-8.8, -4.6, z0)),
        but_proto.scale((0.8, 0.85, 0.65)).rotate((0.0, 0.0, 180.0)).translate((-8.8, 5.2, z0)),
    ]

    # 5. Front Entry Portico, Romanesque Doorway & Solid CNC-Safe Cheek-Wall Steps (-Y face)
    porch_surround = _round_arch_2d(half_w=2.7, straight_h=4.6).extrude(2.2).rotate((90.0, 0.0, 0.0)).translate((0.0, -5.6, z0 + 2.4))
    door_recess = _round_arch_2d(half_w=1.85, straight_h=4.3).extrude(1.6).rotate((90.0, 0.0, 0.0)).translate((0.0, -6.5, z0 + 2.4))
    door_stile = Manifold.cube((0.45, 1.6, 4.3), center=True).translate((0.0, -6.3, z0 + 4.55))
    door_transom = Manifold.cube((4.0, 1.6, 0.45), center=True).translate((0.0, -6.3, z0 + 6.7))

    steps = []
    for i in range(4):
        step_d = 4.2 - i * 0.75
        step_z = z0 + 0.35 + i * 0.65
        steps.append(Manifold.cube((4.8, step_d, 0.70), center=True).translate((0.0, -6.4 - 0.5 * step_d + 1.0, step_z)))

    # Solid sloped cheek walls flanking the steps (replaces fragile open handrails for 6061 aluminum CNC)
    cheek_pts = [(0.0, 0.0), (3.4, 0.0), (3.4, 1.3), (0.0, 3.6)]
    cheek = CrossSection([cheek_pts]).extrude(0.75).rotate((90.0, 0.0, 0.0)).rotate((0.0, 0.0, -90.0))
    cheek_l = cheek.translate((-2.55, -6.22, z0))
    cheek_r = cheek.translate((1.80, -6.22, z0))

    # 6. Front Tall Lancet Window with Voussoir Arch (-Y face, Z = 25.0 to 35.5)
    tall_cut = _round_arch_2d(half_w=1.05, straight_h=6.8).extrude(2.4).rotate((90.0, 0.0, 0.0)).translate((0.0, -5.1, 25.0))
    voussoir = (_round_arch_2d(1.75, 0.2) - _round_arch_2d(1.10, 0.0)).extrude(1.0).rotate((90.0, 0.0, 0.0)).translate((0.0, -5.85, 31.8))

    # 7. Upper 4-sided Belfry (3 tall arched louvered openings per face, Z = 39.6 to 49.0)
    belfry_cutters: list[Manifold] = []
    belfry_louvers: list[Manifold] = []
    b_win = _round_arch_2d(half_w=0.95, straight_h=7.2).extrude(2.2).rotate((90.0, 0.0, 0.0))
    for az in (0.0, 90.0, 180.0, 270.0):
        for dx in (-3.2, 0.0, 3.2):
            belfry_cutters.append(b_win.translate((dx, -4.9, 39.6)).rotate((0.0, 0.0, az)))
            # 7 horizontal louver slats firmly embedded into back wall & side jambs (single watertight shell)
            for k in range(7):
                lz = 40.3 + k * 0.98
                slat = Manifold.cube((2.35, 1.8, 0.44), center=True).rotate((22.0, 0.0, 0.0)).translate((dx, -5.25, lz)).rotate((0.0, 0.0, az))
                belfry_louvers.append(slat)

    # 8. Horizontal Masonry Grooves on main tower (CNC-clean 0.30 mm deep, above lower nave/buttresses)
    brick_cuts: list[Manifold] = []
    ring_2d_outer = CrossSection.square((13.4, 13.4), center=True)
    ring_2d_inner = CrossSection.square((12.05, 12.05), center=True)
    brick_groove_proto = (ring_2d_outer - ring_2d_inner).extrude(0.32)
    for bz in range(25, 50):
        if 37 <= bz <= 39:
            continue
        brick_cuts.append(brick_groove_proto.translate((0.0, 0.0, float(bz) + 0.07)))

    # 9. Cornice, Battlement Parapet, and 4 Corner Turrets (Z = 50.0 to 56.0 mm)
    cornice = Manifold.cube((13.4, 13.4, 1.2), center=True).translate((0.0, 0.0, 50.4))
    parapet_outer = CrossSection.square((12.6, 12.6), center=True)
    parapet_inner = CrossSection.square((8.8, 8.8), center=True)
    parapet = (parapet_outer - parapet_inner).extrude(3.6).translate((0.0, 0.0, 50.9))
    # Solid inner roof slab slightly below parapet rim (no deep dark trap!)
    roof_deck = Manifold.cube((9.2, 9.2, 2.0), center=True).translate((0.0, 0.0, 51.8))

    turrets: list[Manifold] = []
    for sx in (-1.0, 1.0):
        for sy in (-1.0, 1.0):
            tx, ty = sx * 5.65, sy * 5.65
            # Corner turret rising to Z=56.0
            turret = Manifold.cube((2.6, 2.6, 6.2), center=True).translate((tx, ty, target_height_mm - 3.1))
            # Paired corbelled pilaster ribs below turret
            rib_x = Manifold.cube((0.95, 0.95, 5.2), center=True).translate((tx + sx * 0.85, ty - sy * 0.4, 51.4))
            rib_y = Manifold.cube((0.95, 0.95, 5.2), center=True).translate((tx - sx * 0.4, ty + sy * 0.85, 51.4))
            turrets.extend([turret, rib_x, rib_y])

    # Assemble positive tower mass, subtract windows/grooves, then union louvers/details
    tower_mass = union_all(
        [base_m, plinth1, plinth2, tower_low, tower_belt, tower_high, nave_box, roof_r, roof_l, porch_surround, cornice, parapet, roof_deck]
        + buttresses
        + steps
        + [cheek_l, cheek_r]
        + turrets
    )
    carved = subtract_all(tower_mass, nave_win_cutters + [door_recess, tall_cut] + belfry_cutters + brick_cuts)
    full_rook = union_all([carved, door_stile, door_transom, voussoir] + nave_win_sills + belfry_louvers)
    return full_rook


if __name__ == "__main__":
    from src.mesh_utils import ensure_single_solid_z0

    out_dir = Path("output_stl")
    pawn_m = build_gothic_floral_pawn(target_height_mm=50.0, base_height_mm=10.5)
    pawn_tm = ensure_single_solid_z0(manifold_to_trimesh(pawn_m))
    export_binary_stl(pawn_tm, out_dir / "pawn_gothic_floral.stl")
    print("Pawn Audit:", audit_mesh(pawn_tm))

    rook_m = build_st_johns_rook(target_height_mm=56.0, base_height_mm=10.5)
    rook_tm = ensure_single_solid_z0(manifold_to_trimesh(rook_m))
    export_binary_stl(rook_tm, out_dir / "rook_st_johns.stl")
    print("Rook Audit:", audit_mesh(rook_tm))
