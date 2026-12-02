"""Preprocess concept PNGs into centered RGBA cutouts for Hunyuan3D reconstruction."""

from __future__ import annotations

from pathlib import Path
import numpy as np
from PIL import Image
from rembg import remove, new_session
import yaml


def crop_and_pad_rgba(im_rgba: Image.Image, out_size: int = 1024, fill_ratio: float = 0.84) -> Image.Image:
    """Tightly crop to non-transparent foreground alpha and pad onto a square transparent canvas."""
    arr = np.array(im_rgba)
    alpha = arr[:, :, 3]
    ys, xs = np.where(alpha > 15)
    if len(xs) == 0 or len(ys) == 0:
        return im_rgba.resize((out_size, out_size), Image.Resampling.LANCZOS)

    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    cropped = im_rgba.crop((x0, y0, x1, y1))

    cw, ch = cropped.size
    scale = (out_size * fill_ratio) / max(cw, ch)
    nw, nh = max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))
    resized = cropped.resize((nw, nh), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (out_size, out_size), (0, 0, 0, 0))
    ox = (out_size - nw) // 2
    oy = (out_size - nh) // 2
    canvas.paste(resized, (ox, oy), resized)
    return canvas


def extract_rabbit_multiview(sheet_path: Path, out_dir: Path, session) -> dict[str, Path]:
    """
    Split 'Rabbit - Knight multiview reference.png' (1774x887) into clean front/right/back/left RGBA crops.
    Top row contains FRONT, RIGHT, BACK, LEFT, TOP side-by-side.
    """
    im = Image.open(sheet_path).convert("RGB")
    w, h = im.size
    # Exact horizontal bands for the 4 side views in the top strip (y: 45..535 out of 887)
    y0 = int(round(h * 0.060))
    y1 = int(round(h * 0.600))
    boxes = {
        "front": (int(round(w * 0.152)), y0, int(round(w * 0.285)), y1),
        "right": (int(round(w * 0.300)), y0, int(round(w * 0.442)), y1),
        "back":  (int(round(w * 0.454)), y0, int(round(w * 0.596)), y1),
        "left":  (int(round(w * 0.628)), y0, int(round(w * 0.770)), y1),
    }

    mv_session = new_session("isnet-general-use")
    out_paths: dict[str, Path] = {}
    for view_name, box in boxes.items():
        sub = im.crop(box)
        rgba = remove(sub, session=mv_session)
        arr = np.array(rgba)
        arr[int(arr.shape[0] * 0.975):, :, 3] = 0
        arr[arr[:, :, 3] < 24, 3] = 0
        padded = crop_and_pad_rgba(Image.fromarray(arr), out_size=1024, fill_ratio=0.84)
        out_p = out_dir / f"knight_rabbit_{view_name}.png"
        padded.save(out_p)
        out_paths[view_name] = out_p
    return out_paths


def main():
    cfg = yaml.safe_load(Path("config/pieces.yaml").read_text())
    pre_dir = Path(cfg["global"]["preprocessed_dir"])
    pre_dir.mkdir(parents=True, exist_ok=True)

    session = new_session("u2net")

    for p in cfg["pieces"]:
        pid = p["id"]
        method = p["method"]
        if method == "cad_procedural":
            continue

        if method == "hunyuan3d_mv" and "multiview_sheet" in p:
            mv_paths = extract_rabbit_multiview(Path(p["multiview_sheet"]), pre_dir, session)
            print(f"{pid}: extracted multiview -> { {k: str(v) for k, v in mv_paths.items()} }")

        src = Path(p["source_image"])
        im = Image.open(src).convert("RGB")
        rgba = remove(im, session=session)
        arr = np.array(rgba)
        arr[arr[:, :, 3] < 24, 3] = 0
        padded = crop_and_pad_rgba(Image.fromarray(arr), out_size=1024, fill_ratio=0.86)
        out_p = pre_dir / f"{pid}.png"
        padded.save(out_p)
        print(f"{pid}: saved single view -> {out_p}")


if __name__ == "__main__":
    main()
