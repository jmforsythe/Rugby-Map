"""Instagram 9:8 profile-grid preset: canvas sizing, seam-aware crest shifts, tile splitting."""

from __future__ import annotations

import re
from collections import defaultdict
from functools import cache

import pytest
from PIL import Image

from core.config import CURRENT_SEASON
from rugby import pyramid_image as pi
from rugby.instagram_grid import (
    assemble_preview,
    fit_to_grid,
    posting_number,
    split_grid,
    tile_filename,
)


def test_canvas_size_is_exact_9_by_8() -> None:
    w, h = pi.instagram_grid_canvas_size(4838)
    assert (w, h) == (4860, 4320)
    assert w * 8 == h * 9


def test_raster_size_and_tile_height_are_exact() -> None:
    assert pi.instagram_grid_raster_size(4860, 1.3333333) == (6480, 5760)
    t = pi._exact_raster_tile_height_css(4320, 5760)
    assert 4320 % t == 0 and (t * 5760) % 4320 == 0


def test_seam_shifts_clear_crests() -> None:
    lefts = [100.0 + k * 50.0 for k in range(10)]  # tiles 40 wide, 10 px gaps
    with pi._instagram_seam_xs_scope([265.0]):
        shifts = pi._seam_clear_column_shifts(lefts, 40.0, 0.0, 700.0)
    assert shifts is not None
    m = pi.SEAM_CREST_MARGIN_PX
    for x, s in zip(lefts, shifts, strict=True):
        assert x + s + 40.0 <= 265.0 - m or x + s >= 265.0 + m


def test_seam_shifts_are_noop_without_seams() -> None:
    assert pi._seam_clear_column_shifts([0.0, 50.0], 40.0, 0.0, 100.0) == [0.0, 0.0]


def test_seam_shifts_infeasible_without_slack() -> None:
    lefts = [k * 50.0 for k in range(4)]
    with pi._instagram_seam_xs_scope([70.0]):
        assert pi._seam_clear_column_shifts(lefts, 50.0, 0.0, 200.0) is None


def test_centre_tile_span_only_for_cells_crossing_both_seams() -> None:
    m = pi.SEAM_TILE_INSET_PX
    with pi._instagram_seam_xs_scope([1620.0, 3240.0]):
        assert pi._centre_tile_span(1300.0, 3550.0) == (1620.0 + m, 3240.0 - m)
        assert pi._centre_tile_span(1300.0, 2400.0) is None
        assert pi._centre_tile_span(1700.0, 3100.0) is None
    assert pi._centre_tile_span(1300.0, 3550.0) is None


def test_header_clamped_between_seams() -> None:
    cx = pi._clamp_centre_between_seams(2665.0, 600.0, 1620.0, 3240.0)
    assert cx - 600.0 >= 1620.0 and cx + 600.0 <= 3240.0


def test_post_order_bottom_right_first() -> None:
    assert posting_number(2, 3, 2, 3) == 1
    assert posting_number(1, 1, 2, 3) == 6


def test_split_and_preview_dimensions() -> None:
    src = Image.new("RGB", (6480, 5760), (10, 20, 30))
    grid = fit_to_grid(src, 2, 3)
    assert grid.size == (3240, 2880)
    tiles = split_grid(grid, 2, 3)
    assert len(tiles) == 6
    assert tile_filename(2, 3, 2, 3) == "post-1_row2-col3.png"
    assert tile_filename(1, 1, 2, 3) == "post-6_row1-col1.png"
    assert all(t.size == (1080, 1440) for t in tiles.values())
    assert assemble_preview(tiles, 2, 3, gap=4).size == (3248, 2884)


def test_fit_rejects_wrong_aspect() -> None:
    with pytest.raises(ValueError):
        fit_to_grid(Image.new("RGB", (4838, 4155)), 2, 3)


_FO_RE = re.compile(
    r'<foreignObject[^>]*x="([\d.]+)" y="([\d.]+)" width="([\d.]+)"[^>]*>(.*?)</foreignObject>',
    re.S,
)
_CREST_W_RE = re.compile(r'data-crest-slot="1"[^>]*width:([\d.]+)px')
_ALT_RE = re.compile(r'alt="([^"]*)"')


@cache
def _mens_render_inputs() -> tuple[list[pi.LeagueData], pi.StemParentOverrides]:
    leagues = pi.load_pyramid_leagues(CURRENT_SEASON, gender="mens")
    by_tier: dict[int, list[pi.LeagueData]] = defaultdict(list)
    for lg in leagues:
        by_tier[lg.tier_num].append(lg)
    return leagues, pi.stem_parent_overrides_load_merged(CURRENT_SEASON, by_tier)


def _crests_on_seams(svg: str, rows: int, cols: int) -> list[str]:
    w, h = map(float, re.search(r'viewBox="0 0 (\S+) (\S+)"', svg).groups())
    xs = [w * c / cols for c in range(1, cols)]
    ys = [h * r / rows for r in range(1, rows)]
    cut: list[str] = []
    for m in _FO_RE.finditer(svg):
        crest = _CREST_W_RE.search(m.group(4))
        if crest is None:
            continue
        fo_x, fo_y, fo_w = map(float, m.groups()[:3])
        size = float(crest.group(1))
        left, top = fo_x + (fo_w - size) / 2, fo_y + (fo_w - size) / 2
        if any(left < s < left + size for s in xs) or any(top < s < top + size for s in ys):
            alt = _ALT_RE.search(m.group(4))
            cut.append(f"{alt.group(1) if alt else '?'} @ ({left:.0f}, {top:.0f})")
    return cut


@pytest.mark.parametrize(
    ("kwargs", "rows", "cols"),
    [
        ({"instagram_grid": True}, 2, 3),
        ({"layout": pi.INSTAGRAM_3X3_LAYOUT}, 3, 3),
    ],
    ids=["3x2", "3x3"],
)
def test_no_crest_crosses_a_tile_seam(kwargs: dict, rows: int, cols: int) -> None:
    leagues, overrides = _mens_render_inputs()
    if not leagues:
        pytest.skip(f"no league_data for {CURRENT_SEASON}")
    svg = pi.render_pyramid_svg(
        CURRENT_SEASON,
        leagues,
        gender="mens",
        parent_overrides=overrides,
        stem_slot_strips=pi.stem_slot_strips_load(CURRENT_SEASON),
        crest_transparency_workers=1,
        **kwargs,
    )
    assert _crests_on_seams(svg, rows, cols) == []


def test_instagram_grid_rejects_grid_layout() -> None:
    with pytest.raises(ValueError):
        pi.render_pyramid_svg("2026-2027", [], instagram_grid=True, layout=pi.INSTAGRAM_3X3_LAYOUT)
