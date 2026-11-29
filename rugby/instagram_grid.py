"""
Split a portrait image into Instagram profile-grid tiles (any ``rows`` × ``cols`` mosaic).

The profile grid shows posts as 3:4 tiles (1080×1440 px uncropped), newest first from the
top-left. A mosaic is therefore posted bottom-right first: tile files are named by posting
order, e.g. for 3 × 3 ``post-1_row3-col3.png`` … ``post-9_row1-col1.png``.

Usage::

    python -m rugby.instagram_grid pyramid.png --rows 3 --cols 3 \\
        --out-dir tiles/ --full-output pyramid-3240x4320.png --preview pyramid-preview.png
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from PIL import Image

from core.config import setup_logging

logger = logging.getLogger(__name__)

TILE_WIDTH = 1080
TILE_HEIGHT = 1440
PREVIEW_GAP_PX = 4
PREVIEW_GAP_COLOR = "#ffffff"
# Largest relative aspect error accepted before refusing to stretch the source.
ASPECT_TOLERANCE = 0.005


def grid_size_px(
    rows: int, cols: int, tile_w: int = TILE_WIDTH, tile_h: int = TILE_HEIGHT
) -> tuple[int, int]:
    """Full mosaic size in pixels (e.g. 3 × 3 → 3240×4320)."""
    return cols * tile_w, rows * tile_h


def posting_number(row: int, col: int, rows: int, cols: int) -> int:
    """1-based posting order for the tile at 1-based ``(row, col)`` (bottom-right is post 1)."""
    if not (1 <= row <= rows and 1 <= col <= cols):
        raise ValueError(f"tile ({row}, {col}) outside {rows}x{cols} grid")
    return (rows - row) * cols + (cols - col) + 1


def tile_filename(row: int, col: int, rows: int, cols: int) -> str:
    return f"post-{posting_number(row, col, rows, cols)}_row{row}-col{col}.png"


def fit_to_grid(
    image: Image.Image,
    rows: int,
    cols: int,
    tile_w: int = TILE_WIDTH,
    tile_h: int = TILE_HEIGHT,
) -> Image.Image:
    """LANCZOS-resize ``image`` to the exact mosaic size; refuses a visibly wrong aspect ratio."""
    target = grid_size_px(rows, cols, tile_w, tile_h)
    want = target[0] / target[1]
    have = image.width / image.height
    if abs(have / want - 1.0) > ASPECT_TOLERANCE:
        raise ValueError(
            f"image is {image.width}x{image.height} (aspect {have:.4f}); "
            f"a {rows}x{cols} grid needs aspect {want:.4f}"
        )
    rgb = image.convert("RGB")
    if rgb.size == target:
        return rgb
    return rgb.resize(target, Image.LANCZOS)


def split_grid(
    image: Image.Image,
    rows: int,
    cols: int,
    tile_w: int = TILE_WIDTH,
    tile_h: int = TILE_HEIGHT,
) -> dict[tuple[int, int], Image.Image]:
    """Cut an exact-size mosaic into tiles keyed by 1-based ``(row, col)``."""
    if image.size != grid_size_px(rows, cols, tile_w, tile_h):
        raise ValueError(f"expected {grid_size_px(rows, cols, tile_w, tile_h)}, got {image.size}")
    return {
        (r, c): image.crop(((c - 1) * tile_w, (r - 1) * tile_h, c * tile_w, r * tile_h))
        for r in range(1, rows + 1)
        for c in range(1, cols + 1)
    }


def assemble_preview(
    tiles: dict[tuple[int, int], Image.Image],
    rows: int,
    cols: int,
    *,
    gap: int = PREVIEW_GAP_PX,
    gap_color: str = PREVIEW_GAP_COLOR,
) -> Image.Image:
    """Re-join tiles with ``gap`` px gutters, simulating the profile grid."""
    tw, th = tiles[(1, 1)].size
    out = Image.new("RGB", (cols * tw + (cols - 1) * gap, rows * th + (rows - 1) * gap), gap_color)
    for (r, c), tile in tiles.items():
        out.paste(tile, ((c - 1) * (tw + gap), (r - 1) * (th + gap)))
    return out


def write_instagram_grid(
    source: Path,
    out_dir: Path,
    rows: int,
    cols: int,
    *,
    full_output: Path | None = None,
    preview_output: Path | None = None,
    tile_w: int = TILE_WIDTH,
    tile_h: int = TILE_HEIGHT,
) -> list[Path]:
    """Resize ``source`` to the mosaic size, write posting-order tiles (+ optional full / preview)."""
    max_pixels = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = None  # our own large pyramid renders, not untrusted uploads
    try:
        with Image.open(source) as src:
            full = fit_to_grid(src, rows, cols, tile_w, tile_h)
    finally:
        Image.MAX_IMAGE_PIXELS = max_pixels
    if full_output is not None:
        full_output.parent.mkdir(parents=True, exist_ok=True)
        full.save(full_output, format="PNG", optimize=True)
        logger.info("Wrote %s (%dx%d)", full_output, *full.size)
    tiles = split_grid(full, rows, cols, tile_w, tile_h)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for (r, c), tile in sorted(
        tiles.items(), key=lambda kv: posting_number(kv[0][0], kv[0][1], rows, cols)
    ):
        path = out_dir / tile_filename(r, c, rows, cols)
        tile.save(path, format="PNG", optimize=True)
        written.append(path)
    logger.info("Wrote %d tiles (%dx%d) to %s", len(written), tile_w, tile_h, out_dir)
    if preview_output is not None:
        preview_output.parent.mkdir(parents=True, exist_ok=True)
        preview = assemble_preview(tiles, rows, cols)
        preview.save(preview_output, format="PNG", optimize=True)
        logger.info("Wrote preview %s (%dx%d)", preview_output, *preview.size)
    return written


def main() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", type=Path, help="Portrait PNG matching the grid aspect ratio.")
    parser.add_argument("--rows", type=int, default=3)
    parser.add_argument("--cols", type=int, default=3)
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory for tile PNGs.")
    parser.add_argument("--full-output", type=Path, default=None, help="Exact-size full mosaic.")
    parser.add_argument("--preview", type=Path, default=None, help="Gapped grid preview PNG.")
    args = parser.parse_args()
    if not (1 <= args.rows <= 10 and 1 <= args.cols <= 3):
        logger.error("--rows must be 1-10 and --cols 1-3 (the profile grid is 3 wide)")
        return 1
    write_instagram_grid(
        args.source,
        args.out_dir,
        args.rows,
        args.cols,
        full_output=args.full_output,
        preview_output=args.preview,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
