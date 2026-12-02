"""CNC conditioning v2: detail-preserving 4-axis accessibility fill + union onto the exact 35.00 mm CAD base.

Machine model (Makera Carvera + harmonic-drive 4th axis, published specs):
  * 0.01 mm linear resolution, <0.01 mm spindle run-out, 0.01 deg rotary precision, 15,000 rpm, 1/8" collet.
  * Stock fine tooling for metal: 0.1 mm x 60deg and 0.2-0.5 mm x 30deg engraving bits, R0.5 ball nose;
    readily available 1/8"-shank extras: tapered ball nose R0.25 / R0.15, 0.3-0.5 mm long-reach micro end mills.

What "machinable" means on a 4-axis rotary: the cutter is always perpendicular to the piece's long axis (Z) but
may approach from ANY angle around it and at ANY lateral offset.  A pocket is therefore reachable whenever some
straight line lying in a Z = const plane connects it to the outside.  That is a per-slice visibility problem, and
it is solved here exactly (per degree) on a fine signed-distance grid, with a stepped tool profile:

      distance behind tip [mm]   0 - 1      1 - 4      4 - 10     > 10
      tool radius         [mm]   0.10       0.35       0.75       1.60   (0.2 mm tip ... 1/8" shank)

Only air that NO orientation can reach (true undercuts / blind voids, thicker than a despeckle threshold) is
turned into metal.  Everything else - open eyeglass frames, the hollow crozier crook, gaps between sceptre and
body, fingers, hair, embroidery - is left exactly as modelled.  No blur, no closing, no heavy decimation.
"""

from __future__ import annotations

import argparse
import math
import sys
import time
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F
import trimesh
import yaml
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import mem_guard  # noqa: E402
from src.cad_base import build_base  # noqa: E402
from src.mesh_utils import audit_mesh, export_binary_stl, manifold_to_trimesh, trimesh_to_manifold, union_all  # noqa: E402

DEV = "cuda"


def pace():
    """Finish queued GPU work, then wait here if the GPU is hot (cooperative thermostat, see mem_guard)."""
    torch.cuda.synchronize()
    mem_guard.thermal_pace()

# (distance behind the tool tip in mm, tool radius in mm) - see module docstring
DEFAULT_TOOL_STEPS = ((0.0, 0.10), (1.0, 0.35), (4.0, 0.75), (10.0, 1.60))


# --------------------------------------------------------------------------------------------------------------
# mesh helpers
# --------------------------------------------------------------------------------------------------------------
def face_components(n_verts: int, faces: np.ndarray) -> np.ndarray:
    """Connected-component label per face (via shared vertices)."""
    e = np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]]], axis=0)
    g = coo_matrix((np.ones(len(e), dtype=np.int8), (e[:, 0], e[:, 1])), shape=(n_verts, n_verts))
    _, vlabel = connected_components(g, directed=False)
    return vlabel[faces[:, 0]]


def signed_volume(v: np.ndarray, f: np.ndarray) -> float:
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    return float(np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6.0)


def keep_main_shells(v: np.ndarray, f: np.ndarray, min_rel_volume: float = 0.005) -> list[tuple[np.ndarray, np.ndarray]]:
    """Split into shells; keep the dominant outward-oriented shell plus any other substantial outward shell.
    Inverted shells (internal bubbles) and specks are dropped."""
    lab = face_components(len(v), f)
    shells = []
    for l in np.unique(lab):
        ff = f[lab == l]
        if len(ff) < 16:
            continue
        shells.append((signed_volume(v, ff), ff))
    shells.sort(key=lambda t: -abs(t[0]))
    main_vol = shells[0][0]
    if main_vol < 0:  # whole mesh is inside-out
        shells = [(-vol, ff[:, ::-1]) for vol, ff in shells]
        main_vol = -main_vol
    out = []
    for vol, ff in shells:
        if vol >= min_rel_volume * main_vol:
            used = np.unique(ff)
            remap = np.full(len(v), -1, dtype=np.int64)
            remap[used] = np.arange(len(used))
            out.append((v[used].astype(np.float32), remap[ff].astype(np.int32)))
    return out


def separate_coincident_vertices(tm: trimesh.Trimesh, log=print, delta_mm: float = 0.004) -> trimesh.Trimesh:
    """STL stores bare float32 triangles, so distinct vertices that land on the same float32 position are welded
    by every reader; where two sheets of the surface touch along an edge that turns a manifold mesh into one with
    an edge shared by four faces ("not watertight").  Nudge such vertices a few microns into the solid along
    their own normals so the sheets stay separate after a round trip through STL."""
    for it in range(4):
        v32 = np.ascontiguousarray(tm.vertices, dtype=np.float32)
        _, inv, cnt = np.unique(v32, axis=0, return_inverse=True, return_counts=True)
        dup = np.flatnonzero(cnt[inv.ravel()] > 1)
        if len(dup) == 0:
            return tm
        v = np.array(tm.vertices, dtype=np.float64)
        v[dup] -= np.asarray(tm.vertex_normals)[dup] * delta_mm * (it + 1)
        log(f"  separated {len(dup)} coincident vertices by {delta_mm * (it + 1) * 1000:.0f} um "
            f"(near {np.round(v[dup[0]], 2).tolist()})")
        tm = trimesh.Trimesh(vertices=v, faces=tm.faces, process=False)
    return tm


def largest_shell(tm: trimesh.Trimesh) -> trimesh.Trimesh:
    lab = face_components(len(tm.vertices), tm.faces)
    counts = np.bincount(lab)
    if len(counts) == 1:
        return tm
    keep = lab == counts.argmax()
    out = trimesh.Trimesh(vertices=tm.vertices, faces=tm.faces[keep], process=False)
    out.remove_unreferenced_vertices()
    return out


# --------------------------------------------------------------------------------------------------------------
# GPU volume helpers  (volumes are laid out [Z, X, Y])
# --------------------------------------------------------------------------------------------------------------
def _ball_offsets(radius_vox: float) -> np.ndarray:
    r = int(math.ceil(radius_vox))
    g = np.arange(-r, r + 1)
    zz, xx, yy = np.meshgrid(g, g, g, indexing="ij")
    return (zz * zz + xx * xx + yy * yy) <= radius_vox * radius_vox + 1e-6


@torch.no_grad()
def ball_dilate(mask: torch.Tensor, radius_vox: float, chunk: int = 32) -> torch.Tensor:
    """Binary dilation with a true ball structuring element, chunked along Z.
    Large balls are applied as a chain of small ones (ball(a) + ball(b) = ball(a + b)), which is several
    times cheaper and keeps every GPU kernel short enough for thermal pacing."""
    if radius_vox > 4.0:
        n = int(math.ceil(radius_vox / 3.5))
        out = mask
        for _ in range(n):
            out = ball_dilate(out, radius_vox / n, chunk)
        return out
    ker = torch.from_numpy(_ball_offsets(radius_vox)).to(DEV, torch.float16)[None, None]
    r = ker.shape[-1] // 2
    Z = mask.shape[0]
    out = torch.empty_like(mask)
    for z0 in range(0, Z, chunk):
        z1 = min(Z, z0 + chunk)
        a, b = max(0, z0 - r), min(Z, z1 + r)
        blk = mask[a:b].to(torch.float16)[None, None]
        res = F.conv3d(blk, ker, padding=r)[0, 0] > 0.5
        out[z0:z1] = res[z0 - a: z0 - a + (z1 - z0)]
        del blk, res
        pace()
    return out


def ball_erode(mask: torch.Tensor, radius_vox: float) -> torch.Tensor:
    return ~ball_dilate(~mask, radius_vox)


@torch.no_grad()
def gaussian_blur3d(vol: torch.Tensor, sigma_vox: float, chunk: int = 48) -> torch.Tensor:
    r = int(math.ceil(3 * sigma_vox))
    x = torch.arange(-r, r + 1, device=DEV, dtype=torch.float32)
    k = torch.exp(-0.5 * (x / sigma_vox) ** 2)
    k = (k / k.sum()).to(torch.float16)
    Z = vol.shape[0]
    out = torch.empty(vol.shape, dtype=torch.float16, device=DEV)
    for z0 in range(0, Z, chunk):
        z1 = min(Z, z0 + chunk)
        a, b = max(0, z0 - r), min(Z, z1 + r)
        blk = vol[a:b].to(torch.float16)[None, None]
        blk = F.conv3d(blk, k.view(1, 1, -1, 1, 1), padding=(r, 0, 0))
        blk = F.conv3d(blk, k.view(1, 1, 1, -1, 1), padding=(0, r, 0))
        blk = F.conv3d(blk, k.view(1, 1, 1, 1, -1), padding=(0, 0, r))
        out[z0:z1] = blk[0, 0, z0 - a: z0 - a + (z1 - z0)]
        del blk
        pace()
    return out


def _flip_cummax(x: torch.Tensor, dim: int, from_high: bool) -> torch.Tensor:
    """blocked[i] = any(x[j]) for all j on the tool side of i (inclusive)."""
    if from_high:
        return x.flip(dim).cummax(dim).values.flip(dim)
    return x.cummax(dim).values


def _shift(x: torch.Tensor, n: int, dim: int, from_high: bool) -> torch.Tensor:
    """y[i] = x[i + n] (towards the tool), zero where out of range."""
    if n == 0:
        return x
    y = torch.zeros_like(x)
    L = x.shape[dim]
    if n >= L:
        return y
    if from_high:
        y.narrow(dim, 0, L - n).copy_(x.narrow(dim, n, L - n))
    else:
        y.narrow(dim, n, L - n).copy_(x.narrow(dim, 0, L - n))
    return y


@torch.no_grad()
def reachable_tool_centres(sdf: torch.Tensor, pitch: float, tool_steps=DEFAULT_TOOL_STEPS, n_rot: int = 90,
                           chunk: int = 64, log=print) -> torch.Tensor:
    """For every voxel: can the centre of the tool's tip ball sit there for at least one 4-axis orientation?

    sdf: [Z, X, Y] signed distance in mm (negative inside), X == Y.  The rotary axis is Z.
    Each of the `n_rot` in-plane rotations is evaluated for 4 approach directions (+X, -X, +Y, -Y of the rotated
    frame), so n_rot = 90 gives one approach direction per degree over the full 360 deg.
    """
    Z, X, Y = sdf.shape
    assert X == Y
    reach = torch.zeros((Z, X, Y), dtype=torch.bool, device=DEV)
    lin = torch.linspace(-1.0, 1.0, X, device=DEV)
    gh, gw = torch.meshgrid(lin, lin, indexing="ij")  # gh indexes dim X (height), gw indexes dim Y (width)
    rmax = max(r for _, r in tool_steps)
    sdf_c = sdf.clamp(-0.5, rmax + 0.5).to(torch.float16)
    shifts = [int(round(s / pitch)) for s, _ in tool_steps]
    radii = [r for _, r in tool_steps]

    t0 = time.time()
    for i in range(n_rot):
        th = (math.pi / 2.0) * i / n_rot
        c, s = math.cos(th), math.sin(th)

        def grid(sign):
            ss = s * sign
            # sample source at R(theta) * (w, h)
            gx = c * gw - ss * gh
            gy = ss * gw + c * gh
            return torch.stack([gx, gy], dim=-1)[None].to(torch.float16)

        g_fwd, g_back = grid(+1.0), grid(-1.0)
        for z0 in range(0, Z, chunk):
            z1 = min(Z, z0 + chunk)
            rot = F.grid_sample(sdf_c[z0:z1][None], g_fwd, mode="bilinear", padding_mode="border",
                                align_corners=True)[0]
            ok_any = torch.zeros(rot.shape, dtype=torch.bool, device=DEV)
            solids = [(rot < r).to(torch.uint8) for r in radii]
            for dim in (1, 2):
                for from_high in (True, False):
                    blocked = torch.zeros(rot.shape, dtype=torch.uint8, device=DEV)
                    for sol, n in zip(solids, shifts):
                        blocked |= _shift(_flip_cummax(sol, dim, from_high), n, dim, from_high)
                    ok_any |= blocked == 0
            back = F.grid_sample(ok_any.to(torch.float16)[None], g_back, mode="bilinear", padding_mode="zeros",
                                 align_corners=True)[0]
            reach[z0:z1] |= back > 0.5
            del rot, ok_any, solids, back
            pace()
        if i % 15 == 0:
            log(f"    accessibility sweep {i + 1}/{n_rot} rotations ({time.time() - t0:.0f}s)")
    return reach


# --------------------------------------------------------------------------------------------------------------
# surface extraction
# --------------------------------------------------------------------------------------------------------------
@torch.no_grad()
def marching_cubes_gpu(sdf: torch.Tensor, origin_zxy: np.ndarray, pitch: float, chunk: int = 96) -> trimesh.Trimesh:
    """Marching cubes of the zero level set of a [Z, X, Y] grid; returns a mesh in (x, y, z) mm."""
    import cubvh

    Z = sdf.shape[0]
    coords_all, corners_all = [], []
    for z0 in range(0, Z - 1, chunk):
        z1 = min(Z - 1, z0 + chunk)
        blk = sdf[z0:z1 + 1].float()
        c = [blk[:-1, :-1, :-1], blk[1:, :-1, :-1], blk[1:, 1:, :-1], blk[:-1, 1:, :-1],
             blk[:-1, :-1, 1:], blk[1:, :-1, 1:], blk[1:, 1:, 1:], blk[:-1, 1:, 1:]]
        mn = c[0].clone()
        mx = c[0].clone()
        for t in c[1:]:
            mn = torch.minimum(mn, t)
            mx = torch.maximum(mx, t)
        idx = ((mn < 0) & (mx >= 0)).nonzero(as_tuple=False)
        if len(idx):
            a, b, d = idx[:, 0], idx[:, 1], idx[:, 2]
            corners_all.append(torch.stack([t[a, b, d] for t in c], dim=1))
            idx = idx.clone()
            idx[:, 0] += z0
            coords_all.append(idx)
        del blk, c, mn, mx
        pace()
    coords = torch.cat(coords_all).int()
    corners = torch.cat(corners_all)
    verts, tris = cubvh.sparse_marching_cubes(coords, corners, 0.0, True)
    verts = verts.double().cpu().numpy()
    tris = tris.cpu().numpy().astype(np.int64)
    # grid index (z, x, y) -> world (x, y, z)
    world = np.empty_like(verts)
    world[:, 0] = origin_zxy[1] + verts[:, 1] * pitch
    world[:, 1] = origin_zxy[2] + verts[:, 2] * pitch
    world[:, 2] = origin_zxy[0] + verts[:, 0] * pitch
    tm = trimesh.Trimesh(vertices=world, faces=tris, process=False)
    tm.merge_vertices()
    if tm.volume < 0:
        tm.invert()
    return tm


def decimate(tm: trimesh.Trimesh, target_faces: int) -> trimesh.Trimesh:
    if len(tm.faces) <= target_faces:
        return tm
    import pymeshlab

    ms = pymeshlab.MeshSet()
    ms.add_mesh(pymeshlab.Mesh(np.asarray(tm.vertices, dtype=np.float64), np.asarray(tm.faces, dtype=np.int32)))
    ms.meshing_decimation_quadric_edge_collapse(
        targetfacenum=int(target_faces), qualitythr=0.4, preserveboundary=True, preservenormal=True,
        preservetopology=True, optimalplacement=True, planarquadric=True, planarweight=0.002,
    )
    m = ms.current_mesh()
    return trimesh.Trimesh(vertices=m.vertex_matrix(), faces=m.face_matrix(), process=False)


# --------------------------------------------------------------------------------------------------------------
# main per-piece routine
# --------------------------------------------------------------------------------------------------------------
def place_figure(shells, piece_cfg: dict, base_h: float, target_h: float, embed: float, max_r: float, log=print):
    """Rotate Hunyuan frame (Y-up, front +Z) to CNC frame (Z-up, front -Y), cut plane -> z_c, scale to height."""
    placed = []
    for v, f in shells:
        w = np.stack([v[:, 0], -v[:, 2], v[:, 1]], axis=1).astype(np.float64)
        placed.append([w, f])
    main = placed[0][0]
    zmin, zmax = main[:, 2].min(), main[:, 2].max()
    H = zmax - zmin
    ratio = float(piece_cfg.get("figure_cut_ratio", 0.13))
    if "figure_cut_y" in piece_cfg:
        # absolute cut height in the source-mesh frame (stays valid when the head is re-grafted and the
        # overall height of the mesh changes)
        ratio = (float(piece_cfg["figure_cut_y"]) - zmin) / H
    z_cut = zmin + ratio * H

    # piece axis = centre of the AI-generated round base
    low = main[main[:, 2] < zmin + 0.6 * ratio * H]
    axis = 0.5 * (low[:, :2].min(axis=0) + low[:, :2].max(axis=0))

    z_c = base_h - embed
    scale = (target_h - z_c) / (zmax - z_cut)
    fig = main[main[:, 2] >= z_cut]
    r_axis = np.linalg.norm(fig[:, :2] - axis, axis=1).max() * scale
    centre = axis
    if r_axis > max_r:
        bb = 0.5 * (fig[:, :2].min(axis=0) + fig[:, :2].max(axis=0))
        r_bb = np.linalg.norm(fig[:, :2] - bb, axis=1).max() * scale
        if r_bb < r_axis:
            centre, r_axis = bb, r_bb

    # The concept figures are stockier than a 35 mm x 77 mm chess piece.  Rather than squeezing the whole
    # figure sideways (which narrows the faces), everything within `knee` of the axis - head, crown, torso -
    # keeps its true proportions and only the wide outer drapery (cloak hems, gown skirts) is drawn in
    # smoothly so it lands inside the turning envelope:  r' = knee + a * tanh((r - knee) / a).
    knee = float(piece_cfg.get("radial_knee_mm", 10.5))
    r_lim = max_r - 0.10
    a = None
    if r_axis > r_lim:
        knee = min(knee, r_lim - 2.0)
        D, m = r_axis - knee, r_lim - knee
        lo, hi = m, 1e4
        for _ in range(80):
            mid = 0.5 * (lo + hi)
            if mid * math.tanh(D / mid) < m:
                lo = mid
            else:
                hi = mid
        a = 0.5 * (lo + hi)
        log(f"  placement: scale {scale:.3f} mm/unit, figure max radius {r_axis:.2f} mm > {r_lim:.2f} mm: "
            f"radial soft-limit beyond {knee:.1f} mm (edge slope {1.0 / math.cosh(D / a) ** 2:.2f})")
    else:
        log(f"  placement: scale {scale:.3f} mm/unit, figure max radius {r_axis:.2f} mm (fits, no radial limiting)")

    for item in placed:
        w = item[0]
        w[:, 0] = (w[:, 0] - centre[0]) * scale
        w[:, 1] = (w[:, 1] - centre[1]) * scale
        w[:, 2] = (w[:, 2] - z_cut) * scale + z_c
        if a is not None:
            r = np.hypot(w[:, 0], w[:, 1])
            out = (r > knee) & (w[:, 2] >= z_c - 1e-6)
            f = np.ones_like(r)
            f[out] = (knee + a * np.tanh((r[out] - knee) / a)) / r[out]
            w[:, 0] *= f
            w[:, 1] *= f
    return placed, {"scale": scale, "radial_limit_a": a, "knee": knee, "z_c": z_c}


def spread_midplane(placed, cfg: dict, log=print):
    """Move the two halves of the figure apart above a given height (the rabbit's ears), in the CNC frame (mm):

        x' = x + sign(x - x_mid) * add/2 * S(|x - x_mid| / split_halfwidth) * S((z - z0) / (z1 - z0))

    with S = smoothstep.  Below z0 nothing moves; above z1 each half is translated rigidly by add/2, so a gap
    that straddles the mirror plane becomes exactly `add` wider.  Whatever crosses the mirror plane (the crown
    between the ears) is stretched across the new width, so the surface stays one closed, non-folding sheet
    (dx'/dx >= 1 everywhere)."""
    add = float(cfg["add_mm"])
    z0, z1 = (float(t) for t in cfg["z_ramp_mm"])
    x0 = float(cfg.get("split_halfwidth_mm", 0.25))
    xm = float(cfg.get("x_mid_mm", 0.0))

    def smooth(t):
        t = np.clip(t, 0.0, 1.0)
        return t * t * (3.0 - 2.0 * t)

    moved = 0
    for item in placed:
        w = item[0]
        x = w[:, 0] - xm
        d = 0.5 * add * np.sign(x) * smooth(np.abs(x) / x0) * smooth((w[:, 2] - z0) / (z1 - z0))
        w[:, 0] += d
        moved += int((np.abs(d) > 1e-6).sum())
    log(f"  mid-plane spread: +{add:.2f} mm across x = {xm:.2f} above z {z1:.1f} (ramp from z {z0:.1f}), "
        f"{moved:,} vertices moved")


@torch.no_grad()
def build_sdf(placed, pitch: float, half_xy: float, z_lo: float, z_hi: float, z_c: float, max_r: float, log=print):
    import cubvh

    # Two-level evaluation: exact distances on a 4x coarser lattice everywhere, then exact distances on the
    # fine lattice only inside a band around the surface (the far field is interpolated, which is accurate to
    # a few hundredths of a mm there and only ever used for tool-shank clearance).
    up = 4
    pc = pitch * up
    n_xy_c = int(math.ceil(2 * half_xy / pc)) + 1
    n_z_c = int(math.ceil((z_hi - z_lo) / pc)) + 1
    n_xy = up * (n_xy_c - 1) + 1
    n_z = up * (n_z_c - 1) + 1
    xs = -half_xy + pitch * torch.arange(n_xy, device=DEV, dtype=torch.float32)
    zs = z_lo + pitch * torch.arange(n_z, device=DEV, dtype=torch.float32)
    k_c = int(math.ceil((z_c - z_lo) / pitch))  # first slice at/above the cut plane
    bvhs = [cubvh.cuBVH(w.astype(np.float32), f.astype(np.int32)) for w, f in placed]

    def exact(pts):
        d = None
        for bvh in bvhs:
            di, _, _ = bvh.signed_distance(pts, return_uvw=False, mode="raystab")
            d = di if d is None else torch.minimum(d, di)
        return d

    t0 = time.time()
    xc, zc = xs[::up], zs[::up]
    coarse = torch.empty((n_z_c, n_xy_c, n_xy_c), dtype=torch.float32, device=DEV)
    gxc, gyc = torch.meshgrid(xc, xc, indexing="ij")
    slab = 16
    for k0 in range(0, n_z_c, slab):
        k1 = min(n_z_c, k0 + slab)
        pts = torch.stack([gxc[None].expand(k1 - k0, -1, -1), gyc[None].expand(k1 - k0, -1, -1),
                           zc[k0:k1, None, None].expand(-1, n_xy_c, n_xy_c)], dim=-1).reshape(-1, 3)
        coarse[k0:k1] = exact(pts).view(k1 - k0, n_xy_c, n_xy_c)
        del pts
        pace()
    sdf = F.interpolate(coarse[None, None], size=(n_z, n_xy, n_xy), mode="trilinear", align_corners=True)[0, 0]
    del coarse
    t1 = time.time()

    band = 0.30 + 0.87 * pc  # everything within 0.3 mm of the surface is guaranteed to be re-evaluated exactly
    n_exact = 0
    slab = 8
    for k0 in range(k_c, n_z, slab):
        k1 = min(n_z, k0 + slab)
        sub = sdf[k0:k1]
        idx = (sub.abs() < band).nonzero(as_tuple=False)
        if len(idx) == 0:
            continue
        pts = torch.stack([xs[idx[:, 1]], xs[idx[:, 2]], zs[k0 + idx[:, 0]]], dim=-1)
        sub[idx[:, 0], idx[:, 1], idx[:, 2]] = exact(pts)
        n_exact += len(idx)
        del pts, idx
        pace()
    del bvhs

    # keep the figure inside the turning envelope, extrude the cut-plane footprint straight down into the base
    gx, gy = torch.meshgrid(xs, xs, indexing="ij")
    cyl = torch.sqrt(gx * gx + gy * gy) - max_r
    sdf[k_c:] = torch.maximum(sdf[k_c:], cyl[None])
    sdf[:k_c] = sdf[k_c][None]
    log(f"  SDF grid {n_z} x {n_xy} x {n_xy} = {n_z * n_xy * n_xy / 1e6:.0f} M voxels @ {pitch} mm "
        f"(coarse pass {t1 - t0:.0f}s, exact band {n_exact / 1e6:.0f} M points {time.time() - t1:.0f}s)")
    origin_zxy = np.array([z_lo, -half_xy, -half_xy], dtype=np.float64)
    return sdf, origin_zxy


@torch.no_grad()
def smooth_near_surface(sdf: torch.Tensor, pitch: float, sigma_mm: float) -> torch.Tensor:
    """Light Gaussian smoothing of the distance field near the surface: removes the fine stair-step layering
    left by the neural decoder without touching features larger than ~2 sigma."""
    lim = 0.8
    g = gaussian_blur3d(sdf.clamp(-lim, lim), sigma_vox=sigma_mm / pitch).float()
    out = torch.where(sdf.abs() < 0.6 * lim, g, sdf)
    del g
    return out


@torch.no_grad()
def thicken_thin_features(sdf: torch.Tensor, pitch: float, min_thick_mm: float, grow_mm: float, log=print):
    """Give features thinner than `min_thick_mm` (eyeglass rims, hair strands, staff ornaments) a little more
    metal instead of deleting them: the surface is offset outward by `grow_mm` around those features only,
    blended smoothly, so sub-voxel accuracy is kept everywhere.  Returns (new_sdf, thin_mm3)."""
    solid = sdf < 0
    core = sdf < -(0.5 * min_thick_mm)  # exact erosion: the SDF is a true distance field
    thin = solid & ~ball_dilate(core, 0.5 * min_thick_mm / pitch + 0.5)
    del core, solid
    n = int(thin.sum().item())
    if n == 0:
        return sdf, 0.0
    w = gaussian_blur3d(ball_dilate(thin, 3.0), sigma_vox=1.5).float().clamp_(0.0, 1.0)
    del thin
    out = sdf - grow_mm * w
    del w
    return out, n * pitch ** 3


@torch.no_grad()
def strip_thin_wires(sdf: torch.Tensor, pitch: float, min_thick_mm: float, stub_mm: float, log=print,
                     z_range_vox: tuple[int, int] | None = None):
    """Remove free-standing features thinner than `min_thick_mm` (whiskers, stray hairs) that stick out more than
    `stub_mm` beyond the body that IS thick enough.  Surface relief on thick parts is untouched; a removed wire
    leaves a `stub_mm` high raised stub where it grew out of the body.  Returns (new_sdf, removed_mm3)."""
    solid = sdf < 0
    core = sdf < -(0.5 * min_thick_mm)  # exact erosion: the SDF is a true distance field
    keep = solid & ball_dilate(core, (0.5 * min_thick_mm + stub_mm) / pitch)
    del core
    removed = solid & ~keep
    if z_range_vox is not None:
        k0, k1 = z_range_vox
        removed[:max(0, k0)] = False
        removed[max(0, k1):] = False
        keep = solid & ~removed
    n = int(removed.sum().item())
    if n == 0:
        return sdf, 0.0
    per_z = removed.sum(dim=(1, 2)).float().cpu().numpy() * pitch ** 3
    nb = 10
    edges = np.linspace(0, len(per_z), nb + 1).astype(int)
    hist = [per_z[edges[i]:edges[i + 1]].sum() for i in range(nb)]
    log("    removed volume by height decile (bottom -> top), mm^3: " + " ".join(f"{h:.2f}" for h in hist))
    # New distance values where the wires used to be.  They must be real clearances, not just "positive":
    # the accessibility test reads this field as the room available to the tool, and a token +0.08 mm made it
    # conclude the tool could never get in there - so it filled every whisker straight back in.
    # Only the neighbourhood of the removed wires needs new values, so work on a cropped block.
    reach_mm = 2.2
    steps = int(math.ceil(reach_mm / pitch))
    pad = steps + 4
    sl = []
    for d in range(3):
        other = tuple(i for i in range(3) if i != d)
        nz = removed.any(dim=other[0], keepdim=True).any(dim=other[1], keepdim=True).flatten().nonzero().flatten()
        sl.append(slice(max(0, int(nz.min()) - pad), min(sdf.shape[d], int(nz.max()) + pad + 1)))
    sl = tuple(sl)
    keep_c, removed_c, sdf_c = keep[sl], removed[sl], sdf[sl]
    del keep, removed, solid
    dk = torch.full(sdf_c.shape, float(steps), dtype=torch.float16, device=DEV)
    cur = keep_c.clone()
    dk[cur] = 0.0
    for k in range(1, steps + 1):  # chamfer distance to the kept solid, one voxel ring per step
        nxt = ball_dilate(cur, 1.5, chunk=96)
        dk[nxt & ~cur] = float(k)
        cur = nxt
    del cur, nxt
    g = gaussian_blur3d(keep_c, sigma_vox=1.0)
    pseudo = torch.maximum((0.5 - g.float()) * (2.4 * pitch), (dk.float() - 1.0) * pitch)
    del g, dk
    affected = ball_dilate(removed_c, reach_mm / pitch) & ~keep_c
    out = sdf.clone()
    out[sl] = torch.where(affected, torch.maximum(sdf_c, pseudo), sdf_c)
    del pseudo, affected
    return out, n * pitch ** 3


@torch.no_grad()
def accessibility_fill(sdf: torch.Tensor, pitch: float, tool_steps, n_rot: int, despeckle_mm: float, log=print):
    """Return (new_sdf, stats).  Adds metal only where no 4-axis orientation can bring the tool."""
    r0 = tool_steps[0][1]
    reach = reachable_tool_centres(sdf, pitch, tool_steps, n_rot, log=log)
    removed = ball_dilate(reach, r0 / pitch)  # everything the tip ball can sweep
    del reach
    air = sdf > 0
    blocked = air & ~removed
    del removed
    # ignore unreachable slivers thinner than the despeckle threshold (sharp inside creases etc.)
    k = max(1.0, 0.5 * despeckle_mm / pitch)
    core = ball_erode(blocked, k)
    fill = ball_dilate(core, k + 1.0) & blocked
    del core, blocked
    n_fill = int(fill.sum().item())
    vol_fill = n_fill * pitch ** 3
    solid_vol = float((~air).sum().item()) * pitch ** 3
    if n_fill == 0:
        return sdf, {"fill_mm3": 0.0, "solid_mm3": solid_vol}
    # smooth implicit for (solid U fill); only applied in the neighbourhood of the fill
    g = gaussian_blur3d((~air) | fill, sigma_vox=1.0)
    pseudo = (0.5 - g.float()) * (2.4 * pitch)
    near = ball_dilate(fill, 3.0)
    out = torch.where(near, torch.minimum(sdf, pseudo), sdf)
    del g, pseudo, near
    return out, {"fill_mm3": vol_fill, "solid_mm3": solid_vol, "fill_mask": fill}


def condition_piece(piece_cfg: dict, global_cfg: dict, args) -> Path:
    pid = piece_cfg["id"]
    inter_dir = Path(global_cfg["intermediate_dir"])
    out_dir = Path(args.out_dir or global_cfg["output_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    cnc = global_cfg.get("cnc_rules", {})

    def log(msg):
        print(msg, flush=True)

    src = None
    # a piece may name its own preferred source (e.g. "grafted" for a head-swapped mesh from graft_head.py)
    suffixes = ([piece_cfg["source_suffix"]] if piece_cfg.get("source_suffix") else []) + list(args.source_suffix)
    for suffix in suffixes:
        cand = inter_dir / f"{pid}_{suffix}.ply"
        if cand.exists():
            src = cand
            break
    if src is None:
        raise FileNotFoundError(f"No source mesh for {pid} (tried suffixes {suffixes})")

    t_start = time.time()
    log(f"\n=== Conditioning {pid} from {src.name} ===")
    raw = trimesh.load(src, process=False, force="mesh")
    shells = keep_main_shells(np.asarray(raw.vertices), np.asarray(raw.faces))
    log(f"  source: {len(raw.faces):,} tris, kept {len(shells)} shell(s)")
    del raw

    target_h = float(piece_cfg["target_height_mm"])
    base_h = float(piece_cfg["base_height_mm"])
    embed = float(piece_cfg.get("embed_mm", 0.4))
    max_r = float(piece_cfg.get("max_figure_radius_mm", 16.0))
    pitch = float(args.pitch or piece_cfg.get("sdf_pitch_mm", cnc.get("sdf_pitch_mm", 0.06)))
    tool_steps = tuple(tuple(t) for t in cnc.get("tool_profile_mm", DEFAULT_TOOL_STEPS))

    placed, info = place_figure(shells, piece_cfg, base_h, target_h, embed, max_r, log)
    if piece_cfg.get("midplane_spread"):
        spread_midplane(placed, piece_cfg["midplane_spread"], log)

    # the footprint skirt runs down to the crest of the base's upper torus (R 16.4 mm), i.e. always inside metal
    z_skirt = 8.2 * base_h / 10.5
    sdf, origin = build_sdf(placed, pitch, half_xy=max_r + 0.6, z_lo=z_skirt - pitch, z_hi=target_h + 0.5,
                            z_c=info["z_c"], max_r=max_r, log=log)
    log(f"  SDF built ({time.time() - t_start:.0f}s)")

    sigma = float(args.smooth_mm if args.smooth_mm is not None else cnc.get("smooth_sigma_mm", 0.05))
    if sigma > 0:
        sdf = smooth_near_surface(sdf, pitch, sigma)

    # piece-specific removal of wires that cannot survive milling (rabbit whiskers), limited to a height band
    strip = float(piece_cfg.get("strip_wire_mm", 0.0))
    if strip > 0 and not args.no_wire_strip:
        stub = float(piece_cfg.get("strip_stub_mm", 0.2))
        zr = piece_cfg.get("strip_z_mm")
        zr_vox = None
        if zr:
            zr_vox = (int((float(zr[0]) - origin[0]) / pitch), int((float(zr[1]) - origin[0]) / pitch))
        sdf, removed_mm3 = strip_thin_wires(sdf, pitch, strip, stub, log, zr_vox)
        log(f"  wire strip (< {strip:.2f} mm thick, > {stub:.2f} mm proud, z {zr}): removed {removed_mm3:.2f} mm^3 "
            f"({time.time() - t_start:.0f}s)")

    # everywhere else thin features are kept and given a minimum of metal
    min_wire = float(piece_cfg.get("min_wire_mm", cnc.get("min_wire_mm", 0.40)))
    grow = float(piece_cfg.get("wire_grow_mm", cnc.get("wire_grow_mm", 0.06)))
    if min_wire > 0 and grow > 0:
        sdf, thin_mm3 = thicken_thin_features(sdf, pitch, min_wire, grow, log)
        log(f"  thin features (< {min_wire:.2f} mm): {thin_mm3:.1f} mm^3 thickened by {2 * grow:.2f} mm "
            f"({time.time() - t_start:.0f}s)")

    stats = {"fill_mm3": 0.0}
    if not args.no_fill:
        sdf, stats = accessibility_fill(sdf, pitch, tool_steps, args.n_rot,
                                        float(cnc.get("despeckle_mm", 0.25)), log)
        log(f"  4-axis accessibility: filled {stats['fill_mm3']:.1f} mm^3 of unreachable air "
            f"({100.0 * stats['fill_mm3'] / max(stats['solid_mm3'], 1e-9):.2f}% of figure volume) "
            f"({time.time() - t_start:.0f}s)")
        stats.pop("fill_mask", None)

    # close the grid boundary so the level set is a closed surface
    sdf[0] = 1.0
    sdf[-1] = 1.0
    sdf[:, 0] = 1.0
    sdf[:, -1] = 1.0
    sdf[:, :, 0] = 1.0
    sdf[:, :, -1] = 1.0

    fig = marching_cubes_gpu(sdf, origin, pitch)
    del sdf
    torch.cuda.empty_cache()
    fig = largest_shell(fig)
    log(f"  marching cubes: {len(fig.faces):,} tris, watertight={fig.is_watertight} ({time.time() - t_start:.0f}s)")

    target_faces = int(args.target_faces or piece_cfg.get("target_faces", cnc.get("target_faces", 1_000_000)))
    fig = decimate(fig, target_faces)
    fig = largest_shell(fig)
    log(f"  decimated to {len(fig.faces):,} tris, watertight={fig.is_watertight} ({time.time() - t_start:.0f}s)")

    base_m, _ = build_base(
        base_diameter_mm=float(global_cfg["base_diameter_mm"]),
        base_height_mm=base_h,
        emblem_style=piece_cfg.get("base_emblem", "quatrefoil"),
        emblem_count=int(piece_cfg.get("base_emblem_count", 8)),
        bottom_chamfer_mm=float(cnc.get("bottom_chamfer_mm", 0.4)),
    )
    fig_m = trimesh_to_manifold(fig)
    if fig_m.is_empty():
        raise RuntimeError(f"{pid}: figure mesh is not a valid manifold (status {fig_m.status()})")
    final = manifold_to_trimesh(union_all([base_m, fig_m]))
    final = largest_shell(final)

    # exact seating: bottom at Z = 0 (base is already centred on the rotary axis)
    final.vertices[:, 2] -= final.vertices[:, 2].min()
    top = float(final.vertices[:, 2].max())
    if abs(top - target_h) < 0.1:  # remove the sub-voxel height error so the tier height is exact
        final.vertices[:, 2] *= target_h / top
    final = separate_coincident_vertices(final, log)
    out_stl = out_dir / f"{pid}.stl"
    export_binary_stl(final, out_stl)
    # audit what a CAM package will actually read back (float32, coincident vertices welded)
    reread = trimesh.load(out_stl, process=True, force="mesh")
    if not reread.is_watertight:
        log(f"  WARNING: {out_stl.name} is not watertight after an STL round trip")
    a = audit_mesh(final)
    log(f"  exported {out_stl} | {a['triangles']:,} tris | watertight={a['watertight']} shells={a['shells']} "
        f"| dia {a['max_diameter_mm']} mm | height {a['height_mm']} mm | {time.time() - t_start:.0f}s total "
        f"(thermal pauses so far: {mem_guard._PACE['n']}, {mem_guard._PACE['paused_s']:.0f}s)")
    return out_stl


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/pieces.yaml")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--source-suffix", nargs="*", default=["refined", "raw"],
                    help="preferred intermediate mesh suffixes, first existing wins")
    ap.add_argument("--pitch", type=float, default=None)
    ap.add_argument("--n-rot", type=int, default=90, help="rotations per 90 deg (90 -> one approach per degree)")
    ap.add_argument("--target-faces", type=int, default=None)
    ap.add_argument("--no-fill", action="store_true")
    ap.add_argument("--no-wire-strip", action="store_true")
    ap.add_argument("--smooth-mm", type=float, default=None, help="near-surface Gaussian sigma in mm (0 = off)")
    ap.add_argument("--out-dir", default=None, help="write STLs here instead of the configured output_dir")
    ap.add_argument("--cuda-cap-gb", type=float, default=14.0)
    ap.add_argument("--need-gb", type=float, default=None, help="memory this run needs (default: cap + 8)")
    ap.add_argument("--prereserve-gb", type=float, default=None, help="CUDA pool to grab up front (default: cap - 2)")
    ap.add_argument("--max-temp-c", type=float, default=85.0, help="hard-exit if any thermal zone reaches this")
    args = ap.parse_args()

    Path("logs").mkdir(exist_ok=True)
    need = args.need_gb if args.need_gb is not None else args.cuda_cap_gb + 8.0
    pre = args.prereserve_gb if args.prereserve_gb is not None else args.cuda_cap_gb - 2.0
    mem_guard.protect(cuda_cap_gb=args.cuda_cap_gb, need_gb=need, min_available_gb=10.0,
                      log_path="logs/mem_conditioner.log", prereserve_gb=pre if pre > 0 else None,
                      max_temp_c=args.max_temp_c, external=True)

    cfg = yaml.safe_load(Path(args.config).read_text())
    pieces = [p for p in cfg["pieces"] if p["method"] != "cad_procedural"]
    if args.only:
        pieces = [p for p in pieces if p["id"] in set(args.only)]
    for p in pieces:
        condition_piece(p, cfg["global"], args)


if __name__ == "__main__":
    main()
