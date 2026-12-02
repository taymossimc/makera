"""Headless Blender mesh cleanup: keep largest island, voxel remesh, light smooth."""

from __future__ import annotations

import sys
import bpy


def clean_mesh(in_path: str, out_path: str, voxel_size: float = 0.14, smooth_iters: int = 2):
    bpy.ops.wm.read_factory_settings(use_empty=True)

    if hasattr(bpy.ops.wm, "stl_import"):
        bpy.ops.wm.stl_import(filepath=in_path)
    else:
        bpy.ops.import_mesh.stl(filepath=in_path)

    obj = bpy.context.selected_objects[0]
    bpy.context.view_layer.objects.active = obj

    # Keep only largest connected island
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.mesh.separate(type="LOOSE")
    bpy.ops.object.mode_set(mode="OBJECT")

    objs = list(bpy.context.scene.objects)
    objs.sort(key=lambda o: len(o.data.polygons), reverse=True)
    main_obj = objs[0]
    for extra in objs[1:]:
        bpy.data.objects.remove(extra, do_unlink=True)

    bpy.context.view_layer.objects.active = main_obj
    bpy.ops.object.select_all(action="DESELECT")
    main_obj.select_set(True)
    if main_obj.data.users > 1:
        main_obj.data = main_obj.data.copy()

    # Voxel remesh for guaranteed manifold topology
    remesh = main_obj.modifiers.new(name="VoxelRemesh", type="REMESH")
    remesh.mode = "VOXEL"
    remesh.voxel_size = voxel_size
    remesh.use_remove_disconnected = True
    bpy.ops.object.modifier_apply(modifier=remesh.name)

    if smooth_iters > 0:
        sm = main_obj.modifiers.new(name="Smooth", type="SMOOTH")
        sm.factor = 0.32
        sm.iterations = smooth_iters
        bpy.ops.object.modifier_apply(modifier=sm.name)

    bpy.ops.object.select_all(action="DESELECT")
    main_obj.select_set(True)
    bpy.ops.export_mesh.stl(filepath=out_path, ascii=False, use_selection=True)


if __name__ == "__main__":
    argv = sys.argv
    args = argv[argv.index("--") + 1 :] if "--" in argv else []
    if len(args) < 2:
        raise SystemExit("Usage: blender --background --python blender_cnc_sculpt.py -- <in.stl> <out.stl> [voxel_mm] [smooth_iters]")
    v_sz = float(args[2]) if len(args) >= 3 else 0.14
    s_it = int(args[3]) if len(args) >= 4 else 2
    clean_mesh(args[0], args[1], voxel_size=v_sz, smooth_iters=s_it)
