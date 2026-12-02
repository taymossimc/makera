"""Stage-2 geometric refinement with UltraShape 1.0.

Takes each character's coarse Hunyuan3D mesh ({id}_raw.ply) plus its 1024 px reference cut-out and synthesizes
high-frequency geometry (faces, glasses, hair, embroidery) with 32k voxel-anchored latent tokens, extracted at
1024^3.  Output: intermediate_meshes/{id}_refined.ply in the same (Y-up, front +Z) frame as the coarse mesh.
"""

from __future__ import annotations

import argparse
import gc
import sys
import time
from pathlib import Path

import numpy as np
import torch
import trimesh
import yaml
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import mem_guard  # noqa: E402

US_ROOT = ROOT / "third_party" / "UltraShape-1.0"


def load_pipeline(config_path: Path, ckpt_path: Path, device="cuda"):
    sys.path.insert(0, str(US_ROOT))
    from omegaconf import OmegaConf
    from ultrashape.pipelines import UltraShapePipeline
    from ultrashape.utils.misc import instantiate_from_config

    config = OmegaConf.load(config_path)
    params = config.model.params
    scheduler = instantiate_from_config(params.scheduler_cfg)
    image_processor = instantiate_from_config(params.image_processor_cfg)

    # Build every module directly on the GPU (inside the pre-reserved pool) and copy weights straight from the
    # memory-mapped checkpoint, one module at a time, so no full CPU-side copy of the 7 GB model ever exists.
    weights = torch.load(ckpt_path, map_location="cpu", mmap=True, weights_only=True)
    modules = {}
    for name, cfg_key in (("vae", "vae_config"), ("conditioner", "conditioner_config"), ("dit", "dit_cfg")):
        with torch.device(device):
            mod = instantiate_from_config(params[cfg_key])
        mod.to(device)
        mod.load_state_dict(weights[name], strict=True)
        mod.eval()
        modules[name] = mod
        gc.collect()
    del weights
    gc.collect()
    mem_guard.drop_file_cache(ckpt_path)
    vae, conditioner, dit = modules["vae"], modules["conditioner"], modules["dit"]
    if hasattr(vae, "enable_flashvdm_decoder"):
        vae.enable_flashvdm_decoder()

    pipe = UltraShapePipeline(vae=vae, model=dit, scheduler=scheduler, conditioner=conditioner,
                              image_processor=image_processor)
    return pipe, config


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config/pieces.yaml")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--steps", type=int, default=50)
    ap.add_argument("--num-latents", type=int, default=32768)
    ap.add_argument("--octree", type=int, default=1024)
    ap.add_argument("--chunk-size", type=int, default=8000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--coarse-suffix", default="raw")
    ap.add_argument("--suffix", default="refined")
    ap.add_argument("--image-suffix", default="",
                    help="condition on preprocessed {id}{image_suffix}.png (e.g. _bust for a head close-up)")
    ap.add_argument("--scale", type=float, default=0.99)
    ap.add_argument("--cuda-cap-gb", type=float, default=30.0)
    ap.add_argument("--prereserve-gb", type=float, default=24.0)
    ap.add_argument("--max-temp-c", type=float, default=85.0)
    args = ap.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text())
    pre_dir = Path(cfg["global"]["preprocessed_dir"])
    mid_dir = Path(cfg["global"]["intermediate_dir"])

    pieces = [p for p in cfg["pieces"] if p["method"].startswith("hunyuan3d")]
    if args.only:
        pieces = [p for p in pieces if p["id"] in set(args.only)]
    todo = [p for p in pieces if args.force or not (mid_dir / f"{p['id']}_{args.suffix}.ply").exists()]
    if not todo:
        print("Nothing to refine.")
        return

    Path("logs").mkdir(exist_ok=True)
    mem_guard.protect(cuda_cap_gb=args.cuda_cap_gb, need_gb=args.cuda_cap_gb + 5.0, min_available_gb=10.0,
                      log_path="logs/mem_ultrashape.log", prereserve_gb=args.prereserve_gb,
                      max_temp_c=args.max_temp_c)

    t0 = time.time()
    pipe, us_cfg = load_pipeline(US_ROOT / "configs" / "infer_dit_refine.yaml",
                                 US_ROOT / "checkpoints" / "ultrashape_v1.pt")
    print(f"UltraShape loaded in {time.time() - t0:.1f}s")

    from ultrashape.surface_loaders import SharpEdgeSurfaceLoader
    from ultrashape.utils import voxelize_from_point

    voxel_res = us_cfg.model.params.vae_config.params.voxel_query_res
    loader = SharpEdgeSurfaceLoader(num_sharp_points=204800, num_uniform_points=204800)

    for p in todo:
        pid = p["id"]
        # Multi-view pieces are conditioned on their FRONT view so that the image matches the mesh pose.
        if args.image_suffix:
            img_path = pre_dir / f"{pid}{args.image_suffix}.png"
        else:
            img_path = pre_dir / (f"{pid}_front.png" if p["method"] == "hunyuan3d_mv" else f"{pid}.png")
        coarse_path = mid_dir / f"{pid}_{args.coarse_suffix}.ply"
        out_path = mid_dir / f"{pid}_{args.suffix}.ply"
        t1 = time.time()

        image = Image.open(img_path).convert("RGBA")
        coarse = trimesh.load(coarse_path, process=False, force="mesh")
        # keep only the dominant shell so stray floaters do not steal voxel tokens
        parts = coarse.split(only_watertight=False)
        if len(parts) > 1:
            coarse = max(parts, key=lambda m: len(m.faces))
        tmp_path = mid_dir / f"_{pid}_coarse_main.ply"
        coarse.export(tmp_path)

        surface = loader(str(tmp_path), normalize_scale=args.scale).to("cuda", dtype=torch.float16)
        pc = surface[:, :, :3]
        _, voxel_idx = voxelize_from_point(pc, args.num_latents, resolution=voxel_res)

        gen = torch.Generator("cuda").manual_seed(args.seed)
        with torch.autocast(device_type="cuda", dtype=torch.bfloat16):
            mesh, _ = pipe(
                image=image,
                voxel_cond=voxel_idx,
                generator=gen,
                box_v=1.0,
                mc_level=0.0,
                octree_resolution=args.octree,
                num_inference_steps=args.steps,
                num_chunks=args.chunk_size,
            )
        mesh = mesh[0]
        mesh.export(out_path)
        tmp_path.unlink(missing_ok=True)
        print(f"[{pid}] refined -> {out_path} ({len(mesh.faces)} tris, bounds {np.round(mesh.bounds, 3).tolist()}) "
              f"in {time.time() - t1:.1f}s", flush=True)
        del surface, pc, voxel_idx, mesh
        gc.collect()
        torch.cuda.empty_cache()


if __name__ == "__main__":
    main()
