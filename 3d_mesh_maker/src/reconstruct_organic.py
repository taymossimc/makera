"""Run local GB10 GPU Image-to-3D reconstruction (Hunyuan3D-2mv for Rabbit, Hunyuan3D-2.1 for portraits)."""

from __future__ import annotations

import argparse
import gc
import sys
import time
from pathlib import Path

import torch
from PIL import Image
import yaml


def run_multiview_rabbit(cfg: dict, pre_dir: Path, out_dir: Path, force: bool = False,
                         octree: int = 384, steps: int = 50, seed: int = 42, suffix: str = "raw",
                         num_chunks: int = 16000):
    out_path = out_dir / f"knight_rabbit_{suffix}.ply"
    if out_path.exists() and not force:
        print(f"Skipping existing {out_path}")
        return

    hy2_path = str(Path("third_party/Hunyuan3D-2").resolve())
    if hy2_path not in sys.path:
        sys.path.insert(0, hy2_path)

    from hy3dgen.shapegen import Hunyuan3DDiTFlowMatchingPipeline

    # Hunyuan3D-2mv convention: 'left' has face pointing LEFT (sheet's RIGHT view);
    # 'right' has face pointing RIGHT (sheet's LEFT view).
    mv_images = {
        "front": Image.open(pre_dir / "knight_rabbit_front.png").convert("RGBA"),
        "left": Image.open(pre_dir / "knight_rabbit_right.png").convert("RGBA"),
        "back": Image.open(pre_dir / "knight_rabbit_back.png").convert("RGBA"),
        "right": Image.open(pre_dir / "knight_rabbit_left.png").convert("RGBA"),
    }

    print("Loading Hunyuan3D-2mv on CUDA...")
    t0 = time.time()
    pipe = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained(
        "tencent/Hunyuan3D-2mv",
        subfolder="hunyuan3d-dit-v2-mv",
        variant="fp16",
        use_safetensors=True,
        device="cuda",
        dtype=torch.float16,
    )
    print(f"Loaded 2mv in {time.time() - t0:.1f}s")

    t1 = time.time()
    mesh = pipe(
        image=mv_images,
        num_inference_steps=steps,
        guidance_scale=5.0,
        octree_resolution=octree,
        num_chunks=num_chunks,
        mc_algo="mc",
        generator=torch.Generator(device="cuda").manual_seed(seed),
        output_type="trimesh",
    )[0]
    mesh.export(out_path)
    print(f"Generated {out_path} ({len(mesh.faces)} tris) in {time.time() - t1:.1f}s")

    del pipe
    gc.collect()
    torch.cuda.empty_cache()


def run_single_view_characters(pieces: list[dict], pre_dir: Path, out_dir: Path, force: bool = False,
                               octree: int = 384, steps: int = 50, seed: int = 42, suffix: str = "raw",
                               num_chunks: int = 16000, guidance: float = 5.5, image_suffix: str = ""):
    todo = [p for p in pieces if p["method"] == "hunyuan3d_single" and (force or not (out_dir / f"{p['id']}_{suffix}.ply").exists())]
    if not todo:
        print("All single-view raw meshes already exist.")
        return

    hy21_root = Path("third_party/Hunyuan3D-2.1").resolve()
    hy21_shape = str((hy21_root / "hy3dshape").resolve())
    for p_str in (str(hy21_root), hy21_shape):
        if p_str not in sys.path:
            sys.path.insert(0, p_str)

    try:
        from torchvision_fix import fix_torchvision_functional_tensor
        fix_torchvision_functional_tensor()
    except Exception as exc:
        print("torchvision_fix warning:", exc)

    from hy3dshape.pipelines import Hunyuan3DDiTFlowMatchingPipeline

    print("Loading Hunyuan3D-2.1 shape pipeline on CUDA...")
    t0 = time.time()
    pipe = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained(
        "tencent/Hunyuan3D-2.1",
        subfolder="hunyuan3d-dit-v2-1",
        variant="fp16",
        use_safetensors=False,
        device="cuda",
        dtype=torch.float16,
    )
    print(f"Loaded 2.1 in {time.time() - t0:.1f}s")

    for p in todo:
        pid = p["id"]
        img = Image.open(pre_dir / f"{pid}{image_suffix}.png").convert("RGBA")
        out_path = out_dir / f"{pid}_{suffix}.ply"
        t1 = time.time()
        mesh = pipe(
            image=img,
            num_inference_steps=steps,
            guidance_scale=guidance,
            octree_resolution=octree,
            num_chunks=num_chunks,
            mc_algo="mc",
            generator=torch.Generator(device="cuda").manual_seed(seed),
            output_type="trimesh",
        )[0]
        mesh.export(out_path)
        print(f"Generated {out_path} ({len(mesh.faces)} tris) in {time.time() - t1:.1f}s")

    del pipe
    gc.collect()
    torch.cuda.empty_cache()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config/pieces.yaml")
    parser.add_argument("--only", nargs="*", help="Only process specific piece IDs")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--octree", type=int, default=384)
    parser.add_argument("--steps", type=int, default=50)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--guidance", type=float, default=5.5)
    parser.add_argument("--num-chunks", type=int, default=16000)
    parser.add_argument("--suffix", default="raw", help="output file suffix: {id}_{suffix}.ply")
    parser.add_argument("--image-suffix", default="", help="input image suffix: {id}{image_suffix}.png")
    args = parser.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text())
    pre_dir = Path(cfg["global"]["preprocessed_dir"])
    out_dir = Path(cfg["global"]["intermediate_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)

    pieces = cfg["pieces"]
    if args.only:
        pieces = [p for p in pieces if p["id"] in set(args.only)]

    if any(p["method"] == "hunyuan3d_mv" for p in pieces):
        run_multiview_rabbit(cfg, pre_dir, out_dir, force=args.force, octree=args.octree, steps=args.steps,
                             seed=args.seed, suffix=args.suffix, num_chunks=args.num_chunks)

    run_single_view_characters(pieces, pre_dir, out_dir, force=args.force, octree=args.octree, steps=args.steps,
                               seed=args.seed, suffix=args.suffix, num_chunks=args.num_chunks,
                               guidance=args.guidance, image_suffix=args.image_suffix)


if __name__ == "__main__":
    main()
