"""Headless Blender script to render 5-view turnaround QA PNGs for any STL."""

from __future__ import annotations

import math
import sys
from pathlib import Path
import bpy
from mathutils import Vector


def clear_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)


def point_at(obj, target: Vector):
    direction = target - obj.location
    rot_quat = direction.to_track_quat("-Z", "Y")
    obj.rotation_euler = rot_quat.to_euler()


def setup_world_and_lights(target: Vector, dist: float):
    world = bpy.data.worlds.new("QAWorld")
    bpy.context.scene.world = world
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    if bg:
        bg.inputs[0].default_value = (0.10, 0.10, 0.115, 1.0)
        bg.inputs[1].default_value = 0.75

    def add_area(name: str, loc: Vector, energy: float, size: float):
        ldata = bpy.data.lights.new(name, type="AREA")
        ldata.energy = energy
        ldata.size = size
        lobj = bpy.data.objects.new(name, ldata)
        bpy.context.collection.objects.link(lobj)
        lobj.location = loc
        point_at(lobj, target)

    add_area("KeyLight", Vector((dist * 0.9, -dist * 1.1, target.z + dist * 0.9)), 18000.0, dist * 1.1)
    add_area("FillLight", Vector((-dist * 1.1, -dist * 0.6, target.z + dist * 0.4)), 9000.0, dist * 1.4)
    add_area("RimLight", Vector((0.0, dist * 1.2, target.z + dist * 0.8)), 13000.0, dist * 1.2)
    add_area("TopFill", Vector((0.0, -dist * 0.2, target.z + dist * 1.6)), 6000.0, dist * 1.5)


def make_material(name: str):
    mat = bpy.data.materials.new(name=name)
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    if bsdf:
        # Warm satin boxwood/champagne metal tone matching concept renders
        bsdf.inputs["Base Color"].default_value = (0.78, 0.63, 0.44, 1.0)
        bsdf.inputs["Roughness"].default_value = 0.34
        if "Metallic" in bsdf.inputs:
            bsdf.inputs["Metallic"].default_value = 0.12
    return mat


def render_stl_views(stl_path: str, out_dir: str):
    clear_scene()

    bpy.ops.wm.stl_import(filepath=stl_path) if hasattr(bpy.ops.wm, "stl_import") else bpy.ops.import_mesh.stl(filepath=stl_path)
    obj = bpy.context.selected_objects[0]
    obj.data.materials.append(make_material("MachinedClay"))

    for poly in obj.data.polygons:
        poly.use_smooth = False

    bpy.context.view_layer.update()
    bbox = [obj.matrix_world @ Vector(corner) for corner in obj.bound_box]
    min_v = Vector((min(v.x for v in bbox), min(v.y for v in bbox), min(v.z for v in bbox)))
    max_v = Vector((max(v.x for v in bbox), max(v.y for v in bbox), max(v.z for v in bbox)))
    center = 0.5 * (min_v + max_v)
    height = max(max_v.z - min_v.z, 22.0)

    bpy.ops.mesh.primitive_cylinder_add(vertices=64, radius=24.0, depth=2.0, location=(0.0, 0.0, min_v.z - 1.0))
    floor = bpy.context.active_object
    fmat = bpy.data.materials.new("FloorMat")
    fmat.use_nodes = True
    fmat.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (0.04, 0.04, 0.045, 1.0)
    fmat.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.85
    floor.data.materials.append(fmat)

    dist = max(height * 2.15, 92.0)
    setup_world_and_lights(center, dist)

    cam_data = bpy.data.cameras.new("QACam")
    cam_data.lens = 68.0
    cam_obj = bpy.data.objects.new("QACam", cam_data)
    bpy.context.collection.objects.link(cam_obj)
    bpy.context.scene.camera = cam_obj

    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 24
    scene.cycles.use_denoising = False
    scene.render.resolution_x = 480
    scene.render.resolution_y = 640
    scene.render.image_settings.file_format = "PNG"

    views = {
        "front": Vector((0.0, -dist, center.z + height * 0.08)),
        "three_quarter": Vector((dist * 0.65, -dist * 0.76, center.z + height * 0.22)),
        "right": Vector((dist, 0.0, center.z + height * 0.08)),
        "back": Vector((0.0, dist, center.z + height * 0.08)),
        "left": Vector((-dist, 0.0, center.z + height * 0.08)),
    }

    Path(out_dir).mkdir(parents=True, exist_ok=True)
    stem = Path(stl_path).stem
    for vname, loc in views.items():
        cam_obj.location = loc
        point_at(cam_obj, center)
        scene.render.filepath = str(Path(out_dir) / f"{stem}_{vname}.png")
        bpy.ops.render.render(write_still=True)


if __name__ == "__main__":
    argv = sys.argv
    args = argv[argv.index("--") + 1 :] if "--" in argv else []
    if len(args) < 2:
        raise SystemExit("Usage: blender --background --python blender_qa_render.py -- <stl_path> <out_dir>")
    render_stl_views(args[0], args[1])
