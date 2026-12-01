"""Instagram profile-grid tiling and the pyramid's grid-mode layout helpers."""

from __future__ import annotations

import pytest
from PIL import Image

from rugby import pyramid_image as pi
from rugby.instagram_grid import (
    assemble_preview,
    fit_to_grid,
    grid_size_px,
    posting_number,
    split_grid,
    tile_filename,
)


def test_posting_order_starts_bottom_right():
    assert posting_number(3, 3, 3, 3) == 1
    assert posting_number(3, 1, 3, 3) == 3
    assert posting_number(1, 1, 3, 3) == 9
    assert tile_filename(2, 3, 3, 3) == "post-4_row2-col3.png"
    assert sorted(posting_number(r, c, 2, 3) for r in (1, 2) for c in (1, 2, 3)) == list(
        range(1, 7)
    )


def test_split_and_preview_sizes():
    rows, cols = 3, 3
    img = Image.new("RGB", grid_size_px(rows, cols), "#123456")
    tiles = split_grid(img, rows, cols)
    assert len(tiles) == 9
    assert all(t.size == (1080, 1440) for t in tiles.values())
    preview = assemble_preview(tiles, rows, cols, gap=4)
    assert preview.size == (3 * 1080 + 8, 3 * 1440 + 8)
    assert preview.getpixel((1080 + 1, 10)) == (255, 255, 255)


def test_fit_to_grid_resizes_exact_and_rejects_wrong_aspect():
    big = Image.new("RGB", (6480, 8640), "#000000")
    assert fit_to_grid(big, 3, 3).size == (3240, 4320)
    with pytest.raises(ValueError):
        fit_to_grid(Image.new("RGB", (4838, 4155)), 3, 3)


def test_grid_page_height_is_three_by_four_tiles():
    assert pi._grid_page_height_px(3240, (3, 3)) == 4320
    assert pi._grid_page_height_px(3240, (2, 3)) == 2880


def test_seam_shifts_clear_3x3_seams_and_are_noop_without_grid():
    lefts = [1004.0 + i * 60.0 for i in range(5)]  # crest at 1064 straddles x=1080
    assert pi._seam_clear_column_shifts(lefts, 52.0, 800.0, 1500.0) == [0.0] * 5
    with (
        pi._canvas_width_scope(3240.0),
        pi._pyramid_layout_scope(pi.INSTAGRAM_3X3_LAYOUT),
    ):
        assert pi._tile_seams_x() == [1080.0, 2160.0]
        shifts = pi._seam_clear_column_shifts(lefts, 52.0, 800.0, 1500.0)
    assert shifts is not None
    out = [x + s for x, s in zip(lefts, shifts, strict=True)]
    m = pi.SEAM_CREST_MARGIN_PX
    for x in out:
        assert x + 52.0 <= 1080.0 - m or x >= 1080.0 + m
    assert min(out) >= 800.0 and max(out) + 52.0 <= 1500.0


def test_split_label_two_lines_balances_words():
    assert pi._split_label_two_lines("NATIONAL LEAGUE 1", 12) == ["NATIONAL", "LEAGUE 1"]
    assert pi._split_label_two_lines("COUNTIES 1", 12) == ["COUNTIES 1"]
