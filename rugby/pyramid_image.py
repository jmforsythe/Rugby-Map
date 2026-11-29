"""Generate a hierarchical pyramid image of the English rugby pyramid.

By default this renders the **men's** pyramid (tiers 1–11, with a Counties stem under
tier 6). Pass ``--womens`` for the women's pyramid (Premiership → Championship →
National Challenge, no Counties stem; bands 1–4 use feeder-aware horizontal proportions when
resolution succeeds and bands 5–6 are equal-width rows; the loader re-stamps absolute tiers 101–106 down
to visual bands 1–6 so the same triangle geometry, palette, and crest cells render
unchanged).

Outputs an SVG to ``dist/<season>/pyramid.svg`` for the men's national pyramid (or
``pyramid_womens.svg`` with ``--womens``). After ``--merit``, an **all-leagues** men's diagram
(merit leagues merged at absolute tiers, same offsets as All Leagues maps) is written to
``dist/<season>/pyramid_All_Leagues.{svg,png}``, leaving ``pyramid.svg`` as national-only. With ``--png``, Playwright rasterises full PNGs for
``pyramid`` / ``pyramid_All_Leagues`` (and ``*_Labels`` siblings); other stems get
``*.preview.png`` thumbnails only. PNG export polls ``<img>`` crest loads instead of
waiting for ``networkidle`` so slow RFU hosts do not hang the run.

Cross-tier parent links, sibling ordering, and optional ``stem_slot_strips`` all live
in ``data/rugby/tier_mappings/<season>.json``; mappings from other seasons are merged
in when a league name matches (closest season first), and newly inferred links are
written back so later runs do not repeat inference. See the section banners further
down this file for the exact JSON schema and how each entry feeds layout.

Usage::

    python -m rugby.pyramid_image
    python -m rugby.pyramid_image --season 2026-2027
    python -m rugby.pyramid_image --png
    python -m rugby.pyramid_image --transparent-white-crest-backgrounds
    python -m rugby.pyramid_image --png --png-image-timeout-ms 45000
    python -m rugby.pyramid_image --output some/path.svg --png-output some/path.png
    python -m rugby.pyramid_image --interactive-stem-orphans
    # TTY: auto-prompt when leagues lack parents (use --no-interactive-on-warnings to disable)
    python -m rugby.pyramid_image --ignore-saved-stem-parent-overrides
    python -m rugby.pyramid_image --ignore-stem-slot-strips
    python -m rugby.pyramid_image --womens
    python -m rugby.pyramid_image --womens --season 2026-2027 --png
    python -m rugby.pyramid_image --womens --interactive-stem-orphans  # TTY: bands 2–4 feeders
    python -m rugby.pyramid_image --labels-under-valid-crests --labels-under-layout-height-scale 1.22
    # 3×3 Instagram profile mosaic (exact 3:4 page), then cut into nine posting-order tiles
    python -m rugby.pyramid_image --instagram-3x3 --png --png-scale 2 --output ig.svg --png-output ig.png
    python -m rugby.instagram_grid ig.png --rows 3 --cols 3 --out-dir tiles/ --preview preview.png
"""

from __future__ import annotations

import argparse
import base64
import colorsys
import contextlib
import contextvars
import functools
import hashlib
import html
import io
import itertools
import json
import logging
import math
import re
import sys
import time
import urllib.parse
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape as xml_escape

from core import setup_logging
from core.config import CACHE_DIR, CURRENT_SEASON, DIST_DIR
from core.http import get_headers
from core.slugs import (
    PYRAMID_STEM,
    PYRAMID_STEM_ALL_LEAGUES,
    PYRAMID_STEM_WOMEN,
    pyramid_labels_stem,
    pyramid_merit_stem,
    resolve_pyramid_stem,
)
from core.slugs import stem_wants_full_png as _stem_wants_full_png
from rugby import DATA_DIR, short_season
from rugby.addresses import team_lower_xv_roman, team_name_to_club_name
from rugby.clubs import (
    load_club_addresses,
    load_club_geocodes,
    load_geocoded_league,
    load_rfu_club_coords,
    load_team_club_map,
)
from rugby.distance_lookup import haversine_km
from rugby.tiers import (
    LEAGUE_TITLE_SPONSOR_PHRASES,
    _strip_sponsor_prefix,
    extract_tier,
    get_competition_offset,
    lancashire_merit_geocoded_nonempty,
    mens_current_tier_name,
    pyramid_json_stem_supplanted_by_lancashire_county_merit,
    womens_current_tier_name,
)

logger = logging.getLogger(__name__)

# ``"mens"`` renders the men's pyramid (tiers 1–11, with a Counties stem under tier 6).
# ``"womens"`` renders the women's pyramid (Premiership → Championship → National Challenge,
# absolute tiers 101–106 in JSON, re-stamped to visual bands 1–6 by the loader).
Gender = Literal["mens", "womens"]
DEFAULT_GENDER: Gender = "mens"

# Internally, both genders use **visual** band numbers 1–6 for layout/colour lookups.
# The men's stem (tiers 7+) only exists for ``gender == "mens"``.
_PYRAMID_TIER_NUM_MIN = 1
_PYRAMID_TIER_NUM_MAX_WOMENS = 6  # women's data only goes to NC 3 (visual band 6)

STEM_PARENT_OVERRIDE_SCHEMA_VERSION = 2
# Counties 1 left-to-right column order (feeder parent in tiers 1–6). Stored top-level in
# tier_mappings JSON; legacy copies may still exist under ``men["7"]``.
TIER7_COLUMN_ORDER_JSON_KEY = "tier7_column_order"

# Counties stem overrides: ``(child tier, child league_name) -> parent league names``.
# Empty tuple = explicitly unlinked (JSON ``"-"``). One string = single parent. JSON array =
# span one cell across the horizontal union of those parents' tier-(N−1) bands.
StemParentOverrides = dict[tuple[int, str], tuple[str, ...]]

# Synthetic merit-bridge league names (diagram-only); BOM prefix avoids accidental RFU collisions.
_MERIT_CHAIN_LEAGUE_PREFIX = "\ufeffMeritChain_"
_MERIT_EMPTY_COLUMN_SPACER_PREFIX = "\ufeffMeritColSpacer_"


@dataclass(frozen=True)
class StemSlotBand:
    """One stem tier row inside a :class:`StemSlotStrip` (left-to-right league order)."""

    tier: int
    leagues: tuple[str, ...]
    weights: tuple[float, ...]


@dataclass(frozen=True)
class StemSlotStrip:
    """Horizontal bands sharing one bbox (union of leagues before layout)."""

    bands: tuple[StemSlotBand, ...]


LEAGUE_DATA_DIR = DATA_DIR / "league_data"
TIER_MAPPINGS_DIR = DATA_DIR / "tier_mappings"

_SEASON_RE = re.compile(r"^[12]\d{3}-[12]\d{3}$")
_TIER_MAPPING_FILENAME_RE = re.compile(r"^(?P<season>[12]\d{3}-[12]\d{3})\.json$")

# ---------------------------------------------------------------------------
# Layout parameters
# ---------------------------------------------------------------------------

# Total image width in user units (SVG is scalable; this just sets proportions).
# 2800px canvas widens tier-6 base / Counties stem vs the original 2400 design so lower
# leagues gain horizontal room inside the silhouette.
IMAGE_WIDTH = 3200
# Inner playable chord scales from this baseline horizontal ``weight'' (widest men's pyramid band
# is ~26 leagues; merged merit raises tier‑7 stem demand via summed subtree footprints — see
# :func:`_canvas_horizontal_weight`).
REFERENCE_HORIZONTAL_WEIGHT_CAP = 26
# Merit pages need a generous width so crest grids stay readable; multi-league rows widen
# further via :data:`MERIT_CANVAS_EXTRA_WIDTH_PER_WIDEST_LEAGUE`. The apex chord is proportional
# to canvas width --- keep this close to :data:`IMAGE_WIDTH` so tier‑1 merit rows do not pinch
# vs the men's national pyramid. Single-league trapezoids still bias interior sampling toward
# the wider lower chord (:data:`MERIT_SINGLE_LEAGUE_SAFE_Y_FRAC`).
MERIT_CANVAS_MIN_WIDTH = 3140
# Virtual league-count floor for merit canvas sizing so ``cap_w == 1`` ladders still reserve
# horizontal slack beyond the slot math alone (paired with :data:`MERIT_CANVAS_MIN_WIDTH`).
MERIT_CANVAS_HORIZONTAL_WEIGHT_FLOOR = 14
# Extra page width per league beyond the first at the widest populated merit band (narrow apex).
MERIT_CANVAS_EXTRA_WIDTH_PER_WIDEST_LEAGUE = 340
# Merit SVG export crops empty horizontal gutters: parallel tier/stats labels sit outside the
# outline; this cushion is beyond :data:`EDGE_TIER_LABEL_OUTSET_PX` +
# :data:`EDGE_TIER_STATS_OUTSET_EXTRA_PX` for rotated text extents.
MERIT_SVG_TIGHT_BOUNDS_EXTRA_LEFT = 175.0
MERIT_SVG_TIGHT_BOUNDS_EXTRA_RIGHT = 36.0
# Minimum export width after cropping (avoids degenerate viewBoxes on odd edge cases).
MERIT_SVG_EXPORT_MIN_WIDTH = 480

_canvas_width_px_cv: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "_canvas_width_px_cv", default=None
)


def _effective_canvas_width_px() -> float:
    """Active SVG/page width during :func:`render_pyramid_svg` (defaults to :data:`IMAGE_WIDTH`)."""
    w = _canvas_width_px_cv.get()
    return float(IMAGE_WIDTH if w is None else w)


_side_reserve_px_cv: contextvars.ContextVar[tuple[float, float]] = contextvars.ContextVar(
    "_side_reserve_px_cv", default=(0.0, 0.0)
)


def _effective_side_reserve_px() -> tuple[float, float]:
    """``(left, right)`` canvas width kept outside the triangle chord (tier label gutter)."""
    return _side_reserve_px_cv.get()


@contextlib.contextmanager
def _side_reserve_scope(left_px: float, right_px: float) -> Iterator[None]:
    tok = _side_reserve_px_cv.set((max(0.0, float(left_px)), max(0.0, float(right_px))))
    try:
        yield
    finally:
        _side_reserve_px_cv.reset(tok)


def _compute_canvas_width_px(
    canvas_horizontal_weight: float,
    *,
    for_merit: bool = False,
    merit_widest_band: int = 1,
) -> int:
    """Expand canvas when horizontal demand exceeds :data:`REFERENCE_HORIZONTAL_WEIGHT_CAP`.

    Demand uses league counts on pyramid tiers 1–6 and summed :func:`_stem_branch_column_weight`
    values on stem rows (tier‑7 roots and orphan subtrees), so merged merit ladders widen the
    SVG even when the widest league count barely changes.

    Merit uses a floor from :data:`MERIT_CANVAS_MIN_WIDTH` plus
    :data:`MERIT_CANVAS_EXTRA_WIDTH_PER_WIDEST_LEAGUE` for each extra league at the busiest
    band (``merit_widest_band``), then ``max(..., total)`` from slot math. Merit ``cap_w`` is
    floored at :data:`MERIT_CANVAS_HORIZONTAL_WEIGHT_FLOOR`.
    """
    cap_w = max(1.0, float(canvas_horizontal_weight))
    if for_merit:
        cap_w = max(cap_w, float(MERIT_CANVAS_HORIZONTAL_WEIGHT_FLOOR))
    inner_ref = IMAGE_WIDTH - 2 * PAGE_MARGIN_X
    slot_px = max(1, int(round(inner_ref / float(REFERENCE_HORIZONTAL_WEIGHT_CAP))))
    inner = slot_px * int(math.ceil(cap_w))
    total = PAGE_MARGIN_X * 2 + inner
    if for_merit:
        mw = max(1, int(merit_widest_band))
        merit_floor = MERIT_CANVAS_MIN_WIDTH + (mw - 1) * MERIT_CANVAS_EXTRA_WIDTH_PER_WIDEST_LEAGUE
        return max(merit_floor, total)
    return max(IMAGE_WIDTH, total)


@contextlib.contextmanager
def _canvas_width_scope(width_px: float):
    tok = _canvas_width_px_cv.set(width_px)
    try:
        yield
    finally:
        _canvas_width_px_cv.reset(tok)


# Merit diagrams shorten or extend the taper vs the fixed men's six-row triangle; inset
# geometry and outline corners use this floor *y* while rendering.
_pyramid_interior_floor_y_cv: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "_pyramid_interior_floor_y_cv", default=None
)


def _effective_pyramid_interior_floor_y() -> float:
    """Bottom *y* of the visible pyramid taper for inset math, or full tier‑6 for national diagrams."""
    v = _pyramid_interior_floor_y_cv.get()
    return float(_pyramid_bottom_y() if v is None else v)


@contextlib.contextmanager
def _pyramid_interior_floor_y_scope(floor_y: float | None):
    tok = _pyramid_interior_floor_y_cv.set(floor_y)
    try:
        yield
    finally:
        _pyramid_interior_floor_y_cv.reset(tok)


_labels_under_layout_height_scale_cv: contextvars.ContextVar[float] = contextvars.ContextVar(
    "_labels_under_layout_height_scale_cv", default=1.0
)


def _effective_labels_under_layout_height_scale() -> float:
    """Pyramid tier + Counties stem vertical multiplier (:func:`_labels_under_layout_height_scale_scope`)."""
    s = float(_labels_under_layout_height_scale_cv.get())
    if math.isnan(s):
        return 1.0
    return max(1.0, min(s, 4.0))


@contextlib.contextmanager
def _labels_under_layout_height_scale_scope(scale: float) -> Iterator[None]:
    s = float(scale)
    if not math.isfinite(s) or s < 1.0:
        s = 1.0
    s = max(1.0, min(s, 4.0))
    tok = _labels_under_layout_height_scale_cv.set(s)
    try:
        yield
    finally:
        _labels_under_layout_height_scale_cv.reset(tok)


_labels_under_caption_cell_adjustments_cv: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_labels_under_caption_cell_adjustments_cv", default=False
)


def _effective_labels_under_caption_cell_adjustments() -> bool:
    """True inside :func:`render_pyramid_svg` when ``labels_under_valid_crests`` is on."""
    return bool(_labels_under_caption_cell_adjustments_cv.get())


@contextlib.contextmanager
def _labels_under_caption_cell_adjustments_scope(active: bool) -> Iterator[None]:
    tok = _labels_under_caption_cell_adjustments_cv.set(bool(active))
    try:
        yield
    finally:
        _labels_under_caption_cell_adjustments_cv.reset(tok)


_pyramid_band_height_override_cv: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "_pyramid_band_height_override_cv", default=None
)


@contextlib.contextmanager
def _pyramid_band_height_override_scope(band_h: float | None) -> Iterator[None]:
    """Fix the nominal tier 1–6 band height (Instagram grid seam alignment)."""
    tok = _pyramid_band_height_override_cv.set(None if band_h is None else float(band_h))
    try:
        yield
    finally:
        _pyramid_band_height_override_cv.reset(tok)


_stem_row_scale_cv: contextvars.ContextVar[float] = contextvars.ContextVar(
    "_stem_row_scale_cv", default=1.0
)


@contextlib.contextmanager
def _stem_row_scale_scope(scale: float) -> Iterator[None]:
    """Stretch Counties stem rows / gaps vertically (Instagram grid fills the lower half)."""
    tok = _stem_row_scale_cv.set(max(1.0, float(scale)))
    try:
        yield
    finally:
        _stem_row_scale_cv.reset(tok)


_instagram_seam_xs_cv: contextvars.ContextVar[tuple[float, ...]] = contextvars.ContextVar(
    "_instagram_seam_xs_cv", default=()
)


@contextlib.contextmanager
def _instagram_seam_xs_scope(seam_xs: Sequence[float]) -> Iterator[None]:
    """Vertical tile seams that crest rows should keep clear of (Instagram grid only)."""
    tok = _instagram_seam_xs_cv.set(tuple(float(x) for x in seam_xs))
    try:
        yield
    finally:
        _instagram_seam_xs_cv.reset(tok)


def _seam_clear_column_shifts(
    tile_lefts: Sequence[float], tile_w: float, min_x: float, max_x: float
) -> list[float] | None:
    """Per-tile x shifts moving crest groups apart so no active seam crosses a crest tile.

    Columns split into groups at each seam (by tile centre, or one tile either side); each group
    moves rigidly by the smallest offset that clears its neighbouring seams by
    :data:`INSTAGRAM_GRID_SEAM_CREST_MARGIN_PX` while staying within ``[min_x, max_x]``. The split
    with the least total displacement wins. Returns ``None`` when no split is feasible.
    """
    n = len(tile_lefts)
    seams = sorted(_instagram_seam_xs_cv.get())
    if not seams or n == 0:
        return [0.0] * n
    centre_cuts = [sum(1 for x in tile_lefts if x + tile_w / 2 < s) for s in seams]
    best: list[float] | None = None
    best_cost = math.inf
    for deltas in itertools.product((0, -1, 1), repeat=len(seams)):
        cuts = [min(n, max(0, c + d)) for c, d in zip(centre_cuts, deltas, strict=True)]
        if any(b < a for a, b in itertools.pairwise(cuts)):
            continue
        shifts = _seam_group_shifts(tile_lefts, tile_w, min_x, max_x, seams, cuts)
        if shifts is None:
            continue
        cost = sum(abs(s) for s in shifts)
        if cost < best_cost - 1e-9:
            best, best_cost = shifts, cost
    return best


def _seam_group_shifts(
    tile_lefts: Sequence[float],
    tile_w: float,
    min_x: float,
    max_x: float,
    seams: Sequence[float],
    cuts: Sequence[int],
) -> list[float] | None:
    n = len(tile_lefts)
    shifts = [0.0] * n
    m = INSTAGRAM_GRID_SEAM_CREST_MARGIN_PX
    bounds = [0, *cuts, n]
    for g in range(len(bounds) - 1):
        a, b = bounds[g], bounds[g + 1]
        if a >= b:
            continue
        lo = min_x - tile_lefts[a]
        hi = max_x - (tile_lefts[b - 1] + tile_w)
        if g > 0:
            lo = max(lo, seams[g - 1] + m - tile_lefts[a])
        if g < len(seams):
            hi = min(hi, seams[g] - m - (tile_lefts[b - 1] + tile_w))
        if lo > hi + 1e-6:
            return None
        off = min(max(0.0, lo), hi)
        for i in range(a, b):
            shifts[i] = off
    return shifts


def _ig_grid_seam_fit_logo_size(
    n_slots: int, cols: int, logo_size: float, mid_x: float, min_x: float, max_x: float
) -> float:
    """Largest crest pitch (≤ ``logo_size``) whose rows can all be shifted clear of the seams.

    Steps down by :data:`INSTAGRAM_GRID_SEAM_SHRINK_STEP` to :data:`INSTAGRAM_GRID_SEAM_SHRINK_MIN`;
    keeps ``logo_size`` when no step works (the seam then crosses crests as in the base layout).
    """
    if not _instagram_seam_xs_cv.get() or n_slots <= 0 or logo_size <= 0:
        return logo_size
    n_steps = int(round((1.0 - INSTAGRAM_GRID_SEAM_SHRINK_MIN) / INSTAGRAM_GRID_SEAM_SHRINK_STEP))
    for i in range(n_steps + 1):
        ls = logo_size * (1.0 - i * INSTAGRAM_GRID_SEAM_SHRINK_STEP)
        pad = _crest_slot_pad_px(ls)
        grid_w = cols * ls
        x0 = max(min_x, min(mid_x - grid_w / 2, max_x - grid_w))
        rows = math.ceil(n_slots / cols)
        ok = True
        for r in range(rows):
            row_x = _grid_row_horizontal_offset_px(r, cols, n_slots, ls)
            n_row = min(cols, n_slots - r * cols)
            lefts = [x0 + row_x + k * ls + pad for k in range(n_row)]
            if _seam_clear_column_shifts(lefts, ls - 2 * pad, min_x, max_x) is None:
                ok = False
                break
        if ok:
            return ls
    return logo_size


def instagram_grid_canvas_size(natural_width_px: float) -> tuple[int, int]:
    """``(width, height)`` of the 9:8 Instagram mosaic canvas nearest ``natural_width_px``."""
    step = INSTAGRAM_GRID_WIDTH_STEP_PX
    w = max(step, int(round(float(natural_width_px) / step)) * step)
    return w, w * INSTAGRAM_GRID_H // INSTAGRAM_GRID_W


def _clamp_centre_between_seams(
    preferred_cx: float, half_width: float, left_seam: float, right_seam: float
) -> float:
    """Centre ``x`` closest to ``preferred_cx`` keeping ``±half_width`` inside the seam pair."""
    lo = left_seam + half_width + INSTAGRAM_GRID_SEAM_CLEARANCE_PX
    hi = right_seam - half_width - INSTAGRAM_GRID_SEAM_CLEARANCE_PX
    if lo > hi:
        return (left_seam + right_seam) / 2.0
    return min(max(preferred_cx, lo), hi)


# Merit local tiers > 6 share :func:`_pyramid_height_px`; row height divides by
# ``max(6, merit_max_tier)`` so the stack stays within the triangle to the tier‑6 baseline.
_merit_band_row_divisor_cv: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "_merit_band_row_divisor_cv", default=None
)


@contextlib.contextmanager
def _merit_pyramid_band_row_divisor_scope(merit_max_tier: int | None):
    tok = _merit_band_row_divisor_cv.set(merit_max_tier)
    try:
        yield
    finally:
        _merit_band_row_divisor_cv.reset(tok)


def _pyramid_band_row_divisor() -> int:
    """Band-height divisor: 6 for national/women's; ``max(6, merit_max_tier)`` when rendering merit."""
    v = _merit_band_row_divisor_cv.get()
    if v is not None:
        return max(PYRAMID_NUM_BANDS, v)
    return PYRAMID_NUM_BANDS


# Outer page margin (transparent gutter around the whole graphic).
PAGE_MARGIN_X = 60
PAGE_MARGIN_TOP = 70
PAGE_MARGIN_BOTTOM = 170
# Height of the hero header (title, season, stats line, region legend) inside the page margin.
TITLE_STRIP_HEIGHT = 330
HERO_TITLE_FONT_PX = 96.0
FOOTER_DOMAIN_FONT_PX = 40.0
# Horizontal tier captions (number chip + name + stats) sit right-aligned against the left
# silhouette; this extra canvas width on the left keeps them clear of the widest rows.
TIER_LABEL_GUTTER_PX = 470.0
TIER_LABEL_EDGE_GAP_PX = 34.0
TIER_LABEL_CHIP_PX = 100.0

# Instagram profile-grid mosaic (``--instagram-grid``): ``COLS × ROWS`` posts of 3:4 tiles, so the
# whole canvas is 9:8 and gets cut at x = W/3, 2W/3 and y = H/2.
INSTAGRAM_GRID_COLS = 3
INSTAGRAM_GRID_ROWS = 2
INSTAGRAM_TILE_W = 1080
INSTAGRAM_TILE_H = 1440
INSTAGRAM_GRID_W = INSTAGRAM_GRID_COLS * INSTAGRAM_TILE_W
INSTAGRAM_GRID_H = INSTAGRAM_GRID_ROWS * INSTAGRAM_TILE_H
# Canvas width snaps to a multiple of this so ``2 * INSTAGRAM_GRID_W / W`` is a short fraction
# (4860 px → 4/3 for a 6480 × 5760 raster) and the 9:8 height is an exact integer.
INSTAGRAM_GRID_WIDTH_STEP_PX = 540
# The horizontal seam (y = H/2) lands on the boundary below this pyramid band.
INSTAGRAM_GRID_SEAM_AFTER_TIER = 5
# Header block keeps this clearance from the top-middle tile's vertical seams.
INSTAGRAM_GRID_SEAM_CLEARANCE_PX = 100.0
# Crest tiles keep this clearance from vertical seams when the league cell has slack.
INSTAGRAM_GRID_SEAM_CREST_MARGIN_PX = 8.0
# Crest pitch may shrink in these steps (down to this fraction) to create that slack.
INSTAGRAM_GRID_SEAM_SHRINK_STEP = 0.02
INSTAGRAM_GRID_SEAM_SHRINK_MIN = 0.60
# Tiers 1–3 crests may span tiles, so they skip seam crest-shifting.
INSTAGRAM_GRID_SEAM_FREE_MAX_TIER = 3
# Clear gap either side of a seam that no Counties stem cell may enter.
INSTAGRAM_GRID_STEM_SEAM_GAP_PX = 10.0
INSTAGRAM_GRID_BAND_HEIGHT_RANGE = (300.0, 400.0)
INSTAGRAM_GRID_STEM_SCALE_MAX = 1.6
# All Leagues adds many narrow merit columns, which widens the canvas while stem rows keep their
# national height, so crowded cells pack three tiny crests across. Stretch the stem rows (letting
# narrow cells switch to two larger crests per row) until height / width reaches this ratio —
# roughly the national pyramid's proportions.
ALL_LEAGUES_TARGET_HEIGHT_RATIO = 0.86
ALL_LEAGUES_STEM_SCALE_MAX = 1.5

# Pyramid (tiers 1–6) geometry.
PYRAMID_BAND_HEIGHT = 360  # vertical extent of one tier row inside the triangle
PYRAMID_NUM_BANDS = 6
PYRAMID_HEIGHT = PYRAMID_BAND_HEIGHT * PYRAMID_NUM_BANDS

# Taper = interior width (2 vertical : 1 horizontal half‑width). Narrow canvases shorten
# the six tier bands (:func:`_pyramid_height_px`) so the logical apex stays above band 1.
PYRAMID_COMPRESS_CLEARANCE_PX = 100.0

# Stem (tiers 7–11): same chord width as the tier‑6 base; divider line below Regional 2.
COUNTIES_ROW_HEIGHT = 245
COUNTIES_TIER_GAP = 30  # vertical gap between stem tier sections
STEM_INNER_MARGIN_H = 7.0  # horizontal inset matching :func:`compute_band_layout`
STEM_BOTTOM_MARGIN_Y = 20.0
# Solid band between pyramid tier 6 and Counties stem — inset inside the triangle outline;
# fill is a midpoint of tier 6 / 7 league cell colours (``TIER_COLORS``).
# One gutter thickness ``G`` (``TIER67_SEPARATOR_GAP_PX``) above, below, and inset each side of
# the bar; bar height is ``G * TIER67_SEPARATOR_BAR_GAP_MULT``.
TIER67_SEPARATOR_GAP_PX = 10.0
TIER67_SEPARATOR_BAR_GAP_MULT = 1.0
# Midpoint (#a8c8d8 + #d4d4d4) / 2 → hue between Counties and Regional 2 fills.
TIER67_SEPARATOR_BAR_FILL = "#beced6"
TIER67_SEPARATOR_BAR_STROKE_TOP = "#8eb4c6"
TIER67_SEPARATOR_BAR_STROKE_BOTTOM = "#d2dde4"
STEM_CHILD_GAP_PX = 5.0
STEM_ORPHAN_ROW_GAP_PX = 8.0
COUNTIES_ORPHAN_ROW_HEIGHT = 176  # second league row height when orphans need a fallback band
# Margin captions for tiers 7+ (vertical stem edge); SVG rotate(deg cx cy). Legacy was 90°;
# offset +180° so labels read flipped along that axis.
COUNTIES_MARGIN_TIER_LABEL_ROTATE_DEG = 270.0


@dataclass(frozen=True)
class PyramidLayout:
    """Page proportions for one render; the defaults reproduce the standard landscape diagram.

    ``grid`` (rows, cols) marks an Instagram profile-grid mosaic: the page is exactly
    ``cols * 3 : rows * 4`` and is later cut into 3:4 tiles (:mod:`rugby.instagram_grid`).
    :func:`render_pyramid_svg` then solves ``pyramid_band_heights`` / ``counties_row_height``
    so horizontal tile seams fall between tier bands (:func:`_fit_grid_layout_vertically`).
    """

    name: str = "default"
    # Total SVG width including the label gutter; ``None`` sizes from horizontal demand.
    canvas_width: int | None = None
    grid: tuple[int, int] | None = None
    page_margin_x: float = PAGE_MARGIN_X
    page_margin_top: float = PAGE_MARGIN_TOP
    page_margin_bottom: float = PAGE_MARGIN_BOTTOM
    title_strip_height: float = TITLE_STRIP_HEIGHT
    header_style: Literal["hero", "grid"] = "hero"
    tier_label_gutter: float = TIER_LABEL_GUTTER_PX
    tier_label_edge_gap: float = TIER_LABEL_EDGE_GAP_PX
    tier_label_chip: float = TIER_LABEL_CHIP_PX
    tier_label_style: Literal["inline", "stacked"] = "inline"
    # Explicit per-band heights for tiers 1–6 (national / women's only); ``None`` = uniform.
    pyramid_band_heights: tuple[float, ...] | None = None
    # Taper slope as the top chord's fraction of the tier-6 base; ``None`` = 2:1 slant.
    taper_top_width_frac: float | None = None
    counties_row_height: float = COUNTIES_ROW_HEIGHT
    counties_orphan_row_height: float = COUNTIES_ORPHAN_ROW_HEIGHT
    counties_tier_gap: float = COUNTIES_TIER_GAP
    stem_bottom_margin: float = STEM_BOTTOM_MARGIN_Y
    footer_domain_font: float = FOOTER_DOMAIN_FONT_PX
    footer_credit_font: float = 22.0
    # Grid mode: number of pyramid tiers in the first tile row (seam after this band).
    grid_first_row_tiers: int = 3
    # Grid mode: last tier in the second tile row (6 = break between pyramid and stem, 7+ = a
    # Counties tier); ``None`` picks the stem tier giving the most balanced heights.
    grid_second_row_last_tier: int | None = None
    # Grid mode: pin each NL2 league (and its Regional 1/2 descendants) to one tile column
    # when the tier has exactly ``cols`` leagues (:func:`_nl2_third_spans`).
    nl2_tile_columns: bool = False


DEFAULT_PYRAMID_LAYOUT = PyramidLayout()

# 3 × 3 Instagram profile mosaic (nine 1080×1440 tiles). User units equal Instagram pixels
# so seams sit at x = 1080 / 2160 and y = 1440 / 2880. Band / row heights are placeholders
# re-solved per season by :func:`_fit_grid_layout_vertically`.
INSTAGRAM_3X3_LAYOUT = PyramidLayout(
    name="instagram-3x3",
    canvas_width=3240,
    grid=(3, 3),
    page_margin_x=22.0,
    page_margin_top=40.0,
    page_margin_bottom=172.0,
    title_strip_height=470.0,
    header_style="grid",
    tier_label_gutter=206.0,
    tier_label_edge_gap=16.0,
    tier_label_chip=74.0,
    tier_label_style="stacked",
    pyramid_band_heights=(310.0, 310.0, 310.0, 360.0, 360.0, 360.0),
    taper_top_width_frac=0.47,
    counties_row_height=300.0,
    counties_orphan_row_height=215.0,
    counties_tier_gap=26.0,
    stem_bottom_margin=14.0,
    footer_domain_font=58.0,
    footer_credit_font=26.0,
    nl2_tile_columns=True,
)

_pyramid_layout_cv: contextvars.ContextVar[PyramidLayout] = contextvars.ContextVar(
    "_pyramid_layout_cv", default=DEFAULT_PYRAMID_LAYOUT
)


def _layout() -> PyramidLayout:
    """Active :class:`PyramidLayout` (see :func:`_pyramid_layout_scope`)."""
    return _pyramid_layout_cv.get()


@contextlib.contextmanager
def _pyramid_layout_scope(layout: PyramidLayout) -> Iterator[None]:
    tok = _pyramid_layout_cv.set(layout)
    try:
        yield
    finally:
        _pyramid_layout_cv.reset(tok)


def _grid_seams_x() -> list[float]:
    """Vertical tile seams (canvas x) in grid mode; empty otherwise."""
    lay = _layout()
    if lay.grid is None:
        return []
    cols = lay.grid[1]
    w = _effective_canvas_width_px()
    return [w * c / cols for c in range(1, cols)]


# League cell appearance.
LEAGUE_CELL_PADDING_X = 5
LEAGUE_CELL_PADDING_Y = 4
# Thinner gutter under the crest grid when captions sit beneath crests (see :func:`_render_league_cell`).
LEAGUE_CELL_LOGO_PADDING_BOTTOM_CAPTION_UNDER = 2.0
LEAGUE_TITLE_HEIGHT = 26  # minimum title band height
LEAGUE_TITLE_FONT_MAX = 16.0
LEAGUE_TITLE_FONT_MIN = 10.0
LEAGUE_TITLE_LINE_HEIGHT_RATIO = 1.22
LEAGUE_TITLE_CHAR_WIDTH_EM = 0.52  # Latin sans-ish average em per character (wrapping heuristic)
# When a pyramid band has only one league we skip drawing its in-cell title (the margin tier
# label suffices). Still reserve ~the same vertical slice titled neighbours use so crest grids do
# not scale up purely from extra headroom.
LEAGUE_LOGO_GRID_TITLE_RESERVE_Y = float(LEAGUE_TITLE_HEIGHT) + LEAGUE_CELL_PADDING_Y + 6.0
# Women's Premiership is a lone band-1 cell with no in-cell title; less reserve yields crest scale
# closer to men's Prem without shrinking tier 2+ cells that align with titled neighbours.
LEAGUE_LOGO_GRID_TITLE_RESERVE_WOMENS_PREM = LEAGUE_CELL_PADDING_Y + 14.0
# Women's pyramid only: upper bound on crest tile edge (:func:`_womens_league_logo_cap_px`).
# Men's leagues rely on grid geometry alone so wide taper rows stay visually comparable to legacy output.
# Women's pyramid: allow larger crest tiles on lower bands (still bounded per cell height).
# Band 1 (Premiership): sized closer to men's Prem tier despite fewer squads / narrower apex cues.
_LEAGUE_LOGO_WOMENS_ABS_BY_BAND_MAX_TIER: tuple[tuple[int, float], ...] = (
    (1, 132.0),
    (2, 104.0),
    (4, 112.0),
    (6, 122.0),
)
_LEAGUE_LOGO_WOMENS_CELL_FRAC_BY_BAND_MAX_TIER: tuple[tuple[int, float], ...] = (
    (1, 0.48),
    (2, 0.40),
    (4, 0.43),
    (6, 0.46),
)
LEAGUE_LOGO_PADDING = 3
# Optional caption below valid crest URLs (see ``labels_under_valid_crests`` in :func:`_render_league_cell`).
LEAGUE_LOGO_UNDER_CAPTION_GAP_PX = 2.5
LEAGUE_LOGO_UNDER_CAPTION_LINE_RATIO = 1.15
# Vertical space budgeted inside each crest slot when planning the grid (:func:`_labels_under_logo_layout`,
# :func:`_logo_grid_vertical_layout_height`). Caption HTML still uses ``overflow:visible``—long names may
# extend beyond this without shrinking logos as aggressively as reserving three full lines.
LEAGUE_LOGO_UNDER_CAPTION_RESERVED_LINES = 2
# When ``labels_under_valid_crests`` is on, shrink the vertical budget passed to :func:`_best_grid`
# so typical caption rows avoid clipping (:func:`_logo_grid_vertical_layout_height`).
# Also scale overall pyramid tier height + Counties stem row heights (:func:`_pyramid_height_px`,
# Counties constants below) via :func:`_labels_under_layout_height_scale_scope` for extra headroom.
# (trapezoid) cells, so logos don't crowd or get clipped by the pyramid silhouette.
LEAGUE_LABELS_UNDER_VERTICAL_HEIGHT_SCALE = 1.15

# Pyramid band height ``bh`` vs playable league ``cell_h`` trims (half each above/below the cell).
_PYRAMID_BAND_CELL_VERTICAL_TRIM_DEFAULT = 16.0
_PYRAMID_BAND_CELL_VERTICAL_TRIM_CAPTION_UNDER = 10.0
# Stem Counties / orphan rectangles: nominal row minus this for ``cell_h`` / orphan inner height.
_STEM_BLOC_CELL_VERTICAL_TRIM_DEFAULT = 14.0
_STEM_BLOC_CELL_VERTICAL_TRIM_CAPTION_UNDER = 10.0
LEAGUE_SLANT_GAP = 14
# Merit single-league trapezoids widen toward the band bottom; sample the interior chord
# most of the way down so crest grids use almost the full trap width (mid-band was too tight
# on the sides; band bottom can clip tall rows — ``0.78`` is the compromise).
MERIT_SINGLE_LEAGUE_SAFE_Y_FRAC = 0.78
MERIT_LEAGUE_SLANT_GAP = 9.0
LEAGUE_CELL_STROKE_MENS = "#22324b"

# Per-tier styling (background tint, title text colour): one continuous ramp from a deep navy
# apex through blues and teal down to sage at the base of the Counties stem.
TIER_COLORS: dict[int, tuple[str, str]] = {
    1: ("#1c3772", "#ffffff"),
    2: ("#1f4a8f", "#ffffff"),
    3: ("#215ea6", "#ffffff"),
    4: ("#2472b4", "#ffffff"),
    5: ("#2886b9", "#ffffff"),
    6: ("#2b98b5", "#ffffff"),
    7: ("#33a6a8", "#0f2a2c"),
    8: ("#47b098", "#0f2a24"),
    9: ("#64b98b", "#10291c"),
    10: ("#85c286", "#14291a"),
    11: ("#a3c98d", "#18291a"),
}

# RFU area accents (Regional 1 down): the league title band is filled with the area colour and the
# cell body takes a light tint of it, plus a header legend. National League 2 sits under the
# national competition (``1605``) so it carries no area. Okabe–Ito derived so the four hues stay
# separable under common colour-vision deficiencies and against the tier ramp.
REGION_ACCENT_MIN_TIER = 5
#: Accent strip height for cells drawn without a league title.
REGION_ACCENT_STRIP_PX = 6.0
REGION_ACCENT_COLORS: dict[str, str] = {
    "North": "#c56ba0",
    "Midlands": "#e69f00",
    "South West": "#009e73",
    "London & SE": "#d55e00",
}
#: Share of the area accent blended into each cell body; the saturated pyramid bands go muddy
#: faster than the pale Counties stem, so they take less.
REGION_CELL_BODY_TINT_PYRAMID = 0.07
REGION_CELL_BODY_TINT_STEM = 0.14
REGION_TITLE_TEXT_DARK = "#14181f"
REGION_TITLE_TEXT_LIGHT = "#ffffff"
#: RFU ``competition=`` id on ``league_url`` -> :data:`REGION_ACCENT_COLORS` key. Regional
#: organising competitions (``rugby.scrape._PYRAMID_COMPETITIONS``) plus the merit competitions
#: merged into ``pyramid_All_Leagues`` (``rugby.scrape._MERIT_COMPETITIONS``).
REGION_AREA_BY_COMPETITION: dict[str, str] = {
    "1699": "South West",
    "1597": "Midlands",
    "1623": "North",
    "261": "London & SE",
    "183": "North",  # IMPACT Rugby North West
    "230": "North",  # Lancashire
    "180": "North",  # Yorkshire
    "1600": "Midlands",  # Midlands Reserve Team Leagues
    "252": "Midlands",  # Leicestershire
    "100": "Midlands",  # East Midlands
    "1636": "Midlands",  # Nottinghamshire
    "1770": "South West",  # GRFU District Leagues
    "77": "South West",  # Devon Merit Tables
    "49": "South West",  # CANDY League
    "202": "London & SE",  # Hampshire
    "2330": "London & SE",  # Hampshire Counties 5/6
    "1694": "London & SE",  # Essex
    "1729": "London & SE",  # Surrey
    "206": "London & SE",  # Sussex
    "104": "London & SE",  # Eastern Counties
    "1596": "London & SE",  # Middlesex
    "1681": "London & SE",  # Kent
    "209": "London & SE",  # Hertfordshire & Middlesex
}

# Merged merit cells in region mode keep the RFU area colour on the title band and take their
# competition's colour as a border. The border sits between the navy page and the green cell body,
# so colours are bright (to read on navy) with a dark inner keyline (to separate from the body).
# No greens, nothing close to the competition's own area header, and competitions sharing an area
# get clearly different hues. Keyed by the merit geocode folder name.
MERIT_COMPETITION_COLORS: dict[str, str] = {
    # London & SE
    "Eastern_Counties": "#e055c8",
    "Essex": "#22c3e6",
    "Hampshire": "#9b6bff",
    "Middlesex": "#ffffff",
    "Herts_Middlesex": "#c9b6ff",
    "Rural_Kent": "#ffd23f",
    "Surrey": "#3d7bff",
    "Sussex": "#ff9ec7",
    # Midlands
    "East_Midlands": "#5aa9ff",
    "Leicestershire": "#b06bff",
    "Nottinghamshire": "#7ff0e0",
    "Midlands_Reserve": "#ff6fa8",
    # North
    "NOWIRUL": "#fff06a",
    "Lancashire": "#4fd1ff",
    # South West
    "GRFU_District": "#6b8cff",
    "CANDY": "#d98cff",
    "Devon": "#ffc94d",
}
#: Legend order for merit competitions (by their RFU area, roughly the stem's left → right).
_MERIT_LEGEND_AREA_ORDER = ("South West", "Midlands", "North", "London & SE")
#: Body tint for merit cells; stronger than the area tint so the competition colour carries.
MERIT_CELL_BODY_TINT_PYRAMID = 0.22
MERIT_CELL_BODY_TINT_STEM = 0.32

# Merged merit cells in region mode also get a solid inner border in the competition colour
# plus a pill straddling the bottom edge.
MERIT_REGION_MARKER_STROKE = "#1b2638"
MERIT_REGION_MARKER_STROKE_WIDTH = 4.0
MERIT_REGION_KEYLINE_WIDTH = 1.5
MERIT_REGION_TAG_TEXT = "MERIT"
MERIT_REGION_TAG_FONT_PX = 12.0
MERIT_REGION_TAG_H_PX = 18.0
MERIT_REGION_TAG_W_PX = 56.0
MERIT_REGION_TAG_TEXT_FILL = "#ffffff"


_region_mode_cv: contextvars.ContextVar[set[tuple[int, str]] | None] = contextvars.ContextVar(
    "_region_mode_cv", default=None
)


@contextlib.contextmanager
def _region_mode_scope(active: bool) -> Iterator[None]:
    """Enable area accents (men's national / All Leagues); holds already-logged misses."""
    tok = _region_mode_cv.set(set() if active else None)
    try:
        yield
    finally:
        _region_mode_cv.reset(tok)


def _region_mode_active() -> bool:
    return _region_mode_cv.get() is not None


def league_rfu_region(league: LeagueData) -> str | None:
    """RFU area (key of :data:`REGION_ACCENT_COLORS`) from the league's competition id."""
    return REGION_AREA_BY_COMPETITION.get(_league_rfu_competition_id(league))


# Men's pyramid_All_Leagues.svg: merit rows (merged from geocode merit/) use this fill vs tier blues/greys.
MERIT_MERGED_LEAGUE_CELL_BG_MENS = "#e8893a"
MERIT_MERGED_LEAGUE_CELL_TITLE_MENS = "#1f140a"

# ``pyramid_All_Leagues``: map merit geocode folder → lowercase substring(s) matched against RFU Counties
# league titles / geographic tails so apex merit rows nest under the correct stem league.
_MERGED_MERIT_COUNTIES_PARENT_SUBSTRINGS: dict[str, tuple[str, ...]] = {
    "CANDY": ("wales", "welsh"),
    "Devon": ("devon",),
    "East_Midlands": ("midlands east", "midlands west"),
    "Eastern_Counties": ("eastern counties",),
    "Essex": ("essex",),
    "GRFU_District": ("gloucester", "bristol", "district"),
    "Hampshire": ("hampshire",),
    "Herts_Middlesex": ("herts", "middx"),
    "Leicestershire": ("midlands east", "south north"),
    "Lancashire": ("lancashire", "cheshire"),
    "Middlesex": ("middx", "middlesex"),
    "NOWIRUL": ("lancashire", "cheshire"),
    "Rural_Kent": ("kent",),
    "Surrey": ("surrey",),
    "Sussex": ("sussex",),
}


def _hex_to_rgb_norm(hex_color: str) -> tuple[float, float, float]:
    raw = hex_color.strip().lstrip("#")
    r = int(raw[0:2], 16) / 255.0
    g = int(raw[2:4], 16) / 255.0
    b = int(raw[4:6], 16) / 255.0
    return (r, g, b)


def _hex_relative_luminance(hex_color: str) -> float:
    """WCAG relative luminance for sRGB hex ``#rrggbb`` (0 = black, 1 = white)."""
    r, g, b = _hex_to_rgb_norm(hex_color)

    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    rl, gl, bl = lin(r), lin(g), lin(b)
    return 0.2126 * rl + 0.7152 * gl + 0.0722 * bl


def _rgb_norm_to_hex(r: float, g: float, b: float) -> str:
    ri = int(round(max(0.0, min(1.0, r)) * 255))
    gi = int(round(max(0.0, min(1.0, g)) * 255))
    bi = int(round(max(0.0, min(1.0, b)) * 255))
    return f"#{ri:02x}{gi:02x}{bi:02x}"


def _mix_hex_colors(hex_a: str, hex_b: str, t: float) -> str:
    """Linear sRGB mix: ``(1 - t) * hex_a + t * hex_b`` (``t`` in 0–1)."""
    t_clamped = max(0.0, min(1.0, t))
    ar, ag, ab = _hex_to_rgb_norm(hex_a)
    br, bg, bb = _hex_to_rgb_norm(hex_b)
    u = 1.0 - t_clamped
    return _rgb_norm_to_hex(
        u * ar + t_clamped * br, u * ag + t_clamped * bg, u * ab + t_clamped * bb
    )


def _watermark_fill_for_page_bg(page_bg: str) -> str:
    """Subtle watermark tint derived from the page background colour."""
    return _mix_hex_colors(page_bg, "#ffffff", WATERMARK_PAGE_BG_WHITE_MIX)


def _mens_hex_to_womens_hsv_shifted(mens_hex: str, hue_shift: float) -> str:
    """Same HSV saturation and value as ``mens_hex``; hue rotated by ``hue_shift`` (0–1 turns)."""
    r, g, b = _hex_to_rgb_norm(mens_hex)
    h, s, v = colorsys.rgb_to_hsv(r, g, b)
    h_new = (h + hue_shift) % 1.0
    r2, g2, b2 = colorsys.hsv_to_rgb(h_new, s, v)
    return _rgb_norm_to_hex(r2, g2, b2)


def _build_womens_pyramid_tier_colors_from_mens(hue_shift: float) -> dict[int, tuple[str, str]]:
    """Bands 1–6: men's tier fills hue-shifted in HSV; same title colours per band as men's."""
    out: dict[int, tuple[str, str]] = {}
    for tier_num in range(1, 7):
        mens_bg, mens_fg = TIER_COLORS[tier_num]
        out[tier_num] = (_mens_hex_to_womens_hsv_shifted(mens_bg, hue_shift), mens_fg)
    return out


# Hue rotation from men's blues toward yellow; S and V match ``TIER_COLORS`` per tier.
WOMENS_HSV_HUE_SHIFT = 0.55
WOMENS_TIER_COLORS = _build_womens_pyramid_tier_colors_from_mens(WOMENS_HSV_HUE_SHIFT)

# Brand typography: Oswald (condensed, athletic) for titles/tier labels/league
# names; Barlow for everything else (crest captions, stat lines). Loaded via
# Google Fonts inside the SVG itself (see ``_font_import_style_svg``) so both
# raw SVG viewing and Playwright rasterisation render identically.
FONT_HEADING = "'Oswald', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif"
FONT_BODY = "'Barlow', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif"

# Background colour for the surrounding page.
PAGE_BG = "#0e1726"
PAGE_BG_WOMENS = _mens_hex_to_womens_hsv_shifted(PAGE_BG, WOMENS_HSV_HUE_SHIFT)
TITLE_TEXT = "#f4f4f4"
SUBTITLE_FILL_MENS = "#aab8d8"
SUBTITLE_FILL_WOMENS = _mens_hex_to_womens_hsv_shifted(SUBTITLE_FILL_MENS, WOMENS_HSV_HUE_SHIFT)
# Page watermark (title strip): domain text tinted slightly lighter than ``page_bg``.
WATERMARK_DOMAIN = "rugbyunionmap.uk"
WATERMARK_FONT_SIZE = 24.0
WATERMARK_PAGE_BG_WHITE_MIX = 0.14
TIER_LABEL_TEXT = "#dde6f0"
TIER_MARGIN_LABEL_TEXT_WOMENS = _mens_hex_to_womens_hsv_shifted(
    TIER_LABEL_TEXT, WOMENS_HSV_HUE_SHIFT
)
TRIANGLE_STROKE = "#ffffff"
TRIANGLE_STROKE_WIDTH = 2.5
TRIANGLE_STROKE_OPACITY = 0.55
TRIANGLE_GLOW_COLOR = "#7fc8ff"
PYRAMID_INTERIOR_INSET_PX = TRIANGLE_STROKE_WIDTH / 2 + 6.5
# Tier names sit parallel to the left pyramid boundary on the **exterior** (dark margin),
# this many px away from that edge along the perpendicular, measured outward from play.
EDGE_TIER_LABEL_OUTSET_PX = 26.0
# Second margin line (league/team counts) sits further out than the tier name.
EDGE_TIER_STATS_OUTSET_EXTRA_PX = 30.0
# Stem tiers (7+) use ``rotate_deg=270°``; the same perpendicular step reads tighter visually,
# so counts sit a bit farther out than on the tapered pyramid bands.
EDGE_TIER_STATS_OUTSET_EXTRA_STEM_PX = 42.0
TIER_STATS_LABEL_TEXT = "#b4c2d6"
TIER_STATS_LABEL_TEXT_WOMENS = _mens_hex_to_womens_hsv_shifted(
    TIER_STATS_LABEL_TEXT, WOMENS_HSV_HUE_SHIFT
)

LEAGUE_CELL_STROKE_WOMENS = _mens_hex_to_womens_hsv_shifted(
    LEAGUE_CELL_STROKE_MENS, WOMENS_HSV_HUE_SHIFT
)


def _tier_band_colors(tier_num: int, gender: Gender) -> tuple[str, str]:
    """League cell ``(background, title text)`` for one pyramid/stem tier."""
    table = WOMENS_TIER_COLORS if gender == "womens" else TIER_COLORS
    if tier_num in table:
        return table[tier_num]
    return table[max(table)] if tier_num > max(table) else table[min(table)]


def _league_cell_tier_colors(
    league: LeagueData,
    tier_num: int,
    gender: Gender,
    *,
    mens_merge_merit_leagues: bool = False,
) -> tuple[str, str]:
    """Per-cell colours: orange tint for merit rows in the merged men's All Leagues diagram only.

    With region accents active the orange would read as an area colour, so merit rows that have an
    area keep tier colours and are marked by a dashed border + ``MERIT`` pill instead.
    """
    if (
        mens_merge_merit_leagues
        and gender == "mens"
        and league.merit_geocoded_competition is not None
        and _merit_competition_accent_fill(league) is None
        and _league_region_accent_fill(league) is None
    ):
        return MERIT_MERGED_LEAGUE_CELL_BG_MENS, MERIT_MERGED_LEAGUE_CELL_TITLE_MENS
    return _tier_band_colors(tier_num, gender)


# ---------------------------------------------------------------------------
# Domain types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TeamLogo:
    """One squad member; ``image_url`` is None when missing or not usable."""

    name: str
    image_url: str | None


@dataclass
class LeagueData:
    """A single league with its tier and teams (crest optional per team)."""

    tier_num: int
    tier_name: str
    league_name: str
    teams: list[TeamLogo]
    team_count: int
    #: Geocoded merit folder name when this row was merged into ``pyramid_All_Leagues``; ``None`` for RFU pyramid files.
    merit_geocoded_competition: str | None = None
    #: Merit competition **local** tier from RFU filenames (1-based within that competition). Used for parent matching when
    #: ``tier_num`` is re-stamped to a visible band or to an absolute pyramid tier.
    merit_local_tier: int | None = None
    #: Synthetic row bridging skipped merit tiers so layout aligns under distant JSON parents (diagram only).
    merit_chain_placeholder: bool = False
    #: Diagram-only spacer filling a parent column when no real (or bridge) league maps there (sparse rows).
    merit_column_spacer: bool = False
    #: RFU league page URL (``competition=`` encodes regional organising competition below NL2).
    league_url: str | None = None


@dataclass
class PositionedLeague:
    """A league after layout has been computed."""

    data: LeagueData
    x: float  # left edge
    y: float  # top edge
    width: float
    height: float


@dataclass
class StemTreeNode:
    """Counties stem layout: subtree of leagues sharing geographical ancestry."""

    league: LeagueData
    children: list[StemTreeNode] = field(default_factory=list)
    layout_x: float = 0.0
    layout_w: float = 0.0
    # Multi-parent override: after partitioning, widen this node to the horizontal union of
    # these tier-(N−1) parents (one visual cell, not duplicated).
    layout_span_union_parent_names: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# RFU crest URL validation
# ---------------------------------------------------------------------------

_RFU_IMAGE_HOST = "images.englandrugby.com"


def _valid_image_url(url: object) -> bool:
    """True if ``url`` looks like a usable remote crest URL for SVG embedding."""
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u.startswith("https://"):
        return False
    try:
        host = u.split("/")[2].lower()
    except IndexError:
        return False
    return host == _RFU_IMAGE_HOST.lower()


# ---------------------------------------------------------------------------
# Optional crest preprocessing: flood white background from top-left corners
# ---------------------------------------------------------------------------

CREST_WHITE_BG_CACHE_SUBDIR = "crest_white_corner_bg_v1"
# Top-left 2×2 pixels must reach this lightness (each channel ≥ 255 − thresh).
CREST_CORNER_WHITE_CHANNEL_THRESH = 28
# Pillow :func:`~PIL.ImageDraw.floodfill` ``thresh`` — max channel delta from pixel (0,0).
CREST_FLOODFILL_MATCH_THRESH = 36


def _rfu_crest_get_bytes(url: str, *, timeout: float = 30.0) -> bytes:
    """HTTPS GET for RFU-hosted crest images only (:func:`_valid_image_url`)."""
    if not _valid_image_url(url):
        raise ValueError("refusing fetch: URL is not a trusted RFU crest host")
    req = Request(url, headers=get_headers())
    with urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _crest_white_corner_cache_path(url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return CACHE_DIR / CREST_WHITE_BG_CACHE_SUBDIR / f"{digest}.png"


def _crest_top_left_2x2_near_white_rgba(im: object, *, channel_thresh: int) -> bool:
    from PIL import Image

    if not isinstance(im, Image.Image):
        return False
    w, h = im.size
    if w < 2 or h < 2:
        return False
    min_rgb = max(0, 255 - int(channel_thresh))
    min_alpha = 200
    for xy in ((0, 0), (1, 0), (0, 1), (1, 1)):
        px = im.getpixel(xy)
        if not isinstance(px, tuple) or len(px) < 3:
            return False
        r, g, b = px[0], px[1], px[2]
        if not (r >= min_rgb and g >= min_rgb and b >= min_rgb):
            return False
        if len(px) >= 4 and px[3] < min_alpha:
            return False
    return True


def _crest_flood_corner_white_transparent_png(png_bytes: bytes) -> bytes | None:
    """If top-left 2×2 reads as white, replace the pixel (0,0) colour-connected region with transparency."""
    from PIL import Image, ImageDraw

    im = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    if not _crest_top_left_2x2_near_white_rgba(
        im, channel_thresh=CREST_CORNER_WHITE_CHANNEL_THRESH
    ):
        return None
    ImageDraw.floodfill(
        im,
        (0, 0),
        (0, 0, 0, 0),
        thresh=int(CREST_FLOODFILL_MATCH_THRESH),
    )
    out = io.BytesIO()
    im.save(out, format="PNG")
    return out.getvalue()


def build_crest_white_corner_transparent_href_map(
    leagues: list[LeagueData],
    *,
    max_workers: int = 12,
) -> dict[str, str]:
    """Return ``original RFU URL -> data:image/png base64 URI`` where the white-corner heuristic applied.

    Unchanged URLs are omitted — callers fall back to the remote ``https`` URL.

    Pillow (``requirements-dev.txt``) must be installed. Results are cached under
    :data:`~core.config.CACHE_DIR` / ``CREST_WHITE_BG_CACHE_SUBDIR``.
    """
    uniq = sorted({tm.image_url for lg in leagues for tm in lg.teams if tm.image_url})
    if not uniq:
        return {}
    try:
        import PIL  # noqa: F401
    except ImportError:
        logger.warning(
            "Skipping white-corner crest transparency: install Pillow "
            "(e.g. pip install -r requirements-dev.txt)."
        )
        return {}

    def worker(url: str) -> tuple[str, str | None]:
        cp = _crest_white_corner_cache_path(url)
        try:
            if cp.is_file():
                png_out = cp.read_bytes()
            else:
                raw = _rfu_crest_get_bytes(url)
                png_out_opt = _crest_flood_corner_white_transparent_png(raw)
                if png_out_opt is None:
                    return url, None
                png_out = png_out_opt
                cp.parent.mkdir(parents=True, exist_ok=True)
                cp.write_bytes(png_out)
            uri = "data:image/png;base64," + base64.standard_b64encode(png_out).decode("ascii")
            return url, uri
        except (OSError, ValueError, HTTPError, URLError, TimeoutError) as exc:
            logger.debug("crest white-bg pass skipped for %s: %s", url, exc)
            return url, None

    result: dict[str, str] = {}
    mw = max(1, min(int(max_workers), 32))
    with ThreadPoolExecutor(max_workers=mw) as pool:
        for url, mapped in pool.map(worker, uniq):
            if mapped is not None:
                result[url] = mapped

    logger.info(
        "White-corner crest transparency: inlined %d of %d unique crest URLs (cache %s).",
        len(result),
        len(uniq),
        CACHE_DIR / CREST_WHITE_BG_CACHE_SUBDIR,
    )
    return result


# ---------------------------------------------------------------------------
# League name normalisation, identity keys, and display helpers
# ---------------------------------------------------------------------------
#
# Stem matching strips RFU sponsor prefixes (same list as in tier filenames), removes
# ``Tribute Ale``, normalises ``/`` and ``&``, and falls back to prefix comparison with
# tier digits stripped so renamed subdivisions still nest. Identity-tail keys peel the
# canonical tier label off the front so that e.g. ``Counties 3 Hampshire`` reliably
# matches ``Counties 2 Hampshire`` across seasons; trailing division digits / words
# (``1``, ``One``, …) are removed before comparing tails.

# RFU Counties / Regional naming includes this sponsor slab in API league titles.
TRIBUTE_ALE_PATTERN = re.compile(r"\s*Tribute Ale\s*", re.IGNORECASE)
# Standalone ``Tribute`` (without ``Ale``) appears in some Regional league API titles.
TRIBUTE_WORD_PATTERN = re.compile(r"\s+Tribute\b\s*", re.IGNORECASE)


def _normalize_league_title_apostrophe(s: str) -> str:
    return s.replace("\u2019", "'").replace("\u2018", "'")


def _strip_league_title_sponsor_phrases_anywhere(title: str) -> str:
    """Remove :data:`~rugby.tiers.LEAGUE_TITLE_SPONSOR_PHRASES` wherever they appear as words."""
    normalized = _normalize_league_title_apostrophe(title.strip())
    if not normalized:
        return normalized
    out = normalized
    for _ in range(4):
        prev = out
        for phrase in LEAGUE_TITLE_SPONSOR_PHRASES:
            words = phrase.split()
            if not words:
                continue
            core = r"\s+".join(re.escape(w) for w in words)
            out = re.sub(rf"(?i)\b{core}\b", " ", out)
        out = " ".join(out.split())
        if out == prev:
            break
    return out


def _east_midlands_pyramid_league_title_normalize(league_name: str) -> str:
    """Normalize East Midlands merit titles without stripping sponsor wording.

    Pyramid labels keep Bombardier/Eagle IPA/etc. as part of the league identity; only
    legacy ``x`` scrape markers and obsolete ``RFUW`` prefixes are removed (same as the
    leading cleanup in :func:`_strip_league_title_sponsors`).
    """
    s = league_name.strip()
    if not s:
        return s
    while len(s) >= 2 and s.startswith("x"):
        s = s[1:].lstrip()
    if not s:
        return s
    while s.startswith("RFUW "):
        s = s[len("RFUW ") :].lstrip()
    if not s:
        return s
    return _normalize_league_title_apostrophe(" ".join(s.split()))


def _strip_league_title_sponsors(league_name: str) -> str:
    """Strip known RFU sponsor slabs from league titles.

    Removes a leading historical RFU ``x`` marker (same convention as ``x`` filenames in
    :mod:`rugby.tiers`), drops the obsolete women's ``RFUW`` brand prefix (RFU Women — the
    governing-body acronym used in pre-2012 league names; the body itself was merged into the
    RFU, so the label is just legacy noise on the pyramid), then applies ``Tribute Ale``
    removal, then standalone ``Tribute``, then leading tokens from
    :func:`rugby.tiers._strip_sponsor_prefix` on an underscore-normalised form so filename
    sponsor lists match API ``league_name`` strings (e.g. ``Cotton Traders Counties …``).

    Finally removes each phrase in :data:`rugby.tiers.LEAGUE_TITLE_SPONSOR_PHRASES` wherever it
    appears as a whole word (longest phrases first), so mid-title slabs such as
    ``Greene King`` / ``Greene King IPA`` are dropped for diagram labels.
    """
    s = league_name.strip()
    if not s:
        return s
    while len(s) >= 2 and s.startswith("x"):
        s = s[1:].lstrip()
    if not s:
        return s
    while s.startswith("RFUW "):
        s = s[len("RFUW ") :].lstrip()
    if not s:
        return s
    s = TRIBUTE_ALE_PATTERN.sub(" ", s)
    s = TRIBUTE_WORD_PATTERN.sub(" ", s)
    compact = re.sub(r"\s+", "_", s)
    while True:
        stripped = _strip_sponsor_prefix(compact)
        if stripped == compact:
            break
        compact = stripped
    spaced = compact.replace("_", " ")
    spaced = " ".join(spaced.split())
    return _strip_league_title_sponsor_phrases_anywhere(spaced)


_TRAILING_SPACE_DIGITS_RE = re.compile(r"\s+\d+$")
# Longest tokens first so e.g. ``fourteen`` wins over ``four``.
_TRAILING_DIVISION_NUMBER_WORDS: tuple[str, ...] = (
    "seventeen",
    "eighteen",
    "nineteen",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "eleven",
    "twelve",
    "twenty",
    "eight",
    "three",
    "seven",
    "zero",
    "five",
    "four",
    "nine",
    "one",
    "six",
    "ten",
    "two",
)
_TRAILING_SPACE_NUMBER_WORD_RE = re.compile(
    r"\s+(?:" + "|".join(re.escape(w) for w in _TRAILING_DIVISION_NUMBER_WORDS) + r")\s*$",
    re.IGNORECASE,
)
# Whole-token removal (longest tokens first so ``fourteen`` beats ``four``).
_STEM_NUMBER_WORD_BOUNDARY_RE = re.compile(
    r"\b(?:"
    + "|".join(re.escape(w) for w in sorted(_TRAILING_DIVISION_NUMBER_WORDS, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)


def _strip_trailing_numeric_suffix(s: str) -> str:
    """Remove trailing `` … <digits>`` or `` … <English number word>`` segments.

    Examples: ``North 1`` → ``North``; ``North One`` → ``North``; ``London 3 South East 2``
    → strips only the final division marker.

    Digits must be preceded by whitespace so tier labels like ``Regional 2`` stay intact when
    passed whole. Number words are matched as a final whitespace-delimited token only.

    Applied to geographic tails after the canonical tier prefix is removed in
    :func:`league_short_display_name`.
    """
    t = s.rstrip()
    if not t:
        return s
    original = t
    while True:
        new = _TRAILING_SPACE_DIGITS_RE.sub("", t).rstrip()
        new = _TRAILING_SPACE_NUMBER_WORD_RE.sub("", new).rstrip()
        if not new:
            return original
        if new == t:
            break
        t = new
    return t


_MENS_NATIONAL_LEAGUE_GEO_RE = re.compile(
    r"(?i)^National\s+League\s+(?:One|Two|Three|1|2|3)\s+(.+)$"
)


def _mens_short_after_national_league_division(league_name: str) -> str | None:
    """``National League …`` + geography → short region title (e.g. NL3 North → ``North``)."""
    m = _MENS_NATIONAL_LEAGUE_GEO_RE.match(league_name.strip())
    if not m:
        return None
    tail = m.group(1).strip()
    if not tail:
        return None
    out = _strip_trailing_numeric_suffix(tail)
    return out if out else tail


def _feeder_match_key(league_name: str) -> str:
    """Normalised league name for NL2 → Regional feeder lookups (sponsors stripped)."""
    return _strip_league_title_sponsors(league_name).strip().casefold()


def _stem_parent_relaxed_match_key(league_name: str) -> str:
    """Normalise league titles for Counties stem parent lookup.

    Strips sponsors via :func:`_strip_league_title_sponsors` (same token list as tier
    filenames / ``rugby.tiers._strip_sponsor_prefix``), folds ``/`` and ``&`` to
    whitespace, removes **all** digit runs and English number-word tokens (``zero`` …
    ``twenty``, longest-token-safe boundaries), then collapses whitespace.
    """
    s = _strip_league_title_sponsors(league_name).strip().casefold()
    s = s.replace("&", " ")
    s = re.sub(r"[/]", " ", s)
    s = " ".join(s.split())
    if not s:
        return ""
    while True:
        prev = s
        s = re.sub(r"\d+", "", s)
        s = _STEM_NUMBER_WORD_BOUNDARY_RE.sub(" ", s)
        s = " ".join(s.split())
        if s == prev:
            break
    return s


def _stem_identity_tail_key(league_name: str, tier_num: int, season: str) -> str:
    """Geographic tail after the canonical tier label; trailing division markers stripped then digits removed."""
    stripped = _strip_league_title_sponsors(league_name).strip()
    tier_label = mens_current_tier_name(tier_num, season)
    prefix = tier_label + " "
    stripped_cf = stripped.casefold()
    if stripped_cf.startswith(prefix.casefold()):
        tail = stripped[len(tier_label) + 1 :].strip()
    elif stripped_cf.startswith(tier_label.casefold()):
        tail = stripped[len(tier_label) :].strip().lstrip()
    else:
        tail = stripped
    tail = _strip_trailing_numeric_suffix(tail)
    tail_norm = tail.casefold().replace("&", " and ")
    tail_norm = re.sub(r"[/]", " ", tail_norm)
    tail_norm = re.sub(r"\d+", "", tail_norm)
    return " ".join(tail_norm.split())


def _season_start_year(season_label: str) -> int:
    return int(season_label.split("-", maxsplit=1)[0])


def _label_text_ignore_whitespace(s: str) -> str:
    """Case-folded, whitespace-stripped form for comparing merit band labels."""
    return "".join(s.split()).casefold()


def _longest_common_string_prefix(strings: Sequence[str]) -> str:
    """Character-longest prefix common to every non-empty string in ``strings``."""
    if not strings:
        return ""
    first = strings[0]
    for other in strings[1:]:
        n = min(len(first), len(other))
        i = 0
        while i < n and first[i] == other[i]:
            i += 1
        first = first[:i]
        if not first:
            return ""
    return first


_MIN_MERIT_MARGIN_LCP_CHARS = 3


def _merit_band_normalize_league_title_for_margin(league: LeagueData) -> str:
    """Sponsor-stripped (or East Midlands–specific) title for margin LCP."""
    if league.merit_geocoded_competition == "East_Midlands":
        return _east_midlands_pyramid_league_title_normalize(league.league_name).strip()
    return _strip_league_title_sponsors(league.league_name).strip()


def _merit_band_margin_primary_label(
    leagues_by_tier: dict[int, list[LeagueData]],
    visible_tier: int,
    _season: str,
    gender: Gender,
    *,
    merit_competition: str | None = None,
) -> str | None:
    """Merit left margin: longest prefix shared by every league title in this band.

    Normalization matches cell-title cleanup: global sponsor strip, except East Midlands
    which keeps sponsor league identity via :func:`_east_midlands_pyramid_league_title_normalize`.

    When the shared prefix is shorter than :data:`_MIN_MERIT_MARGIN_LCP_CHARS`, returns
    ``None`` so the margin falls back to :func:`pyramid_band_tier_label`.

    When the shared prefix equals the merit competition display name (whitespace ignored),
    returns ``None`` — the competition name alone is not a useful tier label.
    """
    if gender == "womens":
        return None
    row = [
        lg
        for lg in leagues_by_tier.get(visible_tier, [])
        if not getattr(lg, "merit_chain_placeholder", False)
        and not getattr(lg, "merit_column_spacer", False)
    ]
    if not row:
        return None
    norms = [_merit_band_normalize_league_title_for_margin(lg) for lg in row]
    if any(not n for n in norms):
        return None
    lcp = _longest_common_string_prefix(norms).rstrip()
    if len(lcp) < _MIN_MERIT_MARGIN_LCP_CHARS:
        return None
    if merit_competition:
        comp_display = merit_competition.replace("_", " ").strip()
        if _label_text_ignore_whitespace(lcp) == _label_text_ignore_whitespace(comp_display):
            return None
    return lcp


def _strip_merit_league_title_tier_prefix(title: str, merit_tier_label: str) -> str:
    """Drop a leading merit band label from ``title`` when it duplicates the margin tier name.

    RFU titles usually start with ``"{Competition} {local_n} …"`` (matching ``tier_name``), but some
    files omit the tier digit — ``"{Competition} Greene King …"`` while the margin still says
    ``"{Competition} {n}"``. In that case strip the competition name prefix once.

    East Midlands (and similar) sometimes use ``"… 2 - Northants"``; stripping the numeric tier
    can leave a leading hyphen — :func:`_strip_diagram_title_leading_hyphen` removes that.
    """
    label = merit_tier_label.strip()
    if not label:
        return _strip_diagram_title_leading_hyphen(title)
    t = title.strip()
    m = re.match(rf"(?i){re.escape(label)}\s+(?P<rest>.+)", t)
    if m:
        return _strip_diagram_title_leading_hyphen(m.group("rest"))
    mnum = re.match(r"^(?P<base>.+)\s+(?P<num>\d+)\s*$", label)
    if not mnum:
        return _strip_diagram_title_leading_hyphen(t)
    base, num = mnum.group("base").strip(), mnum.group("num")
    m2 = re.match(rf"(?i){re.escape(base)}\s+{re.escape(num)}\s+(?P<rest>.+)", t)
    if m2:
        return _strip_diagram_title_leading_hyphen(m2.group("rest"))
    if re.fullmatch(rf"(?i){re.escape(base)}\s+{re.escape(num)}\s*", t):
        return t
    m3 = re.match(rf"(?i){re.escape(base)}\s+(?P<rest>.+)", t)
    if m3:
        return _strip_diagram_title_leading_hyphen(m3.group("rest"))
    return _strip_diagram_title_leading_hyphen(t)


def _strip_diagram_title_leading_hyphen(s: str) -> str:
    """Strip leading hyphen/dash characters and whitespace (RFU ``tier - geo`` naming leftovers)."""
    t = s.strip()
    return re.sub(r"^[\s\u2013\u2014\u2212\-]+", "", t).strip()


def league_short_display_name(
    league_name: str,
    tier_num: int,
    season: str,
    *,
    gender: Gender = DEFAULT_GENDER,
    merit_geocoded_competition: str | None = None,
    prefix_merit_competition_if_absent: bool = False,
    strip_merit_tier_display_prefix: bool = False,
    merit_tier_display_label: str | None = None,
) -> str:
    """Strip sponsor prefixes and pyramid tier redundancy for diagram titles.

    Examples (men's): ``National League Three North`` → ``North``;
    ``National League 3 North`` → ``North``;
    ``Regional 2 Anglia`` → ``Anglia``;
    ``Regional 1 Tribute Ale South West`` → ``Regional 1 South West`` → ``South West``;
    ``Counties 1 Hampshire`` → ``Hampshire``.

    Examples (women's): ``Women's Championship North 1`` → ``North``;
    ``Women's NC 1 South East (South)`` → ``South East (South)``;
    ``Women's Premiership`` → ``Premiership``.

    Trailing division markers (space + digits at end, or a trailing English number word such
    as ``One`` / ``Two``) are stripped from the title **after** removing the redundant tier
    prefix — not from strings that are exactly the tier label.

    Men's ``National League [1–3] …`` titles are shortened using only the geographic tail
    (before the canonical ``Regional`` / ``Counties`` prefix rules apply).

    When ``prefix_merit_competition_if_absent`` is set with ``merit_geocoded_competition``,
    the competition label (folder name with underscores → spaces) is prepended as
    ``"<Competition>: <tail>"`` only if it is not already present as a substring of the
    sponsor-stripped name (case-insensitive). Used on ``pyramid_All_Leagues`` merit cells.

    When ``strip_merit_tier_display_prefix`` is set with ``merit_tier_display_label`` (per-league
    merit ``tier_name``, matching the standalone merit margin), that label plus a space is removed
    from the title before other men's shortening. Used only on per-competition merit pyramids,
    not on national or All Leagues diagrams.

    East Midlands merit (``merit_geocoded_competition == "East_Midlands"``): sponsor wording in
    ``league_name`` is kept for diagram titles; only legacy ``x`` / ``RFUW`` prefixes are cleaned.
    """
    if gender == "womens":
        return _womens_league_short_display_name(league_name, tier_num)
    sponsor_stripped = (
        _east_midlands_pyramid_league_title_normalize(league_name)
        if merit_geocoded_competition == "East_Midlands"
        else _strip_league_title_sponsors(league_name)
    )
    stripped = sponsor_stripped
    if (
        strip_merit_tier_display_prefix
        and merit_tier_display_label
        and merit_tier_display_label.strip()
    ):
        stripped = _strip_merit_league_title_tier_prefix(stripped, merit_tier_display_label)
    nl_geo = _mens_short_after_national_league_division(stripped)
    # Per-competition merit pyramids pass **visual** band 1..K as ``tier_num``; that must not be
    # interpreted as a national pyramid tier. Otherwise band 2 sets the label to "Championship"
    # and mangles NOWIRUL (and similar) titles that contain that word — e.g. "… Championship League"
    # becomes the nonsense tail "League".
    if strip_merit_tier_display_prefix:
        out = stripped if nl_geo is None else nl_geo
    elif nl_geo is not None:
        out = nl_geo
    else:
        tier_label = mens_current_tier_name(tier_num, season)
        if stripped == tier_label:
            out = stripped
        else:
            prefix = tier_label + " "
            if stripped.startswith(prefix):
                tail = stripped[len(prefix) :].strip() or stripped
                out = _strip_trailing_numeric_suffix(tail) or tail
            else:
                out = stripped

    if (
        prefix_merit_competition_if_absent
        and merit_geocoded_competition
        and merit_geocoded_competition.strip()
    ):
        comp_disp = merit_geocoded_competition.replace("_", " ").strip()
        if comp_disp.casefold() not in sponsor_stripped.casefold():
            return f"{comp_disp}: {out}"
    return out


# Women's league names use ``Women's NC <N>`` shorthand on disk even though the human tier
# label is ``National Challenge <N>``. Strip the on-disk prefix per visual band number.
_WOMENS_LEAGUE_PREFIXES_BY_VISIBLE_TIER: dict[int, tuple[str, ...]] = {
    1: ("Women's Premiership",),
    2: ("Women's Championship",),
    3: ("Women's Championship",),
    4: ("Women's NC 1",),
    5: ("Women's NC 2",),
    6: ("Women's NC 3",),
}


def _womens_league_short_display_name(league_name: str, visible_tier: int) -> str:
    """Strip ``Women's <tier shorthand>`` prefixes for women's pyramid cell titles."""
    name = _strip_league_title_sponsors(league_name).strip()
    for prefix in _WOMENS_LEAGUE_PREFIXES_BY_VISIBLE_TIER.get(visible_tier, ()):
        if name == prefix:
            return name
        full = prefix + " "
        if name.startswith(full):
            tail = name[len(full) :].strip() or name
            out = _strip_trailing_numeric_suffix(tail)
            return out or tail
    if name.startswith("Women's "):
        tail = name[len("Women's ") :].strip() or name
        out = _strip_trailing_numeric_suffix(tail)
        return out or tail
    out = _strip_trailing_numeric_suffix(name)
    return out or name


# Local merit tier spelled out after ``Division`` (Eastern Counties, etc.).
_MERIT_DIVISION_CARDINAL_WORD: dict[int, str] = {
    1: "One",
    2: "Two",
    3: "Three",
    4: "Four",
    5: "Five",
    6: "Six",
    7: "Seven",
    8: "Eight",
    9: "Nine",
    10: "Ten",
    11: "Eleven",
    12: "Twelve",
}


def _merit_division_geo_tail(stripped_title: str, local_tier: int) -> str | None:
    """Subdivision tail after ``Division Two`` / ``Division 2`` (word or digit tier).

    Returns ``None`` when this naming pattern does not apply. Matches Eastern Counties
    style titles where :func:`_merit_geo_tail` cannot see ``"<comp> N …"``.
    """
    n = stripped_title.strip()
    word = _MERIT_DIVISION_CARDINAL_WORD.get(local_tier)
    digits = str(local_tier)
    tier_union = rf"(?:{re.escape(word)}|{re.escape(digits)})" if word else re.escape(digits)
    m = re.search(rf"(?i)\bDivision\s+{tier_union}\b\s*(?P<tail>.*)$", n)
    if not m:
        return None
    return m.group("tail").strip()


_RE_MERIT_TAIL_DIGIT_ONLY_TIER = re.compile(r"^(.+)\s+(\d+)\s*$")


def _merit_stem_if_digit_suffixed_tier(league_name: str, local_tier: int) -> str | None:
    """Stem before a trailing tier integer when that integer matches ``local_tier``.

    Matches ``… Bristol & District 2`` vs ``… Bristol & District 1`` (GRFU District, etc.);
    skips names whose last token is non-numeric so ``CANDY 2 North`` continues to use
    geo-tail logic.
    """
    n = _strip_league_title_sponsors(league_name).strip()
    m = _RE_MERIT_TAIL_DIGIT_ONLY_TIER.match(n)
    if not m:
        return None
    suffix = int(m.group(2))
    if suffix != int(local_tier):
        return None
    stem = m.group(1).strip()
    return stem if stem else None


def _stem_league_core_suffix(league: LeagueData, season: str) -> str:
    """Text after the canonical tier title (e.g. ``Counties 2``) for stem matching."""
    n = _strip_league_title_sponsors(league.league_name).strip()
    prefix = mens_current_tier_name(league.tier_num, season) + " "
    if n.startswith(prefix):
        return n[len(prefix) :].strip() or n
    return n


def _merit_geo_tail(league_name: str, local_tier: int, competition: str) -> str | None:
    """Geographic / subdivision tail after competition name + ``local_tier``.

    Primary pattern: titles like ``"CANDY 2 North"`` or ``"East Midlands 3 Foo"`` —
    display competition (underscores→spaces), a space, the local merit tier integer,
    optional tail.

    Fallback: ``… Division Two North`` vs ``Division One North`` (Eastern Counties,
    Cheshire, etc.), using :func:`_merit_division_geo_tail`.

    Returns ``""`` when the apex has no subdivisions beyond the tier slug; ``None``
    only when neither pattern applies (non-standard naming).
    """
    comp_disp = competition.replace("_", " ")
    n = _strip_league_title_sponsors(league_name).strip()
    pattern = rf"^{re.escape(comp_disp)}\s+{int(local_tier)}\s*(.*?)\s*$"
    match = re.match(pattern, n, flags=re.IGNORECASE)
    if match:
        return match.group(1).strip()
    div = _merit_division_geo_tail(n, local_tier)
    return div


def _merit_local_tier_for_naming(league: LeagueData) -> int:
    """Local merit tier for geo/naming heuristics (visible band / absolute tier alone is wrong)."""
    return league.merit_local_tier if league.merit_local_tier is not None else league.tier_num


# Canonical lower-case cardinal / inter-cardinal tails for merit subdivision matching.
_MERIT_COMPASS_DIRECTION_PHRASES: tuple[str, ...] = (
    "north east",
    "north west",
    "south east",
    "south west",
    # Single-word compass points last so compound tails beat single tokens.
    "north",
    "south",
    "east",
    "west",
)
_MERIT_COMPASS_DIRECTION_PHRASES_DESC: tuple[str, ...] = tuple(
    sorted(_MERIT_COMPASS_DIRECTION_PHRASES, key=len, reverse=True)
)


def _merit_normalize_direction_tail(fragment: str) -> str:
    """Lower-case collapsed tail for cardinal comparison (digits / number-words stripped)."""
    raw = fragment.strip().casefold().replace("-", " ")
    raw = _strip_trailing_numeric_suffix(raw).strip()
    raw = " ".join(raw.split())
    return raw


def _merit_tail_contains_direction_phrase_casefold(norm_tail: str, phrase_lc: str) -> bool:
    """True iff ``phrase_lc`` occurs in ``norm_tail`` as a consecutive word run."""
    if not phrase_lc or not norm_tail:
        return False
    parts = phrase_lc.split()
    core = r"\s+".join(re.escape(t) for t in parts)
    return re.search(rf"(?i)\b{core}\b", norm_tail) is not None


def _merit_clear_cardinal_in_geo_tail(child_tail_opt: str | None) -> str | None:
    """If merit geo tail denotes a single unambiguous compass direction, return canonical phrase.

    Used when :func:`_merit_geo_tail` failed to tie child to exactly one parent: we still nest
    under a tier-above league whose geographic tail **is exactly** that direction
    (e.g. child's tail ``North Premier`` vs parent ``County 2 North`` → ``north``). The
    direction may be an unambiguous prefix or suffix of the child's tail.

    Requires that no second direction phrase appears in the non-direction remainder so we avoid
    false positives on tails like ``North East Mid`` or ``Southern North``.
    """
    if child_tail_opt is None:
        return None
    n = _merit_normalize_direction_tail(child_tail_opt)
    if not n:
        return None

    for phrase in _MERIT_COMPASS_DIRECTION_PHRASES_DESC:
        if n == phrase:
            return phrase
        if len(n) > len(phrase) and n.startswith(phrase + " "):
            rem = n[len(phrase) + 1 :].strip()
            if any(
                _merit_tail_contains_direction_phrase_casefold(rem, p)
                for p in _MERIT_COMPASS_DIRECTION_PHRASES
            ):
                continue
            return phrase
        if not (
            n.endswith(phrase) and (len(n) == len(phrase) or n[len(n) - len(phrase) - 1].isspace())
        ):
            continue
        rem = n[: len(n) - len(phrase)].rstrip()
        if any(
            _merit_tail_contains_direction_phrase_casefold(rem, p)
            for p in _MERIT_COMPASS_DIRECTION_PHRASES
        ):
            continue
        return phrase

    return None


def _merit_matching_direction_parents(
    parents: list[LeagueData],
    competition: str,
    canon_direction: str,
) -> list[LeagueData]:
    """Parents whose merit geo tail normalises exactly to ``canon_direction``."""
    matched: list[LeagueData] = []
    for p in parents:
        pt_opt = _merit_geo_tail(p.league_name, _merit_local_tier_for_naming(p), competition)
        if pt_opt is None:
            continue
        if _merit_normalize_direction_tail(pt_opt) != canon_direction:
            continue
        matched.append(p)
    return matched


def _merit_counties_hint_matches(hint: str, blob: str) -> bool:
    """True when ``hint`` appears as a whole token in ``blob`` (not e.g. ``essex`` ⊂ ``middlesex``)."""
    if not hint or not blob:
        return False
    return re.search(rf"(?<![a-z]){re.escape(hint)}(?![a-z])", blob) is not None


def _merit_same_competition_parents(
    child: LeagueData,
    parents: list[LeagueData],
    competition: str,
) -> list[LeagueData]:
    """Parents from the same merit geocode folder as ``child`` when identifiable."""
    comp = child.merit_geocoded_competition or competition
    if not comp:
        return list(parents)
    scoped = [p for p in parents if p.merit_geocoded_competition == comp]
    return scoped if scoped else list(parents)


def _find_merit_parent_league(
    child: LeagueData,
    parents: list[LeagueData],
    competition: str,
) -> LeagueData | None:
    """Choose parent at tier-*N−1* for merit naming (competition + tier + geography).

    Mirrors the intent of Counties stem prefix nesting: same geographic subdivisions nest
    (``CANDY 3 South`` → ``CANDY 2 South``); ``Division Two North`` nests under ``Division One
    North``; digit-suffix stems (``… District 2`` → ``… District 1``); and a subdivided row
    nests under an apex league with no tail (``CANDY 2 North`` → ``CANDY 1``). Falls back to
    the longest sponsor-stripped literal parent prefix when ambiguous cases still share a
    substring.
    """
    if not parents:
        return None
    parents_u = sorted(
        _merit_same_competition_parents(child, parents, competition), key=lambda lg: lg.league_name
    )
    if len(parents_u) == 1:
        return parents_u[0]

    child_loc = _merit_local_tier_for_naming(child)

    child_tail = _merit_geo_tail(child.league_name, child_loc, competition)

    exact_tail: list[LeagueData] = []
    for p in parents_u:
        pt = _merit_geo_tail(p.league_name, _merit_local_tier_for_naming(p), competition)
        if pt is None:
            continue
        if child_tail is not None and pt == child_tail:
            exact_tail.append(p)

    if len(exact_tail) == 1:
        return exact_tail[0]
    if len(exact_tail) > 1:
        return max(
            exact_tail,
            key=lambda lg: len(_strip_league_title_sponsors(lg.league_name)),
        )

    cardinal = _merit_clear_cardinal_in_geo_tail(child_tail)
    if cardinal is not None:
        dir_parents = _merit_matching_direction_parents(parents_u, competition, cardinal)
        if len(dir_parents) == 1:
            return dir_parents[0]

    if child_tail:
        apex: list[LeagueData] = []
        for p in parents_u:
            pt = _merit_geo_tail(p.league_name, _merit_local_tier_for_naming(p), competition)
            if pt == "":
                apex.append(p)
        if len(apex) == 1:
            return apex[0]

    stem = _merit_stem_if_digit_suffixed_tier(child.league_name, child_loc)
    if stem is not None:
        stem_matches = [
            p
            for p in parents_u
            if _merit_stem_if_digit_suffixed_tier(p.league_name, _merit_local_tier_for_naming(p))
            == stem
        ]
        if len(stem_matches) == 1:
            return stem_matches[0]

    cn = _strip_league_title_sponsors(child.league_name).strip()
    literals: list[LeagueData] = []
    for p in parents_u:
        pn = _strip_league_title_sponsors(p.league_name).strip()
        if pn and cn.startswith(pn):
            literals.append(p)
    if literals:
        return max(literals, key=lambda lg: len(_strip_league_title_sponsors(lg.league_name)))

    return None


def merit_apply_parent_heuristics_local(
    leagues_by_local_tier: dict[int, list[LeagueData]],
    competition: str,
    overrides: StemParentOverrides,
    season: str,
) -> int:
    """Fill deterministic ``overrides[(local_tier, child)]`` using intra-merit and apex rules.

    The shallowest local tier attaches to men's pyramid tier
    :func:`merit_pyramid_absolute_parent_tier`; deeper rows use :func:`_find_merit_parent_league`.
    Existing keys are never overwritten. Returns the count of newly added tuples.
    """
    tiers_sorted = sorted(leagues_by_local_tier.keys())
    if not tiers_sorted:
        return 0
    apex_local = tiers_sorted[0]

    mens_by = _load_mens_pyramid_leagues_by_tier(season)

    n_added = 0
    pyramid_parents = mens_by.get(
        merit_pyramid_absolute_parent_tier(competition, apex_local, season), ()
    )
    if pyramid_parents:
        for lg in sorted(leagues_by_local_tier.get(apex_local, ()), key=lambda x: x.league_name):
            key = (apex_local, lg.league_name)
            if key in overrides:
                continue
            found_p = _merit_infer_pyramid_parent_for_apex(
                lg, list(pyramid_parents), competition, season, apex_local
            )
            if found_p is None:
                continue
            overrides[key] = (found_p.league_name,)
            n_added += 1
            logger.info(
                "Merit %s apex: inferred national parent for %r (local tier %d) "
                "→ men's %r (tier %d)",
                competition,
                lg.league_name,
                apex_local,
                found_p.league_name,
                found_p.tier_num,
            )

    if len(tiers_sorted) < 2:
        return n_added

    min_tier = apex_local
    for tier in tiers_sorted:
        if tier <= min_tier:
            continue
        parents_ld = leagues_by_local_tier.get(tier - 1, [])
        parents_list = list(parents_ld)
        if not parents_list:
            continue
        for lg in leagues_by_local_tier.get(tier, ()):
            key = (tier, lg.league_name)
            if key in overrides:
                continue
            found = _find_merit_parent_league(lg, parents_list, competition)
            if found is None:
                continue
            overrides[key] = (found.league_name,)
            n_added += 1
            logger.info(
                "Merit %s: inferred parent for %r tier %d → %r tier %d",
                competition,
                lg.league_name,
                lg.tier_num,
                found.league_name,
                found.tier_num,
            )
    return n_added


def _find_stem_parent_league(
    child: LeagueData,
    parents: list[LeagueData],
    season: str,
) -> LeagueData | None:
    """Prefer the longest tier‑(N−1) ``league_name`` that is a prefix of ``child``; failing
    that, longest core‑suffix prefix (stripped ``Counties N`` tier titles vs child) — RFU naming
    for ``Counties 2 Hampshire`` → ``Counties 3 Hampshire``.

    Sponsor slabs are stripped first (same tokens as tier filenames). If literals fail,
    prefix checks repeat under :func:`_stem_parent_relaxed_match_key` (sponsors removed; all
    digits and English number words stripped; whitespace normalised) so renames and
    divisions still nest — e.g. ``Durham/Northumberland Two`` under ``Durham/Northumberland One``.
    """
    cn = _strip_league_title_sponsors(child.league_name).strip()

    literals: list[LeagueData] = []
    for p in parents:
        pn = _strip_league_title_sponsors(p.league_name).strip()
        if pn and cn.startswith(pn):
            literals.append(p)
    if literals:
        return max(literals, key=lambda lg: len(_strip_league_title_sponsors(lg.league_name)))

    cn_rx = _stem_parent_relaxed_match_key(child.league_name)
    literals_rx: list[LeagueData] = []
    if cn_rx:
        for p in parents:
            pn_rx = _stem_parent_relaxed_match_key(p.league_name)
            if pn_rx and cn_rx.startswith(pn_rx):
                literals_rx.append(p)
    if literals_rx:
        return max(literals_rx, key=lambda lg: len(_stem_parent_relaxed_match_key(lg.league_name)))

    cc = _stem_league_core_suffix(child, season)
    tails: list[LeagueData] = []
    for p in parents:
        core = _stem_league_core_suffix(p, season)
        if core and cc.startswith(core):
            tails.append(p)
    if tails:
        return max(tails, key=lambda lg: len(_stem_league_core_suffix(lg, season)))

    cc_rx = _stem_parent_relaxed_match_key(cc)
    tails_rx: list[LeagueData] = []
    if cc_rx:
        for p in parents:
            core = _stem_league_core_suffix(p, season)
            core_rx = _stem_parent_relaxed_match_key(core)
            if core_rx and cc_rx.startswith(core_rx):
                tails_rx.append(p)
    if tails_rx:
        return max(
            tails_rx,
            key=lambda lg: len(
                _stem_parent_relaxed_match_key(_stem_league_core_suffix(lg, season))
            ),
        )

    return None


def _match_parent_override_label(
    parents: list[LeagueData],
    want_raw: str,
    ptier: int,
    season: str,
    child_league_name: str,
    *,
    log_miss: bool = True,
    child_merit_competition: str | None = None,
) -> LeagueData | None:
    """Resolve one override parent string against tier-(``ptier``) ``parents``."""
    want = _strip_league_title_sponsors(want_raw).strip().casefold()
    if not want:
        return None
    exact = [
        p for p in parents if _strip_league_title_sponsors(p.league_name).strip().casefold() == want
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        if child_merit_competition:
            scoped = [p for p in exact if p.merit_geocoded_competition == child_merit_competition]
            if len(scoped) == 1:
                return scoped[0]
        if log_miss:
            logger.warning(
                "Ambiguous stem parent override %r for %r (tier %d); skipping entry.",
                want_raw,
                child_league_name,
                ptier,
            )
        return None
    tail_key = _stem_identity_tail_key(want_raw, ptier, season)
    fuzzy = [
        p for p in parents if _stem_identity_tail_key(p.league_name, ptier, season) == tail_key
    ]
    if len(fuzzy) == 1:
        return fuzzy[0]
    if log_miss:
        logger.warning(
            "Stem parent override %r for %r does not match any tier-%d league; ignoring.",
            want_raw,
            child_league_name,
            ptier,
        )
    return None


def _merit_ancestor_candidate_pool(
    leagues_by_tier: dict[int, list[LeagueData]],
    child: LeagueData,
) -> list[LeagueData]:
    """Same-geocode-merit leagues strictly below ``child`` within this diagram slice.

    Counties stem merit rows use absolute tiers ``>= 7`` so ancestors live in ``7 … child-1``.
    Standalone merit pyramids use visible bands ``1 … K``; ancestors live in ``1 … child-1``.

    Used when RFU data skips a rung but tier_mappings tie a child to a grandparent-style feeder.
    Chain placeholders (:attr:`LeagueData.merit_chain_placeholder`) are excluded — only real RFU leagues
    anchor overrides.
    """
    comp = child.merit_geocoded_competition
    if comp is None:
        return []
    ct = child.tier_num
    lo = 7 if ct >= 7 else 0
    out: list[LeagueData] = []
    for t in range(lo, ct):
        for lg in leagues_by_tier.get(t, ()):
            if lg.merit_geocoded_competition != comp:
                continue
            if getattr(lg, "merit_chain_placeholder", False):
                continue
            out.append(lg)
    return out


def _match_parent_override_in_merit_ancestor_pool(
    pool: list[LeagueData],
    want_raw: str,
    season: str,
    child_tier_num: int,
    *,
    child_merit_competition: str | None = None,
) -> LeagueData | None:
    """Match override label to any same-competition ancestor; prefer the closest tier below the child."""
    want_cf = _strip_league_title_sponsors(want_raw).strip().casefold()
    if not want_cf:
        return None
    elig = [p for p in pool if p.tier_num < child_tier_num]
    exact = [
        p for p in elig if _strip_league_title_sponsors(p.league_name).strip().casefold() == want_cf
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        if child_merit_competition:
            scoped = [p for p in exact if p.merit_geocoded_competition == child_merit_competition]
            if scoped:
                return max(scoped, key=lambda p: p.tier_num)
        return max(exact, key=lambda p: p.tier_num)

    fuzzy: list[LeagueData] = []
    for p in elig:
        tk_w = _stem_identity_tail_key(want_raw, p.tier_num, season)
        tk_p = _stem_identity_tail_key(p.league_name, p.tier_num, season)
        if tk_w == tk_p:
            fuzzy.append(p)
    if len(fuzzy) == 1:
        return fuzzy[0]
    if len(fuzzy) > 1:
        return max(fuzzy, key=lambda p: p.tier_num)
    return None


def _merged_merit_counties_parent_hints(competition: str) -> tuple[str, ...]:
    """Lowercase substring hints for RFU Counties titles feeding ``competition``."""
    if competition in _MERGED_MERIT_COUNTIES_PARENT_SUBSTRINGS:
        return _MERGED_MERIT_COUNTIES_PARENT_SUBSTRINGS[competition]
    noise = frozenset({"merit", "table", "reserve"})
    parts = competition.replace("_", " ").split()
    out: list[str] = []
    for p in parts:
        cf = p.casefold()
        if len(cf) <= 2 or cf in noise:
            continue
        out.append(cf)
    return tuple(out)


def _find_merged_merit_counties_anchor_parent(
    child: LeagueData,
    parents: list[LeagueData],
    season: str,
) -> LeagueData | None:
    """Attach apex merit rows under the RFU Counties league for their region (merged diagram)."""
    comp = child.merit_geocoded_competition
    if comp is None or not parents:
        return None
    hints = _merged_merit_counties_parent_hints(comp)
    if not hints:
        return None

    nationals = [p for p in parents if p.merit_geocoded_competition is None]
    pool = nationals if nationals else list(parents)

    scored: list[tuple[int, LeagueData]] = []
    for p in pool:
        stripped = _strip_league_title_sponsors(p.league_name).strip().casefold()
        core = _stem_league_core_suffix(p, season).casefold()
        blob = f"{stripped} {core}"
        hits = sum(1 for h in hints if _merit_counties_hint_matches(h, blob))
        if hits <= 0:
            continue
        scored.append((hits, p))

    if not scored:
        return None
    scored.sort(key=lambda hp: (-hp[0], len(hp[1].league_name)))
    top_hits = scored[0][0]
    tied = [lg for h, lg in scored if h == top_hits]
    if len(tied) == 1:
        return tied[0]
    return min(tied, key=lambda lg: len(lg.league_name))


def _national_stem_ancestor_candidate_pool(
    leagues_by_tier: dict[int, list[LeagueData]],
    child: LeagueData,
) -> list[LeagueData]:
    """National (non-merit) leagues on tiers 7 .. child-1 for skip-a-level stem links."""
    if child.tier_num < 8:
        return []
    out: list[LeagueData] = []
    for t in range(7, child.tier_num):
        for lg in leagues_by_tier.get(t, ()):
            if lg.merit_geocoded_competition is not None:
                continue
            if getattr(lg, "merit_chain_placeholder", False):
                continue
            out.append(lg)
    return out


def _match_parent_override_in_ancestor_pool(
    pool: list[LeagueData],
    want_raw: str,
    season: str,
    child_tier_num: int,
) -> LeagueData | None:
    """Match a parent label against any ancestor league below *child_tier_num*."""
    return _match_parent_override_in_merit_ancestor_pool(
        pool,
        want_raw,
        season,
        child_tier_num,
        child_merit_competition=None,
    )


def _parent_override_specs_for_child(
    child: LeagueData,
    season: str,
    parent_overrides: StemParentOverrides,
    *,
    merit_competition: str | None = None,
) -> tuple[str, ...] | None:
    """JSON parent label(s) for ``child``, preferring per-merit sections when keys collide.

    ``stem_parent_overrides_merge_merit_sections_for_absolute_tiers`` keys only
    ``(absolute_tier, child_name)``, so e.g. Essex and Middlesex both named ``Division 1``
    at tier 10 share one merged entry — use the competition's own JSON row instead.
    """
    comp = child.merit_geocoded_competition or merit_competition
    cloc = child.merit_local_tier
    if comp is not None and cloc is not None:
        payload = _stem_parent_override_read_payload(season)
        if payload is not None:
            local_flat = merit_parent_overrides_from_payload(payload, comp)
            if local_flat is not None:
                local_specs = local_flat.get((cloc, child.league_name))
                if local_specs is not None:
                    return local_specs
    return parent_overrides.get((child.tier_num, child.league_name))


def _resolve_stem_parents(
    child: LeagueData,
    parents: list[LeagueData],
    season: str,
    parent_overrides: StemParentOverrides | None,
    *,
    merit_competition: str | None = None,
    leagues_by_tier: dict[int, list[LeagueData]] | None = None,
) -> list[LeagueData]:
    """Heuristic parents unless ``parent_overrides`` fixes ``(tier, child) -> parent names``."""
    ovs = parent_overrides or {}
    specs = _parent_override_specs_for_child(
        child, season, ovs, merit_competition=merit_competition
    )
    if specs is not None:
        if not specs:
            return []
        ptier = child.tier_num - 1
        matched: list[LeagueData] = []
        seen_pk: set[tuple[int, str]] = set()
        use_merit_pool = (
            child.merit_geocoded_competition is not None and leagues_by_tier is not None
        )
        merit_pool: list[LeagueData] = (
            _merit_ancestor_candidate_pool(leagues_by_tier, child)
            if use_merit_pool and leagues_by_tier is not None
            else []
        )
        child_comp = child.merit_geocoded_competition or merit_competition
        for want_raw in specs:
            p: LeagueData | None = None
            comp = child_comp
            if comp is not None:
                same_comp = [x for x in parents if x.merit_geocoded_competition == comp]
                if same_comp:
                    p = _match_parent_override_label(
                        same_comp,
                        want_raw,
                        ptier,
                        season,
                        child.league_name,
                        log_miss=False,
                        child_merit_competition=comp,
                    )
            if p is None:
                p = _match_parent_override_label(
                    parents,
                    want_raw,
                    ptier,
                    season,
                    child.league_name,
                    log_miss=False,
                    child_merit_competition=child_comp,
                )
            if p is None and merit_pool:
                p = _match_parent_override_in_merit_ancestor_pool(
                    merit_pool,
                    want_raw,
                    season,
                    child.tier_num,
                    child_merit_competition=child_comp,
                )
            if (
                p is None
                and leagues_by_tier is not None
                and child.merit_geocoded_competition is None
                and child.tier_num >= 8
            ):
                national_pool = _national_stem_ancestor_candidate_pool(leagues_by_tier, child)
                if national_pool:
                    p = _match_parent_override_in_ancestor_pool(
                        national_pool,
                        want_raw,
                        season,
                        child.tier_num,
                    )
            if p is None:
                logger.warning(
                    "Stem parent override %r for %r does not match tier-%d or same-competition "
                    "ancestor pool; ignoring.",
                    want_raw,
                    child.league_name,
                    ptier,
                )
                continue
            pk = (p.tier_num, p.league_name)
            if pk not in seen_pk:
                seen_pk.add(pk)
                matched.append(p)
        return matched
    if merit_competition is not None:
        found_m = _find_merit_parent_league(child, parents, merit_competition)
        if found_m is not None:
            return [found_m]

    if child.merit_geocoded_competition is not None and merit_competition is None:
        comp = child.merit_geocoded_competition
        cloc = child.merit_local_tier

        if cloc is not None and cloc > 1:
            ladder_parents = [
                p
                for p in parents
                if p.merit_geocoded_competition == comp
                and p.merit_local_tier is not None
                and p.merit_local_tier == cloc - 1
            ]
            if len(ladder_parents) == 1:
                return ladder_parents
            if len(ladder_parents) > 1:
                ladder_parents.sort(key=lambda lg: lg.league_name)
                return [ladder_parents[0]]

        found_m = _find_merit_parent_league(child, parents, comp)
        if found_m is not None:
            return [found_m]

        found_c = _find_merged_merit_counties_anchor_parent(child, parents, season)
        if found_c is not None:
            return [found_c]

    found = _find_stem_parent_league(child, parents, season)
    return [found] if found is not None else []


def _stem_resolve_league_identity(
    candidates: list[LeagueData],
    league_label: str,
    tier_num: int,
    season_here: str,
    season_foreign: str,
) -> LeagueData | None:
    """Pick the unique league in ``candidates`` matching ``league_label`` across seasons."""
    key_foreign = _stem_identity_tail_key(league_label, tier_num, season_foreign)
    matches = [
        lg
        for lg in candidates
        if lg.tier_num == tier_num
        and _stem_identity_tail_key(lg.league_name, tier_num, season_here) == key_foreign
    ]
    if len(matches) == 1:
        return matches[0]
    want_cf = _strip_league_title_sponsors(league_label).strip().casefold()
    exact = [
        lg
        for lg in candidates
        if lg.tier_num == tier_num
        and _strip_league_title_sponsors(lg.league_name).strip().casefold() == want_cf
    ]
    if len(exact) == 1:
        return exact[0]
    return None


def _womens_feeder_resolve_league_identity(
    candidates: list[LeagueData],
    league_label: str,
    visual_band: int,
    _season_here: str,
    _season_foreign: str,
) -> LeagueData | None:
    """Pick the unique women's pyramid league matching ``league_label`` from another season.

    Uses geography tails after band-specific ``Women's …`` prefixes (see :func:`_womens_geo_tail_raw`),
    then exact sponsor-stripped name match. Season parameters mirror :func:`_stem_resolve_league_identity`
    for API consistency (reserved for future era-specific rules).
    """
    tail_foreign = _womens_geo_tail_raw(league_label, visual_band).casefold()
    matches = [
        lg
        for lg in candidates
        if lg.tier_num == visual_band
        and _womens_geo_tail_raw(lg.league_name, visual_band).casefold() == tail_foreign
    ]
    if len(matches) == 1:
        return matches[0]
    want_cf = _strip_league_title_sponsors(league_label).strip().casefold()
    exact = [
        lg
        for lg in candidates
        if lg.tier_num == visual_band
        and _strip_league_title_sponsors(lg.league_name).strip().casefold() == want_cf
    ]
    if len(exact) == 1:
        return exact[0]
    return None


def pyramid_band_tier_label(
    visible_tier: int,
    season: str,
    gender: Gender,
    *,
    merit_competition: str | None = None,
    merit_local_offset: int = 0,
) -> str:
    """Human display label for visual tier band ``visible_tier`` (1-based).

    Internally both genders use bands 1..N. For women's, the underlying RFU tier numbers
    (101..) are recovered by adding 100 before consulting :func:`womens_current_tier_name`.

    Men's seasons before 2022–2023 use neutral ``Level N`` on the exterior margin from tier 5
    downward (below National League 2), instead of anachronistic Regional / Counties wording.

    For merit mode, ``merit_competition`` is the geocoded directory name (e.g. ``"Hampshire"``)
    and ``merit_local_offset`` is what :func:`load_merit_pyramid_leagues` returned so the
    margin label reads ``"Hampshire 5"`` for visible band 1 of a 5..6 comp.
    """
    if merit_competition is not None:
        comp_display = merit_competition.replace("_", " ")
        return f"{comp_display} {visible_tier + merit_local_offset}"
    if gender == "womens":
        return womens_current_tier_name(visible_tier + 100)
    if _season_start_year(season) <= 2021 and visible_tier >= 5:
        return f"Level {visible_tier}"
    return mens_current_tier_name(visible_tier, season)


def merit_augment_skipped_parent_chains_for_pyramid(
    leagues_by_tier: dict[int, list[LeagueData]],
    parent_overrides: StemParentOverrides | None,
    *,
    season: str,
    merit_competition: str,
    merit_local_offset: int,
) -> tuple[dict[int, list[LeagueData]], StemParentOverrides]:
    """Insert synthetic leagues so JSON parents multiple bands above lay out tier-by-tier.

    When tier_mappings tie a merit child to an ancestor more than one visible band above (RFU data
    skipped intermediate rungs), :func:`_merit_parent_aligned_band_placements` cannot map the child
    under that parent and the SVG stretches it across the full chord. For each single-parent override
    that resolves to such an ancestor, this inserts one placeholder row per skipped band, wires each
    placeholder's override to the league immediately below, and retargets the real child's override to
    the nearest placeholder — yielding an imaginary chain ``child → … → anchor``. Multi-parent
    overrides are unchanged.
    """
    src = parent_overrides or {}
    lb: dict[int, list[LeagueData]] = {t: list(ls) for t, ls in leagues_by_tier.items()}
    ovs: StemParentOverrides = dict(src)
    uid = [0]

    def synth_league(tier_visible: int) -> LeagueData:
        uid[0] += 1
        label = pyramid_band_tier_label(
            tier_visible,
            season,
            DEFAULT_GENDER,
            merit_competition=merit_competition,
            merit_local_offset=merit_local_offset,
        )
        name = f"{_MERIT_CHAIN_LEAGUE_PREFIX}{tier_visible}_{uid[0]}"
        return LeagueData(
            tier_num=tier_visible,
            tier_name=label,
            league_name=name,
            teams=[],
            team_count=0,
            merit_geocoded_competition=merit_competition,
            merit_local_tier=None,
            merit_chain_placeholder=True,
        )

    def anchor_parent(pspec: tuple[str, ...], child_ld: LeagueData) -> LeagueData | None:
        if len(pspec) != 1:
            return None
        pool = _merit_ancestor_candidate_pool(lb, child_ld)
        return _match_parent_override_in_merit_ancestor_pool(
            pool,
            pspec[0],
            season,
            child_ld.tier_num,
            child_merit_competition=merit_competition,
        )

    for tc in sorted(lb.keys()):
        if tc <= 1:
            continue
        for lg in list(lb.get(tc, ())):
            if getattr(lg, "merit_chain_placeholder", False):
                continue
            key = (tc, lg.league_name)
            pspec = ovs.get(key)
            if not pspec:
                continue
            anchor = anchor_parent(pspec, lg)
            if anchor is None:
                continue
            tp = anchor.tier_num
            if tp >= tc - 1:
                continue

            cur_below = anchor.league_name
            top_syn_name = ""
            for mid in range(tp + 1, tc):
                syn = synth_league(mid)
                lb.setdefault(mid, []).append(syn)
                ovs[(mid, syn.league_name)] = (cur_below,)
                cur_below = syn.league_name
                top_syn_name = syn.league_name
            ovs[key] = (top_syn_name,)

    return lb, ovs


# ---------------------------------------------------------------------------
# Data loading (league_data league JSON -> LeagueData)
# ---------------------------------------------------------------------------
#
# Each league JSON in ``data/rugby/league_data/<season>/`` is loaded into a
# :class:`LeagueData` (men's tiers 1-11 or women's visual bands 1-6 from absolute tiers
# 101-106). Files that resolve to the other gender's pyramid are silently skipped so the
# same loader can handle both modes by switching the ``gender`` argument.


def _load_league_file(
    filepath: Path,
    season: str,
    *,
    gender: Gender = DEFAULT_GENDER,
    extract_rel: str | None = None,
) -> LeagueData | None:
    """Load a single league_data JSON, returning None for files outside this gender's pyramid.

    For ``gender == "womens"`` the absolute women's tier (101+) is **re-stamped down** to a
    visual band number (1..6) so the rest of the layout pipeline can treat both pyramids
    uniformly. The original display name from :mod:`rugby.tiers` is preserved as
    ``LeagueData.tier_name``.

    ``extract_rel`` overrides the path string handed to :func:`extract_tier`. The men's /
    women's loaders pass the bare filename (canonical pyramid file naming); the merit loader
    passes the full ``merit/<Competition>/<file>.json`` path so that
    :func:`rugby.tiers.extract_tier` triggers its merit branch and returns **local** tier
    numbers (1-based within the competition) plus a merit-qualified tier name.
    """
    rel = extract_rel if extract_rel is not None else filepath.name
    tier_num, tier_name = extract_tier(rel, season)

    if tier_num >= 999:
        return None
    if gender == "mens":
        if tier_num >= 100:
            return None
    else:
        if tier_num < 100 or tier_num >= 200:
            return None
        visual_tier = tier_num - 100
        if visual_tier < _PYRAMID_TIER_NUM_MIN or visual_tier > _PYRAMID_TIER_NUM_MAX_WOMENS:
            logger.debug(
                "Skipping women's league %s: visual tier %d outside supported bands (1..%d)",
                rel,
                visual_tier,
                _PYRAMID_TIER_NUM_MAX_WOMENS,
            )
            return None
        tier_num = visual_tier

    # Joins in club address/geocode data (unused here) and — critically — filters out
    # "To be arranged"/"TBC" placeholder teams exactly as the old committed geocoded_teams
    # tree did, so team counts/rosters match what used to be read from that tree.
    data = load_geocoded_league(filepath)

    teams_raw = data.get("teams") or []
    teams: list[TeamLogo] = []
    for t in teams_raw:
        name = t.get("name")
        if not name:
            continue
        raw_url = t.get("image_url")
        teams.append(
            TeamLogo(
                name=str(name),
                image_url=str(raw_url).strip() if _valid_image_url(raw_url) else None,
            )
        )

    tc = data.get("team_count")
    team_count = int(tc) if isinstance(tc, int) else len(teams_raw)

    league_url_raw = data.get("league_url")
    league_url = str(league_url_raw).strip() if isinstance(league_url_raw, str) else None

    return LeagueData(
        tier_num=tier_num,
        tier_name=tier_name,
        league_name=data.get("league_name", filepath.stem),
        teams=teams,
        team_count=team_count,
        league_url=league_url or None,
    )


def load_pyramid_leagues(
    season: str,
    *,
    gender: Gender = DEFAULT_GENDER,
    omit_top_level_filepath: Callable[[Path], bool] | None = None,
) -> list[LeagueData]:
    """Load this gender's pyramid leagues from the league_data directory.

    Men's: tiers 1–11. Tiers 1–6 occupy the tapered section; tiers 7–11 continue in an
    integrated stem beneath tier 6. Women's leagues, merit competitions, and the county
    championship are skipped.

    Women's: tiers 101–106 (Premiership → NC 3) re-stamped to visual bands 1–6. No stem.
    Men's leagues, merit competitions, and the county championship are skipped.

    ``omit_top_level_filepath``: if set, invoked for each top-level ``*.json`` path; returning
    True skips loading that league (used by merged pyramid+merit when Lancashire merit
    subsumes duplicate NW Counties ladders).
    """
    season_dir = LEAGUE_DATA_DIR / season
    if not season_dir.is_dir():
        raise FileNotFoundError(f"No league_data for season {season} at {season_dir}")

    leagues: list[LeagueData] = []
    # Only top-level files — merit/, county_championship/, etc. are skipped.
    for filepath in sorted(season_dir.glob("*.json")):
        if filepath.name.startswith("_"):
            continue
        if omit_top_level_filepath is not None and omit_top_level_filepath(filepath):
            continue
        league = _load_league_file(filepath, season, gender=gender)
        if league is None:
            continue
        leagues.append(league)

    return leagues


def load_merit_pyramid_leagues_raw(season: str, competition: str) -> list[LeagueData]:
    """Load one merit competition's leagues with **local** tier numbers (no re-stamping).

    Each :class:`LeagueData` carries the local tier as returned by
    :func:`rugby.tiers.extract_tier` (e.g. Hampshire 2025-2026 returns tiers 5 and 6).
    Used by the interactive linker, cross-season inference, and per-comp JSON I/O — all
    of which key off the local tier so the JSON file is robust across seasons with
    different comp ranges.

    Files that resolve to tier ``999`` (unknown) are skipped silently.
    """
    season_dir = LEAGUE_DATA_DIR / season
    if not season_dir.is_dir():
        raise FileNotFoundError(f"No league_data for season {season} at {season_dir}")
    comp_dir = season_dir / "merit" / competition
    if not comp_dir.is_dir():
        raise FileNotFoundError(
            f"No merit data for competition {competition!r} in season {season} " f"at {comp_dir}"
        )

    raw: list[LeagueData] = []
    for filepath in sorted(comp_dir.glob("*.json")):
        if filepath.name.startswith("_"):
            continue
        rel = f"merit/{competition}/{filepath.name}"
        # ``gender="mens"`` ensures the women's tier-100+ filter is not applied; merit
        # files always return local tiers below 100 via the merit branch of extract_tier.
        league = _load_league_file(filepath, season, gender="mens", extract_rel=rel)
        if league is None:
            continue
        raw.append(
            replace(
                league,
                merit_local_tier=league.tier_num,
                merit_geocoded_competition=competition,
            )
        )
    return raw


def load_merit_pyramid_leagues(season: str, competition: str) -> tuple[list[LeagueData], int]:
    """Load one merit competition's leagues plus the local-tier offset for display.

    Some merit competitions (Hampshire 2025-2026 covers local tiers 5–6 only, Sussex covers
    3–5, …) do not start at local tier 1, so the loader **re-stamps** ``tier_num`` to a
    visible band 1..K based on the minimum local tier present. The original local tier name
    is preserved on ``LeagueData.tier_name`` so callers can still display it. The integer
    returned alongside the league list is ``min_local_tier - 1`` — add it back to a visible
    band number to recover the actual local tier (used by :func:`pyramid_band_tier_label`).

    Falls back to offset ``0`` (visible band == local tier) when the competition has no
    leagues at all.
    """
    raw = load_merit_pyramid_leagues_raw(season, competition)
    if not raw:
        return [], 0

    min_local = min(lg.tier_num for lg in raw)
    offset = max(0, min_local - 1)
    if offset == 0:
        return raw, 0
    leagues: list[LeagueData] = []
    for lg in raw:
        leagues.append(
            LeagueData(
                tier_num=lg.tier_num - offset,
                tier_name=lg.tier_name,
                league_name=lg.league_name,
                teams=lg.teams,
                team_count=lg.team_count,
                merit_geocoded_competition=lg.merit_geocoded_competition,
                merit_local_tier=lg.merit_local_tier,
                league_url=lg.league_url,
            )
        )
    return leagues, offset


def merit_overrides_local_to_visible(
    overrides_local: StemParentOverrides,
    offset: int,
) -> StemParentOverrides:
    """Translate merit overrides from local-tier keys to visible-band keys.

    Pre-rendering step: the JSON section / interactive linker / cross-season inference all
    work on local tiers, but :func:`render_pyramid_svg` expects visible-band keys. Entries
    whose local tier is ``<= display_offset`` (not represented in this competition slice) are
    dropped; the shallowest merit row maps to visible band ``1``.
    """
    return {(t - offset, n): v for (t, n), v in overrides_local.items() if t > offset}


def merit_pyramid_absolute_child_tier(competition: str, local_child_tier: int, season: str) -> int:
    """Absolute men's pyramid tier occupied by merit ``local_child_tier``.

    Matches map/match-day conventions: ``local + competition_offset``.
    """
    return int(local_child_tier) + get_competition_offset(competition, season)


def merit_pyramid_absolute_parent_tier(competition: str, local_child_tier: int, season: str) -> int:
    """Men's pyramid tier immediately above this merit local tier."""
    return merit_pyramid_absolute_child_tier(competition, local_child_tier, season) - 1


def _load_mens_pyramid_leagues_by_tier(season: str) -> dict[int, list[LeagueData]]:
    by: dict[int, list[LeagueData]] = {}
    for lg in load_pyramid_leagues(season, gender="mens"):
        by.setdefault(lg.tier_num, []).append(lg)
    return by


def _merit_infer_pyramid_parent_for_apex(
    apex: LeagueData,
    mens_parents: list[LeagueData],
    competition: str,
    season: str,
    apex_local_tier: int,
) -> LeagueData | None:
    if not mens_parents:
        return None
    if len(mens_parents) == 1:
        return mens_parents[0]

    abs_child_tier = merit_pyramid_absolute_child_tier(competition, apex_local_tier, season)
    feed_tier = abs_child_tier - 1
    apex_key = _stem_identity_tail_key(apex.league_name, abs_child_tier, season)
    if apex_key.strip():
        tail_hit = [
            p
            for p in mens_parents
            if _stem_identity_tail_key(p.league_name, feed_tier, season) == apex_key
        ]
        if len(tail_hit) == 1:
            return tail_hit[0]

    cn_cf = _strip_league_title_sponsors(apex.league_name).casefold()
    subcontain = [
        p
        for p in mens_parents
        if (pn_cf := _strip_league_title_sponsors(p.league_name).casefold()) and pn_cf in cn_cf
    ]
    if len(subcontain) == 1:
        return subcontain[0]

    cn_rx = _stem_parent_relaxed_match_key(apex.league_name)
    if cn_rx:
        rxm = [
            p
            for p in mens_parents
            if (pn_rx := _stem_parent_relaxed_match_key(p.league_name))
            and (pn_rx in cn_rx or cn_rx in pn_rx)
        ]
        if len(rxm) == 1:
            return rxm[0]
    return None


def merit_overrides_visible_to_local(
    overrides_visible: StemParentOverrides,
    offset: int,
) -> StemParentOverrides:
    """Translate merit overrides from visible-band keys back to local-tier keys."""
    return {(b + offset, n): v for (b, n), v in overrides_visible.items()}


def discover_merit_competitions(season: str) -> list[str]:
    """Return every merit competition with a populated directory for ``season``.

    Used by ``--merit`` (without an explicit competition) to iterate every competition's
    pyramid in a single CLI invocation.
    """
    season_dir = LEAGUE_DATA_DIR / season / "merit"
    if not season_dir.is_dir():
        return []
    out: list[str] = []
    for d in sorted(season_dir.iterdir()):
        if not d.is_dir():
            continue
        if any(f for f in d.glob("*.json") if not f.name.startswith("_")):
            out.append(d.name)
    return out


def load_pyramid_leagues_with_merit(season: str) -> list[LeagueData]:
    """Men's national pyramid leagues plus merit leagues mapped to absolute pyramid tiers.

    Each merit row uses ``local_tier + get_competition_offset(competition, season)``, consistent
    with All Leagues maps. Used for ``pyramid_All_Leagues.svg`` so merit competitions appear in
    the taper (absolute tiers 1–6) and stem (7+) alongside RFU pyramid leagues.

    Absolute tiers may exceed 11 for deep local structures; stem styling falls back to default
    greys beyond :data:`TIER_COLORS`.

    Lancashire county merit (competition 230) occupies the Lancashire-area Counties ladders in
    some seasons — matching top-level pyramid files are omitted so duplicated NW ladders do not
    appear beside ``merit/Lancashire``.
    """
    geo_root = LEAGUE_DATA_DIR / season

    def _omit_duplicate_lancashire_pyramid(filepath: Path) -> bool:
        return lancashire_merit_geocoded_nonempty(
            geo_root
        ) and pyramid_json_stem_supplanted_by_lancashire_county_merit(filepath.stem)

    merged = list(
        load_pyramid_leagues(
            season, gender="mens", omit_top_level_filepath=_omit_duplicate_lancashire_pyramid
        )
    )
    n_nat = len(merged)
    comps = discover_merit_competitions(season)
    for competition in comps:
        raw = load_merit_pyramid_leagues_raw(season, competition)
        for lg in raw:
            abs_tier = merit_pyramid_absolute_child_tier(competition, lg.tier_num, season)
            merged.append(
                LeagueData(
                    tier_num=abs_tier,
                    tier_name=mens_current_tier_name(abs_tier, season),
                    league_name=lg.league_name,
                    teams=lg.teams,
                    team_count=lg.team_count,
                    merit_geocoded_competition=competition,
                    merit_local_tier=lg.merit_local_tier,
                    league_url=lg.league_url,
                )
            )
    logger.info(
        "Merged men's pyramid + merit: %d national leagues + %d merit league rows "
        "from %d competition(s) → %d total.",
        n_nat,
        len(merged) - n_nat,
        len(comps),
        len(merged),
    )
    return merged


# ---------------------------------------------------------------------------
# Tiers 4-6 nesting: feeder hierarchy + RFU regional competition clustering
# ---------------------------------------------------------------------------
#
# Tiers 4-6 nest using each parent's visible trapezoid span (pyramid slants plus
# vertical mid-gaps between neighbours). Tier-6 ``team_count`` drives proportional
# widths: leaf fractions along each band's ``avail_w`` aggregate upward so NL2,
# Regional 1, and Regional 2 dividers stay vertically aligned and heavier leagues gain
# horizontal space. Parent links for tiers 5 and 6 (Regional 1 -> NL2, Regional 2 ->
# Regional 1) come from ``data/rugby/tier_mappings/<season>.json`` (same file as the
# Counties stem). Siblings under each parent keep JSON insertion order **within** the
# same RFU regional competition (``competition=`` on ``league_url``); competition
# blocks are ordered South West → Midlands → Northern → London & SE (see
# :data:`RFU_ROC_BLOCK_ORDER`).


# RFU meta-league / regional organising competition IDs (``rugby.scrape._PYRAMID_COMPETITIONS``).
# Single west→east block sequence for tiers 5–7 (South West → Midlands → Northern → London & SE).
RFU_ROC_BLOCK_ORDER: tuple[str, ...] = (
    "1699",  # South West
    "1597",  # Midlands
    "1623",  # Northern
    "261",  # London and SE
)
RFU_REGIONAL_COMPETITION_ORDER = RFU_ROC_BLOCK_ORDER
RFU_NATIONAL_LEAGUES_COMPETITION = "1605"
_PYRAMID_REGIONAL_COMP_RANK: dict[str, int] = {cid: i for i, cid in enumerate(RFU_ROC_BLOCK_ORDER)}


def _rfu_competition_id_from_url(league_url: str | None) -> str:
    """Return RFU ``competition=`` query value from a league page URL, or ``""``."""
    if not league_url:
        return ""
    params = urllib.parse.parse_qs(urllib.parse.urlparse(league_url).query)
    comp_ids = params.get("competition", [])
    return comp_ids[0] if comp_ids else ""


def _league_rfu_competition_id(lg: LeagueData) -> str:
    return _rfu_competition_id_from_url(lg.league_url)


def _cluster_feeder_child_names(
    child_names: list[str],
    leagues_by_tier: dict[int, list[LeagueData]],
    child_tier: int,
) -> list[str]:
    """Stable-sort feeder siblings so leagues in the same RFU regional comp sit adjacent."""
    if len(child_names) <= 1:
        return list(child_names)
    by_fk = _leagues_by_feeder_key(leagues_by_tier.get(child_tier, []))

    def comp_rank(name: str) -> int:
        lg = by_fk.get(_feeder_match_key(name))
        if lg is None:
            return len(_PYRAMID_REGIONAL_COMP_RANK) + 1
        cid = _league_rfu_competition_id(lg)
        return _PYRAMID_REGIONAL_COMP_RANK.get(cid, len(_PYRAMID_REGIONAL_COMP_RANK) + 1)

    return sorted(child_names, key=comp_rank)


def _parents_for_child_tier(
    parent_overrides: StemParentOverrides | None,
    child_tier: int,
) -> dict[str, list[str]]:
    """Invert ``parent_overrides`` to ``{parent_match_key: [child league_name, ...]}``.

    ``parent_overrides`` maps ``(child_tier, child_name) -> (parent_names...)`` for every tier in
    the per-season ``data/rugby/tier_mappings/<season>.json`` file (the same source that drives
    Counties stem nesting). For tiers 5–6 it now also drives NL2 → Regional 1 → Regional 2
    nesting; previously these were hardcoded ``_TIER4_TO_TIER5`` / ``_TIER5_TO_TIER6`` dicts in
    this module.

    Children with multiple parents (JSON array) appear under each of those parents.
    Sponsor-stripped match keys (:func:`_feeder_match_key`) keep RFU sponsor renamings linked.
    Per-parent child order follows JSON insertion order so seasons can encode left-to-right
    visual ordering directly in the file.
    """
    out: dict[str, list[str]] = {}
    if not parent_overrides:
        return out
    for (t_child, child_name), parent_names in parent_overrides.items():
        if t_child != child_tier:
            continue
        for pn in parent_names:
            out.setdefault(_feeder_match_key(pn), []).append(child_name)
    return out


def _pyramid_league_lacks_parent(
    leagues_by_tier: dict[int, list[LeagueData]],
    season: str,
    lg: LeagueData,
    *,
    gender: Gender,
    parent_overrides: StemParentOverrides,
    womens_parent_overrides: StemParentOverrides,
    merit_competition: str | None,
) -> bool:
    """True when *lg* has no explicit/inferred/heuristic parent for pyramid layout."""
    if gender == "womens":
        tier = lg.tier_num
        if tier < 2 or tier > 4:
            return False
        key = (tier, lg.league_name)
        if key in womens_parent_overrides and not womens_parent_overrides[key]:
            return False
        return not _resolve_womens_feeder_parents(lg, leagues_by_tier, womens_parent_overrides)

    if merit_competition is not None:
        # ``leagues_by_tier`` is scoped to this one competition's own (visible-renumbered)
        # rows, so its lowest populated tier is this competition's apex — regardless of
        # what its *local* tier number happens to be (some competitions' merit folders
        # skip local tiers 1-2, so the apex's local tier isn't always 1). The apex's real
        # parent is a men's pyramid league outside this scope, so it can never resolve here.
        apex_tier = min(leagues_by_tier, default=None)
        if lg.tier_num == apex_tier:
            return False
        key = (lg.tier_num, lg.league_name)
        if key in parent_overrides and not parent_overrides[key]:
            return False
        parents_ld = leagues_by_tier.get(lg.tier_num - 1, [])
        return not _resolve_stem_parents(
            lg,
            parents_ld,
            season,
            parent_overrides,
            merit_competition=merit_competition,
            leagues_by_tier=leagues_by_tier,
        )

    if lg.merit_geocoded_competition is not None:
        return False

    key = (lg.tier_num, lg.league_name)
    if key in parent_overrides:
        # An explicit unlink (empty override) is a deliberate "no parent" decision,
        # same as merit/womens branches above — not a missing mapping to warn about.
        return False

    if lg.tier_num in (5, 6):
        return True

    if lg.tier_num >= 8:
        parents_ld = leagues_by_tier.get(lg.tier_num - 1, [])
        return not _resolve_stem_parents(
            lg,
            parents_ld,
            season,
            parent_overrides,
            merit_competition=None,
            leagues_by_tier=leagues_by_tier,
        )

    return False


def _count_pyramid_missing_parents(
    leagues_by_tier: dict[int, list[LeagueData]],
    season: str,
    *,
    gender: Gender,
    parent_overrides: StemParentOverrides | None = None,
    womens_parent_overrides: StemParentOverrides | None = None,
    merit_competition: str | None = None,
) -> int:
    ovs = parent_overrides or {}
    wovs = womens_parent_overrides or {}
    n = 0
    if gender == "womens":
        tiers = range(2, 5)
    elif merit_competition is not None:
        tiers = sorted(leagues_by_tier)
    else:
        tiers = sorted({*(5, 6), *(t for t in leagues_by_tier if t >= 8)})
    for tier in tiers:
        for lg in leagues_by_tier.get(tier, ()):
            if _pyramid_league_lacks_parent(
                leagues_by_tier,
                season,
                lg,
                gender=gender,
                parent_overrides=ovs,
                womens_parent_overrides=wovs,
                merit_competition=merit_competition,
            ):
                n += 1
    return n


def _warn_pyramid_leagues_without_parent(
    leagues_by_tier: dict[int, list[LeagueData]],
    season: str,
    *,
    gender: Gender,
    parent_overrides: StemParentOverrides | None = None,
    womens_parent_overrides: StemParentOverrides | None = None,
    merit_competition: str | None = None,
) -> None:
    """Log when a league has no parent in tier_mappings and none could be inferred/heuristic."""
    ovs = parent_overrides or {}
    wovs = womens_parent_overrides or {}

    if gender == "womens":
        for tier in range(2, 5):
            for lg in leagues_by_tier.get(tier, ()):
                if not _pyramid_league_lacks_parent(
                    leagues_by_tier,
                    season,
                    lg,
                    gender=gender,
                    parent_overrides=ovs,
                    womens_parent_overrides=wovs,
                    merit_competition=None,
                ):
                    continue
                logger.warning(
                    "Women's pyramid: no feeder parent given or inferred for %r (band %d).",
                    lg.league_name,
                    tier,
                )
        return

    if merit_competition is not None:
        for tier in sorted(leagues_by_tier):
            for lg in leagues_by_tier.get(tier, ()):
                if not _pyramid_league_lacks_parent(
                    leagues_by_tier,
                    season,
                    lg,
                    gender=gender,
                    parent_overrides=ovs,
                    womens_parent_overrides=wovs,
                    merit_competition=merit_competition,
                ):
                    continue
                logger.warning(
                    "Merit %s: no parent given or inferred for %r (local tier %s).",
                    merit_competition,
                    lg.league_name,
                    lg.merit_local_tier,
                )
        return

    for tier in sorted({*(5, 6), *(t for t in leagues_by_tier if t >= 8)}):
        for lg in leagues_by_tier.get(tier, ()):
            if not _pyramid_league_lacks_parent(
                leagues_by_tier,
                season,
                lg,
                gender=gender,
                parent_overrides=ovs,
                womens_parent_overrides=wovs,
                merit_competition=None,
            ):
                continue
            if tier in (5, 6):
                logger.warning(
                    "Tier %d league %r has no parent given or inferred in tier_mappings; "
                    "feeder nesting may be wrong.",
                    tier,
                    lg.league_name,
                )
            else:
                logger.warning(
                    "Stem tier %d league %r has no parent given or inferred; "
                    "appending as orphan row.",
                    tier,
                    lg.league_name,
                )


def _warn_merged_merit_stem_orphans(
    leagues_by_tier: dict[int, list[LeagueData]],
    season: str,
    parent_overrides: StemParentOverrides | None,
    stem_forest: tuple[list[StemTreeNode], dict[int, list[StemTreeNode]]],
) -> None:
    """Log when merged merit rows in ``pyramid_All_Leagues`` land in full-width orphan bands.

    National missing-parent checks skip merit leagues; without this pass a broken apex link
    (e.g. Eagle IPA → Midlands 4 East in tier_mappings at the wrong local tier) silently
    stretches every downstream merit row across the Counties stem chord.
    """
    _, orphans = stem_forest
    for tier in sorted(orphans):
        parents_ld = leagues_by_tier.get(tier - 1, [])
        for node in orphans[tier]:
            lg = node.league
            comp = lg.merit_geocoded_competition
            if comp is None:
                continue
            comp_display = comp.replace("_", " ")
            parent_lds = _resolve_stem_parents(
                lg,
                parents_ld,
                season,
                parent_overrides,
                merit_competition=None,
                leagues_by_tier=leagues_by_tier,
            )
            if not parent_lds:
                logger.warning(
                    "All Leagues merit %s: no parent given or inferred for %r (tier %d) — "
                    "full-width orphan row; check tier_mappings %r section.",
                    comp_display,
                    lg.league_name,
                    tier,
                    comp,
                )
                continue
            logger.warning(
                "All Leagues merit %s: parent %r for %r (tier %d) is not in the stem tree — "
                "full-width orphan row (fix the upstream parent link first).",
                comp_display,
                parent_lds[0].league_name,
                lg.league_name,
                tier,
            )


def _interactive_on_warnings_enabled(args: argparse.Namespace) -> bool:
    return sys.stdin.isatty() and not getattr(args, "no_interactive_on_warnings", False)


def _maybe_interactive_resolve_missing_parents(
    *,
    args: argparse.Namespace,
    season: str,
    gender: Gender,
    leagues_by_tier: dict[int, list[LeagueData]],
    parent_overrides: StemParentOverrides | None,
    womens_parent_overrides: StemParentOverrides | None = None,
    merit_competition: str | None = None,
    leagues_by_local_tier: dict[int, list[LeagueData]] | None = None,
    already_interactive: bool = False,
) -> tuple[StemParentOverrides | None, StemParentOverrides | None, StemParentOverrides | None]:
    """TTY: run the parent linker when leagues lack mappings; return updated override dicts."""
    if already_interactive or not _interactive_on_warnings_enabled(args):
        return parent_overrides, womens_parent_overrides, None

    missing = _count_pyramid_missing_parents(
        leagues_by_tier,
        season,
        gender=gender,
        parent_overrides=parent_overrides,
        womens_parent_overrides=womens_parent_overrides,
        merit_competition=merit_competition,
    )
    if missing <= 0:
        return parent_overrides, womens_parent_overrides, None

    logger.info(
        "%d league(s) lack parent mappings — starting interactive linker "
        "(parents may skip levels on the Counties stem).",
        missing,
    )

    if merit_competition is not None and leagues_by_local_tier is not None:
        seed_local: StemParentOverrides | None = None
        if not args.ignore_saved_stem_parent_overrides:
            base_local = merit_parent_overrides_load(season, merit_competition) or {}
            seed_local = merit_parent_overrides_merge_cross_season(
                season, merit_competition, leagues_by_local_tier, dict(base_local)
            )
        overrides_local = merit_interactive_feeder_overrides(
            leagues_by_local_tier,
            merit_competition,
            season,
            seed_overrides_local=seed_local,
        )
        merit_parent_overrides_save(season, merit_competition, overrides_local)
        return parent_overrides, womens_parent_overrides, overrides_local

    if gender == "womens":
        seed_w: StemParentOverrides | None = None
        if not args.ignore_saved_stem_parent_overrides:
            base_w = womens_parent_overrides_load(season) or {}
            merged_w = womens_parent_overrides_merge_cross_season(season, leagues_by_tier, base_w)
            seed_w = merged_w if merged_w else None
        womens_out = womens_interactive_feeder_overrides(leagues_by_tier, seed_overrides=seed_w)
        womens_parent_overrides_save(season, womens_out)
        return parent_overrides, womens_out, None

    seed: StemParentOverrides | None = None
    if not args.ignore_saved_stem_parent_overrides:
        merged_seed = stem_parent_overrides_load_merged(season, leagues_by_tier)
        seed = merged_seed if merged_seed else None
    parent_out = stem_interactive_parent_overrides(
        leagues_by_tier,
        season,
        seed_overrides=seed,
        skip_tier7_column_order=True,
    )
    stem_parent_overrides_save(season, parent_out)
    if args.ignore_saved_stem_parent_overrides:
        return parent_out, womens_parent_overrides, None
    return stem_parent_overrides_load_merged(season, leagues_by_tier), womens_parent_overrides, None


def _leagues_by_feeder_key(leagues: list[LeagueData]) -> dict[str, LeagueData]:
    """Map sponsor-normalised names to leagues (last wins on duplicate keys)."""
    out: dict[str, LeagueData] = {}
    for lg in leagues:
        fk = _feeder_match_key(lg.league_name)
        prev = out.get(fk)
        if prev is not None and prev.league_name != lg.league_name:
            logger.warning(
                "Duplicate feeder key %r for tier-%d leagues %r and %r",
                fk,
                prev.tier_num,
                prev.league_name,
                lg.league_name,
            )
        out[fk] = lg
    return out


def _ordered_tier4_leagues(leagues_at_tier_4: list[LeagueData]) -> list[LeagueData]:
    """Order tier 4 leagues left-to-right: West, North, East (geographic-ish)."""
    desired = ["National League 2 West", "National League 2 North", "National League 2 East"]
    by_name = {lg.league_name: lg for lg in leagues_at_tier_4}
    ordered: list[LeagueData] = []
    for name in desired:
        if name in by_name:
            ordered.append(by_name[name])
    # Append any unrecognised tier 4 leagues at the end (defensive).
    for lg in leagues_at_tier_4:
        if lg.league_name not in desired:
            ordered.append(lg)
    return ordered


def order_pyramid_leaves(
    leagues_by_tier: dict[int, list[LeagueData]],
    *,
    parent_overrides: StemParentOverrides | None = None,
) -> list[LeagueData]:
    """Return tier 6 leagues ordered such that descendants of the same parent
    (and grandparent) are adjacent.

    Walks the feeder tree top-down: NL2 (tier 4) ordered West→North→East; each NL2's R1
    children and each R1's R2 children clustered by RFU regional competition (JSON order
    preserved within each comp block). Parent assignments come from ``parent_overrides``
    (the per-season ``tier_mappings`` JSON). Any tier 6 league missing from the feeder
    map is appended at the end so it still appears in the visual (with no parent linkage).
    """
    tier_6_by_feeder = _leagues_by_feeder_key(leagues_by_tier.get(6, []))
    tier_4_ordered = _ordered_tier4_leagues(leagues_by_tier.get(4, []))
    t4_to_t5 = _parents_for_child_tier(parent_overrides, 5)
    t5_to_t6 = _parents_for_child_tier(parent_overrides, 6)

    seen: set[str] = set()
    ordered: list[LeagueData] = []

    for nl2 in tier_4_ordered:
        r1_names = _cluster_feeder_child_names(
            t4_to_t5.get(_feeder_match_key(nl2.league_name), []),
            leagues_by_tier,
            5,
        )
        for r1_name in r1_names:
            r2_names = _cluster_feeder_child_names(
                t5_to_t6.get(_feeder_match_key(r1_name), []),
                leagues_by_tier,
                6,
            )
            for r2_name in r2_names:
                lg = tier_6_by_feeder.get(_feeder_match_key(r2_name))
                if lg is not None and lg.league_name not in seen:
                    ordered.append(lg)
                    seen.add(lg.league_name)

    # Catch any tier 6 leagues that weren't reachable through the feeder map.
    for lg in leagues_by_tier.get(6, []):
        if lg.league_name not in seen:
            ordered.append(lg)

    return ordered


# ---------------------------------------------------------------------------
# Slot-based layout: each league has a horizontal "slot" in [0, 1]
# ---------------------------------------------------------------------------


def compute_league_slots(
    leagues_by_tier: dict[int, list[LeagueData]],
    leaf_order: list[LeagueData],
    *,
    parent_overrides: StemParentOverrides | None = None,
) -> dict[tuple[int, str], float]:
    """Return ``{(tier_num, league_name): slot}`` where slot ∈ [0, 1].

    Tier 6 leaves are evenly spaced. Each higher-tier league's slot is the
    average slot of its tier 6 descendants — so a parent is centred above its
    children's collective horizontal range. Tiers 1–3 (each a single league)
    naturally collapse to slot 0.5.

    Parent → child relations for tiers 5/6 come from ``parent_overrides`` (the per-season
    ``tier_mappings`` JSON).
    """
    n_leaves = max(1, len(leaf_order))
    slots: dict[tuple[int, str], float] = {}

    leaf_slot_by_feeder: dict[str, float] = {}
    for i, lg in enumerate(leaf_order):
        s = (i + 0.5) / n_leaves
        slots[(lg.tier_num, lg.league_name)] = s
        leaf_slot_by_feeder[_feeder_match_key(lg.league_name)] = s

    t4_to_t5 = _parents_for_child_tier(parent_overrides, 5)
    t5_to_t6 = _parents_for_child_tier(parent_overrides, 6)

    # Tier 5: average of its R2 descendants' slots
    for r1 in leagues_by_tier.get(5, []):
        children = t5_to_t6.get(_feeder_match_key(r1.league_name), [])
        child_slots = [
            leaf_slot_by_feeder[_feeder_match_key(c)]
            for c in children
            if _feeder_match_key(c) in leaf_slot_by_feeder
        ]
        if not child_slots:
            child_slots = [0.5]
            logger.warning(
                "Regional 1 league %r has no Regional 2 children in tier_mappings JSON; "
                "centering at 0.5.",
                r1.league_name,
            )
        slots[(r1.tier_num, r1.league_name)] = sum(child_slots) / len(child_slots)

    # Tier 4: average of its R1 descendants' slots
    for nl2 in leagues_by_tier.get(4, []):
        r1_children = t4_to_t5.get(_feeder_match_key(nl2.league_name), [])
        descendant_slots: list[float] = []
        for r1 in r1_children:
            for r2 in t5_to_t6.get(_feeder_match_key(r1), []):
                fk = _feeder_match_key(r2)
                if fk in leaf_slot_by_feeder:
                    descendant_slots.append(leaf_slot_by_feeder[fk])
        if not descendant_slots:
            descendant_slots = [0.5]
        slots[(nl2.tier_num, nl2.league_name)] = sum(descendant_slots) / len(descendant_slots)

    # Tiers 1–3: a single league centred over the whole pyramid.
    for t in (1, 2, 3):
        for lg in leagues_by_tier.get(t, []):
            slots[(t, lg.league_name)] = 0.5

    return slots


# ---------------------------------------------------------------------------
# Triangle silhouette helpers
# ---------------------------------------------------------------------------


def _pyramid_top_y() -> float:
    lay = _layout()
    return lay.page_margin_top + lay.title_strip_height


def _pyramid_center_x() -> float:
    """Horizontal centre of the pyramid trapezoid / triangle."""
    left, right = _effective_side_reserve_px()
    return (_effective_canvas_width_px() + left - right) / 2


def _triangle_base_width() -> float:
    """Chord width at the pyramid base (tier-6 baseline)."""
    left, right = _effective_side_reserve_px()
    return _effective_canvas_width_px() - 2 * _layout().page_margin_x - left - right


def _pyramid_height_px() -> float:
    """Vertical span of visual bands 1–6 inside the triangle.

    With :func:`_triangle_taper_height_px` equal to interior width (2:1 slant), the apex
    must sit above band 1, so ``height < interior width``. On narrow canvases we compress
    row height; at the default width this matches :data:`PYRAMID_HEIGHT`.
    """
    band_override = _pyramid_band_height_override_cv.get()
    if band_override is not None:
        return band_override * PYRAMID_NUM_BANDS
    band_heights = _explicit_pyramid_band_heights()
    if band_heights is not None:
        raw_h = float(sum(band_heights))
    else:
        w = _triangle_base_width()
        max_h = max(float(PYRAMID_BAND_HEIGHT) * 2.0, w - PYRAMID_COMPRESS_CLEARANCE_PX)
        raw_h = float(min(float(PYRAMID_HEIGHT), max_h))
    return raw_h * _effective_labels_under_layout_height_scale()


def _explicit_pyramid_band_heights() -> tuple[float, ...] | None:
    """Per-band heights from the active layout (national / women's six-band pyramids only)."""
    hs = _layout().pyramid_band_heights
    if (
        hs is None
        or len(hs) != PYRAMID_NUM_BANDS
        or _pyramid_band_row_divisor() != PYRAMID_NUM_BANDS
    ):
        return None
    return hs


def _pyramid_band_height_px() -> float:
    return _pyramid_height_px() / float(_pyramid_band_row_divisor())


def _pyramid_band_span(tier_num: int) -> tuple[float, float]:
    """``(band_top, band_bottom)`` of visual band ``tier_num`` (1-based)."""
    band_heights = _explicit_pyramid_band_heights()
    if band_heights is not None and 1 <= tier_num <= len(band_heights):
        s = _effective_labels_under_layout_height_scale()
        top = _pyramid_top_y() + sum(band_heights[: tier_num - 1]) * s
        return top, top + band_heights[tier_num - 1] * s
    bh = _pyramid_band_height_px()
    top = _pyramid_top_y() + (tier_num - 1) * bh
    return top, top + bh


def _pyramid_band_playable_vertical_trim_px() -> float:
    """Total px shaved from nominal band height ``bh`` when deriving league ``cell_h``."""
    if _effective_labels_under_caption_cell_adjustments():
        return float(_PYRAMID_BAND_CELL_VERTICAL_TRIM_CAPTION_UNDER)
    return float(_PYRAMID_BAND_CELL_VERTICAL_TRIM_DEFAULT)


def _stem_row_playable_vertical_trim_px() -> float:
    """Subtract from Counties / orphan nominal row heights for inner ``cell_h``."""
    if _effective_labels_under_caption_cell_adjustments():
        return float(_STEM_BLOC_CELL_VERTICAL_TRIM_CAPTION_UNDER)
    return float(_STEM_BLOC_CELL_VERTICAL_TRIM_DEFAULT)


def _pyramid_bottom_y() -> float:
    return _pyramid_top_y() + _pyramid_height_px()


def _triangle_taper_height_px() -> float:
    """Vertical distance from logical apex to tier‑6 baseline (2 down : 1 across half‑width)."""
    frac = _layout().taper_top_width_frac
    if frac is not None and 0.0 < frac < 1.0:
        return _pyramid_height_px() / (1.0 - frac)
    return float(_triangle_base_width())


def _triangle_apex_y() -> float:
    """Logical apex y of the linear width function. Above the visible top so
    that tier 1's row has a usable width."""
    return _triangle_base_y() - _triangle_taper_height_px()


def _triangle_base_y() -> float:
    return _pyramid_bottom_y()


def _triangle_width_at(y: float) -> float:
    """Width of the linear-taper triangle at vertical coordinate ``y`` (px)."""
    apex = _triangle_apex_y()
    base = _triangle_base_y()
    base_w = _triangle_base_width()
    if base <= apex:
        return base_w
    ratio = (y - apex) / (base - apex)
    return max(0.0, base_w * ratio)


def _triangle_left_x(y: float) -> float:
    """Left boundary of the pyramid outline at vertical ``y``."""
    return _pyramid_center_x() - _triangle_width_at(y) / 2


def _outline_left_x_at_y(y: float) -> float:
    """Left silhouette at ``y``: taper while ``y`` is on the visible pyramid, then vertical."""
    y_cut = _effective_pyramid_interior_floor_y()
    if y <= y_cut:
        return _triangle_left_x(y)
    return _triangle_left_x(y_cut)


def _triangle_right_x(y: float) -> float:
    """Right boundary of the pyramid outline at vertical ``y``."""
    return _pyramid_center_x() + _triangle_width_at(y) / 2


def _parallel_line_from_left_pyramid_edge(
    band_top: float,
    band_bottom: float,
    perpendicular_px: float,
) -> tuple[float, float, float, float]:
    """Segment parallel to the left pyramid boundary, shifted perpendicular to it.

    ``perpendicular_px`` advances along the **inward** normal (into coloured play). Negative
    values move into the exterior margin — where tier captions sit.

    Uses :func:`_outline_left_x_at_y` so stem rows (below tier 6) track the vertical sides
    rather than an extrapolated taper.

    Returned as ``(x0, y0, x1, y1)`` with ``y0`` at ``band_top`` and ``y1`` at ``band_bottom``.
    """
    x0_raw = _outline_left_x_at_y(band_top)
    x1_raw = _outline_left_x_at_y(band_bottom)
    dx = x1_raw - x0_raw
    dy = band_bottom - band_top
    length = math.hypot(dx, dy)
    if length < 1e-9:
        return x0_raw, band_top, x1_raw, band_bottom
    nx, ny = -dy / length, dx / length
    midx = (x0_raw + x1_raw) / 2
    midy = (band_top + band_bottom) / 2
    cx = _pyramid_center_x()
    ref_y = (_pyramid_top_y() + _effective_pyramid_interior_floor_y()) / 2
    if nx * (cx - midx) + ny * (ref_y - midy) < 0:
        nx, ny = -nx, -ny
    ox = nx * perpendicular_px
    oy = ny * perpendicular_px
    return x0_raw + ox, band_top + oy, x1_raw + oy, band_bottom + oy


def _triangle_left_x_interior(y: float) -> float:
    """Inside edge of playable fill: pyramid left slant offset perpendicularly into the silhouette."""
    inset = PYRAMID_INTERIOR_INSET_PX
    if inset <= 1e-9:
        return _triangle_left_x(y)
    yt = _pyramid_top_y()
    yb = _effective_pyramid_interior_floor_y()
    x_top, y_top, x_bot, y_bot = _parallel_line_from_left_pyramid_edge(yt, yb, inset)
    denom = y_bot - y_top
    if abs(denom) < 1e-9:
        return x_top
    return x_top + (y - y_top) * (x_bot - x_top) / denom


def _triangle_right_x_interior(y: float) -> float:
    """Mirror of :func:`_triangle_left_x_interior` for the right slant (symmetric about centre x)."""
    if PYRAMID_INTERIOR_INSET_PX <= 1e-9:
        return _triangle_right_x(y)
    return 2 * _pyramid_center_x() - _triangle_left_x_interior(y)


def _triangle_interior_width_at(y: float) -> float:
    """Chord width between inset left and right silhouettes."""
    return _triangle_right_x_interior(y) - _triangle_left_x_interior(y)


def _stem_inner_playfield() -> tuple[float, float]:
    """``(inner_left_x, inner_width)`` at the pyramid base chord where the stem attaches."""
    yb = _effective_pyramid_interior_floor_y()
    iw = max(40.0, _triangle_interior_width_at(yb) - 2 * STEM_INNER_MARGIN_H)
    return _pyramid_center_x() - iw / 2, iw


def _stem_content_top_y() -> float:
    """Y for the tier‑7 stem row cursor: gap + separator bar + matching gap below."""
    y6 = _effective_pyramid_interior_floor_y()
    g = TIER67_SEPARATOR_GAP_PX
    bar_h = g * TIER67_SEPARATOR_BAR_GAP_MULT
    return y6 + g + bar_h + g


def _pyramid_left_edge_angle_deg_bottom_to_top() -> float:
    """Clockwise SVG ``rotate`` angle so horizontal text aligns with base→apex on the visible left slant.

    Uses the tapered left edge from the apex down to the tier‑6 baseline so captions
    match the stroke above the stem.
    """
    yt = _pyramid_top_y()
    yb = _effective_pyramid_interior_floor_y()
    x_lt = _triangle_left_x(yt)
    x_lb = _triangle_left_x(yb)
    return math.degrees(math.atan2(yt - yb, x_lt - x_lb))


def _trapezoid_left_points(y0: float, y1: float, x_inner_right: float) -> list[tuple[float, float]]:
    """Trapezium for the leftmost league cell: slanted left (inset pyramid edge), vertical right."""
    return [
        (_triangle_left_x_interior(y0), y0),
        (_triangle_left_x_interior(y1), y1),
        (x_inner_right, y1),
        (x_inner_right, y0),
    ]


def _trapezoid_right_points(y0: float, y1: float, x_inner_left: float) -> list[tuple[float, float]]:
    """Trapezium for the rightmost league cell: vertical left, slanted right (inset pyramid edge)."""
    return [
        (x_inner_left, y0),
        (x_inner_left, y1),
        (_triangle_right_x_interior(y1), y1),
        (_triangle_right_x_interior(y0), y0),
    ]


def _trapezoid_both_points(y0: float, y1: float) -> list[tuple[float, float]]:
    """Trapezium when a single league spans the full tier (both inset pyramid slants)."""
    return [
        (_triangle_left_x_interior(y0), y0),
        (_triangle_left_x_interior(y1), y1),
        (_triangle_right_x_interior(y1), y1),
        (_triangle_right_x_interior(y0), y0),
    ]


@dataclass(frozen=True)
class BandLayout:
    """Horizontal strip geometry for one pyramid tier band."""

    tier_num: int
    band_top: float
    band_bottom: float
    band_center_y: float
    avail_w: float
    row_left_x: float
    cell_w_raw: float
    gap: float
    cell_w: float
    cell_h: float
    row_top_y: float


def compute_band_layout(
    tier_num: int,
    n: int,
    *,
    interior_width_y: float | None = None,
) -> BandLayout | None:
    """Shared layout for tier ``tier_num`` with ``n`` equal league slots.

    By default the playable width is the **narrower** of this band's top and bottom interior
    chords (so slots fit the full vertical extent). When ``interior_width_y`` is set,
    horizontal pitch uses the interior width at that *y* only — e.g. the band bottom
    for merit column templates so vertical dividers follow thirds of the wider lower edge.
    """
    if n <= 0:
        return None
    band_top, band_bottom = _pyramid_band_span(tier_num)
    bh = band_bottom - band_top
    band_center_y = (band_top + band_bottom) / 2
    inset = 7.0
    safe_w_top = _triangle_interior_width_at(band_top)
    safe_w_bottom = _triangle_interior_width_at(band_bottom)
    if interior_width_y is not None:
        chord_w = _triangle_interior_width_at(interior_width_y)
    else:
        chord_w = min(safe_w_top, safe_w_bottom)
    avail_w = max(40.0, chord_w - 2 * inset)
    cell_w_raw = avail_w / n
    gap = min(8.0, cell_w_raw * 0.06)
    cell_w = cell_w_raw - gap
    cell_h = bh - _pyramid_band_playable_vertical_trim_px()
    row_left_x = _pyramid_center_x() - avail_w / 2
    row_top_y = band_center_y - cell_h / 2
    return BandLayout(
        tier_num=tier_num,
        band_top=band_top,
        band_bottom=band_bottom,
        band_center_y=band_center_y,
        avail_w=avail_w,
        row_left_x=row_left_x,
        cell_w_raw=cell_w_raw,
        gap=gap,
        cell_w=cell_w,
        cell_h=cell_h,
        row_top_y=row_top_y,
    )


def _merit_equal_column_templates(
    leagues_by_tier: dict[int, list[LeagueData]],
    *,
    max_tier: int | None = None,
) -> dict[int, BandLayout]:
    """For each column count ``n`` (>= 2), layout from the **shallowest** tier with ``n`` leagues.

    Reusing ``row_left_x`` / ``cell_w_raw`` / ``cell_w`` across wider bands keeps vertical
    dividers plumb-aligned on merit pyramids (e.g. Eastern Counties 3 | 3). Horizontal
    pitch comes from each reference tier's **band bottom** (lower trapezium edge) so
    column thirds match the wider chord.
    """
    templates: dict[int, BandLayout] = {}
    t_cap = max_tier if max_tier is not None else PYRAMID_NUM_BANDS
    for t in range(1, t_cap + 1):
        row = leagues_by_tier.get(t, [])
        if not row:
            continue
        n_here = len(row)
        if n_here < 2 or n_here in templates:
            continue
        bh = _pyramid_band_height_px()
        band_top = _pyramid_top_y() + (t - 1) * bh
        band_bottom = band_top + bh
        bl = compute_band_layout(t, n_here, interior_width_y=band_bottom)
        if bl is not None:
            templates[n_here] = bl
    return templates


def cell_horizontal_extent(layout: BandLayout, index: int) -> tuple[float, float]:
    """Left / right x of league slot ``index`` (rectangular interior)."""
    cx_cell = layout.row_left_x + (index + 0.5) * layout.cell_w_raw
    left = cx_cell - layout.cell_w / 2
    return left, left + layout.cell_w


def _divide_span_into_cells(
    span_left: float, span_right: float, n: int
) -> list[tuple[float, float]]:
    """Split ``[span_left, span_right]`` into ``n`` equal slots using the same gap
    ratios as :func:`compute_band_layout` (for nested tiers 5–6 under a parent).
    """
    if n <= 0:
        return []
    avail_w = max(40.0, span_right - span_left)
    cell_w_raw = avail_w / n
    gap = min(8.0, cell_w_raw * 0.06)
    cell_w = cell_w_raw - gap
    cells: list[tuple[float, float]] = []
    for i in range(n):
        cx = span_left + (i + 0.5) * cell_w_raw
        x_rect = cx - cell_w / 2
        cells.append((x_rect, cell_w))
    return cells


def _apply_interior_column_gaps(
    cells: list[tuple[float, float]], gap: float
) -> list[tuple[float, float]]:
    """Inset shared boundaries between adjacent columns by ``gap / 2`` per side."""
    if len(cells) <= 1:
        return cells
    out: list[tuple[float, float]] = []
    for i, (x, w) in enumerate(cells):
        xl, xr = x, x + w
        if i > 0:
            xl += gap / 2
        if i < len(cells) - 1:
            xr -= gap / 2
        out.append((xl, max(40.0, xr - xl)))
    return out


def _divide_span_weighted(
    span_left: float,
    span_right: float,
    weights: list[float],
) -> list[tuple[float, float]]:
    """Split ``[span_left, span_right]`` proportionally with the same outer inset and
    inter-cell gaps as :func:`_divide_span_into_cells` (symmetric ``gap/2`` margins)."""
    n = len(weights)
    avail_w = max(40.0, span_right - span_left)
    if n == 0:
        return []
    if n == 1:
        gap = min(8.0, avail_w * 0.06)
        inner_w = max(40.0, avail_w - gap)
        return [(span_left + gap / 2, inner_w)]
    sum_w = sum(weights)
    if sum_w <= 0:
        return _divide_span_into_cells(span_left, span_right, n)
    cell_w_raw_equiv = avail_w / n
    gap = min(8.0, cell_w_raw_equiv * 0.06)
    inner_seg_budget = avail_w - n * gap
    raw_segments = [inner_seg_budget * (weights[i] / sum_w) for i in range(n)]
    cells: list[tuple[float, float]] = []
    x_cursor = span_left + gap / 2
    for i, seg_w in enumerate(raw_segments):
        cells.append((x_cursor, seg_w))
        x_cursor += seg_w
        if i < n - 1:
            x_cursor += gap
    return cells


def _outer_span_for_cell(
    index: int,
    n: int,
    cells: list[tuple[float, float]],
    y_ref: float,
) -> tuple[float, float]:
    """Return ``(x_min, x_max)`` for a league cell's **clipped trapezoid** footprint.

    ``cells[i]`` is ``(x_rect, cell_w)`` from the rectangular row layout (same as
    used for tier band rendering). Outer columns use :func:`_triangle_left_x_interior` /
    :func:`_triangle_right_x_interior` at ``y_ref``; interior boundaries use the vertical
    midline between adjacent rectangular interiors.
    """
    if n <= 0 or index < 0 or index >= n:
        return 0.0, 0.0
    x_rect, cell_w = cells[index]
    xr = x_rect + cell_w
    if n == 1:
        return _triangle_left_x_interior(y_ref), _triangle_right_x_interior(y_ref)
    if index == 0:
        left = _triangle_left_x_interior(y_ref)
        x_next = cells[1][0]
        right = (xr + x_next) / 2
        return left, right
    if index == n - 1:
        x_prev, w_prev = cells[index - 1]
        left = (x_prev + w_prev + x_rect) / 2
        right = _triangle_right_x_interior(y_ref)
        return left, right
    x_prev, w_prev = cells[index - 1]
    x_next = cells[index + 1][0]
    left = (x_prev + w_prev + x_rect) / 2
    right = (xr + x_next) / 2
    return left, right


def _nl2_third_spans(n4: int) -> list[tuple[float, float]] | None:
    """Canvas x-ranges of the tile columns when the ``n4`` NL2 leagues map 1:1 onto them."""
    lay = _layout()
    if not lay.nl2_tile_columns or lay.grid is None or n4 != lay.grid[1]:
        return None
    edges = [0.0, *_grid_seams_x(), _effective_canvas_width_px()]
    return [(edges[i], edges[i + 1]) for i in range(n4)]


@dataclass(frozen=True)
class NestedTier56Layout:
    """Tier 4–6 horizontal geometry: proportional NL2 columns from tier‑6 weights."""

    tier4_order: tuple[LeagueData, ...]
    tier4_rects: dict[str, tuple[float, float]]
    tier5_order: tuple[LeagueData, ...]
    tier5_rects: dict[str, tuple[float, float]]
    tier6_order: tuple[LeagueData, ...]
    tier6_rects: dict[str, tuple[float, float]]


def _tier6_leaf_horizontal_weight(lg: LeagueData) -> float:
    """Positive weight for proportional column widths (broader leagues → wider slices)."""
    return float(max(8, lg.team_count))


def compute_nested_tier56_layout(
    leagues_by_tier: dict[int, list[LeagueData]],
    slots: dict[tuple[int, str], float],
    *,
    parent_overrides: StemParentOverrides | None = None,
) -> NestedTier56Layout | None:
    """Allocate tiers 4–6 horizontally from tier‑6 leaf weights + feeder tree.

    Tier 6 bands define fractional widths along each row's ``avail_w``; tier 5 splits
    each NL2 column among Regional 1 leagues weighted by descendant tier‑6 totals;
    tier 4 NL2 columns span the union of those fractions. Falls back (returns ``None``)
    when feeder coverage does not match every tier‑5 / tier‑6 league on disk.
    """
    t4_ordered = _ordered_tier_leagues(4, leagues_by_tier, slots)
    if not t4_ordered:
        return None

    n4 = len(t4_ordered)

    t4_to_t5 = _parents_for_child_tier(parent_overrides, 5)
    t5_to_t6 = _parents_for_child_tier(parent_overrides, 6)

    tier6_by_feeder = _leagues_by_feeder_key(leagues_by_tier.get(6, []))
    tier5_by_feeder = _leagues_by_feeder_key(leagues_by_tier.get(5, []))

    tier6_ordered: list[LeagueData] = []
    tier6_parent_nl2: list[str] = []
    tier6_parent_r1: list[str] = []

    for nl2 in t4_ordered:
        nk = nl2.league_name
        r1_names = _cluster_feeder_child_names(
            t4_to_t5.get(_feeder_match_key(nk), []),
            leagues_by_tier,
            5,
        )
        for r1_name in r1_names:
            r2_names = _cluster_feeder_child_names(
                t5_to_t6.get(_feeder_match_key(r1_name), []),
                leagues_by_tier,
                6,
            )
            for r2_name in r2_names:
                lg = tier6_by_feeder.get(_feeder_match_key(r2_name))
                if lg is not None:
                    tier6_ordered.append(lg)
                    tier6_parent_nl2.append(nk)
                    tier6_parent_r1.append(r1_name)

    mapped_t6_names = {lg.league_name for lg in tier6_ordered}
    all_t6 = {lg.league_name for lg in leagues_by_tier.get(6, [])}
    if mapped_t6_names != all_t6:
        logger.warning(
            "Tier 6 leagues with no parent given or inferred in tier_mappings %s — "
            "using equal-width pyramid.",
            sorted(all_t6 - mapped_t6_names),
        )
        return None

    tier5_expected_names: list[str] = []
    for nl2 in t4_ordered:
        r1_names = _cluster_feeder_child_names(
            t4_to_t5.get(_feeder_match_key(nl2.league_name), []),
            leagues_by_tier,
            5,
        )
        for r1_name in r1_names:
            lg5 = tier5_by_feeder.get(_feeder_match_key(r1_name))
            if lg5 is not None:
                tier5_expected_names.append(lg5.league_name)
    mapped_t5_names = set(tier5_expected_names)
    all_t5 = {lg.league_name for lg in leagues_by_tier.get(5, [])}
    if mapped_t5_names != all_t5:
        logger.warning(
            "Tier 5 leagues with no parent given or inferred in tier_mappings %s — "
            "using equal-width pyramid.",
            sorted(all_t5 - mapped_t5_names),
        )
        return None

    weights = [_tier6_leaf_horizontal_weight(lg) for lg in tier6_ordered]
    tw = sum(weights)
    cumfrac = [0.0]
    for w in weights:
        cumfrac.append(cumfrac[-1] + w / tw)

    lay4 = compute_band_layout(4, 1)
    lay4_slots = compute_band_layout(4, n4)
    lay5_ref = compute_band_layout(5, 1)
    lay6_ref = compute_band_layout(6, 1)
    if lay4 is None or lay4_slots is None or lay5_ref is None or lay6_ref is None:
        return None

    gap_t4 = lay4_slots.gap
    inner_left_t4 = lay4.row_left_x + gap_t4 / 2
    inner_avail_t4 = lay4.avail_w - gap_t4

    seam_xs = sorted(_instagram_seam_xs_cv.get())
    thirds = len(seam_xs) == n4 - 1 and all(
        inner_left_t4 < s < inner_left_t4 + inner_avail_t4 for s in seam_xs
    )
    tier4_cells_list: list[tuple[float, float]] = []
    for i_nl2, nl2 in enumerate(t4_ordered):
        nk = nl2.league_name
        idxs = [i for i, nm in enumerate(tier6_parent_nl2) if nm == nk]
        if not idxs:
            logger.warning("No tier 6 leaves under NL2 %r — using equal-width pyramid.", nk)
            return None
        if thirds:
            # Instagram grid: each NL2 owns one column of tiles, bounded by the seams.
            edges = [inner_left_t4, *seam_xs, inner_left_t4 + inner_avail_t4]
            xl, xr = edges[i_nl2], edges[i_nl2 + 1]
        else:
            lam_a = cumfrac[idxs[0]]
            lam_b = cumfrac[idxs[-1] + 1]
            xl = inner_left_t4 + lam_a * inner_avail_t4
            xr = inner_left_t4 + lam_b * inner_avail_t4
        tier4_cells_list.append((xl, xr - xl))

    thirds = _nl2_third_spans(n4)
    if thirds is not None:
        row_l, row_r = inner_left_t4, inner_left_t4 + inner_avail_t4
        inner_edges = [a for a, _b in thirds[1:]]
        if all(row_l < e < row_r for e in inner_edges):
            edges = [row_l, *inner_edges, row_r]
            tier4_cells_list = [(edges[i], edges[i + 1] - edges[i]) for i in range(n4)]

    tier4_cells_list = _apply_interior_column_gaps(tier4_cells_list, gap_t4)
    tier4_rects = {nl2.league_name: tier4_cells_list[i] for i, nl2 in enumerate(t4_ordered)}

    y_alloc5 = lay5_ref.band_center_y
    y_alloc6 = lay6_ref.band_center_y

    tier5_order_list: list[LeagueData] = []
    tier5_rects: dict[str, tuple[float, float]] = {}

    for i_nl2, nl2 in enumerate(t4_ordered):
        outer_l, outer_r = _outer_span_for_cell(i_nl2, n4, tier4_cells_list, y_alloc5)
        r1_feed = _cluster_feeder_child_names(
            t4_to_t5.get(_feeder_match_key(nl2.league_name), []),
            leagues_by_tier,
            5,
        )
        r1_kids: list[LeagueData] = []
        for r1_name in r1_feed:
            lg = tier5_by_feeder.get(_feeder_match_key(r1_name))
            if lg is None:
                logger.warning("Missing tier 5 league %r under NL2 %r.", r1_name, nl2.league_name)
                return None
            r1_kids.append(lg)
        child_weights = [
            sum(
                weights[i]
                for i in range(len(tier6_ordered))
                if _feeder_match_key(tier6_parent_r1[i]) == _feeder_match_key(rlg.league_name)
            )
            for rlg in r1_kids
        ]
        child_weights = [max(1.0, w) for w in child_weights]
        cells = _divide_span_weighted(outer_l, outer_r, child_weights)
        if len(cells) != len(r1_kids):
            return None
        for lg, cell in zip(r1_kids, cells, strict=False):
            tier5_rects[lg.league_name] = cell
            tier5_order_list.append(lg)

    if [lg.league_name for lg in tier5_order_list] != tier5_expected_names:
        return None

    tier5_cells_ordered = [tier5_rects[lg.league_name] for lg in tier5_order_list]
    n5 = len(tier5_cells_ordered)

    tier6_order_list: list[LeagueData] = []
    tier6_rects: dict[str, tuple[float, float]] = {}

    name_to_idx = {lg.league_name: i for i, lg in enumerate(tier6_ordered)}
    for j, r1 in enumerate(tier5_order_list):
        outer_l, outer_r = _outer_span_for_cell(j, n5, tier5_cells_ordered, y_alloc6)
        r2_feed = _cluster_feeder_child_names(
            t5_to_t6.get(_feeder_match_key(r1.league_name), []),
            leagues_by_tier,
            6,
        )
        kids: list[LeagueData] = []
        for r2_name in r2_feed:
            lg = tier6_by_feeder.get(_feeder_match_key(r2_name))
            # JSON parent maps may list alternate RFU namesakes for the same branch (e.g.
            # Midlands West vs West Midlands); absent slots are skipped so each season only
            # uses the entries that actually appear on disk.
            if lg is not None:
                kids.append(lg)
        if not kids:
            logger.warning(
                "No tier 6 leagues on disk for feeder children of %r — using equal-width pyramid.",
                r1.league_name,
            )
            return None
        cw = [max(1.0, weights[name_to_idx[lg.league_name]]) for lg in kids]
        cells = _divide_span_weighted(outer_l, outer_r, cw)
        if len(cells) != len(kids):
            return None
        for lg, cell in zip(kids, cells, strict=False):
            tier6_rects[lg.league_name] = cell
            tier6_order_list.append(lg)

    if [lg.league_name for lg in tier6_order_list] != [lg.league_name for lg in tier6_ordered]:
        return None

    return NestedTier56Layout(
        tier4_order=tuple(t4_ordered),
        tier4_rects=tier4_rects,
        tier5_order=tuple(tier5_order_list),
        tier5_rects=tier5_rects,
        tier6_order=tuple(tier6_order_list),
        tier6_rects=tier6_rects,
    )


def _mens_merge_hybrid_band_layout(
    tier_num: int,
    leagues: list[LeagueData],
    nested: NestedTier56Layout,
) -> tuple[list[LeagueData], dict[str, tuple[float, float]]] | None:
    """Scale nested national geometry horizontally; place merit leagues in an equal-width strip.

    ``pyramid_All_Leagues`` merges county merit rows into tiers 4–6. Without this, extra merit
    names force :func:`compute_nested_tier56_layout` to bail and every column becomes equal
    width, breaking alignment with the national NL2 / Regional grid.
    """
    nat = [lg for lg in leagues if lg.merit_geocoded_competition is None]
    mer = [lg for lg in leagues if lg.merit_geocoded_competition is not None]
    if not mer or not nat:
        return None
    if tier_num == 4:
        order = nested.tier4_order
        rects = nested.tier4_rects
    elif tier_num == 5:
        order = nested.tier5_order
        rects = nested.tier5_rects
    elif tier_num == 6:
        order = nested.tier6_order
        rects = nested.tier6_rects
    else:
        return None
    nat_names = {lg.league_name for lg in nat}
    if nat_names != {lg.league_name for lg in order} or len(nat) != len(order):
        return None
    nat_ordered = list(order)
    mer_sorted = sorted(mer, key=lambda lg: (lg.league_name.lower(), lg.league_name))
    n_nat = len(nat_ordered)
    n_mer = len(mer_sorted)
    n_tot = n_nat + n_mer
    lay = compute_band_layout(tier_num, n_tot)
    if lay is None:
        return None
    gap = lay.gap
    inner_left = lay.row_left_x + gap / 2
    inner_avail = max(40.0, lay.avail_w - gap)
    w_nat = inner_avail * n_nat / n_tot
    w_mer = inner_avail * n_mer / n_tot
    xs = [rects[lg.league_name][0] for lg in nat_ordered]
    ws = [rects[lg.league_name][1] for lg in nat_ordered]
    x_min = min(xs)
    x_max = max(x + w for x, w in zip(xs, ws, strict=False))
    span = x_max - x_min
    scale = w_nat / span if span > 1e-9 else 0.0
    out_rects: dict[str, tuple[float, float]] = {}
    for lg in nat_ordered:
        x, w = rects[lg.league_name]
        out_rects[lg.league_name] = (inner_left + (x - x_min) * scale, w * scale)
    mer_left = inner_left + w_nat
    mer_cells = _divide_span_into_cells(mer_left, mer_left + w_mer, n_mer)
    for lg, (x, w) in zip(mer_sorted, mer_cells, strict=False):
        out_rects[lg.league_name] = (x, w)
    leagues_ordered = nat_ordered + mer_sorted
    return leagues_ordered, out_rects


@dataclass(frozen=True)
class WomensNestedLayout:
    """Visual bands 1–6 geometry for ``--womens`` (tier 7+ stem omitted)."""

    tier_orders: dict[int, tuple[LeagueData, ...]]
    tier_rects: dict[int, dict[str, tuple[float, float]]]


def _womens_geo_tail_raw(league_name: str, tier_band: int) -> str:
    """RFU geography after stripping this visual band's ``Women's …`` title prefix."""
    name = _strip_league_title_sponsors(league_name).strip()
    remainder: str | None = None
    for prefix in _WOMENS_LEAGUE_PREFIXES_BY_VISIBLE_TIER.get(tier_band, ()):
        if name.casefold() == prefix.casefold():
            return ""
        full = prefix + " "
        if name.casefold().startswith(full.casefold()):
            remainder = name[len(prefix) + 1 :].strip()
            break
    if remainder is None:
        lowered = name.casefold()
        if lowered.startswith("women's"):
            remainder = name.partition("women's")[2].lstrip().strip()
        else:
            remainder = name
    return _strip_trailing_numeric_suffix(remainder.strip())


def _womens_remainder_prefix_anchor_ok(parent_cf: str, child_cf: str) -> bool:
    """True when ``parent_cf`` prefixes ``child_cf`` before a finer subdivision."""
    if not parent_cf:
        return False
    if not child_cf.startswith(parent_cf):
        return False
    if len(child_cf) == len(parent_cf):
        return True
    boundary = child_cf[len(parent_cf)]
    return boundary.isspace() or boundary == "("


def _womens_normalize_label_for_band(name: str, tier_band: int) -> str:
    """Comparable tail for JSON parent shorthand (digits stripped after prefix removal)."""
    return _womens_geo_tail_raw(name, tier_band).casefold()


def _match_womens_parent_override_label(
    parents: list[LeagueData],
    want_raw: str,
    ptier: int,
    *,
    child_league_name: str,
) -> LeagueData | None:
    """Resolve one ``women`` section parent entry against tier-(``ptier``) leagues."""
    want_raw = _strip_league_title_sponsors(want_raw).strip()
    if not want_raw:
        return None
    want_cf = want_raw.casefold()
    exact = [
        lg
        for lg in parents
        if _strip_league_title_sponsors(lg.league_name).strip().casefold() == want_cf
    ]
    if len(exact) == 1:
        return exact[0]
    elif len(exact) > 1:
        logger.warning(
            "Ambiguous women's parent override %r for %r (tier %d); skipping entry.",
            want_raw,
            child_league_name,
            ptier,
        )
        return None
    want_tail = _womens_normalize_label_for_band(want_raw, ptier)
    tails: list[tuple[str, LeagueData]] = []
    for p in parents:
        tails.append((_womens_normalize_label_for_band(p.league_name, p.tier_num), p))
    if want_tail != "":
        by_tail = [(t, lg) for t, lg in tails if want_tail == t]
        if len(by_tail) == 1:
            return by_tail[0][1]
        if len(by_tail) > 1:
            by_tail_sorted = sorted(by_tail, key=lambda it: (-len(it[0]), it[1].league_name))
            return by_tail_sorted[0][1]
        suff = [(t, lg) for t, lg in tails if t.endswith(want_tail) or want_tail.endswith(t)]
        suff = [(t, lg) for t, lg in suff if t and want_tail]
        if len(suff) == 1:
            return suff[0][1]
        if len(suff) > 1:
            suff.sort(key=lambda it: (-min(len(it[0]), len(want_tail)), it[1].league_name))
            return suff[0][1]
    logger.warning(
        "Women's parent override %r for %r does not match any tier-%d league; ignoring.",
        want_raw,
        child_league_name,
        ptier,
    )
    return None


def _womens_infer_parent_leagues(
    child: LeagueData,
    candidates: list[LeagueData],
) -> list[LeagueData]:
    """Infer feeder parent row by longest anchored geographic prefix on tails."""
    if not candidates:
        return []
    child_cf = _womens_geo_tail_raw(child.league_name, child.tier_num).casefold()
    if not child_cf:
        return []
    best_score = -1
    winners: list[LeagueData] = []
    for p in candidates:
        p_cf = _womens_geo_tail_raw(p.league_name, p.tier_num).casefold()
        if not _womens_remainder_prefix_anchor_ok(p_cf, child_cf):
            continue
        sc = len(p_cf)
        if sc > best_score:
            best_score = sc
            winners = [p]
        elif sc == best_score:
            winners.append(p)
    if winners:
        if len(winners) > 1:
            winners.sort(key=lambda lg: lg.league_name)
            return [winners[0]]
        return winners

    wc = child_cf.strip()
    if wc == "east" or wc.startswith("east ") or wc.startswith("east("):
        mids: list[tuple[int, LeagueData]] = []
        for p in candidates:
            p_cf_all = _womens_geo_tail_raw(p.league_name, p.tier_num).casefold()
            if "midlands" in p_cf_all:
                mids.append((len(p_cf_all), p))
        if mids:
            mids.sort(key=lambda kv: (-kv[0], kv[1].league_name))
            return [mids[0][1]]

    fc_head = child_cf.split("(", maxsplit=1)[0].strip()
    if fc_head.startswith("midlands"):
        mids2: list[tuple[int, LeagueData]] = []
        for p in candidates:
            p_cf_all = _womens_geo_tail_raw(p.league_name, p.tier_num).casefold()
            p_head = p_cf_all.split("(", maxsplit=1)[0].strip()
            if p_head.startswith("midlands"):
                mids2.append((len(p_cf_all), p))
        if mids2:
            mids2.sort(key=lambda kv: (-kv[0], kv[1].league_name))
            return [mids2[0][1]]

    if " " in fc_head:
        cl: list[tuple[int, LeagueData]] = []
        for p in candidates:
            p_cf_all = _womens_geo_tail_raw(p.league_name, p.tier_num).casefold()
            p_head = p_cf_all.split("(", maxsplit=1)[0].strip()
            if p_head == fc_head:
                cl.append((len(p_cf_all), p))
        if cl:
            cl.sort(key=lambda kv: (-kv[0], kv[1].league_name))
            return [cl[0][1]]

    return []


def _bridge_womens_midlands_championship_to_north_band2(
    child: LeagueData,
    tier_2_parents: list[LeagueData],
) -> list[LeagueData]:
    """Tier-3 Midlands Championship nests under tier-2 North (RFU pyramid split convention)."""
    if child.tier_num != 3 or not tier_2_parents:
        return []
    cf = _womens_geo_tail_raw(child.league_name, child.tier_num).casefold()
    if not cf.startswith("midlands"):
        return []
    north_parents = sorted(
        (
            lg
            for lg in tier_2_parents
            if _womens_geo_tail_raw(lg.league_name, lg.tier_num).casefold().startswith("north")
        ),
        key=lambda lg: lg.league_name,
    )
    return [north_parents[0]] if north_parents else []


def _resolve_womens_feeder_parents(
    child: LeagueData,
    leagues_by_tier: dict[int, list[LeagueData]],
    womens_overrides: StemParentOverrides | None,
) -> list[LeagueData]:
    """JSON ``women`` section wins; else prefix inference on tier-(N−1) row.

    Used only for feeder bands ``2``–``4`` (Championship / NC1); bands ``5``–``6`` do not call this.
    """
    ptier = child.tier_num - 1
    if ptier < 1:
        return []
    parents_here = list(leagues_by_tier.get(ptier, ()))
    key = (child.tier_num, child.league_name)
    ovs = womens_overrides or {}
    if key in ovs:
        specs = ovs[key]
        if not specs:
            return []
        matched: list[LeagueData] = []
        seen: set[tuple[int, str]] = set()
        for want_raw in specs:
            p = _match_womens_parent_override_label(
                parents_here,
                want_raw,
                ptier,
                child_league_name=child.league_name,
            )
            if p is None:
                continue
            pk = (p.tier_num, p.league_name)
            if pk not in seen:
                seen.add(pk)
                matched.append(p)
        return matched
    if ptier == 1:
        return parents_here
    inferred = _womens_infer_parent_leagues(child, parents_here)
    if inferred:
        return inferred
    if child.tier_num == 3:
        bridged = _bridge_womens_midlands_championship_to_north_band2(child, parents_here)
        if bridged:
            return bridged
    return []


def compute_womens_nested_layout(
    leagues_by_tier: dict[int, list[LeagueData]],
    womens_overrides: StemParentOverrides | None,
) -> WomensNestedLayout | None:
    """Taper women's bands 1–4 only: Premiership → Championship → NC1.

    Uses :func:`_outer_span_for_cell` and :func:`_divide_span_weighted` under inferred or JSON
    feeder links for bands ``2``–``4``. Bands ``5``–``6`` (NC2, NC3) are equal-width rows with
    no parent–child geometry — RFU promotion mapping between NC1 and NC2 is not encoded here.
    """

    parent_map: dict[tuple[int, str], tuple[LeagueData, ...]] = {}
    for tier in range(2, 5):
        for lg in leagues_by_tier.get(tier, ()):
            plist = _resolve_womens_feeder_parents(lg, leagues_by_tier, womens_overrides)
            if not plist:
                return None
            parent_map[(tier, lg.league_name)] = tuple(plist)

    children_by: dict[tuple[int, str], list[LeagueData]] = defaultdict(list)
    for tier in range(2, 5):
        for lg in leagues_by_tier.get(tier, ()):
            p0 = parent_map[(tier, lg.league_name)][0]
            children_by[(p0.tier_num, p0.league_name)].append(lg)
    for k in children_by:
        children_by[k].sort(key=lambda x: x.league_name)

    sw_memo: dict[tuple[int, str], float] = {}

    def subtree_w(lg: LeagueData) -> float:
        key = (lg.tier_num, lg.league_name)
        if key in sw_memo:
            return sw_memo[key]
        kids = children_by.get((lg.tier_num, lg.league_name), ())
        if not kids:
            sw_memo[key] = 1.0
            return 1.0
        v = sum(subtree_w(c) for c in kids)
        sw_memo[key] = v
        return v

    tier_orders_acc: dict[int, list[LeagueData]] = {t: [] for t in range(1, 7)}
    tier_rects_acc: dict[int, dict[str, tuple[float, float]]] = {}

    tier1_parents = sorted(leagues_by_tier.get(1, ()), key=lambda lg: lg.league_name)
    if not tier1_parents:
        logger.warning("Women's pyramid: no tier-1 league — using equal-width layout.")
        return None

    n1 = len(tier1_parents)
    lay1 = compute_band_layout(1, n1)
    if lay1 is None:
        return None
    rects1: dict[str, tuple[float, float]] = {}
    for i, lg in enumerate(tier1_parents):
        cx_cell = lay1.row_left_x + (i + 0.5) * lay1.cell_w_raw
        x_rect = cx_cell - lay1.cell_w / 2
        rects1[lg.league_name] = (x_rect, lay1.cell_w)
    tier_orders_acc[1] = list(tier1_parents)
    tier_rects_acc[1] = rects1

    parent_row = tier1_parents
    parent_rects = rects1
    parent_tier = 1

    for child_tier in range(2, 5):
        lay_child = compute_band_layout(child_tier, 1)
        if lay_child is None:
            return None
        y_child = lay_child.band_center_y

        npc = len(parent_row)
        parent_cells_list = [parent_rects[lg.league_name] for lg in parent_row]

        child_order: list[LeagueData] = []
        rects_next: dict[str, tuple[float, float]] = {}

        for j, p in enumerate(parent_row):
            outer_l, outer_r = _outer_span_for_cell(j, npc, parent_cells_list, y_child)
            kids = children_by.get((parent_tier, p.league_name), [])
            if not kids:
                logger.warning(
                    "Women's pyramid: no children under %r (band %d) — using equal-width layout.",
                    p.league_name,
                    parent_tier,
                )
                return None
            weights = [max(1.0, subtree_w(c)) for c in kids]
            cells = _divide_span_weighted(outer_l, outer_r, weights)
            if len(cells) != len(kids):
                return None
            for c, cell in zip(kids, cells, strict=False):
                child_order.append(c)
                rects_next[c.league_name] = cell

        parent_row = child_order
        parent_rects = rects_next
        parent_tier = child_tier
        tier_orders_acc[child_tier] = child_order
        tier_rects_acc[child_tier] = rects_next

    for lower_tier in (5, 6):
        leagues_low = sorted(
            leagues_by_tier.get(lower_tier, ()),
            key=lambda lg: lg.league_name,
        )
        if not leagues_low:
            logger.warning(
                "Women's pyramid: no tier-%d leagues — using equal-width layout.",
                lower_tier,
            )
            return None
        lay_low = compute_band_layout(lower_tier, len(leagues_low))
        if lay_low is None:
            return None
        rects_low: dict[str, tuple[float, float]] = {}
        for i, lg in enumerate(leagues_low):
            cx_cell = lay_low.row_left_x + (i + 0.5) * lay_low.cell_w_raw
            x_rect = cx_cell - lay_low.cell_w / 2
            rects_low[lg.league_name] = (x_rect, lay_low.cell_w)
        tier_orders_acc[lower_tier] = leagues_low
        tier_rects_acc[lower_tier] = rects_low

    tier_orders = {t: tuple(tier_orders_acc[t]) for t in range(1, 7)}
    return WomensNestedLayout(tier_orders=tier_orders, tier_rects=tier_rects_acc)


def _ordered_tier_leagues(
    tier_num: int,
    leagues_by_tier: dict[int, list[LeagueData]],
    slots: dict[tuple[int, str], float],
) -> list[LeagueData]:
    leagues = leagues_by_tier.get(tier_num, [])
    return sorted(leagues, key=lambda lg: slots.get((lg.tier_num, lg.league_name), 0.5))


# ---------------------------------------------------------------------------
# Logo grid sizing within a league cell
# ---------------------------------------------------------------------------


def _crest_slot_team_name_font_scale(tier_num: int) -> float:
    """Scale crest-slot team labels down for dense Counties (tier 7+) grids."""
    if tier_num <= 6:
        return 1.0
    return max(0.2, 0.38 - (tier_num - 7) * 0.058)


def _best_grid(n: int, box_w: float, box_h: float) -> tuple[int, int, float]:
    """Pick (cols, rows, logo_size) maximising logo_size while covering ``n``
    items within a box of ``box_w × box_h``."""
    if n <= 0:
        return (1, 1, 0.0)

    best_cols, best_rows, best_size = 1, n, 0.0
    # Try a sensible range of column counts; the optimum is near
    # ``sqrt(n * box_w / box_h)`` but we sweep widely to be safe.
    max_cols = max(1, n)
    for cols in range(1, max_cols + 1):
        rows = math.ceil(n / cols)
        size = min(box_w / cols, box_h / rows)
        if size > best_size:
            best_size = size
            best_cols, best_rows = cols, rows
    return (best_cols, best_rows, best_size)


def _grid_row_horizontal_offset_px(
    row_index: int, cols: int, n_slots: int, logo_size: float
) -> float:
    """Centre incomplete rows horizontally within ``cols × logo_size``."""
    remaining = n_slots - row_index * cols
    n_this_row = min(cols, max(0, remaining))
    if n_this_row <= 0 or n_this_row >= cols:
        return 0.0
    return (cols - n_this_row) * logo_size / 2.0


GRID_SEAM_CREST_MARGIN_PX = 5.0


def _seam_dodged_slot_xs(
    slot_xs: list[float], size: float, pad: float, lo: float, hi: float
) -> list[float]:
    """Slide crest slots in one grid row so no vertical tile seam cuts a crest.

    For each seam crossing a crest, either the crests up to it shift left or the crests from
    it onward shift right (smaller move first), staying within ``[lo, hi]``; failing that the
    whole row shifts. Rows that cannot be cleared keep their original positions.
    """
    seams = _grid_seams_x()
    if not seams or not slot_xs:
        return slot_xs
    m = GRID_SEAM_CREST_MARGIN_PX

    def first_hit(xs: list[float], s: float) -> int | None:
        for i, x in enumerate(xs):
            if x + pad - m < s < x + size - pad + m:
                return i
        return None

    def fits(xs: list[float]) -> bool:
        return min(xs) + pad >= lo - 0.5 and max(xs) + size - pad <= hi + 0.5

    xs = list(slot_xs)
    for s in seams:
        i = first_hit(xs, s)
        if i is None:
            continue
        d_left = xs[i] + size - pad + m - s
        d_right = s - (xs[i] + pad - m)
        options = [
            [x - d_left if j <= i else x for j, x in enumerate(xs)],
            [x + d_right if j >= i else x for j, x in enumerate(xs)],
            [x - d_left for x in xs],
            [x + d_right for x in xs],
        ]
        moves = [d_left, d_right, d_left, d_right]
        order = sorted(range(len(options)), key=lambda k: (moves[k], k))
        for k in order:
            cand = options[k]
            if fits(cand) and all(first_hit(cand, s2) is None for s2 in seams if s2 <= s):
                xs = cand
                break
    if any(first_hit(xs, s) is not None for s in seams):
        return slot_xs
    return xs


GRID_SEAM_MAX_CREST_SHRINK = 0.4
# Tiers 1..N may span tile seams (big crests read fine across a seam); no dodge or shrink.
GRID_SEAM_FREE_MAX_TIER = 3
GRID_SEAM_CREST_SHRINK_STEP = 0.25 / 12


def _crest_slot_pad_px(logo_size: float) -> float:
    return min(max(float(LEAGUE_LOGO_PADDING), logo_size * 0.06), logo_size * 0.12)


def _seam_fit_logo_size(
    logo_size: float,
    cols: int,
    rows: int,
    n_slots: int,
    content_mid_x: float,
    area_x: float,
    area_w: float,
) -> float:
    """Largest crest size (≤ ``logo_size``, ≥ ``1 - GRID_SEAM_MAX_CREST_SHRINK`` of it) whose rows
    can all be slid clear of the vertical tile seams by :func:`_seam_dodged_slot_xs`."""
    if not _grid_seams_x():
        return logo_size
    area_r = area_x + area_w
    steps = int(GRID_SEAM_MAX_CREST_SHRINK / GRID_SEAM_CREST_SHRINK_STEP + 1e-9)
    for k in range(steps + 1):
        size = logo_size * (1.0 - GRID_SEAM_CREST_SHRINK_STEP * k)
        grid_w = cols * size
        x0 = max(area_x, min(content_mid_x - grid_w / 2, area_r - grid_w))
        pad = _crest_slot_pad_px(size)
        ok = True
        for r in range(rows):
            n_row = max(0, min(cols, n_slots - r * cols))
            if n_row == 0:
                continue
            row_x = _grid_row_horizontal_offset_px(r, cols, n_slots, size)
            xs = [x0 + row_x + c * size for c in range(n_row)]
            dodged = _seam_dodged_slot_xs(xs, size, pad, area_x, area_r)
            if any(
                x + pad - GRID_SEAM_CREST_MARGIN_PX < s < x + size - pad + GRID_SEAM_CREST_MARGIN_PX
                for x in dodged
                for s in _grid_seams_x()
            ):
                ok = False
                break
        if ok:
            return size
    return logo_size


def _womens_league_logo_cap_px(cell_h: float, visible_tier: int) -> float:
    """Upper bound on crest tile edge for women's pyramid league cells."""
    abs_cap = _LEAGUE_LOGO_WOMENS_ABS_BY_BAND_MAX_TIER[-1][1]
    frac_cap = _LEAGUE_LOGO_WOMENS_CELL_FRAC_BY_BAND_MAX_TIER[-1][1]
    for mx, cap in _LEAGUE_LOGO_WOMENS_ABS_BY_BAND_MAX_TIER:
        if visible_tier <= mx:
            abs_cap = cap
            break
    for mx, fc in _LEAGUE_LOGO_WOMENS_CELL_FRAC_BY_BAND_MAX_TIER:
        if visible_tier <= mx:
            frac_cap = fc
            break
    return min(abs_cap, cell_h * frac_cap)


# ---------------------------------------------------------------------------
# SVG primitives
# ---------------------------------------------------------------------------


def _page_watermark_x(export_w: float, *, merit_crop_tx: float = 0.0) -> float:
    """Horizontal centre of the watermark in export coordinates.

    Midway between the right page margin and the top chord's right corner of the pyramid
    trapezoid (``merit_crop_tx`` maps canvas x into the cropped SVG viewBox).
    """
    margin = float(_layout().page_margin_x)
    corner_x = export_w - margin
    pyramid_top_right_x = _triangle_right_x(_pyramid_top_y()) + merit_crop_tx
    return (corner_x + pyramid_top_right_x) / 2.0


def _page_watermark_svg(
    export_w: float, y: float, page_bg: str, *, merit_crop_tx: float = 0.0
) -> list[str]:
    """Domain label in the title strip (export coordinates, above the pyramid)."""
    fill = _watermark_fill_for_page_bg(page_bg)
    return [
        _svg_text(
            WATERMARK_DOMAIN,
            _page_watermark_x(export_w, merit_crop_tx=merit_crop_tx),
            y,
            fill=fill,
            size=WATERMARK_FONT_SIZE,
            weight="500",
            anchor="middle",
        ),
    ]


HERO_SEASON_ACCENT = "#5fd0e0"
FOOTER_DOMAIN_FILL = "#e4ecf7"
FOOTER_CREDIT_FILL = "#8193ae"


def _page_background_svg(width: float, height: float, page_bg: str) -> str:
    """Flat page colour plus a soft radial lift behind the upper pyramid."""
    lift = _mix_hex_colors(page_bg, "#3a6ea8", 0.22)
    return (
        '<defs><radialGradient id="pyrPageGlow" cx="0.5" cy="0.28" r="0.75">'
        f'<stop offset="0" stop-color="{lift}"/>'
        f'<stop offset="1" stop-color="{page_bg}"/>'
        "</radialGradient></defs>"
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="{page_bg}"/>'
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="url(#pyrPageGlow)"/>'
    )


def _svg_spaced_text(
    text: str,
    x: float,
    y: float,
    *,
    fill: str,
    size: float,
    weight: str,
    family: str,
    spacing: float,
    anchor: str = "middle",
) -> str:
    return (
        f'<text x="{x:.2f}" y="{y:.2f}" font-family="{family}" font-size="{size:.2f}" '
        f'font-weight="{weight}" fill="{fill}" text-anchor="{anchor}" '
        f'letter-spacing="{spacing:.2f}" dominant-baseline="middle">{xml_escape(text)}</text>'
    )


_HERO_LEGEND_CAPTION = "RFU AREAS (REGIONAL 1+)"
_HERO_LEGEND_ITEM_GAP = 44.0
_HERO_LEGEND_SWATCH_W = 40.0
_HERO_LEGEND_FONT_PX = 28.0
_HERO_LEGEND_MERIT_LABEL = "Merit league"
_HERO_LEGEND_MERIT_SWATCH_W = 52.0
_HERO_MERIT_LEGEND_CAPTION = "MERIT COMPETITIONS"
#: Second legend row below the RFU areas; the title strip grows by this much when it is shown.
HERO_MERIT_LEGEND_ROW_PX = 58.0


def _hero_legend_item_widths(*, show_merit_legend: bool) -> list[float]:
    font = _HERO_LEGEND_FONT_PX
    widths = [len(_HERO_LEGEND_CAPTION) * font * 0.5]
    widths += [
        _HERO_LEGEND_SWATCH_W + 12.0 + len(name) * font * 0.5 for name in REGION_ACCENT_COLORS
    ]
    if show_merit_legend:
        widths.append(
            _HERO_LEGEND_MERIT_SWATCH_W + 12.0 + len(_HERO_LEGEND_MERIT_LABEL) * font * 0.5
        )
    return widths


def _hero_merit_legend_item_widths(competitions: Sequence[str]) -> list[float]:
    font = _HERO_LEGEND_FONT_PX
    widths = [len(_HERO_MERIT_LEGEND_CAPTION) * font * 0.5]
    widths += [
        _HERO_LEGEND_MERIT_SWATCH_W + 12.0 + len(merit_competition_display_name(c)) * font * 0.5
        for c in competitions
    ]
    return widths


def _hero_merit_legend_svg(cx: float, legend_y: float, competitions: Sequence[str]) -> list[str]:
    """One row of dashed competition swatches (matching the merit cells) centred on ``cx``."""
    font = _HERO_LEGEND_FONT_PX
    gap = _HERO_LEGEND_ITEM_GAP
    sw_w, sw_h = _HERO_LEGEND_MERIT_SWATCH_W, 24.0
    widths = _hero_merit_legend_item_widths(competitions)
    x = cx - (sum(widths) + gap * (len(widths) - 1)) / 2.0
    out = [
        _svg_spaced_text(
            _HERO_MERIT_LEGEND_CAPTION,
            x,
            legend_y,
            fill=FOOTER_CREDIT_FILL,
            size=font * 0.86,
            weight="600",
            family=FONT_HEADING,
            spacing=2.0,
            anchor="start",
        )
    ]
    x += widths[0] + gap
    for comp, w_item in zip(competitions, widths[1:], strict=True):
        sy = legend_y - sw_h / 2
        out.append(_svg_rect(x, sy, sw_w, sw_h, fill=MERIT_COMPETITION_COLORS[comp], rx=4.0))
        out.append(
            _svg_text(
                merit_competition_display_name(comp),
                x + sw_w + 12.0,
                legend_y,
                fill="#dbe4f0",
                size=font,
                weight="500",
                anchor="start",
            )
        )
        x += w_item + gap
    return out


def _hero_header_half_width(
    *,
    main_title: str,
    info_line: str,
    show_region_legend: bool,
    show_merit_legend: bool,
) -> float:
    """Estimated half extent of :func:`_hero_header_svg` about its centre ``x``."""
    title_w = len(main_title) * (HERO_TITLE_FONT_PX * 0.52 + 4.0)
    info_w = len(info_line) * 30.0 * 0.5
    legend_w = 0.0
    if show_region_legend:
        widths = _hero_legend_item_widths(show_merit_legend=show_merit_legend)
        legend_w = sum(widths) + _HERO_LEGEND_ITEM_GAP * (len(widths) - 1)
    return max(title_w, info_w, legend_w) / 2.0


def _hero_header_svg(
    cx: float,
    *,
    main_title: str,
    subtitle_text: str,
    stats_text: str,
    season_label: str,
    subtitle_fill: str,
    merit_highlight: bool = False,
    show_region_legend: bool = True,
    show_merit_legend: bool = False,
    merit_competitions: Sequence[str] = (),
) -> list[str]:
    """Season pill, large Oswald title, subtitle + stats line and the RFU area legend.

    With ``merit_competitions`` the generic merit swatch is replaced by a second row listing each
    competition's colour (the caller grows ``title_strip_height`` by
    :data:`HERO_MERIT_LEGEND_ROW_PX`).
    """
    if _layout().header_style == "grid":
        return _grid_header_svg(
            cx,
            main_title=main_title,
            subtitle_text=subtitle_text,
            stats_text=stats_text,
            season_label=season_label,
            subtitle_fill=subtitle_fill,
            show_region_legend=show_region_legend,
            show_merit_legend=show_merit_legend,
        )
    top = float(PAGE_MARGIN_TOP)
    out: list[str] = []
    pill_text = f"{season_label} SEASON"
    pill_w = len(pill_text) * 21.0 + 70.0
    pill_h = 56.0
    pill_y = top + 30.0
    out.append(
        f'<rect x="{cx - pill_w / 2:.2f}" y="{pill_y - pill_h / 2:.2f}" width="{pill_w:.2f}" '
        f'height="{pill_h:.2f}" rx="{pill_h / 2:.2f}" fill="{HERO_SEASON_ACCENT}" '
        f'fill-opacity="0.12" stroke="{HERO_SEASON_ACCENT}" stroke-width="2"/>'
    )
    out.append(
        _svg_spaced_text(
            pill_text,
            cx,
            pill_y + 1.0,
            fill=HERO_SEASON_ACCENT,
            size=30.0,
            weight="600",
            family=FONT_HEADING,
            spacing=6.0,
        )
    )
    out.append(
        _svg_spaced_text(
            main_title,
            cx,
            top + 128.0,
            fill=TITLE_TEXT,
            size=HERO_TITLE_FONT_PX,
            weight="700",
            family=FONT_HEADING,
            spacing=4.0,
        )
    )
    sep = "  ·  "
    line_y = top + 208.0
    if merit_highlight:
        out.append(
            _svg_text_tspans(
                cx,
                line_y,
                (
                    ("Men's pyramid + ", subtitle_fill),
                    (
                        "merit leagues",
                        TITLE_TEXT if show_region_legend else MERIT_MERGED_LEAGUE_CELL_BG_MENS,
                    ),
                    (f"{sep}{stats_text}", subtitle_fill),
                ),
                size=30.0,
                weight="500",
                anchor="middle",
            )
        )
    else:
        out.append(
            _svg_text(
                f"{subtitle_text}{sep}{stats_text}",
                cx,
                line_y,
                fill=subtitle_fill,
                size=30.0,
                weight="500",
                anchor="middle",
            )
        )
    if show_region_legend:
        legend_y = top + 268.0
        if merit_competitions:
            show_merit_legend = False
            out.extend(
                _hero_merit_legend_svg(cx, legend_y + HERO_MERIT_LEGEND_ROW_PX, merit_competitions)
            )
        caption = _HERO_LEGEND_CAPTION
        item_gap = _HERO_LEGEND_ITEM_GAP
        sw_w, sw_h = _HERO_LEGEND_SWATCH_W, 12.0
        font = _HERO_LEGEND_FONT_PX
        widths = _hero_legend_item_widths(show_merit_legend=show_merit_legend)
        merit_label = _HERO_LEGEND_MERIT_LABEL
        merit_sw_w, merit_sw_h = _HERO_LEGEND_MERIT_SWATCH_W, 24.0
        total = sum(widths) + item_gap * (len(widths) - 1)
        x = cx - total / 2.0
        out.append(
            _svg_spaced_text(
                caption,
                x,
                legend_y,
                fill=FOOTER_CREDIT_FILL,
                size=font * 0.86,
                weight="600",
                family=FONT_HEADING,
                spacing=2.0,
                anchor="start",
            )
        )
        x += widths[0] + item_gap
        for (name, color), w_item in zip(
            REGION_ACCENT_COLORS.items(), widths[1 : 1 + len(REGION_ACCENT_COLORS)], strict=True
        ):
            out.append(_svg_rect(x, legend_y - sw_h / 2, sw_w, sw_h, fill=color, rx=sw_h / 2))
            out.append(
                _svg_text(
                    name,
                    x + sw_w + 12.0,
                    legend_y,
                    fill="#dbe4f0",
                    size=font,
                    weight="500",
                    anchor="start",
                )
            )
            x += w_item + item_gap
        if show_merit_legend:
            sy = legend_y - merit_sw_h / 2
            out.append(_svg_rect(x, sy, merit_sw_w, merit_sw_h, fill=TIER_COLORS[9][0], rx=4.0))
            out.append(_merit_region_outline_svg(x, sy, merit_sw_w, merit_sw_h))
            out.append(
                _svg_text(
                    merit_label,
                    x + merit_sw_w + 12.0,
                    legend_y,
                    fill="#dbe4f0",
                    size=font,
                    weight="500",
                    anchor="start",
                )
            )
    return out


def _grid_middle_tile_span() -> tuple[float, float]:
    """Canvas x-range of the centre tile column in grid mode (whole page otherwise)."""
    w = _effective_canvas_width_px()
    lay = _layout()
    if lay.grid is None:
        return 0.0, w
    cols = lay.grid[1]
    c = cols // 2
    return w * c / cols, w * (c + 1) / cols


def _grid_centre_x(preferred_cx: float, half_width: float, pad: float) -> float:
    """``preferred_cx`` clamped so ``±half_width`` (+ ``pad``) stays inside the middle tile."""
    x0, x1 = _grid_middle_tile_span()
    lo, hi = x0 + pad + half_width, x1 - pad - half_width
    if lo > hi:
        return (x0 + x1) / 2.0
    return min(max(preferred_cx, lo), hi)


GRID_TITLE_FONT_PX = 134.0
GRID_TITLE_LINE_HEIGHT = 1.0
GRID_PILL_FONT_PX = 36.0
GRID_STATS_FONT_PX = 33.0
GRID_LEGEND_FONT_PX = 38.0


def _grid_header_svg(
    cx: float,
    *,
    main_title: str,
    subtitle_text: str,
    stats_text: str,
    season_label: str,
    subtitle_fill: str,
    show_region_legend: bool,
    show_merit_legend: bool,
) -> list[str]:
    """Header for Instagram mosaics: pill, two-line title and stats inside the top-middle tile;
    the RFU area legend stacks as a card in the top-right tile (above the pyramid's right flank).
    """
    lay = _layout()
    top = float(lay.page_margin_top)
    out: list[str] = []
    title_lines = _split_label_two_lines(main_title, 14)
    tile_x0, tile_x1 = _grid_middle_tile_span()
    title_pad = 56.0
    title_spacing = 3.0
    longest = max(len(s) for s in title_lines)
    # Oswald 700 caps average ~0.56 em; shrink until the longest line clears the tile seams.
    title_f = min(
        GRID_TITLE_FONT_PX,
        (tile_x1 - tile_x0 - 2 * title_pad - longest * title_spacing) / (longest * 0.56),
    )
    title_half = longest * (title_f * 0.56 + title_spacing) / 2.0
    stat_items = _grid_stat_items(stats_text) if lay.grid is not None else None
    stats_line = subtitle_text if stat_items else f"{subtitle_text}  ·  {stats_text}"
    stats_half = len(stats_line) * GRID_STATS_FONT_PX * 0.26
    cx = _grid_centre_x(cx, max(title_half, stats_half), title_pad)

    pill_text = f"{season_label} SEASON"
    pill_f = GRID_PILL_FONT_PX
    pill_w = len(pill_text) * pill_f * 0.7 + 84.0
    pill_h = pill_f * 1.9
    pill_y = top + pill_h / 2.0
    out.append(
        f'<rect x="{cx - pill_w / 2:.2f}" y="{pill_y - pill_h / 2:.2f}" width="{pill_w:.2f}" '
        f'height="{pill_h:.2f}" rx="{pill_h / 2:.2f}" fill="{HERO_SEASON_ACCENT}" '
        f'fill-opacity="0.12" stroke="{HERO_SEASON_ACCENT}" stroke-width="2.5"/>'
    )
    out.append(
        _svg_spaced_text(
            pill_text,
            cx,
            pill_y + 1.0,
            fill=HERO_SEASON_ACCENT,
            size=pill_f,
            weight="600",
            family=FONT_HEADING,
            spacing=pill_f * 0.2,
        )
    )
    y = pill_y + pill_h / 2.0 + 26.0 + title_f * 0.5
    for line in title_lines:
        out.append(
            _svg_spaced_text(
                line,
                cx,
                y,
                fill=TITLE_TEXT,
                size=title_f,
                weight="700",
                family=FONT_HEADING,
                spacing=title_spacing,
            )
        )
        y += title_f * GRID_TITLE_LINE_HEIGHT
    y += GRID_STATS_FONT_PX * 0.5 - title_f * 0.5 + 34.0
    out.append(
        _svg_text(
            stats_line,
            cx,
            y,
            fill=subtitle_fill,
            size=GRID_STATS_FONT_PX,
            weight="500",
            anchor="middle",
        )
    )

    if show_region_legend and lay.grid is not None:
        out.extend(_grid_region_legend_svg(show_merit_legend=show_merit_legend))
    if stat_items:
        out.extend(_grid_stats_card_svg(stat_items))
    return out


def _grid_stat_items(stats_text: str) -> list[tuple[str, str]] | None:
    """``"11 tiers  ·  118 leagues"`` → ``[("11", "TIERS"), ("118", "LEAGUES")]`` (else ``None``)."""
    items: list[tuple[str, str]] = []
    for bit in stats_text.split("·"):
        num, _, word = bit.strip().partition(" ")
        if not num or not word or not num.replace(",", "").isdigit():
            return None
        items.append((num, word.upper()))
    return items or None


def _grid_card_svg(x: float, y: float, w: float, h: float) -> str:
    return (
        f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{h:.2f}" '
        f'rx="22" fill="#ffffff" fill-opacity="0.045" stroke="#ffffff" stroke-opacity="0.14" '
        f'stroke-width="2"/>'
    )


def _grid_header_card_y(card_h: float) -> float:
    """Vertically centre a header card between the top margin and the pyramid top."""
    lay = _layout()
    avail_top = lay.page_margin_top
    avail_bot = _pyramid_top_y() - 24.0
    return avail_top + max(0.0, (avail_bot - avail_top - card_h) / 2.0)


def _grid_stats_card_svg(items: list[tuple[str, str]]) -> list[str]:
    """ "In numbers" card (big figure + caption per row) centred in the top-left tile."""
    lay = _layout()
    assert lay.grid is not None
    w = _effective_canvas_width_px()
    tile_w = w / lay.grid[1]
    num_f = GRID_LEGEND_FONT_PX * 1.75
    cap_f = GRID_LEGEND_FONT_PX * 0.8
    row_h = num_f * 1.12
    pad = 34.0
    num_w = max(len(n) for n, _ in items) * num_f * 0.42
    cap_w = max(len(c) for _, c in items) * cap_f * 0.62
    card_w = num_w + 22.0 + cap_w + 2 * pad
    card_h = row_h * len(items) + pad * 1.4
    card_x = max(lay.page_margin_x, (tile_w - card_w) / 2.0)
    card_y = _grid_header_card_y(card_h)
    out = [_grid_card_svg(card_x, card_y, card_w, card_h)]
    num_right = card_x + pad + num_w
    y = card_y + pad * 0.7 + row_h / 2.0
    for num, cap in items:
        out.append(
            _svg_spaced_text(
                num,
                num_right,
                y,
                fill=HERO_SEASON_ACCENT,
                size=num_f,
                weight="700",
                family=FONT_HEADING,
                spacing=1.0,
                anchor="end",
            )
        )
        out.append(
            _svg_spaced_text(
                cap,
                num_right + 22.0,
                y + num_f * 0.04,
                fill="#dbe4f0",
                size=cap_f,
                weight="600",
                family=FONT_HEADING,
                spacing=3.0,
                anchor="start",
            )
        )
        y += row_h
    return out


def _grid_region_legend_svg(*, show_merit_legend: bool) -> list[str]:
    """Stacked RFU area legend card centred in the top-right tile, above the pyramid top."""
    lay = _layout()
    assert lay.grid is not None
    w = _effective_canvas_width_px()
    cols = lay.grid[1]
    tile_x0 = w * (cols - 1) / cols
    font = GRID_LEGEND_FONT_PX
    row_h = font * 1.55
    sw_w, sw_h = font * 1.25, font * 0.36
    caption = "RFU AREAS"
    sub_caption = "Regional 1 and below"
    items: list[tuple[str, str | None]] = list(REGION_ACCENT_COLORS.items())
    if show_merit_legend:
        items.append(("Merit league", None))
    text_w = max(len(n) for n, _ in items) * font * 0.5
    block_w = max(sw_w + 18.0 + text_w, len(sub_caption) * font * 0.78 * 0.5)
    pad = 34.0
    card_w = block_w + 2 * pad
    card_h = font * 1.1 + font * 0.95 + 20.0 + row_h * len(items) + pad * 1.4
    right_x = w - lay.page_margin_x
    card_x = min(tile_x0 + (w - tile_x0 - card_w) / 2.0, right_x - card_w)
    card_y = _grid_header_card_y(card_h)
    out: list[str] = [_grid_card_svg(card_x, card_y, card_w, card_h)]
    x = card_x + pad
    y = card_y + pad * 0.7 + font * 0.55
    out.append(
        _svg_spaced_text(
            caption,
            x,
            y,
            fill=TITLE_TEXT,
            size=font * 1.0,
            weight="600",
            family=FONT_HEADING,
            spacing=4.0,
            anchor="start",
        )
    )
    y += font * 0.95
    out.append(
        _svg_text(
            sub_caption,
            x,
            y,
            fill=FOOTER_CREDIT_FILL,
            size=font * 0.78,
            weight="500",
            anchor="start",
        )
    )
    y += 20.0 + row_h * 0.5 + font * 0.2
    for name, color in items:
        if color is None:
            mh = sw_h * 2.0
            out.append(_svg_rect(x, y - mh / 2, sw_w, mh, fill=TIER_COLORS[9][0], rx=4.0))
            out.append(_merit_region_outline_svg(x, y - mh / 2, sw_w, mh))
        else:
            out.append(_svg_rect(x, y - sw_h / 2, sw_w, sw_h, fill=color, rx=sw_h / 2))
        out.append(
            _svg_text(
                name,
                x + sw_w + 18.0,
                y,
                fill="#dbe4f0",
                size=font,
                weight="500",
                anchor="start",
            )
        )
        y += row_h
    return out


def _page_footer_svg(cx: float, image_height: float, page_bg: str) -> str:
    """Readable domain + credits centred in the bottom page margin."""
    lay = _layout()
    domain_font, credit_font = lay.footer_domain_font, lay.footer_credit_font
    k = domain_font / FOOTER_DOMAIN_FONT_PX
    if lay.grid is not None:
        # Compact stack measured up from the page bottom so it always fits the bottom margin.
        y_credit = image_height - 22.0 - credit_font
        y_domain = y_credit - credit_font * 0.9 - domain_font * 0.75
        y_rule = y_domain - domain_font * 0.95
    else:
        y_rule = image_height - lay.page_margin_bottom + 40.0 * k
        y_domain = y_rule + 50.0 * k
        y_credit = y_domain + 44.0 * k
    rule_half = 260.0 * k
    rule_col = _mix_hex_colors(page_bg, "#ffffff", 0.18)
    # Grid pages sit the footer straight under the stem outline; a rule there reads as clutter.
    rule = (
        ""
        if lay.grid is not None
        else f'<line x1="{cx - rule_half:.2f}" y1="{y_rule:.2f}" x2="{cx + rule_half:.2f}" '
        f'y2="{y_rule:.2f}" stroke="{rule_col}" stroke-width="2" stroke-linecap="round"/>'
    )
    return "\n".join(
        [
            rule,
            _svg_spaced_text(
                WATERMARK_DOMAIN.upper(),
                cx,
                y_domain,
                fill=FOOTER_DOMAIN_FILL,
                size=domain_font,
                weight="600",
                family=FONT_HEADING,
                spacing=5.0 * k,
            ),
            _svg_text(
                "Interactive league maps for every tier  ·  Data: England Rugby (RFU)",
                cx,
                y_credit,
                fill=FOOTER_CREDIT_FILL,
                size=credit_font,
                weight="500",
                anchor="middle",
            ),
        ]
    )


def _font_import_style_svg() -> str:
    """``<style>`` importing the brand Google Fonts (Oswald + Barlow) for SVG text.

    Works both when the SVG is opened directly in a browser and when rasterised
    to PNG via Playwright/Chromium (see :func:`rasterise_svg_to_png`) — both are
    real browser engines that resolve the ``@import`` over the network, the same
    way remote crest ``<image>`` URLs are already resolved in this diagram.
    """
    return (
        "<style>@import url("
        "'https://fonts.googleapis.com/css2?family=Oswald:wght@500;600;700"
        "&amp;family=Barlow:wght@400;500;600&amp;display=swap');</style>"
    )


def _svg_text(
    text: str,
    x: float,
    y: float,
    *,
    fill: str = "#000000",
    size: float = 14.0,
    weight: str = "normal",
    anchor: str = "start",
    family: str = FONT_BODY,
) -> str:
    return (
        f'<text x="{x:.2f}" y="{y:.2f}" '
        f'font-family="{family}" font-size="{size:.2f}" '
        f'font-weight="{weight}" fill="{fill}" text-anchor="{anchor}" '
        f'dominant-baseline="middle">{xml_escape(text)}</text>'
    )


def _svg_text_tspans(
    x: float,
    y: float,
    segments: tuple[tuple[str, str], ...],
    *,
    size: float = 14.0,
    weight: str = "normal",
    anchor: str = "start",
    family: str = FONT_BODY,
) -> str:
    """One SVG ``<text>`` containing ``<tspan fill="…">…</tspan>`` runs."""
    tspans = "".join(
        f'<tspan fill="{fill}">{xml_escape(fragment)}</tspan>' for fragment, fill in segments
    )
    return (
        f'<text x="{x:.2f}" y="{y:.2f}" '
        f'font-family="{family}" font-size="{size:.2f}" '
        f'font-weight="{weight}" fill="transparent" text-anchor="{anchor}" '
        f'dominant-baseline="middle">{tspans}</text>'
    )


def _svg_rotated_centred_text(
    text: str,
    cx: float,
    cy: float,
    rotate_deg: float,
    *,
    fill: str = TIER_LABEL_TEXT,
    size: float = 16.0,
    weight: str = "600",
    family: str = FONT_HEADING,
) -> str:
    esc = xml_escape(text)
    return (
        f'<text x="{cx:.3f}" y="{cy:.3f}" '
        f'transform="rotate({rotate_deg:.5f} {cx:.3f} {cy:.3f})" '
        f'font-family="{family}" font-size="{size:.2f}" font-weight="{weight}" '
        f'fill="{fill}" text-anchor="middle" dominant-baseline="middle" '
        f'text-rendering="geometricPrecision">{esc}</text>'
    )


def _svg_rect(
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    fill: str = "none",
    stroke: str = "none",
    stroke_width: float = 1.0,
    rx: float = 0.0,
) -> str:
    corner = f' rx="{rx:.2f}"' if rx > 0 else ""
    return (
        f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{h:.2f}"{corner} '
        f'fill="{fill}" stroke="{stroke}" '
        f'stroke-width="{stroke_width:.2f}"/>'
    )


def _svg_line_horizontal(
    x0: float,
    x1: float,
    y: float,
    *,
    stroke: str,
    stroke_width: float,
) -> str:
    return (
        f'<line x1="{x0:.2f}" y1="{y:.2f}" x2="{x1:.2f}" y2="{y:.2f}" '
        f'stroke="{stroke}" stroke-width="{stroke_width:.2f}" stroke-linecap="butt"/>'
    )


def _crest_club_label(team_name: str) -> str:
    """Prefer club name over RFU XV suffixes ("II", "2nd XV", …); matches address dedup rules."""
    raw = (team_name or "").strip()
    if not raw:
        return "?"
    cand = team_name_to_club_name(raw).strip()
    return cand or raw


def _svg_lower_xv_roman_corner(
    roman: str,
    bx: float,
    by_slot: float,
    inner_sz: float,
    *,
    fill: str,
) -> str:
    """Small serif Roman badge, top-right inside the crest square (stroke halo for contrast)."""
    size = max(8.0, min(15.0, inner_sz * 0.26))
    tx = bx + inner_sz - max(1.5, size * 0.12)
    ty = by_slot + size * 0.58
    esc = xml_escape(roman)
    sw = max(0.75, size * 0.13)
    # Tier bands use either light or dark league titles; halo must contrast with both fill and crests.
    halo = "#1a2330" if _hex_relative_luminance(fill) > 0.55 else "#ffffff"
    hop = "0.88" if halo == "#ffffff" else "0.92"
    return (
        f'<text x="{tx:.2f}" y="{ty:.2f}" '
        f'font-family="Times New Roman, Times, serif" font-size="{size:.2f}" '
        f'font-weight="700" fill="{fill}" text-anchor="end" dominant-baseline="middle" '
        f'stroke="{halo}" stroke-opacity="{hop}" stroke-width="{sw:.2f}" '
        f'paint-order="stroke fill" text-rendering="geometricPrecision">{esc}</text>'
    )


# Extra padding around each crest tile so embedded HTML/CSS can draw club labels past the crest box.
_LABEL_EXPAND_INNER_RATIO = 0.70

# Fallback SVG text wrapping: refuse unbounded stacking for pathological RFU strings.
_FALLBACK_CLUB_LABEL_MAX_LINES = 18


def _labels_under_logo_layout(
    slot_inner_px: float,
    font_scale: float,
) -> tuple[float, float, int]:
    """Return ``(crest_img_px, caption_block_h, caption_fz)`` reserving space beneath the crest.

    ``caption_block_h`` includes top gap + ``LEAGUE_LOGO_UNDER_CAPTION_RESERVED_LINES`` line-heights.

    The league grid allocates a reduced vertical bbox (see :func:`_logo_grid_vertical_layout_height`)
    so bottom-row captions do not spill past the cell.
    """
    cap_fz = max(5, min(12, int(slot_inner_px * 0.21 * font_scale)))
    lh = cap_fz * LEAGUE_LOGO_UNDER_CAPTION_LINE_RATIO
    block_h = LEAGUE_LOGO_UNDER_CAPTION_GAP_PX + lh * float(
        LEAGUE_LOGO_UNDER_CAPTION_RESERVED_LINES
    )
    crest_px = float(max(14.0, slot_inner_px - block_h))
    return crest_px, block_h, cap_fz


def _logo_grid_vertical_layout_height(
    logo_area_h: float,
    n_slots: int,
    logo_area_w: float,
    *,
    reserve_bottom_caption: bool,
    crest_name_font_scale: float,
) -> tuple[float, float]:
    """Height passed to :func:`_best_grid` and centered stretch for crest rows vs full logo strip.

    When ``reserve_bottom_caption``, peels off a strip at the bottom of ``logo_area_h`` sized for
    ``LEAGUE_LOGO_UNDER_CAPTION_RESERVED_LINES`` caption lines (from a provisional grid cell size).
    """
    if not reserve_bottom_caption or n_slots <= 0 or logo_area_h <= 0.0 or logo_area_w <= 0.0:
        return logo_area_h, 0.0

    _, _, sz_probe = _best_grid(n_slots, float(logo_area_w), float(logo_area_h))
    if sz_probe <= 0.0:
        return logo_area_h, 0.0
    pad_p = min(float(LEAGUE_LOGO_PADDING), sz_probe * 0.08)
    inner_probe = float(max(1.0, sz_probe - 2.0 * pad_p))
    fz_probe = max(5, min(12, int(inner_probe * 0.21 * crest_name_font_scale)))
    lh_probe = fz_probe * LEAGUE_LOGO_UNDER_CAPTION_LINE_RATIO
    bottom_reserve = LEAGUE_LOGO_UNDER_CAPTION_GAP_PX + lh_probe * float(
        LEAGUE_LOGO_UNDER_CAPTION_RESERVED_LINES
    )
    bottom_reserve = min(bottom_reserve, max(0.0, logo_area_h * 0.5))
    used_h = max(0.0, logo_area_h - bottom_reserve)
    return used_h, bottom_reserve


def _svg_crest_foreign_object_slot(
    x: float,
    y: float,
    crest_img_px: float,
    href: str,
    club_label: str,
    *,
    text_fill: str,
    font_scale: float = 1.0,
    caption_under_px: tuple[float, float] | None = None,
) -> str:
    """Crest tile: remote ``<img>`` plus fallback club label when the URL fails.

    When ``caption_under_px`` is set, the club label is also shown beneath successfully loaded crests,
    reserving vertical space inside the tile while allowing overflow (``overflow: visible``).

    Fallback text paints **below** the image clip inside ``data-crest-slot``. The crest shell is
    stacked above the caption (``z-index``) so small transparent PNGs are not visibly composited over
    the club name underneath. ``onload`` also forces ``display:none`` on the fallback DIV after loads.

    If both caption and crest load fail (fallback text shown), ``onerror`` hides the bottom caption via
    ``querySelector('[data-slot-caption-under]')``.

    SVG ``<image>`` cannot switch to fallback text like HTML ``img`` ``onerror``; Playwright/Chromium
    rasterisation follows HTML behaviour.
    """
    nm = (club_label or "").strip() or "?"
    fz_fb = max(5, min(12, int(crest_img_px * 0.21 * font_scale)))
    name_body = html.escape(nm, quote=False)
    alt_h = html.escape(nm, quote=True)
    src_h = html.escape(href, quote=True)

    expand = max(14.0, crest_img_px * _LABEL_EXPAND_INNER_RATIO)

    img_shell = "this.closest('[data-crest-slot]')"
    img_onerror_plain = (
        "onerror=\"this.style.display='none';this.parentNode.style.display='none';var bx="
        f"{img_shell};if(!bx)return;var fb=bx.querySelector('[data-crest-img-fallback]');"
        "if(fb)fb.style.display='flex';\""
    )
    img_onerror_hide_caption = (
        "onerror=\"this.style.display='none';this.parentNode.style.display='none';var bx="
        f"{img_shell};if(!bx)return;var fb=bx.querySelector('[data-crest-img-fallback]');"
        "if(fb)fb.style.display='flex';var pr=bx.closest('[data-pyramid-slot-root]');"
        "if(!pr)return;var cn=pr.querySelector('[data-slot-caption-under]');"
        "if(cn)cn.style.display='none';\""
    )
    img_onerr = img_onerror_hide_caption if caption_under_px is not None else img_onerror_plain
    img_onload_suppress_fallback = (
        "onload=\"var bx=this.closest('[data-crest-slot]');if(!bx)return;"
        "var fb=bx.querySelector('[data-crest-img-fallback]');"
        "if(fb){fb.style.display='none';}\""
    )

    tile_radius = crest_img_px * CREST_TILE_RADIUS_FRAC
    crest_fb_overlay = (
        '<div data-crest-img-fallback="1" '
        'style="display:none;box-sizing:border-box;position:absolute;left:0;top:0;'
        f"width:{crest_img_px:.2f}px;min-height:{crest_img_px:.2f}px;z-index:1;"
        "align-content:center;align-items:center;display:flex;flex-wrap:wrap;justify-content:center;"
        "text-align:center;line-height:1.12;pointer-events:none;"
        f"color:{text_fill};font-size:{fz_fb}px;font-weight:600;"
        "font-family:'Barlow',system-ui,-apple-system,Segoe UI,Roboto,sans-serif;overflow:visible;"
        'word-wrap:break-word;hyphens:auto;padding:4px;">'
        f"{name_body}</div>"
    )
    crest_img_clip = (
        f'<div style="position:absolute;left:0;top:0;box-sizing:border-box;z-index:2;'
        f"isolation:isolate;width:{crest_img_px:.2f}px;height:{crest_img_px:.2f}px;"
        f"padding:{crest_img_px * CREST_TILE_INNER_PAD_FRAC:.2f}px;background:#ffffff;"
        f"border-radius:{tile_radius:.2f}px;box-shadow:{CREST_TILE_SHADOW_CSS};"
        'overflow:hidden;display:flex;align-items:center;justify-content:center">'
        '<img referrerpolicy="no-referrer" '
        f"{img_onload_suppress_fallback} "
        f"{img_onerr} "
        ' style="max-width:100%;max-height:100%;width:auto;height:auto;object-fit:contain;'
        'display:block" '
        f'src="{src_h}" alt="{alt_h}" />'
        "</div>"
    )
    crest_stack_z = ";z-index:2" if caption_under_px is not None else ""
    crest_box = (
        f'<div data-crest-slot="1" style="flex:0 0 auto;box-sizing:border-box;position:relative;'
        f"width:{crest_img_px:.2f}px;height:{crest_img_px:.2f}px;max-width:{crest_img_px:.2f}px;"
        f'max-height:{crest_img_px:.2f}px;overflow:visible{crest_stack_z}">'
        f"{crest_fb_overlay}{crest_img_clip}</div>"
    )

    if caption_under_px is None:
        content_h = crest_img_px
        fo_w = crest_img_px + 2.0 * expand
        fo_h = content_h + 2.0 * expand
        inner_stack = crest_box
    else:
        cap_fz, cap_block_h = caption_under_px
        content_h = crest_img_px + cap_block_h
        fo_w = crest_img_px + 2.0 * expand
        fo_h = content_h + 2.0 * expand
        lh = cap_fz * LEAGUE_LOGO_UNDER_CAPTION_LINE_RATIO
        caption_min_h = max(1.0, cap_block_h - LEAGUE_LOGO_UNDER_CAPTION_GAP_PX)
        gap_s = f"{LEAGUE_LOGO_UNDER_CAPTION_GAP_PX:.2f}px"
        cap_style_inner = (
            "position:relative;z-index:1;flex-shrink:0;box-sizing:border-box;display:flex;"
            f"width:{crest_img_px:.2f}px;"
            f"max-width:{crest_img_px:.2f}px;min-height:{caption_min_h:.2f}px;"
            "align-items:flex-start;justify-content:center;text-align:center;flex-wrap:wrap;"
            f"overflow:visible;line-height:{lh:.2f}px;color:{text_fill};"
            f"font-size:{int(cap_fz)}px;font-weight:600;font-family:'Barlow',system-ui,-apple-system,"
            "Segoe UI,Roboto,sans-serif;word-wrap:break-word;hyphens:auto;"
        )
        inner_stack = (
            '<div data-pyramid-slot-root="1" '
            'style="display:flex;flex-direction:column;align-items:center;justify-content:flex-start;'
            f'gap:{gap_s};position:relative;box-sizing:border-box;margin:0;padding:0;overflow:visible">'
            f"{crest_box}"
            f'<div data-slot-caption-under="1" style="{cap_style_inner}">{name_body}</div>'
            "</div>"
        )

    div_body = (
        f'<div xmlns="http://www.w3.org/1999/xhtml" '
        f'style="box-sizing:border-box;margin:0;padding:{expand:.2f}px;width:100%;height:100%;'
        "display:flex;flex-direction:column;align-items:center;justify-content:flex-start;"
        'overflow:visible">'
        f"{inner_stack}"
        "</div>"
    )

    fox = x - expand
    foy = y - expand
    return (
        f'<foreignObject overflow="visible" x="{fox:.2f}" y="{foy:.2f}" '
        f'width="{fo_w:.2f}" height="{fo_h:.2f}">{div_body}</foreignObject>'
    )


def _shorten(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "\u2026"


# Common English place-name suffixes (longest / most specific first so a
# meaningful morpheme boundary wins when more than one technically matches).
# Used to hyphenate oversized county/place words at a natural break — e.g.
# "Gloucestershire" → "Gloucester-" / "shire" — rather than an arbitrary
# fixed-width character chop.
_PLACE_NAME_SUFFIXES = (
    "borough",
    "chester",
    "cester",
    "worth",
    "field",
    "shire",
    "wood",
    "mouth",
    "bury",
    "town",
    "gate",
    "side",
    "dale",
    "moor",
    "ford",
    "land",
    "ham",
    "ton",
    "ley",
)


def _suffix_split_point(token: str, max_chars_per_line: int) -> int | None:
    """Index to split ``token`` right before a recognised suffix, if any fits.

    Only returns a split where the prefix fits within ``max_chars_per_line``
    and both sides are non-trivial (≥3 chars); picks the suffix giving the
    longest usable prefix. Returns ``None`` when no suffix boundary applies,
    so the caller falls back to an even character split.
    """
    lower = token.lower()
    best_idx: int | None = None
    for suffix in _PLACE_NAME_SUFFIXES:
        idx = len(token) - len(suffix)
        if idx < 3 or not lower.endswith(suffix):
            continue
        if idx > max_chars_per_line:
            continue
        if best_idx is None or idx > best_idx:
            best_idx = idx
    return best_idx


def _split_oversized_token(token: str, max_chars_per_line: int) -> list[str]:
    """Split a too-long word into balanced chunks.

    Prefers breaking right before a recognised place-name suffix (see
    :data:`_PLACE_NAME_SUFFIXES`) so the break reads naturally. Otherwise
    distributes the word evenly across the minimum number of chunks needed —
    a naive fixed-width chop (``token[i:i+max_chars_per_line]``) can leave a
    tiny orphan remainder on words that only slightly exceed the budget
    (e.g. "Gloucestershire" at max_chars=14 → "Gloucestershir" + "e"), and
    that orphan then reads as nonsense once glued to the next word by the
    caller (see :func:`_wrap_league_title_lines`).
    """
    if max_chars_per_line < 1:
        max_chars_per_line = 1
    if len(token) <= max_chars_per_line:
        return [token]
    split_idx = _suffix_split_point(token, max_chars_per_line)
    if split_idx is not None:
        prefix, suffix = token[:split_idx], token[split_idx:]
        if len(suffix) <= max_chars_per_line:
            return [prefix, suffix]
    n_chunks = -(-len(token) // max_chars_per_line)  # ceil division
    chunk_len = -(-len(token) // n_chunks)  # ceil division, evenly sized
    return [token[i : i + chunk_len] for i in range(0, len(token), chunk_len)]


def _has_oversized_word(text: str, max_width_px: float, font_size: float) -> bool:
    """True if any single word in ``text`` is too long to fit one line at ``font_size``."""
    char_w = max(font_size * LEAGUE_TITLE_CHAR_WIDTH_EM, 2.5)
    max_chars = max(4, int(max_width_px / char_w))
    return any(len(w) > max_chars for w in text.split())


def _wrap_league_title_lines(text: str, max_width_px: float, font_size: float) -> list[str]:
    """Greedy word-wrap; splits long tokens so each line stays within estimated width.

    Words too long for one line are hyphenated across their own line(s); only
    the final chunk of a split word re-enters the normal wrap stream so it can
    still share a line with the word that follows (standard hyphenated
    line-break behaviour), e.g. "Gloucestershire North" → "Gloucester-" /
    "shire North" rather than splitting mid-word with no indication of the
    break and no wrapping.
    """
    char_w = max(font_size * LEAGUE_TITLE_CHAR_WIDTH_EM, 2.5)
    max_chars = max(4, int(max_width_px / char_w))

    lines: list[str] = []
    current: list[str] = []

    def flush_current() -> None:
        if current:
            lines.append(" ".join(current))
            current.clear()

    for w in text.split():
        if len(w) <= max_chars:
            trial = " ".join(current + [w]) if current else w
            if current and len(trial) * char_w > max_width_px:
                flush_current()
            current.append(w)
        else:
            flush_current()
            chunks = _split_oversized_token(w, max_chars)
            for chunk in chunks[:-1]:
                lines.append(f"{chunk}-")
            current.append(chunks[-1])
    flush_current()
    return lines


def _pick_league_title_font_and_lines(
    short_name: str, inner_w_title: float, max_title_px: float
) -> tuple[float, list[str]]:
    """Shrink-to-fit the league title font, preferring sizes that never hyphenate a word.

    Walks font sizes from :data:`LEAGUE_TITLE_FONT_MAX` down to
    :data:`LEAGUE_TITLE_FONT_MIN`. A size that fits the line budget *and*
    needs no mid-word split wins outright — a slightly smaller, unsplit title
    reads better than a larger one broken mid-word (e.g. "Gloucestershire"
    should shrink to fit whole before it gets hyphenated). If no such size
    exists anywhere in the range, falls back to the largest size that merely
    fits the line budget, splitting the offending word if needed.
    """
    best_fit: tuple[float, list[str]] | None = None
    font_sz = LEAGUE_TITLE_FONT_MAX
    while font_sz >= LEAGUE_TITLE_FONT_MIN - 1e-9:
        line_h_try = font_sz * LEAGUE_TITLE_LINE_HEIGHT_RATIO
        max_lines_allowed = max(1, int(max_title_px / line_h_try))
        lines = _wrap_league_title_lines(short_name, inner_w_title, font_sz)
        if len(lines) <= max_lines_allowed:
            if best_fit is None:
                best_fit = (font_sz, lines)
            if not _has_oversized_word(short_name, inner_w_title, font_sz):
                return font_sz, lines
        font_sz -= 1.0
    if best_fit is not None:
        return best_fit
    font_sz = LEAGUE_TITLE_FONT_MIN
    return font_sz, _wrap_league_title_lines(short_name, inner_w_title, font_sz)


def _crest_slot_fallback_name_svg(
    bx: float,
    by: float,
    inner_sz: float,
    club_label: str,
    *,
    fill: str,
    font_scale: float = 1.0,
    label_expand_px: float = 0.0,
    wrap_width_px: float | None = None,
) -> str:
    """Render a club label for a crest slot when no usable ``image_url`` is available."""
    nm = (club_label or "").strip() or "?"
    margin = 3.0
    mw = wrap_width_px
    if mw is None:
        mw = max(24.0, inner_sz - 2 * margin + 2.0 * label_expand_px)

    font_sz = min(11.0 * font_scale, max(4.8, inner_sz * 0.22 * font_scale))
    line_h = font_sz * LEAGUE_TITLE_LINE_HEIGHT_RATIO

    lines = _wrap_league_title_lines(nm, max(6.0, mw), font_sz)
    if len(lines) > _FALLBACK_CLUB_LABEL_MAX_LINES:
        lines = lines[:_FALLBACK_CLUB_LABEL_MAX_LINES]
        lines[-1] = _shorten(
            lines[-1],
            max(4, int(mw / (font_sz * LEAGUE_TITLE_CHAR_WIDTH_EM))),
        )

    cx = bx + inner_sz / 2.0
    cy_mid = by + inner_sz / 2.0
    y0 = cy_mid - (len(lines) - 1) * line_h / 2.0
    return "\n".join(
        _svg_text(
            line,
            cx,
            y0 + i * line_h,
            fill=fill,
            size=font_sz,
            weight="600",
            anchor="middle",
        )
        for i, line in enumerate(lines)
    )


# ---------------------------------------------------------------------------
# Pyramid rendering (tiers 1–6)
# ---------------------------------------------------------------------------


def _svg_polygon_points_attr(points: list[tuple[float, float]]) -> str:
    return " ".join(f"{x:.2f},{y:.2f}" for x, y in points)


CELL_SHEEN_GRADIENT_ID = "pyrCellSheen"
OUTLINE_GLOW_FILTER_ID = "pyrOutlineGlow"
CREST_TILE_RADIUS_FRAC = 0.16
CREST_TILE_INNER_PAD_FRAC = 0.08
CREST_TILE_SHADOW_CSS = "0 1px 2px rgba(4,12,28,0.35),0 3px 8px rgba(4,12,28,0.22)"


def _pyramid_svg_defs() -> str:
    """Shared gradients / filters referenced by league cells, crest tiles, and the outline."""
    return (
        "<defs>"
        f'<linearGradient id="{CELL_SHEEN_GRADIENT_ID}" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#ffffff" stop-opacity="0.16"/>'
        '<stop offset="0.42" stop-color="#ffffff" stop-opacity="0"/>'
        '<stop offset="1" stop-color="#000814" stop-opacity="0.18"/>'
        "</linearGradient>"
        f'<filter id="{OUTLINE_GLOW_FILTER_ID}" x="-5%" y="-5%" width="110%" height="110%">'
        '<feGaussianBlur in="SourceGraphic" stdDeviation="7" result="blur"/>'
        '<feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>'
        "</filter>"
        "</defs>"
    )


def _league_region_accent_fill(league: LeagueData, *, skip: bool = False) -> str | None:
    if skip or league.tier_num < REGION_ACCENT_MIN_TIER:
        return None
    logged = _region_mode_cv.get()
    if logged is None or getattr(league, "merit_chain_placeholder", False):
        return None
    region = league_rfu_region(league)
    if region is None:
        key = (league.tier_num, league.league_name)
        if key in logged:
            return None
        logged.add(key)
        logger.info(
            "Region colour-coding: no area for tier %d %r (competition %r)",
            league.tier_num,
            league.league_name,
            _league_rfu_competition_id(league),
        )
        return None
    return REGION_ACCENT_COLORS[region]


def _merit_competition_accent_fill(league: LeagueData, *, skip: bool = False) -> str | None:
    """Competition colour for a merged merit cell in region mode (``None`` for national leagues)."""
    comp = league.merit_geocoded_competition
    if skip or comp is None or _region_mode_cv.get() is None:
        return None
    if getattr(league, "merit_chain_placeholder", False):
        return None
    color = MERIT_COMPETITION_COLORS.get(comp)
    if color is None:
        logger.warning("Merit competition %r has no colour in MERIT_COMPETITION_COLORS", comp)
    return color


def merit_competition_display_name(competition: str) -> str:
    return competition.replace("_", " ")


def _region_title_text_fill(accent: str) -> str:
    """Higher-contrast of dark/white text on ``accent`` (WCAG contrast ratio)."""
    lum = _hex_relative_luminance(accent)
    on_dark = (lum + 0.05) / (_hex_relative_luminance(REGION_TITLE_TEXT_DARK) + 0.05)
    on_light = 1.05 / (lum + 0.05)
    return REGION_TITLE_TEXT_DARK if on_dark >= on_light else REGION_TITLE_TEXT_LIGHT


def _merit_region_outline_svg(
    x: float,
    y: float,
    w: float,
    h: float,
    *,
    colour: str = MERIT_REGION_MARKER_STROKE,
    trapezoid_points: Sequence[tuple[float, float]] | None = None,
) -> str:
    """Solid border marking a merged merit cell (inset so it stays inside the cell / clip).

    Rectangular cells also get a dark keyline just inside the border.
    """
    stroke = f'fill="none" stroke="{colour}" stroke-width="{MERIT_REGION_MARKER_STROKE_WIDTH:.2f}"'
    if trapezoid_points is not None:
        return f'<polygon points="{_svg_polygon_points_attr(list(trapezoid_points))}" {stroke}/>'

    def inset_rect(inset: float, attrs: str) -> str:
        return (
            f'<rect x="{x + inset:.2f}" y="{y + inset:.2f}" width="{max(0.0, w - 2 * inset):.2f}" '
            f'height="{max(0.0, h - 2 * inset):.2f}" {attrs}/>'
        )

    keyline = f'fill="none" stroke="{PAGE_BG}" stroke-width="{MERIT_REGION_KEYLINE_WIDTH:.2f}"'
    return inset_rect(MERIT_REGION_MARKER_STROKE_WIDTH / 2.0, stroke) + inset_rect(
        MERIT_REGION_MARKER_STROKE_WIDTH + MERIT_REGION_KEYLINE_WIDTH / 2.0, keyline
    )


def _merit_region_tag_svg(x: float, w: float, bottom_y: float) -> str:
    """Small ``MERIT`` pill centred on a cell's bottom edge."""
    tag_w = min(MERIT_REGION_TAG_W_PX, max(0.0, w - 8.0))
    if tag_w <= 0:
        return ""
    cx = x + w / 2.0
    pill = _svg_rect(
        cx - tag_w / 2.0,
        bottom_y - MERIT_REGION_TAG_H_PX / 2.0,
        tag_w,
        MERIT_REGION_TAG_H_PX,
        fill=MERIT_REGION_MARKER_STROKE,
        rx=MERIT_REGION_TAG_H_PX / 2.0,
    )
    label = _svg_spaced_text(
        MERIT_REGION_TAG_TEXT,
        cx,
        bottom_y + 0.5,
        fill=MERIT_REGION_TAG_TEXT_FILL,
        size=MERIT_REGION_TAG_FONT_PX,
        weight="700",
        family=FONT_HEADING,
        spacing=1.2,
    )
    return f'<g data-merit-tag="1">{pill}{label}</g>'


def _render_league_cell(
    league: LeagueData,
    x: float,
    y: float,
    w: float,
    h: float,
    bg: str,
    title_color: str,
    season: str,
    *,
    trapezoid_points: list[tuple[float, float]] | None = None,
    clip_id: str | None = None,
    safe_left_x: float | None = None,
    safe_right_x: float | None = None,
    show_league_title: bool = True,
    crest_href_remap: dict[str, str] | None = None,
    gender: Gender = DEFAULT_GENDER,
    prefix_merged_merit_competition: bool = False,
    strip_merit_tier_display_prefix: bool = False,
    labels_under_valid_crests: bool = False,
    bg_bleed_l: float = 0.0,
    bg_bleed_r: float = 0.0,
) -> str:
    """SVG fragment for one league cell: optional title strip + grid of crests or name fallbacks
    (``+X`` badge only when ``team_count`` exceeds loaded team rows).

    When ``trapezoid_points`` is set (four corners), league titles and the polygon fill use
    the clip path; crest tiles (**foreignObject**, SVG name fallbacks, ``+X`` badges) render in
    an overlay group **without** that clip so long club labels can extend past cells.

    When ``safe_left_x`` / ``safe_right_x`` are provided they bound the logo grid to a
    rectangle inscribed inside the trapezium so placements do not crowd the slanted pyramid
    edge.

    When ``labels_under_valid_crests`` is true, crest images shrink within each slot so the club
    name can render beneath URLs that load successfully, and vertical layout leaves a padded band at
    the bottom of the logo area so captions do not cross the league cell edge.

    ``bg_bleed_l`` / ``bg_bleed_r`` widen the flat rectangle background only (tier bands with
    multiple columns) so inter-column gutters do not show page behind; layout ``x`` / ``w`` stay
    unchanged for titles and crests.
    """
    if getattr(league, "merit_chain_placeholder", False):
        # Layout still reserves this slot (parent-aligned merit columns / bridged rungs); draw nothing
        # so the pyramid interior reads as empty space, as before synthetic leagues existed.
        return ""

    bg_y, bg_h = y, h
    skip_accent = strip_merit_tier_display_prefix or getattr(league, "merit_column_spacer", False)
    merit_fill = _merit_competition_accent_fill(league, skip=skip_accent)
    area_fill = _league_region_accent_fill(league, skip=skip_accent)
    accent_fill = area_fill or merit_fill
    league_title_fill = title_color
    accent_title_band = False
    if accent_fill is not None:
        stem = league.tier_num >= 7
        if area_fill is None:
            body_tint = MERIT_CELL_BODY_TINT_STEM if stem else MERIT_CELL_BODY_TINT_PYRAMID
        else:
            body_tint = REGION_CELL_BODY_TINT_STEM if stem else REGION_CELL_BODY_TINT_PYRAMID
        bg = _mix_hex_colors(bg, accent_fill, body_tint)
        league_title_fill = _region_title_text_fill(accent_fill)

    team_rows = list(league.teams)
    extra_vs_count = max(0, league.team_count - len(team_rows))
    place_extra_badge = extra_vs_count > 0
    n_slots = len(team_rows) + (1 if place_extra_badge else 0)
    crest_name_font_scale = _crest_slot_team_name_font_scale(league.tier_num)
    cell_stroke = LEAGUE_CELL_STROKE_WOMENS if gender == "womens" else LEAGUE_CELL_STROKE_MENS
    logo_strip_bottom_pad = (
        LEAGUE_CELL_LOGO_PADDING_BOTTOM_CAPTION_UNDER
        if labels_under_valid_crests
        else float(LEAGUE_CELL_PADDING_Y)
    )

    merit_frame = (
        MERIT_REGION_MARKER_STROKE_WIDTH + MERIT_REGION_KEYLINE_WIDTH
        if accent_fill is not None and league.merit_geocoded_competition is not None
        else 0.0
    )
    cell_pad_l = x + LEAGUE_CELL_PADDING_X + merit_frame
    cell_pad_r = x + w - LEAGUE_CELL_PADDING_X - merit_frame

    grid_left = cell_pad_l
    grid_right = cell_pad_r
    if safe_left_x is not None:
        grid_left = max(grid_left, safe_left_x)
    if safe_right_x is not None:
        grid_right = min(grid_right, safe_right_x)
    logo_area_x = grid_left
    logo_area_w = max(0.0, grid_right - grid_left)
    content_mid_x = logo_area_x + logo_area_w / 2.0

    title_parts: list[str] = []
    crest_parts: list[str] = []

    if show_league_title:
        short_name = league_short_display_name(
            league.league_name,
            league.tier_num,
            season,
            gender=gender,
            merit_geocoded_competition=league.merit_geocoded_competition,
            prefix_merit_competition_if_absent=prefix_merged_merit_competition,
            strip_merit_tier_display_prefix=strip_merit_tier_display_prefix,
            merit_tier_display_label=league.tier_name if strip_merit_tier_display_prefix else None,
        )
        inner_w_title = max(24.0, logo_area_w)
        min_logo_reserve = max(52.0, min(h * 0.26, logo_area_w * 0.45)) if n_slots > 0 else 8.0
        max_title_px = max(
            float(LEAGUE_TITLE_HEIGHT),
            min(h - LEAGUE_CELL_PADDING_Y - min_logo_reserve, h * 0.62),
        )

        font_sz, lines = _pick_league_title_font_and_lines(short_name, inner_w_title, max_title_px)

        line_h = font_sz * LEAGUE_TITLE_LINE_HEIGHT_RATIO
        max_lines_allowed = max(1, int(max_title_px / line_h))
        if len(lines) > max_lines_allowed:
            lines = lines[:max_lines_allowed]
            est_chars = max(6, int(inner_w_title / (font_sz * LEAGUE_TITLE_CHAR_WIDTH_EM)))
            lines[-1] = _shorten(lines[-1], est_chars)
        if not lines:
            lines = [short_name]

        title_area_h = min(max_title_px, len(lines) * line_h + 4.0)
        title_area_h = max(title_area_h, min(line_h + 4.0, float(LEAGUE_TITLE_HEIGHT)))

        cx = content_mid_x
        cy_mid = y + merit_frame + title_area_h / 2
        y_line0 = cy_mid - (len(lines) - 1) * line_h / 2
        if accent_fill is not None:
            if trapezoid_points is not None:
                band_x0 = min(px for px, _py in trapezoid_points)
                band_x1 = max(px for px, _py in trapezoid_points)
            else:
                band_x0 = x - max(0.0, bg_bleed_l)
                band_x1 = x + w + max(0.0, bg_bleed_r)
            title_parts.append(
                _svg_rect(
                    band_x0, y, band_x1 - band_x0, merit_frame + title_area_h, fill=accent_fill
                )
            )
            accent_title_band = True
        for i, line in enumerate(lines):
            title_parts.append(
                _svg_text(
                    line,
                    cx,
                    y_line0 + i * line_h,
                    fill=league_title_fill,
                    size=font_sz,
                    weight="600",
                    anchor="middle",
                    family=FONT_HEADING,
                )
            )

        logo_area_y = y + merit_frame + title_area_h
        logo_area_h = max(0.0, h - title_area_h - logo_strip_bottom_pad - 2 * merit_frame)
    else:
        if gender == "mens":
            logo_area_y = y + LEAGUE_CELL_PADDING_Y
            logo_area_h = max(0.0, h - LEAGUE_CELL_PADDING_Y - logo_strip_bottom_pad)
        else:
            reserve_top = (
                LEAGUE_LOGO_GRID_TITLE_RESERVE_WOMENS_PREM
                if league.tier_num == 1
                else LEAGUE_LOGO_GRID_TITLE_RESERVE_Y
            )
            logo_area_y = y + reserve_top
            logo_area_h = max(0.0, h - reserve_top - logo_strip_bottom_pad)

    layout_logo_h, _ = _logo_grid_vertical_layout_height(
        logo_area_h,
        n_slots,
        logo_area_w,
        reserve_bottom_caption=labels_under_valid_crests,
        crest_name_font_scale=crest_name_font_scale,
    )
    cols, rows, logo_size = _best_grid(n_slots, logo_area_w, layout_logo_h)
    if gender == "womens":
        logo_cap = _womens_league_logo_cap_px(h, league.tier_num)
        if logo_size > logo_cap > 0:
            logo_size = logo_cap
    seam_dodge = league.tier_num > GRID_SEAM_FREE_MAX_TIER
    if logo_size > 0 and n_slots > 0:
        logo_area_inner_r = logo_area_x + logo_area_w
        if seam_dodge:
            logo_size = _seam_fit_logo_size(
                logo_size, cols, rows, n_slots, content_mid_x, logo_area_x, logo_area_w
            )
        seam_fit = league.tier_num > INSTAGRAM_GRID_SEAM_FREE_MAX_TIER
        if seam_fit:
            logo_size = _ig_grid_seam_fit_logo_size(
                n_slots, cols, logo_size, content_mid_x, logo_area_x, logo_area_inner_r
            )
        grid_w = cols * logo_size
        grid_h = rows * logo_size
        ideal_x0 = content_mid_x - grid_w / 2
        grid_x0 = max(logo_area_x, min(ideal_x0, logo_area_inner_r - grid_w))
        v_anchor_h = float(logo_area_h) if labels_under_valid_crests else float(layout_logo_h)
        grid_y0 = logo_area_y + max(0.0, (v_anchor_h - grid_h) / 2.0)

        pad = _crest_slot_pad_px(logo_size)
        slot_inner_px = logo_size - 2 * pad

        crest_label_expand = max(14.0, slot_inner_px * _LABEL_EXPAND_INNER_RATIO)
        crest_wrap_w = max(
            24.0,
            slot_inner_px + 2.0 * crest_label_expand,
            logo_size * 1.08,
        )

        if labels_under_valid_crests:
            crest_img_px, _cap_bh, caption_fz = _labels_under_logo_layout(
                float(slot_inner_px),
                crest_name_font_scale,
            )
            caption_tuple: tuple[float, float] | None = (float(caption_fz), _cap_bh)
        else:
            crest_img_px = float(slot_inner_px)
            caption_tuple = None

        row_slot_xs: list[list[float]] = []
        for r in range(rows):
            row_x = _grid_row_horizontal_offset_px(r, cols, n_slots, logo_size)
            xs_r = [grid_x0 + row_x + c * logo_size for c in range(cols)]
            xs_row = xs_r[: max(0, min(cols, n_slots - r * cols))] or xs_r
            row_slot_xs.append(
                _seam_dodged_slot_xs(xs_row, logo_size, pad, logo_area_x, logo_area_inner_r)
                if seam_dodge
                else xs_row
            )

        row_seam_shifts: dict[int, list[float]] = {}

        def _seam_shift(r: int, c: int, row_x: float) -> float:
            if not seam_fit or not _instagram_seam_xs_cv.get():
                return 0.0
            if r not in row_seam_shifts:
                n_row = min(cols, n_slots - r * cols)
                lefts = [grid_x0 + row_x + k * logo_size + pad for k in range(n_row)]
                row_seam_shifts[r] = (
                    _seam_clear_column_shifts(lefts, slot_inner_px, logo_area_x, logo_area_inner_r)
                    or [0.0] * n_row
                )
            shifts = row_seam_shifts[r]
            return shifts[c] if c < len(shifts) else 0.0

        idx = 0
        for tm in team_rows:
            r = idx // cols
            c = idx % cols
            row_x = _grid_row_horizontal_offset_px(r, cols, n_slots, logo_size)
            cell_x = row_slot_xs[r][c] + _seam_shift(r, c, row_x)
            cell_y = grid_y0 + r * logo_size
            bx = cell_x + pad
            by_slot = cell_y + pad
            # Shrunk crest + under-caption stacks are narrower than ``slot_inner_px``; centre in slot
            # so ``foreignObject`` boxes line up under the league title.
            crest_col_x = bx + max(0.0, (slot_inner_px - crest_img_px) / 2.0)
            club_nm = _crest_club_label(tm.name)
            if tm.image_url:
                href = (
                    crest_href_remap.get(tm.image_url, tm.image_url)
                    if crest_href_remap
                    else tm.image_url
                )
                crest_parts.append(
                    _svg_crest_foreign_object_slot(
                        crest_col_x,
                        by_slot,
                        crest_img_px,
                        href,
                        club_nm,
                        text_fill=title_color,
                        font_scale=crest_name_font_scale,
                        caption_under_px=caption_tuple,
                    )
                )
            else:
                crest_parts.append(
                    _crest_slot_fallback_name_svg(
                        bx,
                        by_slot,
                        slot_inner_px,
                        club_nm,
                        fill=title_color,
                        font_scale=crest_name_font_scale,
                        label_expand_px=crest_label_expand,
                        wrap_width_px=crest_wrap_w,
                    )
                )
            roman_badge = team_lower_xv_roman(tm.name)
            if roman_badge:
                roman_left_x = crest_col_x if tm.image_url else bx
                crest_parts.append(
                    _svg_lower_xv_roman_corner(
                        roman_badge,
                        roman_left_x,
                        by_slot,
                        crest_img_px,
                        fill=title_color,
                    )
                )
            idx += 1

        if place_extra_badge:
            r = idx // cols
            c = idx % cols
            row_x = _grid_row_horizontal_offset_px(r, cols, n_slots, logo_size)
            cell_x = row_slot_xs[r][c] + _seam_shift(r, c, row_x)
            cell_y = grid_y0 + r * logo_size
            bx = cell_x + pad
            by_slot = cell_y + pad
            crest_col_x = bx + max(0.0, (slot_inner_px - crest_img_px) / 2.0)
            if gender == "womens":
                badge_bg = "#3d282c"
                badge_border = "#6d5256"
                badge_text_fill = "#fdf7f6"
            else:
                badge_bg = "#2a3548"
                badge_border = "#5a6a85"
                badge_text_fill = "#eef3fa"
            crest_parts.append(
                _svg_rect(
                    crest_col_x,
                    by_slot,
                    crest_img_px,
                    crest_img_px,
                    fill=badge_bg,
                    stroke=badge_border,
                    stroke_width=1.5,
                )
            )
            crest_parts.append(
                _svg_text(
                    f"+{extra_vs_count}",
                    crest_col_x + crest_img_px / 2,
                    by_slot + crest_img_px / 2,
                    fill=badge_text_fill,
                    size=max(11.0, min(slot_inner_px * 0.42, 22.0)),
                    weight="700",
                    anchor="middle",
                )
            )

    if accent_fill is not None and league.merit_geocoded_competition is not None:
        use_trap = trapezoid_points is not None and clip_id is not None
        title_parts.append(
            _merit_region_outline_svg(
                x,
                bg_y,
                w,
                bg_h,
                colour=merit_fill or accent_fill,
                trapezoid_points=trapezoid_points if use_trap else None,
            )
        )
        if use_trap:
            assert trapezoid_points is not None
            bottom_xs = [px for px, py in trapezoid_points if abs(py - (bg_y + bg_h)) < 0.5]
            tag_l, tag_r = (min(bottom_xs), max(bottom_xs)) if bottom_xs else (x, x + w)
            tag_l, tag_r = max(tag_l, x), min(tag_r, x + w)
        else:
            tag_l, tag_r = x, x + w
        crest_parts.append(_merit_region_tag_svg(tag_l, tag_r - tag_l, bg_y + bg_h))

    clipped_body = "\n".join(title_parts)
    crest_layer_xml = "\n".join(crest_parts)

    if trapezoid_points is not None and clip_id is not None:
        pts = _svg_polygon_points_attr(trapezoid_points)
        poly_bg = (
            f'<polygon points="{pts}" fill="{bg}" stroke="{cell_stroke}" stroke-width="1.00"/>\n'
            f'<polygon points="{pts}" fill="url(#{CELL_SHEEN_GRADIENT_ID})" stroke="none"/>'
        )
        accent_xml = ""
        if accent_fill is not None and not accent_title_band:
            xs = [p[0] for p in trapezoid_points]
            accent_xml = _svg_rect(
                min(xs), bg_y, max(xs) - min(xs), REGION_ACCENT_STRIP_PX, fill=accent_fill
            )
        return (
            f'<defs><clipPath id="{xml_escape(clip_id)}">'
            f'<polygon points="{pts}"/></clipPath></defs>\n'
            f'<g clip-path="url(#{xml_escape(clip_id)})">\n'
            f"{poly_bg}\n"
            f"{accent_xml}\n"
            f"{clipped_body}\n"
            "</g>\n"
            f"<g>\n{crest_layer_xml}\n</g>"
        )

    bx = x - max(0.0, bg_bleed_l)
    bw = w + max(0.0, bg_bleed_l) + max(0.0, bg_bleed_r)
    outline = _svg_rect(bx, bg_y, bw, bg_h, fill=bg, stroke=cell_stroke, stroke_width=1.0)
    sheen = _svg_rect(bx, bg_y, bw, bg_h, fill=f"url(#{CELL_SHEEN_GRADIENT_ID})")
    accent_xml = (
        _svg_rect(x, bg_y, w, REGION_ACCENT_STRIP_PX, fill=accent_fill)
        if accent_fill is not None and not accent_title_band
        else ""
    )
    return f"{outline}\n{sheen}\n{accent_xml}\n{clipped_body}\n{crest_layer_xml}"


def _tier_band_stats_line(league_count: int, total_teams: int) -> str:
    lw = "league" if league_count == 1 else "leagues"
    tw = "team" if total_teams == 1 else "teams"
    return f"{league_count} {lw} · {total_teams} {tw}"


def _tier_margin_label_svg(
    tier_num: int,
    season: str,
    band_top: float,
    band_bottom: float,
    *,
    rotate_deg: float | None = None,
    league_count: int | None = None,
    total_teams: int | None = None,
    gender: Gender = DEFAULT_GENDER,
    merit_competition: str | None = None,
    merit_local_offset: int = 0,
    primary_label_override: str | None = None,
    edge_x: float | None = None,
) -> str:
    """Horizontal tier caption right-aligned against the left silhouette (``edge_x`` at band mid).

    Layout from the edge outward: short connector, tier-number chip in the band colour, then the
    tier name with a league/team stats line beneath. ``rotate_deg`` is accepted for backwards
    compatibility and ignored. The stats line appears when ``league_count`` and ``total_teams``
    are set.

    ``tier_num`` is the **visual** band number (1..6 for women's, 1..11 for men's). The
    human-readable tier name is derived from ``gender`` so women's bands read e.g.
    ``Premiership Women's`` and ``National Challenge 1``.

    When ``primary_label_override`` is set, it replaces the tier name on the primary margin
    line (merit pyramids: longest common prefix of normalized league titles in that band).
    """
    tier_human = pyramid_band_tier_label(
        tier_num,
        season,
        gender,
        merit_competition=merit_competition,
        merit_local_offset=merit_local_offset,
    )
    primary_text = tier_human if primary_label_override is None else primary_label_override
    label = _shorten(primary_text, 24)
    my = (band_top + band_bottom) / 2.0
    ex = _outline_left_x_at_y(my) if edge_x is None else float(edge_x)
    lay = _layout()
    chip = lay.tier_label_chip
    chip_x1 = ex - lay.tier_label_edge_gap
    chip_x0 = chip_x1 - chip
    chip_bg, chip_fg = _tier_band_colors(tier_num, gender)
    # Darkest ramp colours (tier 1 navy) barely separate from the page; lift them toward the
    # mid-blue so the chip stays visible.
    page_bg = PAGE_BG_WOMENS if gender == "womens" else PAGE_BG
    chip_lum, page_lum = _hex_relative_luminance(chip_bg), _hex_relative_luminance(page_bg)
    if (chip_lum + 0.05) / (page_lum + 0.05) < 1.8:
        chip_bg = _mix_hex_colors(chip_bg, "#6fa8ff", 0.35)
    tier_label_fill = TIER_MARGIN_LABEL_TEXT_WOMENS if gender == "womens" else TIER_LABEL_TEXT
    stats_fill = TIER_STATS_LABEL_TEXT_WOMENS if gender == "womens" else TIER_STATS_LABEL_TEXT
    has_stats = league_count is not None and total_teams is not None
    if lay.tier_label_style == "stacked":
        return _tier_margin_label_stacked_svg(
            tier_num,
            label,
            my,
            ex,
            chip_bg=chip_bg,
            chip_fg=chip_fg,
            name_fill=tier_label_fill,
            stats_fill=stats_fill,
            league_count=league_count if has_stats else None,
            total_teams=total_teams if has_stats else None,
        )
    text_x = chip_x0 - 20.0
    name_y = my - 19.0 if has_stats else my
    chunks: list[str] = [
        f'<line x1="{chip_x1:.2f}" y1="{my:.2f}" x2="{ex - 4:.2f}" y2="{my:.2f}" '
        f'stroke="{chip_bg}" stroke-width="3" stroke-linecap="round" stroke-opacity="0.9"/>',
        f'<rect x="{chip_x0:.2f}" y="{my - chip / 2:.2f}" width="{chip:.2f}" height="{chip:.2f}" '
        f'rx="{chip * 0.2:.2f}" fill="{chip_bg}" stroke="#ffffff" stroke-opacity="0.6" '
        f'stroke-width="2"/>',
        f'<rect x="{chip_x0:.2f}" y="{my - chip / 2:.2f}" width="{chip:.2f}" height="{chip:.2f}" '
        f'rx="{chip * 0.2:.2f}" fill="url(#{CELL_SHEEN_GRADIENT_ID})"/>',
        _svg_text(
            str(tier_num),
            chip_x0 + chip / 2,
            my + chip * 0.03,
            fill=chip_fg,
            size=chip * (0.62 if tier_num < 10 else 0.5),
            weight="700",
            anchor="middle",
            family=FONT_HEADING,
        ),
        _svg_text(
            label.upper(),
            text_x,
            name_y,
            fill=tier_label_fill,
            size=40.0,
            weight="600",
            anchor="end",
            family=FONT_HEADING,
        ),
    ]
    if has_stats:
        assert league_count is not None and total_teams is not None
        chunks.append(
            _svg_text(
                _tier_band_stats_line(league_count, total_teams),
                text_x,
                my + 25.0,
                fill=stats_fill,
                size=26.0,
                weight="500",
                anchor="end",
                family=FONT_BODY,
            )
        )
    return "\n".join(chunks)


def _split_label_two_lines(text: str, max_chars: int) -> list[str]:
    """Break ``text`` at the space that best balances two lines when it exceeds ``max_chars``."""
    words = text.split()
    if len(text) <= max_chars or len(words) < 2:
        return [text]
    best = min(
        range(1, len(words)),
        key=lambda i: max(len(" ".join(words[:i])), len(" ".join(words[i:]))),
    )
    return [" ".join(words[:best]), " ".join(words[best:])]


def _tier_margin_label_stacked_svg(
    tier_num: int,
    label: str,
    my: float,
    ex: float,
    *,
    chip_bg: str,
    chip_fg: str,
    name_fill: str,
    stats_fill: str,
    league_count: int | None,
    total_teams: int | None,
) -> str:
    """Narrow-gutter tier caption: chip over the tier name over a two-line stats block.

    The column is centred in a fixed-width slot left of the silhouette edge ``ex``; in grid
    mode it slides left so no part of it straddles a vertical tile seam.
    """
    lay = _layout()
    chip = lay.tier_label_chip
    name_font = chip * 0.5
    name_lh = name_font * 1.08
    stats_font = chip * 0.34
    stats_lh = stats_font * 1.2
    name_lines = _split_label_two_lines(label.upper(), 12)
    stats_lines: list[str] = []
    if league_count is not None and total_teams is not None:
        stats_lines = [
            f"{league_count} {'league' if league_count == 1 else 'leagues'}",
            f"{total_teams} {'team' if total_teams == 1 else 'teams'}",
        ]
    gap_chip, gap_stats = chip * 0.2, chip * 0.1
    stack_h = chip + gap_chip + name_lh * len(name_lines)
    if stats_lines:
        stack_h += gap_stats + stats_lh * len(stats_lines)

    slot_w = max(chip, lay.tier_label_gutter - lay.tier_label_edge_gap - 2 * lay.page_margin_x)
    content_w = max(
        [chip]
        + [len(s) * name_font * 0.52 for s in name_lines]
        + [len(s) * stats_font * 0.52 for s in stats_lines]
    )
    y = my - stack_h / 2.0
    chip_cy = y + chip / 2.0
    # The slope runs down-left, so the stack's lowest line is closest to the silhouette.
    ex_stack = min(ex, _outline_left_x_at_y(y + stack_h))
    ex_chip = _outline_left_x_at_y(chip_cy)
    gap = lay.tier_label_edge_gap
    xc = min(ex - gap - slot_w / 2.0, ex_stack - gap - content_w / 2.0)
    seam_pad = 16.0
    for seam in sorted(_grid_seams_x(), reverse=True):
        if xc - content_w / 2 - seam_pad < seam < xc + content_w / 2 + seam_pad:
            xc = seam - seam_pad - content_w / 2

    chip_x0 = xc - chip / 2.0
    chunks: list[str] = [
        f'<line x1="{chip_x0 + chip:.2f}" y1="{chip_cy:.2f}" x2="{ex_chip - 4:.2f}" y2="{chip_cy:.2f}" '
        f'stroke="{chip_bg}" stroke-width="3" stroke-linecap="round" stroke-opacity="0.9"/>',
        f'<rect x="{chip_x0:.2f}" y="{y:.2f}" width="{chip:.2f}" height="{chip:.2f}" '
        f'rx="{chip * 0.2:.2f}" fill="{chip_bg}" stroke="#ffffff" stroke-opacity="0.6" '
        f'stroke-width="2"/>',
        f'<rect x="{chip_x0:.2f}" y="{y:.2f}" width="{chip:.2f}" height="{chip:.2f}" '
        f'rx="{chip * 0.2:.2f}" fill="url(#{CELL_SHEEN_GRADIENT_ID})"/>',
        _svg_text(
            str(tier_num),
            xc,
            chip_cy + chip * 0.03,
            fill=chip_fg,
            size=chip * (0.62 if tier_num < 10 else 0.5),
            weight="700",
            anchor="middle",
            family=FONT_HEADING,
        ),
    ]
    y += chip + gap_chip
    for line in name_lines:
        chunks.append(
            _svg_text(
                line,
                xc,
                y + name_lh / 2.0,
                fill=name_fill,
                size=name_font,
                weight="600",
                anchor="middle",
                family=FONT_HEADING,
            )
        )
        y += name_lh
    if stats_lines:
        y += gap_stats
        for line in stats_lines:
            chunks.append(
                _svg_text(
                    line,
                    xc,
                    y + stats_lh / 2.0,
                    fill=stats_fill,
                    size=stats_font,
                    weight="500",
                    anchor="middle",
                    family=FONT_BODY,
                )
            )
            y += stats_lh
    return "\n".join(chunks)


def _render_pyramid_band(
    tier_num: int,
    leagues: list[LeagueData],
    slots: dict[tuple[int, str], float],
    season: str,
    *,
    nested: NestedTier56Layout | None = None,
    womens_nested: WomensNestedLayout | None = None,
    crest_href_remap: dict[str, str] | None = None,
    gender: Gender = DEFAULT_GENDER,
    merit_competition: str | None = None,
    merit_local_offset: int = 0,
    leagues_by_tier: dict[int, list[LeagueData]] | None = None,
    merit_pyramid_band_orders: dict[int, list[LeagueData]] | None = None,
    merit_equal_column_templates: dict[int, BandLayout] | None = None,
    merit_max_column_count: int = 0,
    merit_league_column_index: dict[str, int] | None = None,
    mens_merge_merit_leagues: bool = False,
    merit_parent_overrides: StemParentOverrides | None = None,
    labels_under_valid_crests: bool = False,
) -> str:
    """Render one tier band of the pyramid triangle (tiers 1–6).

    Tier 4–6 use proportional widths derived from tier‑6 weights when feeder data is
    complete (men's only); otherwise equal-width slots per band.

    For ``gender == "womens"``, :class:`WomensNestedLayout` applies the tier 1–4 taper when feeder
    resolution succeeds (prefix inference plus optional ``women`` section on bands ``2–4``)
    and lays out NC2/NC3 as equal-width rows; otherwise every band is equal-width alphabetical.

    ``leagues_by_tier`` is optional; when set with ``merit_competition``, single-league ladders
    from the apex use the league name on the left margin instead of the generic merit tier label.

    ``merit_pyramid_band_orders`` supplies left-to-right column order from merit parent overrides
    (dual-feed columns centred between single-feed neighbours).

    ``merit_equal_column_templates`` maps league count ``n`` (>= 2) to horizontal strip geometry
    from the shallowest tier with ``n`` columns so vertical dividers align across wider bands below.

    ``merit_parent_overrides`` keys visible-band tier numbers; when a row has fewer leagues than
    the tier above, children are aligned to parent columns (sparse rows) so a single child is not
    stretched across the full chord.
    """
    if not leagues:
        return ""

    use_nested_t4 = (
        gender == "mens"
        and tier_num == 4
        and nested is not None
        and len(leagues) == len(nested.tier4_order)
        and all(lg.league_name in nested.tier4_rects for lg in leagues)
    )
    use_nested_t5 = (
        gender == "mens"
        and tier_num == 5
        and nested is not None
        and len(leagues) == len(nested.tier5_order)
        and all(lg.league_name in nested.tier5_rects for lg in leagues)
    )
    use_nested_t6 = (
        gender == "mens"
        and tier_num == 6
        and nested is not None
        and len(leagues) == len(nested.tier6_order)
        and all(lg.league_name in nested.tier6_rects for lg in leagues)
    )

    w_order = womens_nested.tier_orders.get(tier_num, ()) if womens_nested is not None else ()
    w_rects = womens_nested.tier_rects.get(tier_num, {}) if womens_nested is not None else {}
    use_womens_nested = (
        gender == "womens"
        and w_order
        and len(w_order) == len(leagues)
        and frozenset(lg.league_name for lg in w_order)
        == frozenset(lg.league_name for lg in leagues)
        and all(lg.league_name in w_rects for lg in leagues)
    )

    merge_hybrid: tuple[list[LeagueData], dict[str, tuple[float, float]]] | None = None
    if (
        mens_merge_merit_leagues
        and gender == "mens"
        and nested is not None
        and tier_num in (4, 5, 6)
    ):
        merge_hybrid = _mens_merge_hybrid_band_layout(tier_num, leagues, nested)

    if merge_hybrid is not None:
        leagues_ordered, rects_map = merge_hybrid
    elif use_nested_t4:
        assert nested is not None
        leagues_ordered = list(nested.tier4_order)
        rects_map = nested.tier4_rects
    elif use_nested_t5:
        assert nested is not None
        leagues_ordered = list(nested.tier5_order)
        rects_map = nested.tier5_rects
    elif use_nested_t6:
        assert nested is not None
        leagues_ordered = list(nested.tier6_order)
        rects_map = nested.tier6_rects
    elif use_womens_nested:
        assert womens_nested is not None
        leagues_ordered = list(w_order)
        rects_map = w_rects
    elif merit_competition is not None:
        custom = (
            merit_pyramid_band_orders.get(tier_num)
            if merit_pyramid_band_orders is not None
            else None
        )
        names_here = frozenset(lg.league_name for lg in leagues)
        if (
            custom
            and frozenset(lg.league_name for lg in custom) == names_here
            and len(custom) == len(leagues)
        ):
            leagues_ordered = list(custom)
        else:
            leagues_ordered = _alpha_sort_leagues(leagues)
        rects_map = None
    elif gender == "womens":
        leagues_ordered = _alpha_sort_leagues(leagues)
        rects_map = None
    else:
        if mens_merge_merit_leagues:
            leagues_ordered = sorted(
                leagues,
                key=lambda lg: (
                    slots.get((lg.tier_num, lg.league_name), 0.5),
                    lg.merit_geocoded_competition is not None,
                    lg.league_name.lower(),
                ),
            )
        else:
            leagues_ordered = sorted(
                leagues, key=lambda lg: slots.get((lg.tier_num, lg.league_name), 0.5)
            )
        rects_map = None

    n = len(leagues_ordered)
    lay_vertical = compute_band_layout(tier_num, 1)
    if lay_vertical is None:
        return ""

    band_gap_half = 0.0
    if n >= 2:
        lay_g = compute_band_layout(tier_num, n)
        if lay_g is not None:
            band_gap_half = lay_g.gap / 2.0

    lay_equal: BandLayout | None = None
    if rects_map is None:
        lay_equal = compute_band_layout(tier_num, n)
        if lay_equal is None:
            return ""
        if (
            merit_competition is not None
            and merit_equal_column_templates is not None
            and n >= 2
            and (tpl := merit_equal_column_templates.get(n)) is not None
        ):
            lay_equal = replace(
                tpl,
                tier_num=tier_num,
                band_top=lay_vertical.band_top,
                band_bottom=lay_vertical.band_bottom,
                band_center_y=lay_vertical.band_center_y,
                cell_h=lay_vertical.cell_h,
                row_top_y=lay_vertical.row_top_y,
            )
    y0 = lay_vertical.row_top_y
    y1 = lay_vertical.row_top_y + lay_vertical.cell_h

    merit_placements: list[tuple[LeagueData, float, float, int]] | None = None
    merit_sparse_gap_half = 0.0
    merit_n_prev = 0
    grid_n = 0
    if (
        merit_competition is not None
        and tier_num > 1
        and merit_equal_column_templates is not None
        and merit_pyramid_band_orders is not None
        and merit_parent_overrides is not None
        and rects_map is None
    ):
        prev_ord_m = merit_pyramid_band_orders.get(tier_num - 1, [])
        merit_n_prev = len(prev_ord_m)
        grid_n = merit_max_column_count if merit_max_column_count >= 2 else merit_n_prev
        tpl_m = merit_equal_column_templates.get(grid_n) if grid_n >= 2 else None
        if tpl_m is not None and n <= grid_n:
            lay_merit_align = replace(
                tpl_m,
                tier_num=tier_num,
                band_top=lay_vertical.band_top,
                band_bottom=lay_vertical.band_bottom,
                band_center_y=lay_vertical.band_center_y,
                cell_h=lay_vertical.cell_h,
                row_top_y=lay_vertical.row_top_y,
            )
            merit_placements = _merit_parent_aligned_band_placements(
                tier_num,
                leagues_ordered,
                prev_ord_m,
                lay_merit_align,
                merit_parent_overrides,
                merit_competition,
                season=season,
                merit_local_offset=merit_local_offset,
                prev_league_col_index=merit_league_column_index,
            )
            if grid_n >= 2:
                merit_sparse_gap_half = lay_merit_align.gap / 2.0

    parts: list[str] = []
    if merit_placements is not None:
        n_m = len(merit_placements)
        show_lt_merit_sparse = n_m > 1 or grid_n >= 2
        for mi, (lg, x_rect, cell_w, col_idx) in enumerate(merit_placements):
            bg, title_color = _league_cell_tier_colors(
                lg, tier_num, gender, mens_merge_merit_leagues=mens_merge_merit_leagues
            )
            trap_pts = None
            clip_id = None
            safe_left_x = None
            safe_right_x = None
            mg = merit_sparse_gap_half
            if col_idx == 0:
                trap_pts = _trapezoid_left_points(y0, y1, x_rect + cell_w + mg)
                clip_id = f"pyramidT{tier_num}Lm{mi}"
                safe_left_x = _triangle_left_x_interior(y0) + LEAGUE_SLANT_GAP
            elif col_idx == grid_n - 1:
                trap_pts = _trapezoid_right_points(y0, y1, x_rect - mg)
                clip_id = f"pyramidT{tier_num}Rm{mi}"
                safe_right_x = _triangle_right_x_interior(y0) - LEAGUE_SLANT_GAP

            mb_l = mg if trap_pts is None and col_idx > 0 else 0.0
            mb_r = mg if trap_pts is None and col_idx < grid_n - 1 else 0.0

            parts.append(
                _render_league_cell(
                    lg,
                    x_rect,
                    lay_vertical.row_top_y,
                    cell_w,
                    lay_vertical.cell_h,
                    bg,
                    title_color,
                    season,
                    trapezoid_points=trap_pts,
                    clip_id=clip_id,
                    safe_left_x=safe_left_x,
                    safe_right_x=safe_right_x,
                    show_league_title=show_lt_merit_sparse,
                    crest_href_remap=crest_href_remap,
                    gender=gender,
                    prefix_merged_merit_competition=mens_merge_merit_leagues,
                    strip_merit_tier_display_prefix=(
                        merit_competition is not None and gender == "mens"
                    ),
                    labels_under_valid_crests=labels_under_valid_crests,
                    bg_bleed_l=mb_l,
                    bg_bleed_r=mb_r,
                )
            )
        if merit_league_column_index is not None:
            for lg, _x, _w, col_idx in merit_placements:
                if not getattr(lg, "merit_column_spacer", False):
                    merit_league_column_index[lg.league_name] = col_idx
    else:
        gh = band_gap_half
        for i, lg in enumerate(leagues_ordered):
            bg, title_color = _league_cell_tier_colors(
                lg, tier_num, gender, mens_merge_merit_leagues=mens_merge_merit_leagues
            )
            if rects_map is not None:
                x_rect, cell_w = rects_map[lg.league_name]
            else:
                assert lay_equal is not None
                cx_cell = lay_equal.row_left_x + (i + 0.5) * lay_equal.cell_w_raw
                x_rect = cx_cell - lay_equal.cell_w / 2
                cell_w = lay_equal.cell_w

            trap_pts = None
            clip_id = None
            safe_left_x = None
            safe_right_x = None
            if n == 1:
                trap_pts = _trapezoid_both_points(y0, y1)
                clip_id = f"pyramidT{tier_num}both"
                if gender == "womens":
                    # Mid-band chord — avoids over-narrow crest grids at the apex when mirroring men's Prem scale.
                    y_safe = (y0 + y1) / 2
                    safe_left_x = _triangle_left_x_interior(y_safe) + LEAGUE_SLANT_GAP
                    safe_right_x = _triangle_right_x_interior(y_safe) - LEAGUE_SLANT_GAP
                elif merit_competition is not None:
                    y_ref = y0 + MERIT_SINGLE_LEAGUE_SAFE_Y_FRAC * (y1 - y0)
                    safe_left_x = _triangle_left_x_interior(y_ref) + MERIT_LEAGUE_SLANT_GAP
                    safe_right_x = _triangle_right_x_interior(y_ref) - MERIT_LEAGUE_SLANT_GAP
                else:
                    safe_left_x = _triangle_left_x_interior(y0) + LEAGUE_SLANT_GAP
                    safe_right_x = _triangle_right_x_interior(y0) - LEAGUE_SLANT_GAP
            elif i == 0:
                trap_pts = _trapezoid_left_points(y0, y1, x_rect + cell_w + gh)
                clip_id = f"pyramidT{tier_num}L{i}"
                safe_left_x = _triangle_left_x_interior(y0) + LEAGUE_SLANT_GAP
            elif i == n - 1:
                trap_pts = _trapezoid_right_points(y0, y1, x_rect - gh)
                clip_id = f"pyramidT{tier_num}R{i}"
                safe_right_x = _triangle_right_x_interior(y0) - LEAGUE_SLANT_GAP

            bg_l = gh if trap_pts is None and i > 0 else 0.0
            bg_r = gh if trap_pts is None and i < n - 1 else 0.0

            parts.append(
                _render_league_cell(
                    lg,
                    x_rect,
                    lay_vertical.row_top_y,
                    cell_w,
                    lay_vertical.cell_h,
                    bg,
                    title_color,
                    season,
                    trapezoid_points=trap_pts,
                    clip_id=clip_id,
                    safe_left_x=safe_left_x,
                    safe_right_x=safe_right_x,
                    show_league_title=n > 1,
                    crest_href_remap=crest_href_remap,
                    gender=gender,
                    prefix_merged_merit_competition=mens_merge_merit_leagues,
                    strip_merit_tier_display_prefix=(
                        merit_competition is not None and gender == "mens"
                    ),
                    labels_under_valid_crests=labels_under_valid_crests,
                    bg_bleed_l=bg_l,
                    bg_bleed_r=bg_r,
                )
            )

    bt = lay_vertical.band_top
    bb = lay_vertical.band_bottom
    tier_total_teams = sum(lg.team_count for lg in leagues_ordered)
    margin_override = None
    if merit_competition is not None and leagues_by_tier is not None:
        margin_override = _merit_band_margin_primary_label(
            leagues_by_tier,
            tier_num,
            season,
            gender,
            merit_competition=merit_competition,
        )
    parts.append(
        _tier_margin_label_svg(
            tier_num,
            season,
            bt,
            bb,
            league_count=len(leagues_ordered),
            total_teams=tier_total_teams,
            gender=gender,
            merit_competition=merit_competition,
            merit_local_offset=merit_local_offset,
            primary_label_override=margin_override,
        )
    )

    return "\n".join(parts)


def _extended_pyramid_outline_points(
    stem_bottom_y: float,
    *,
    pyramid_poly_bottom_y: float | None = None,
) -> list[tuple[float, float]]:
    """Taper closed at ``pyramid_poly_bottom_y`` (merit) or tier‑6 baseline; optional stem below."""
    apex_y = _pyramid_top_y()
    y_corner = _pyramid_bottom_y() if pyramid_poly_bottom_y is None else pyramid_poly_bottom_y
    cx = _pyramid_center_x()
    w_top = _triangle_width_at(apex_y)
    w_corner = _triangle_width_at(y_corner)
    tl = (cx - w_top / 2, apex_y)
    tr = (cx + w_top / 2, apex_y)
    br = (cx + w_corner / 2, y_corner)
    bl = (cx - w_corner / 2, y_corner)
    if stem_bottom_y <= y_corner + 0.05:
        return [tl, tr, br, bl]
    return [
        tl,
        tr,
        br,
        (cx + w_corner / 2, stem_bottom_y),
        (cx - w_corner / 2, stem_bottom_y),
        bl,
    ]


def _render_pyramid_outline(
    stem_bottom_y: float,
    *,
    pyramid_poly_bottom_y: float | None = None,
) -> str:
    pts_str = _svg_polygon_points_attr(
        _extended_pyramid_outline_points(stem_bottom_y, pyramid_poly_bottom_y=pyramid_poly_bottom_y)
    )
    return _svg_outline_polygon(pts_str)


def _tier67_separator_bar_svg() -> str:
    """Band between tier 6 and Counties — uniform inset ``G``, bar height ``G * mult``."""
    y6 = _effective_pyramid_interior_floor_y()
    g = TIER67_SEPARATOR_GAP_PX
    bar_h = g * TIER67_SEPARATOR_BAR_GAP_MULT
    xl = _triangle_left_x(y6) + g
    xr = _triangle_right_x(y6) - g
    w = max(0.0, xr - xl)
    y_top = y6 + g
    body = _svg_rect(
        xl, y_top, w, bar_h, fill=TIER67_SEPARATOR_BAR_FILL, stroke="none", stroke_width=0.0
    )
    y_edge = y_top + bar_h
    cap = _svg_line_horizontal(
        xl,
        xr,
        y_top,
        stroke=TIER67_SEPARATOR_BAR_STROKE_TOP,
        stroke_width=1.25,
    )
    cup = _svg_line_horizontal(
        xl,
        xr,
        y_edge,
        stroke=TIER67_SEPARATOR_BAR_STROKE_BOTTOM,
        stroke_width=1.25,
    )
    return "\n".join([body, cap, cup])


# ---------------------------------------------------------------------------
# Counties stem (tier 7+): forest, partitioning, autolayouts
# ---------------------------------------------------------------------------
#
# Counties leagues (tier 7+) continue below Regional 2 inside a straight-sided stem of
# the same chord width as tier 6. A filled separator band between tier 6 and tier 7
# sits inset inside the triangle outline with equal top, bottom, and side margins; slab
# height scales with that margin. The fill hue is a midpoint between tier-6 and tier-7
# league fills (there is no RFU promotion mapping).
#
# Stem rows nest by name: a league at tier *N+1* is placed under the widest matching
# tier-*N* neighbour - first by literal ``child.league_name.startswith(parent...)``,
# else by the geographical tail after the canonical tier title is stripped (so
# ``Counties 3 Hampshire`` nests under ``Counties 2 Hampshire``). Branch widths: sibling
# columns split proportionally to each child's recursive horizontal footprint — the sum of
# child footprints under plain (single-parent) edges — so nested merit ladders widen ancestor
# bands instead of collapsing when breadth sits on different absolute tiers (the older
# ``max descendants on one tier`` heuristic missed stacked merit depth).
#
# Tier 7 (Counties 1) league columns are ordered left-to-right by RFU regional organising
# competition (``competition=`` on ``league_url``) in the fixed :data:`TIER7_ROC_BLOCK_ORDER`
# sequence, then by canonical column slot within each block (:data:`_TIER7_ROC_COLUMN_SLOTS`).
# Neither depends on the season, so this row keeps the same shape across all seasons.
# Rare merged merit rows at absolute tier 7 (``pyramid_All_Leagues`` only) are inserted
# immediately after the national Counties 1 league whose team centroid is closest.
# Tiers 8–11 remain alphabetically sorted. Legacy ``tier7_column_order`` in tier_mappings JSON
# is still read for cross-season merge but no longer drives render order.
#
# Parent override values in ``data/rugby/tier_mappings/<season>.json`` may be a single
# string (one parent) or a JSON array (one stem cell stretched across the horizontal
# union of those tier-(N-1) parent bands; the subtree attaches under the sort-first
# parent for layout bookkeeping). When exactly three child leagues sit under two of
# those parents (two single-parent cells plus one two-parent span), the SVG layout
# places the outers under their respective parents and the spanning league in the
# middle (see :func:`_stem_autolayout_spanning_middle_three_feeders`). When two leagues
# at tier *N* share the same two-parent span, they are placed side by side across that
# union (2->2 grid) instead of each spanning the full width (see
# :func:`_stem_autolayout_two_into_two_dual_spans`).


def _alpha_sort_leagues(leagues: list[LeagueData]) -> list[LeagueData]:
    """Sort by league_name with natural number ordering (so '10' follows '9')."""

    def key(lg: LeagueData) -> tuple[object, ...]:
        parts = re.split(r"(\d+)", lg.league_name)
        return tuple(int(p) if p.isdigit() else p.lower() for p in parts)

    return sorted(leagues, key=key)


def _merit_natural_league_sort_key(league_name: str) -> tuple[object, ...]:
    parts = re.split(r"(\d+)", league_name)
    return tuple(int(p) if p.isdigit() else p.lower() for p in parts)


def _merit_pyramid_band_column_order(
    tier_num: int,
    leagues: list[LeagueData],
    parent_row_names: tuple[str, ...] | None,
    parent_overrides: StemParentOverrides | None,
) -> list[LeagueData]:
    """Left-to-right column order for a merit tier from tier_mappings parent links.

    Maps each child's parent name(s) to indices in the tier-above row (already ordered).
    Sorting by ``(min_parent_idx, max_parent_idx, name)`` places dual-feed leagues between
    their parents' single-feed branches (e.g. CANDY: North — Central — South).
    """
    if tier_num <= 1 or not parent_row_names or not parent_overrides:
        return _alpha_sort_leagues(leagues)
    parent_index = {name: i for i, name in enumerate(parent_row_names)}
    unset_rank = 10**9

    def sort_key(lg: LeagueData) -> tuple[int, int, tuple[object, ...]]:
        pspec = parent_overrides.get((tier_num, lg.league_name))
        if pspec is None or not pspec:
            return (unset_rank, unset_rank, _merit_natural_league_sort_key(lg.league_name))
        indices: list[int] = []
        for p in pspec:
            idx = parent_index.get(p)
            if idx is not None:
                indices.append(idx)
        if not indices:
            return (unset_rank, unset_rank, _merit_natural_league_sort_key(lg.league_name))
        return (
            min(indices),
            max(indices),
            _merit_natural_league_sort_key(lg.league_name),
        )

    return sorted(leagues, key=sort_key)


def _merit_resolve_parent_column_index(
    child: LeagueData,
    pspec: tuple[str, ...],
    prev_ord: list[LeagueData],
    competition: str,
    *,
    prev_league_col_index: dict[str, int] | None = None,
) -> int | None:
    """Map tier-(N−1) parent name(s) from overrides to a column index in ``prev_ord``.

      When ``prev_league_col_index`` is set (prior band used parent-aligned layout), match
    on the parent's **grid column** from that band—not its index in the sparse ``prev_ord``
    list—so a row of two leagues in columns 1 and 3 of a four-column grid stays narrow.
    """
    if prev_league_col_index:
        cols: list[int] = []
        for p in pspec:
            fk = _feeder_match_key(p)
            for pname, cidx in prev_league_col_index.items():
                if _feeder_match_key(pname) == fk:
                    cols.append(cidx)
                    break
        if len(cols) == 1:
            return cols[0]
        if len(cols) > 1:
            return min(cols)

    if len(pspec) == 1:
        fk = _feeder_match_key(pspec[0])
        matches = [i for i, p in enumerate(prev_ord) if _feeder_match_key(p.league_name) == fk]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            comp = child.merit_geocoded_competition
            if comp:
                for i in matches:
                    if prev_ord[i].merit_geocoded_competition == comp:
                        return i
            return matches[0]
        return None
    pick = _find_merit_parent_league(child, list(prev_ord), competition)
    if pick is None:
        return None
    fk_pick = _feeder_match_key(pick.league_name)
    for i, p in enumerate(prev_ord):
        if _feeder_match_key(p.league_name) == fk_pick:
            return i
    return None


def _merit_empty_column_spacer_league(
    tier_num: int,
    merit_competition: str,
    col_idx: int,
    *,
    season: str,
    merit_local_offset: int,
) -> LeagueData:
    """Reserve a parent-aligned slot when no merit league maps into that column (diagram-only)."""
    label = pyramid_band_tier_label(
        tier_num,
        season,
        DEFAULT_GENDER,
        merit_competition=merit_competition,
        merit_local_offset=merit_local_offset,
    )
    return LeagueData(
        tier_num=tier_num,
        tier_name=label,
        league_name=f"{_MERIT_EMPTY_COLUMN_SPACER_PREFIX}{tier_num}_{col_idx}",
        teams=[],
        team_count=0,
        merit_geocoded_competition=merit_competition or None,
        merit_chain_placeholder=True,
        merit_column_spacer=True,
    )


def _merit_parent_aligned_band_placements(
    tier_num: int,
    leagues_ordered: list[LeagueData],
    prev_ord: list[LeagueData],
    lay_template: BandLayout,
    parent_overrides: StemParentOverrides | None,
    merit_competition: str | None,
    *,
    season: str,
    merit_local_offset: int,
    prev_league_col_index: dict[str, int] | None = None,
) -> list[tuple[LeagueData, float, float, int]] | None:
    """Place leagues in parent-column slots when this band has no more leagues than the tier above.

    Reuses the tier-(N−1) column template so sparse rows do not stretch across the chord.
    Columns with no mapped league render a diagram-only spacer so the tier above keeps correct
    horizontal rhythm (avoid another parent's cell visually occupying that slice).

    Returns ``None`` when alignment cannot be inferred or when there are strictly more leagues here
    than parent columns (caller falls back to equal-width slots).
    """
    n_prev = len(prev_ord)
    n_here = len(leagues_ordered)
    grid_column_count = max(
        n_prev,
        max(prev_league_col_index.values(), default=-1) + 1 if prev_league_col_index else n_prev,
    )
    if grid_column_count < 2 or n_here > grid_column_count or tier_num <= 1:
        return None
    ovs = parent_overrides or {}
    comp = merit_competition or ""
    mc_for_ld = merit_competition or ""
    buckets: defaultdict[int, list[LeagueData]] = defaultdict(list)

    for lg in leagues_ordered:
        pspec = ovs.get((tier_num, lg.league_name))
        if pspec:
            if not pspec:
                return None
            idx = _merit_resolve_parent_column_index(
                lg, pspec, prev_ord, comp, prev_league_col_index=prev_league_col_index
            )
            if idx is None:
                return None
            buckets[idx].append(lg)
        else:
            pick = _find_merit_parent_league(lg, list(prev_ord), comp)
            if pick is None:
                return None
            idx = None
            if prev_league_col_index:
                fk_pick = _feeder_match_key(pick.league_name)
                for pname, cidx in prev_league_col_index.items():
                    if _feeder_match_key(pname) == fk_pick:
                        idx = cidx
                        break
            if idx is None:
                idx = next(
                    (
                        i
                        for i, p in enumerate(prev_ord)
                        if _feeder_match_key(p.league_name) == _feeder_match_key(pick.league_name)
                    ),
                    None,
                )
            if idx is None:
                return None
            buckets[idx].append(lg)

    out: list[tuple[LeagueData, float, float, int]] = []
    for col_idx in range(grid_column_count):
        kids = buckets[col_idx]
        if not kids:
            spacer = _merit_empty_column_spacer_league(
                tier_num,
                mc_for_ld,
                col_idx,
                season=season,
                merit_local_offset=merit_local_offset,
            )
            cx_cell = lay_template.row_left_x + (col_idx + 0.5) * lay_template.cell_w_raw
            x_rect = cx_cell - lay_template.cell_w / 2
            out.append((spacer, x_rect, lay_template.cell_w, col_idx))
            continue
        kids_sorted = sorted(kids, key=lambda x: _merit_natural_league_sort_key(x.league_name))
        span_l, span_r = cell_horizontal_extent(lay_template, col_idx)
        if len(kids_sorted) == 1:
            cx_cell = lay_template.row_left_x + (col_idx + 0.5) * lay_template.cell_w_raw
            x_rect = cx_cell - lay_template.cell_w / 2
            out.append((kids_sorted[0], x_rect, lay_template.cell_w, col_idx))
        else:
            raw_cells = _divide_span_into_cells(span_l, span_r, len(kids_sorted))
            split_cells = _apply_interior_column_gaps(raw_cells, lay_template.gap)
            for lg, (x_rect, cell_w) in zip(kids_sorted, split_cells, strict=True):
                out.append((lg, x_rect, cell_w, col_idx))
    return out


# Counties 1 row (tier 7): fixed RFU regional organising competition (ROC) block order,
# then a canonical column slot within each block. Both are season-independent so the row
# keeps the same shape from 1999-2000 to the current season.
TIER7_ROC_BLOCK_ORDER = RFU_ROC_BLOCK_ORDER
_TIER7_ROC_BLOCK_RANK: dict[str, int] = {c: i for i, c in enumerate(TIER7_ROC_BLOCK_ORDER)}

# Canonical left-to-right column slots per ROC. Each slot lists every sponsor-stripped tail
# (:func:`_tier7_normalized_tail`) that RFU has used for that league, so renames keep the same
# column: e.g. ``Wadworth Southern Counties North`` (2019-2020) and ``Counties 1 Tribute Ale
# Southern North`` (2026-2027) both resolve to South West slot 0. Historical and current tails
# coexist in one list because no two eras' names appear in the same season.
_TIER7_ROC_COLUMN_SLOTS: dict[str, tuple[tuple[str, ...], ...]] = {
    "1699": (  # South West — west (most remote) → east
        ("western counties west", "western west"),
        ("western counties north", "western north"),
        ("southern counties north", "southern north"),
        ("southern counties south", "southern south"),
    ),
    "1597": (  # Midlands
        ("midlands 3 east (north)", "midlands 2 east (north)", "midlands east (north)"),
        ("midlands 3 east (south)", "midlands 2 east (south)", "midlands east (south)"),
        ("midlands 3 west (north)", "midlands 2 west (north)", "midlands west (north)"),
        ("midlands 3 west (south)", "midlands 2 west (south)", "midlands west (south)"),
    ),
    "1623": (  # Northern
        (
            "north west 3",
            "south lancs cheshire 1",
            "south lancs cheshire division one",
            "lancs cheshire division one",
            "north two west",
            "adm lancashire and cheshire",
        ),
        ("north lancs cumbria", "cumbria division one", "cumbria"),
        (
            "north east 3",
            "durham nthmland 1",
            "durham northumberland division one",
            "durham northumberland one",
            "durham and northumberland",
            "north east",
        ),
        ("yorkshire 1", "yorkshire division one", "yorkshire one", "yorkshire"),
    ),
    "261": (  # London and SE
        ("london 3 north east", "london 2 north east"),
        ("london 3 north west", "london 2 north west"),
        ("london 3 south east", "london 2 south east"),
        ("london 3 south west", "london 2 south west"),
        ("eastern counties",),
        ("essex",),
        ("hampshire",),
        # Herts/Middx ran as one league to 2024-2025 and split in 2025-2026; the successors
        # keep the parent's column position so the row does not reshuffle around the split.
        ("herts middx", "herts"),
        ("middx",),
        ("kent",),
        ("surrey sussex",),
    ),
}

# ``tail -> (roc competition id, slot index)`` flattened from :data:`_TIER7_ROC_COLUMN_SLOTS`.
_TIER7_TAIL_TO_ROC_SLOT: dict[str, tuple[str, int]] = {
    tail: (roc, slot_idx)
    for roc, slots in _TIER7_ROC_COLUMN_SLOTS.items()
    for slot_idx, tails in enumerate(slots)
    for tail in tails
}


def _pyramid_above_tier7_postfix_order(
    leagues_by_tier: dict[int, list[LeagueData]],
    parent_overrides: StemParentOverrides | None,
) -> list[LeagueData]:
    """Men's pyramid leagues at tiers 1–6 in postfix order of the tier 4→5→6 feeder tree.

    Walks NL2 (tier 4) West→North→East, each Regional 1 child in JSON insertion order, then each
    Regional 2 child in JSON order; emits tier 6 leaves before their Regional 1 parent, then
    Regional 1 before NL2. Tiers 3, 2, 1 follow (single-league bands). Any tier 5/6 leagues not
    reachable through the feeder map are appended alphabetically at the end.
    """
    ovs = parent_overrides or {}
    t4_to_t5 = _parents_for_child_tier(ovs, 5)
    t5_to_t6 = _parents_for_child_tier(ovs, 6)
    by_tier_fk: dict[int, dict[str, LeagueData]] = {
        t: _leagues_by_feeder_key(leagues_by_tier.get(t, [])) for t in range(1, 7)
    }
    out: list[LeagueData] = []
    seen: set[str] = set()

    def emit(lg: LeagueData) -> None:
        if lg.league_name in seen:
            return
        seen.add(lg.league_name)
        out.append(lg)

    def postfix_regional1(r1_name: str) -> None:
        fk_r1 = _feeder_match_key(r1_name)
        r2_names = _cluster_feeder_child_names(
            t5_to_t6.get(fk_r1, []),
            leagues_by_tier,
            6,
        )
        for r2_name in r2_names:
            lg6 = by_tier_fk[6].get(_feeder_match_key(r2_name))
            if lg6 is not None:
                emit(lg6)
        lg5 = by_tier_fk[5].get(fk_r1)
        if lg5 is not None:
            emit(lg5)

    for nl2 in _ordered_tier4_leagues(leagues_by_tier.get(4, [])):
        fk4 = _feeder_match_key(nl2.league_name)
        r1_names = _cluster_feeder_child_names(
            t4_to_t5.get(fk4, []),
            leagues_by_tier,
            5,
        )
        for r1_name in r1_names:
            postfix_regional1(r1_name)
        emit(nl2)

    for t in (3, 2, 1):
        for lg in sorted(leagues_by_tier.get(t, ()), key=lambda x: x.league_name):
            emit(lg)

    for t in (5, 6):
        for lg in _alpha_sort_leagues(leagues_by_tier.get(t, [])):
            emit(lg)

    return out


def _tier7_parent_sort_index(
    parent_label: str,
    postfix_order: list[LeagueData],
) -> int | None:
    """Index of ``parent_label`` in ``postfix_order``, matching by name or feeder key."""
    by_name = {lg.league_name: i for i, lg in enumerate(postfix_order)}
    if parent_label in by_name:
        return by_name[parent_label]
    fk = _feeder_match_key(parent_label)
    for i, lg in enumerate(postfix_order):
        if _feeder_match_key(lg.league_name) == fk:
            return i
    return None


def _tier7_normalized_tail(league_name: str, season: str) -> str:
    """Lowercase tail after ``Counties 1 `` with sponsors stripped; ``&`` → ``and``, ``/`` → space."""
    stripped = _strip_league_title_sponsors(league_name).strip()
    prefix = mens_current_tier_name(7, season) + " "
    if stripped.lower().startswith(prefix.lower()):
        tail = stripped[len(prefix) :].strip()
    else:
        tail = stripped
    tail_cf = tail.casefold().replace("&", " and ")
    tail_cf = re.sub(r"[/]", " ", tail_cf)
    return " ".join(tail_cf.split())


def _tier7_ordered_leagues_legacy(leagues: list[LeagueData], season: str) -> list[LeagueData]:
    """Tier‑7 fallback when no league carries a recognised ROC: canonical slots, then name."""
    flat = [
        tail
        for roc in TIER7_ROC_BLOCK_ORDER
        for tails in _TIER7_ROC_COLUMN_SLOTS.get(roc, ())
        for tail in tails
    ]
    order = {name: i for i, name in enumerate(flat)}

    def sort_key(lg: LeagueData) -> tuple[int, tuple[object, ...]]:
        nt = _tier7_normalized_tail(lg.league_name, season)
        return order.get(nt, len(flat)), _stem_sort_key_league_name(lg.league_name)

    return sorted(leagues, key=sort_key)


def _tier7_roc_column_slot(roc: str, tail: str) -> int | None:
    """Canonical column index of ``tail`` within its ROC block, or ``None`` when unlisted."""
    entry = _TIER7_TAIL_TO_ROC_SLOT.get(tail)
    if entry is None or entry[0] != roc:
        return None
    return entry[1]


def _tier7_league_centroid_key(lg: LeagueData) -> tuple[str, str]:
    """Lookup key for tier-7 centroid maps: ``(merit_competition or "", league_name)``."""
    return (lg.merit_geocoded_competition or "", lg.league_name)


def _geocoded_league_centroid(data: dict) -> tuple[float, float] | None:
    """Mean team lat/lon for a :func:`load_geocoded_league` payload, or ``None`` when empty."""
    lats: list[float] = []
    lons: list[float] = []
    for team in data.get("teams") or ():
        lat = team.get("latitude")
        lon = team.get("longitude")
        if isinstance(lat, int | float) and isinstance(lon, int | float):
            lats.append(float(lat))
            lons.append(float(lon))
    if not lats:
        return None
    return sum(lats) / len(lats), sum(lons) / len(lons)


@functools.lru_cache(maxsize=64)
def _season_league_path_index(season: str) -> dict[tuple[str, str], Path]:
    """Map ``(merit_competition or "", league_name)`` → ``league_data`` JSON path."""
    season_dir = LEAGUE_DATA_DIR / season
    if not season_dir.is_dir():
        return {}
    index: dict[tuple[str, str], Path] = {}
    for filepath in season_dir.rglob("*.json"):
        if filepath.name.startswith("_"):
            continue
        rel = filepath.relative_to(season_dir)
        comp = rel.parts[1] if len(rel.parts) >= 3 and rel.parts[0] == "merit" else ""
        try:
            with open(filepath, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        name = payload.get("league_name", filepath.stem)
        if isinstance(name, str) and name.strip():
            index[(comp, name.strip())] = filepath
    return index


def _tier7_league_centroids(
    season: str,
    leagues: list[LeagueData],
) -> dict[tuple[str, str], tuple[float, float]]:
    """Mean team coordinates per tier-7 league from geocoded ``league_data`` JSON."""
    if not leagues:
        return {}
    path_index = _season_league_path_index(season)
    team_club_map = load_team_club_map()
    club_addresses = load_club_addresses()
    club_geocodes = load_club_geocodes()
    rfu_club_coords = load_rfu_club_coords()
    out: dict[tuple[str, str], tuple[float, float]] = {}
    for lg in leagues:
        key = _tier7_league_centroid_key(lg)
        if key in out:
            continue
        filepath = path_index.get(key)
        if filepath is None:
            continue
        data = load_geocoded_league(
            filepath,
            team_club_map=team_club_map,
            club_addresses=club_addresses,
            club_geocodes=club_geocodes,
            rfu_club_coords=rfu_club_coords,
        )
        centroid = _geocoded_league_centroid(data)
        if centroid is not None:
            out[key] = centroid
    return out


def _tier7_nearest_national_anchor_index(
    merit: LeagueData,
    national_ordered: list[LeagueData],
    centroids: dict[tuple[str, str], tuple[float, float]],
) -> tuple[int, float]:
    """Index of the closest national tier-7 league and the distance in km."""
    merit_centroid = centroids.get(_tier7_league_centroid_key(merit))
    if merit_centroid is None:
        return len(national_ordered), float("inf")
    best_idx = len(national_ordered)
    best_dist = float("inf")
    for idx, nat in enumerate(national_ordered):
        nat_centroid = centroids.get(_tier7_league_centroid_key(nat))
        if nat_centroid is None:
            continue
        dist = haversine_km(
            merit_centroid[0],
            merit_centroid[1],
            nat_centroid[0],
            nat_centroid[1],
        )
        if dist < best_dist or (dist == best_dist and idx < best_idx):
            best_idx = idx
            best_dist = dist
    return best_idx, best_dist


def _tier7_insert_merit_after_nearest_national(
    national_ordered: list[LeagueData],
    merit_leagues: list[LeagueData],
    centroids: dict[tuple[str, str], tuple[float, float]],
) -> list[LeagueData]:
    """Place each tier-7 merit row immediately after its closest national Counties 1 column."""
    if not merit_leagues:
        return national_ordered

    merit_anchors: list[tuple[int, float, LeagueData]] = []
    for merit in merit_leagues:
        anchor_idx, dist = _tier7_nearest_national_anchor_index(merit, national_ordered, centroids)
        merit_anchors.append((anchor_idx, dist, merit))

    buckets: dict[int, list[tuple[float, LeagueData]]] = defaultdict(list)
    trailing: list[LeagueData] = []
    for anchor_idx, dist, merit in merit_anchors:
        if anchor_idx >= len(national_ordered):
            trailing.append(merit)
        else:
            buckets[anchor_idx].append((dist, merit))

    out: list[LeagueData] = []
    for idx, nat in enumerate(national_ordered):
        out.append(nat)
        grouped = buckets.get(idx, [])
        grouped.sort(key=lambda pair: (pair[0], _stem_sort_key_league_name(pair[1].league_name)))
        out.extend(lg for _, lg in grouped)
    trailing.sort(key=lambda lg: _stem_sort_key_league_name(lg.league_name))
    out.extend(trailing)
    return out


def _tier7_ordered_leagues(
    leagues: list[LeagueData],
    season: str,
    *,
    leagues_by_tier: dict[int, list[LeagueData]] | None = None,
    parent_overrides: StemParentOverrides | None = None,
) -> list[LeagueData]:
    """Tier‑7 left‑to‑right: fixed ROC blocks, then canonical column slot inside each block.

    Block order is :data:`TIER7_ROC_BLOCK_ORDER` and slots come from
    :data:`_TIER7_ROC_COLUMN_SLOTS`, so neither depends on the season, the feeder tree, or
    RFU sponsor/renaming churn. Leagues whose ROC or tail is unrecognised sort to the end of
    their block (or the end of the row) by name, and are logged so new leagues get a slot.

    Merged merit rows at absolute tier 7 are inserted immediately after the national Counties 1
    league whose team centroid is closest (``pyramid_All_Leagues`` only).
    """
    national = [lg for lg in leagues if lg.merit_geocoded_competition is None]
    merit = [lg for lg in leagues if lg.merit_geocoded_competition is not None]

    if not any(_league_rfu_competition_id(lg) in _TIER7_ROC_BLOCK_RANK for lg in national):
        ordered = _tier7_ordered_leagues_legacy(national, season)
    else:
        unknown_block = len(TIER7_ROC_BLOCK_ORDER)
        unslotted: list[str] = []

        def sort_key(lg: LeagueData) -> tuple[int, int, int, tuple[object, ...]]:
            roc = _league_rfu_competition_id(lg)
            block = _TIER7_ROC_BLOCK_RANK.get(roc, unknown_block)
            name_key = _stem_sort_key_league_name(lg.league_name)
            slot = _tier7_roc_column_slot(roc, _tier7_normalized_tail(lg.league_name, season))
            if slot is None:
                if block != unknown_block:
                    unslotted.append(lg.league_name)
                return (block, 1, 0, name_key)
            return (block, 0, slot, name_key)

        ordered = sorted(national, key=sort_key)
        if unslotted:
            logger.warning(
                "Tier 7: no canonical ROC column slot for %s — placed at the end of their "
                "competition block; add the sponsor-stripped tail to _TIER7_ROC_COLUMN_SLOTS.",
                ", ".join(sorted(unslotted)),
            )

    if not merit:
        return ordered

    centroids = _tier7_league_centroids(season, ordered + merit)
    return _tier7_insert_merit_after_nearest_national(ordered, merit, centroids)


def _sorted_stem_leagues_at_tier(
    tier_num: int,
    leagues: list[LeagueData],
    season: str,
    *,
    leagues_by_tier: dict[int, list[LeagueData]] | None = None,
    parent_overrides: StemParentOverrides | None = None,
) -> list[LeagueData]:
    if tier_num == 7:
        return _tier7_ordered_leagues(
            leagues,
            season,
            leagues_by_tier=leagues_by_tier,
            parent_overrides=parent_overrides,
        )
    return _alpha_sort_leagues(leagues)


def _stem_sort_key_league_name(name: str) -> tuple[object, ...]:
    parts = re.split(r"(\d+)", name)
    return tuple(int(p) if p.isdigit() else p.lower() for p in parts)


def _stem_sort_children(nodes: list[StemTreeNode]) -> list[StemTreeNode]:
    return sorted(nodes, key=lambda sn: _stem_sort_key_league_name(sn.league.league_name))


def _stem_forest_registry_key(lg: LeagueData) -> tuple[str, str]:
    """Stem node registry key: merit geocode folder + league name (national rows use ``""``)."""
    return (lg.merit_geocoded_competition or "", lg.league_name)


def _build_stem_forest(
    leagues_by_tier: dict[int, list[LeagueData]],
    season: str,
    parent_overrides: StemParentOverrides | None = None,
    *,
    log_unlinked: bool = True,
    merit_competition: str | None = None,
) -> tuple[list[StemTreeNode], dict[int, list[StemTreeNode]]]:
    stem_tiers = sorted(t for t in leagues_by_tier if t >= 7)
    orphans: dict[int, list[StemTreeNode]] = {}

    tier7_sorted = _sorted_stem_leagues_at_tier(
        7,
        leagues_by_tier.get(7, []),
        season,
        leagues_by_tier=leagues_by_tier,
        parent_overrides=parent_overrides,
    )
    roots: list[StemTreeNode] = []
    by_league: dict[tuple[str, str], list[StemTreeNode]] = defaultdict(list)
    for lg in tier7_sorted:
        n = StemTreeNode(lg)
        roots.append(n)
        by_league[_stem_forest_registry_key(lg)].append(n)

    for t in stem_tiers:
        if t <= 7:
            continue
        parents_ld = leagues_by_tier.get(t - 1, [])
        for lg in _sorted_stem_leagues_at_tier(
            t,
            leagues_by_tier.get(t, []),
            season,
            leagues_by_tier=leagues_by_tier,
            parent_overrides=parent_overrides,
        ):
            parent_lds = _resolve_stem_parents(
                lg,
                parents_ld,
                season,
                parent_overrides,
                merit_competition=merit_competition,
                leagues_by_tier=leagues_by_tier,
            )
            if not parent_lds:
                orphan_node = StemTreeNode(lg)
                orphans.setdefault(t, []).append(orphan_node)
                if log_unlinked:
                    logger.warning(
                        "Stem tier %d: no tier-%d parent given or inferred for %r — "
                        "extra layout row.",
                        t,
                        t - 1,
                        lg.league_name,
                    )
                continue
            parent_lds_sorted = sorted(
                parent_lds,
                key=lambda p: _stem_sort_key_league_name(p.league_name),
            )
            primary = parent_lds_sorted[0]
            parent_nodes = by_league.get(_stem_forest_registry_key(primary), [])
            if not parent_nodes:
                orphans.setdefault(t, []).append(StemTreeNode(lg))
                if log_unlinked:
                    logger.warning(
                        "Stem tier %d: parent tier-%d league missing from stem data for %r — "
                        "extra layout row.",
                        t,
                        t - 1,
                        lg.league_name,
                    )
                continue
            child_node = StemTreeNode(lg)
            if len(parent_lds_sorted) > 1:
                child_node.layout_span_union_parent_names = tuple(
                    p.league_name for p in parent_lds_sorted
                )
            parent_nodes[0].children.append(child_node)
            by_league[_stem_forest_registry_key(lg)].append(child_node)

    uniq_nodes: dict[int, StemTreeNode] = {}
    for r in roots:
        uniq_nodes[id(r)] = r
    for lst in by_league.values():
        for sn in lst:
            uniq_nodes[id(sn)] = sn
    for n in uniq_nodes.values():
        n.children = _stem_sort_children(n.children)

    return roots, orphans


def _stem_subtree_horizontal_footprint(node: StemTreeNode) -> int:
    """Rough horizontal slice needed under ``node`` for nested counties + merit ladders.

    Each plain child contributes at least one unit; grandchildren add recursively so parallel
    merit tiers stacked under different intermediate parents widen higher ancestors (merged
    ``pyramid_All_Leagues`` diagram).
    """
    if not node.children:
        return 1
    total = 0
    for ch in node.children:
        total += max(1, _stem_subtree_horizontal_footprint(ch))
    return max(1, total)


def _stem_branch_column_weight(node: StemTreeNode) -> float:
    """Sibling share from cumulative subtree footprint (national + merit descendants)."""
    return float(max(1, _stem_subtree_horizontal_footprint(node)))


def _stem_child_parent_map(roots: list[StemTreeNode]) -> dict[int, StemTreeNode | None]:
    """Map ``id(node)`` → immediate parent :class:`StemTreeNode` (roots map to ``None``)."""
    out: dict[int, StemTreeNode | None] = {}

    def walk(par: StemTreeNode | None, n: StemTreeNode) -> None:
        out[id(n)] = par
        for ch in n.children:
            walk(n, ch)

    for r in roots:
        walk(None, r)
    return out


def _iter_stem_subtree(node: StemTreeNode) -> Iterator[StemTreeNode]:
    """Yield ``node`` and all its descendants in DFS pre-order (child list order)."""
    yield node
    for ch in node.children:
        yield from _iter_stem_subtree(ch)


def _iter_stem_forest(roots: list[StemTreeNode]) -> Iterator[StemTreeNode]:
    """Yield every node in the stem forest in DFS pre-order (root list, then per-root subtree)."""
    for r in roots:
        yield from _iter_stem_subtree(r)


def _stem_build_stem_node_index(roots: list[StemTreeNode]) -> dict[tuple[int, str], StemTreeNode]:
    return {(n.league.tier_num, n.league.league_name): n for n in _iter_stem_forest(roots)}


def _stem_two_parent_grandparent_ok(
    pa: StemTreeNode, pb: StemTreeNode, child_parent: dict[int, StemTreeNode | None]
) -> bool:
    """True when ``pa``/``pb`` belong to one regional column: same immediate parent, same
    grandparent (e.g. Berks Counties 3 North/South hang under different Counties 2 leagues but
    share a Counties 1 grandparent), or both are stem roots with no parent at all — two Counties 1
    (or equivalent) leagues sitting directly adjacent in the forest.
    """
    parent_pa = child_parent.get(id(pa))
    parent_pb = child_parent.get(id(pb))
    if parent_pa is None and parent_pb is None:
        return True
    if parent_pa is None or parent_pb is None:
        return False
    if parent_pa is parent_pb:
        return True
    grand_pa = child_parent.get(id(parent_pa))
    grand_pb = child_parent.get(id(parent_pb))
    return grand_pa is not None and grand_pa is grand_pb


def _stem_collect_two_parent_siblings(
    pa: StemTreeNode, pb: StemTreeNode, tc: int
) -> tuple[list[StemTreeNode], list[StemTreeNode]]:
    """Non-span tier-``tc`` children of ``pa`` / ``pb``, sorted left-to-right by ``layout_x``."""

    def singles_at(parent: StemTreeNode) -> list[StemTreeNode]:
        return sorted(
            (
                ch
                for ch in parent.children
                if ch.league.tier_num == tc and not ch.layout_span_union_parent_names
            ),
            key=lambda ch: ch.layout_x,
        )

    return singles_at(pa), singles_at(pb)


def _stem_layout_span_collision_row(
    pa: StemTreeNode,
    pb: StemTreeNode,
    span_nodes: list[StemTreeNode],
    *,
    equal_weight_pairs: set[frozenset[int]],
) -> None:
    """Lay ``span_nodes`` (real children spanning exactly ``{pa, pb}``) out in one row alongside
    ``pa``'s / ``pb``'s own non-span children at the same tier, instead of demoting them to a
    full-width orphan row that throws away their real linkage.

    Generalizes the old "exactly one single per parent" (3-under-2) and "exactly two co-spanning
    siblings" (2-into-2) special cases to any number of each: columns run left singles (in their
    existing x-order), then the span node(s) (alphabetically, for determinism), then right
    singles — each weighted by its own existing width, so a lone single (which already inherited
    its full parent band) reduces to the original 3-under-2 math, and an empty side just omits
    itself from the row.
    """
    tc = span_nodes[0].league.tier_num
    left_singles, right_singles = _stem_collect_two_parent_siblings(pa, pb, tc)
    columns = [*left_singles, *span_nodes, *right_singles]
    n = len(columns)
    if n < 2:
        return
    span_ids = frozenset(id(sn) for sn in span_nodes)
    p_left, p_right = sorted((pa, pb), key=lambda p: p.layout_x)
    union_x0 = min(p_left.layout_x, p_right.layout_x)
    union_x1 = max(p_left.layout_x + p_left.layout_w, p_right.layout_x + p_right.layout_w)
    band_w = max(1e-6, union_x1 - union_x0)
    gap = STEM_CHILD_GAP_PX
    inner = max(0.0, band_w - gap * (n - 1))
    if inner <= 0:
        return
    single_weights = [c.layout_w for c in (*left_singles, *right_singles)]
    span_weight = (sum(single_weights) / len(single_weights)) if single_weights else band_w / n
    weights = [span_weight if id(c) in span_ids else c.layout_w for c in columns]
    tw = sum(weights) or 1.0
    pos = union_x0
    for i, (node, wgt) in enumerate(zip(columns, weights, strict=False)):
        if i == n - 1:
            cw = max(1e-6, union_x0 + band_w - pos)
        else:
            cw = max(1e-6, inner * (wgt / tw))
        _stem_partition_subtree(node, pos, cw, equal_weight_pairs=equal_weight_pairs)
        pos += cw + gap
    logger.debug(
        "Stem auto %d-under-2 layout tier %d: %r under %r / %r",
        n,
        tc,
        [c.league.league_name for c in columns],
        p_left.league.league_name,
        p_right.league.league_name,
    )


def _stem_dual_parent_equal_band_pairs(roots: list[StemTreeNode]) -> set[frozenset[int]]:
    """Sibling bands forced equal wherever a league spans exactly two named parents.

    Every dual-parent override identifies two tier-(N−1) anchors ``pa`` / ``pb``. Horizontal weight
    must treat those anchors' partition siblings equally before union-span passes run — otherwise a
    subtree that hosts extra tiers under only one anchor (e.g. Midlands East NE/NW under North while
    Central spans North+South) inflates that anchor and breaks the span geometry.

    Resolution:

    * If both anchors share one immediate parent (common case below Regional roots), average ``pa``
      and ``pb``.
    * If their immediate parents differ (e.g. Berks Counties 3 North vs South → different Counties
      2 parents), average those parents instead.
    * If both anchors are stem roots (parents ``None``), average the anchors themselves — needed
      when a Counties 2 league spans two Counties 1 roots (e.g. Midlands West East/West).
    """
    index = _stem_build_stem_node_index(roots)
    parent_map = _stem_child_parent_map(roots)
    pairs: set[frozenset[int]] = set()

    def walk(n: StemTreeNode) -> None:
        names = n.layout_span_union_parent_names
        if names and len(names) == 2 and len(frozenset(names)) == 2:
            tc = n.league.tier_num
            tp = tc - 1
            ordered = sorted(names, key=lambda s: _stem_sort_key_league_name(s))
            pa = index.get((tp, ordered[0]))
            pb = index.get((tp, ordered[1]))
            if pa is not None and pb is not None and pa is not pb:
                p_par = parent_map.get(id(pa))
                q_par = parent_map.get(id(pb))
                if p_par is not None and q_par is not None:
                    if p_par is not q_par:
                        pairs.add(frozenset({id(p_par), id(q_par)}))
                    else:
                        pairs.add(frozenset({id(pa), id(pb)}))
                elif p_par is None and q_par is None:
                    pairs.add(frozenset({id(pa), id(pb)}))
        for ch in n.children:
            walk(ch)

    for r in roots:
        walk(r)
    return pairs


def _stem_two_into_two_dual_span_pairs(
    roots: list[StemTreeNode],
) -> list[tuple[StemTreeNode, StemTreeNode, StemTreeNode, StemTreeNode]]:
    """Sibling leagues that share the exact same two-parent span → lay out 2×2 under those parents.

    Returns tuples ``(child_left, child_right, parent_left, parent_right)`` with ``*_left`` slots
    ordered by :func:`_stem_sort_key_league_name` (no layout pass required).

    Callers should add ``frozenset({id(parent_left), id(parent_right)})`` to equal-weight sibling
    pairs (``_stem_build_layout`` does this) so the tier-(N−1) columns split 50/50 and line up with
    this row's 50/50 split.
    """
    index = _stem_build_stem_node_index(roots)
    parent_map = _stem_child_parent_map(roots)

    span_children: list[StemTreeNode] = []

    def walk(n: StemTreeNode) -> None:
        if len(n.layout_span_union_parent_names) == 2:
            span_children.append(n)
        for ch in n.children:
            walk(ch)

    for r in roots:
        walk(r)

    groups: dict[tuple[int, frozenset[str]], list[StemTreeNode]] = defaultdict(list)
    for n in span_children:
        groups[(n.league.tier_num, frozenset(n.layout_span_union_parent_names))].append(n)

    out: list[tuple[StemTreeNode, StemTreeNode, StemTreeNode, StemTreeNode]] = []
    for members in groups.values():
        if len(members) != 2:
            continue
        a, b = members[0], members[1]
        if frozenset(a.layout_span_union_parent_names) != frozenset(
            b.layout_span_union_parent_names
        ):
            continue
        tc = a.league.tier_num
        tp = tc - 1
        sorted_names = sorted(
            a.layout_span_union_parent_names,
            key=lambda s: _stem_sort_key_league_name(s),
        )
        pa = index.get((tp, sorted_names[0]))
        pb = index.get((tp, sorted_names[1]))
        if pa is None or pb is None:
            continue
        p_left, p_right = sorted(
            (pa, pb),
            key=lambda p: _stem_sort_key_league_name(p.league.league_name),
        )
        if parent_map.get(id(a)) is None or parent_map.get(id(a)) is not parent_map.get(id(b)):
            continue
        c_left, c_right = sorted(
            (a, b),
            key=lambda sn: _stem_sort_key_league_name(sn.league.league_name),
        )
        out.append((c_left, c_right, p_left, p_right))

    return out


def _stem_resolve_equal_pair_weights(
    children: list[StemTreeNode],
    weights: list[float],
    equal_weight_pairs: set[frozenset[int]],
) -> None:
    """Average weights for sibling pairs in ``equal_weight_pairs`` (preserves their combined share)."""
    if not equal_weight_pairs:
        return
    ids = [id(c) for c in children]
    n = len(children)
    for i in range(n):
        for j in range(i + 1, n):
            if frozenset({ids[i], ids[j]}) in equal_weight_pairs:
                avg = (weights[i] + weights[j]) / 2.0
                weights[i] = avg
                weights[j] = avg


def _stem_partition_subtree(
    node: StemTreeNode,
    x0: float,
    w: float,
    *,
    equal_weight_pairs: set[frozenset[int]],
) -> None:
    node.layout_x = x0
    node.layout_w = max(1e-6, w)
    if not node.children:
        return

    children = node.children
    plain = [c for c in children if not c.layout_span_union_parent_names]
    spanning = [c for c in children if c.layout_span_union_parent_names]

    if not plain:
        for ch in children:
            _stem_partition_subtree(ch, x0, max(1e-6, w), equal_weight_pairs=equal_weight_pairs)
        return

    weights = [_stem_branch_column_weight(c) for c in plain]
    _stem_resolve_equal_pair_weights(plain, weights, equal_weight_pairs)
    tw = sum(weights)
    gap = STEM_CHILD_GAP_PX
    nch = len(plain)
    inner = max(0.0, w - gap * max(0, nch - 1))
    pos = x0
    accrued = 0.0

    for i, ch in enumerate(plain):
        if i == nch - 1:
            cw = max(1e-6, inner - accrued)
        else:
            cw = inner * ((weights[i] / tw) if tw > 0 else 1.0 / nch)
            accrued += cw
        _stem_partition_subtree(ch, pos, cw, equal_weight_pairs=equal_weight_pairs)
        pos += cw
        if i < nch - 1:
            pos += gap

    # Multi-parent leagues take their band from _stem_apply_multi_parent_span_layouts (and related
    # autolayout passes). Including them in this horizontal split steals width from real siblings
    # (e.g. Midlands East NE/NW squeezed beside Counties 3 Central).
    strip = max(1e-6, STEM_CHILD_GAP_PX)
    for sc in spanning:
        sc.layout_x = x0
        sc.layout_w = strip


def _stem_partition_roots(
    roots: list[StemTreeNode],
    stem_inner_w: float,
    *,
    equal_weight_pairs: set[frozenset[int]],
    x0: float = 0.0,
) -> None:
    if not roots:
        return
    weights = [_stem_branch_column_weight(r) for r in roots]
    _stem_resolve_equal_pair_weights(list(roots), weights, equal_weight_pairs)
    tw = sum(weights)
    gap = STEM_CHILD_GAP_PX
    n = len(roots)
    inner = max(0.0, stem_inner_w - gap * max(0, n - 1))
    pos = x0
    accrued = 0.0

    for i, r in enumerate(roots):
        if i == n - 1:
            w_blk = max(1e-6, inner - accrued)
        else:
            w_blk = inner * ((weights[i] / tw) if tw > 0 else 1.0 / n)
            accrued += w_blk
        _stem_partition_subtree(r, pos, w_blk, equal_weight_pairs=equal_weight_pairs)
        pos += w_blk
        if i < n - 1:
            pos += gap


#: Instagram grid tile column (left → right) for each RFU area's Counties 1 subtrees.
INSTAGRAM_GRID_STEM_REGION_COLUMN: dict[str, int] = {
    "South West": 0,
    "Midlands": 1,
    "North": 1,
    "London & SE": 2,
}
_INSTAGRAM_GRID_STEM_REGION_ORDER = ("South West", "Midlands", "North", "London & SE")


def _stem_partition_roots_in_columns(
    roots: list[StemTreeNode],
    stem_inner_w: float,
    seams_rel: Sequence[float],
    *,
    equal_weight_pairs: set[frozenset[int]],
) -> list[list[StemTreeNode]] | None:
    """Instagram grid: place each Counties 1 subtree whole in its RFU area's tile column.

    Columns follow :data:`INSTAGRAM_GRID_STEM_REGION_COLUMN` (inset by
    :data:`INSTAGRAM_GRID_STEM_SEAM_GAP_PX` at each seam); roots keep their hint order within an
    area and areas follow :data:`_INSTAGRAM_GRID_STEM_REGION_ORDER`. A root with no known area
    joins the column of the root before it. Returns the root groups per column, or ``None``
    (caller falls back to full width) when there are no seams.
    """
    seams = [s for s in sorted(seams_rel) if 0.0 < s < stem_inner_w]
    if len(seams) != 2 or not roots:
        return None
    rank = {r: i for i, r in enumerate(_INSTAGRAM_GRID_STEM_REGION_ORDER)}
    keyed: list[tuple[int, int, StemTreeNode]] = []
    prev_region = _INSTAGRAM_GRID_STEM_REGION_ORDER[0]
    for i, r in enumerate(roots):
        region = league_rfu_region(r.league)
        if region not in rank:
            logger.warning(
                "Stem root %r has no RFU area; kept beside its neighbour.", r.league.league_name
            )
            region = prev_region
        prev_region = region
        keyed.append((rank[region], i, r))
        for d in _iter_stem_subtree(r):
            dr = league_rfu_region(d.league)
            if d is not r and dr is not None and dr != region:
                logger.warning(
                    "Stem area mismatch: %r (%s) sits under root %r (%s).",
                    d.league.league_name,
                    dr,
                    r.league.league_name,
                    region,
                )
    groups: list[list[StemTreeNode]] = [[], [], []]
    for rk, _i, r in sorted(keyed, key=lambda t: (t[0], t[1])):
        groups[INSTAGRAM_GRID_STEM_REGION_COLUMN[_INSTAGRAM_GRID_STEM_REGION_ORDER[rk]]].append(r)
    g = INSTAGRAM_GRID_STEM_SEAM_GAP_PX
    edges = [0.0, *seams, stem_inner_w]
    for j, group in enumerate(groups):
        lo = edges[j] + (g if j > 0 else 0.0)
        hi = edges[j + 1] - (g if j < len(seams) else 0.0)
        if group:
            _stem_partition_roots(group, hi - lo, equal_weight_pairs=equal_weight_pairs, x0=lo)
    return groups


def _stem_apply_multi_parent_span_layouts(
    roots: list[StemTreeNode],
    *,
    equal_weight_pairs: set[frozenset[int]],
    dual_span_skip_ids: frozenset[int] = frozenset(),
) -> list[tuple[StemTreeNode, float, float]]:
    """Stretch nodes with multi-parent overrides across the union of parent tier bands.

    Only safe when nothing else at that tier already occupies the union: a multi-parent child
    that is one of *several* children under either named parent (e.g. a merit competition
    linked to two Counties parents that also have their own regular single-parent children)
    would otherwise be stretched straight over those unrelated siblings' cells — two different
    leagues drawn into the same rectangle. Return those nodes unstretched (with the union
    ``(x0, width)`` they *should* have occupied) so the caller can demote them to their own row
    below the linked one instead — using that real geometry rather than an arbitrary equal
    share of the whole canvas — rather than leaving them at the near-zero-width placeholder
    :func:`_stem_partition_subtree` gives every spanning child up front.
    """

    index = _stem_build_stem_node_index(roots)
    span_nodes = [n for n in _iter_stem_forest(roots) if n.layout_span_union_parent_names]
    span_nodes.sort(key=lambda sn: sn.league.tier_num, reverse=True)

    collided: list[tuple[StemTreeNode, float, float]] = []
    for n in span_nodes:
        if id(n) in dual_span_skip_ids:
            continue
        ptier = n.league.tier_num - 1
        rects: list[tuple[float, float]] = []
        for pname in n.layout_span_union_parent_names:
            pnode = index.get((ptier, pname))
            if pnode is None:
                continue
            rects.append((pnode.layout_x, pnode.layout_x + pnode.layout_w))
        if len(rects) < 2:
            continue
        x0 = min(a for a, _ in rects)
        x1 = max(b for _, b in rects)
        siblings_at_tier = (
            sn
            for sn in _iter_stem_forest(roots)
            if sn is not n and sn.league.tier_num == n.league.tier_num
        )
        collides = any(
            sn.layout_x < x1 - 1e-6 and x0 < sn.layout_x + sn.layout_w - 1e-6
            for sn in siblings_at_tier
        )
        if collides:
            collided.append((n, x0, max(1e-6, x1 - x0)))
            continue
        _stem_partition_subtree(n, x0, max(1e-6, x1 - x0), equal_weight_pairs=equal_weight_pairs)
    return collided


def _stem_autolayout_two_into_two_dual_spans(
    pairs: list[tuple[StemTreeNode, StemTreeNode, StemTreeNode, StemTreeNode]],
    roots: list[StemTreeNode],
    *,
    equal_weight_pairs: set[frozenset[int]],
) -> list[tuple[StemTreeNode, StemTreeNode, float, float]]:
    """Split the union of two parent bands evenly between two sibling dual-span leagues.

    Used when overrides give **two** tier-*N* leagues the **same** ``[parent₁, parent₂]`` span so
    both draw from the same Counties pair (e.g. Midlands West East/West each → North+South): draw
    them as **two columns** instead of stacking two full-width spans.

    Only safe as a flat 50/50 split when that union isn't already occupied by *other* real
    children under either named parent (e.g. besides the dual-span pair, each parent also has its
    own single-parent child) — otherwise the pair's 50/50 split lands exactly on top of those
    unrelated siblings' cells, since each half is sized to one parent's own column width. Collided
    pairs are instead handed to :func:`_stem_layout_span_collision_row`, which lays the pair out
    alongside those real siblings in one row rather than demoting them. Always returns an empty
    list now (kept for call-site compatibility) — every pair is fully resolved here.
    """
    if not pairs:
        return []
    gap = STEM_CHILD_GAP_PX
    collided: list[tuple[StemTreeNode, StemTreeNode, float, float]] = []
    for c_left, c_right, p_left, p_right in pairs:
        union_x0 = min(p_left.layout_x, p_right.layout_x)
        union_x1 = max(
            p_left.layout_x + p_left.layout_w,
            p_right.layout_x + p_right.layout_w,
        )
        tier = c_left.league.tier_num
        siblings_at_tier = (
            sn
            for sn in _iter_stem_forest(roots)
            if sn is not c_left and sn is not c_right and sn.league.tier_num == tier
        )
        collides = any(
            sn.layout_x < union_x1 - 1e-6 and union_x0 < sn.layout_x + sn.layout_w - 1e-6
            for sn in siblings_at_tier
        )
        if collides:
            _stem_layout_span_collision_row(
                p_left, p_right, [c_left, c_right], equal_weight_pairs=equal_weight_pairs
            )
            continue
        band_w = max(1e-6, union_x1 - union_x0)
        inner = max(0.0, band_w - gap)
        if inner <= 0:
            continue
        w_first = inner / 2.0
        pos = union_x0
        _stem_partition_subtree(c_left, pos, w_first, equal_weight_pairs=equal_weight_pairs)
        pos += w_first + gap
        w_second = max(1e-6, union_x0 + band_w - pos)
        _stem_partition_subtree(c_right, pos, w_second, equal_weight_pairs=equal_weight_pairs)

        logger.debug(
            "Stem auto 2→2 dual-span tier %d: %r | %r under %r / %r",
            c_left.league.tier_num,
            c_left.league.league_name,
            c_right.league.league_name,
            p_left.league.league_name,
            p_right.league.league_name,
        )
    return collided


def _stem_autolayout_spanning_middle_three_feeders(
    roots: list[StemTreeNode],
    *,
    equal_weight_pairs: set[frozenset[int]],
    dual_span_skip_ids: frozenset[int] = frozenset(),
) -> None:
    """Place a lone two-parent span in a row alongside its parents' own non-span children.

    Structural pattern (child tier ``tc``, parents at ``tc - 1``): one league lists two parents
    (``layout_span_union_parent_names``) and is a real tree child of exactly one of them. Any
    number of non-span children (zero or more, not just exactly one) may sit under either parent —
    see :func:`_stem_layout_span_collision_row` for how they're all laid out together.

    The two parent columns use **equal sibling weights** during :func:`_stem_partition_roots` (see
    :func:`_stem_dual_parent_equal_band_pairs`) so the spanning league, stored under only one
    parent in the tree, does not inflate that parent's column. Optional ``stem_slot_strips`` run
    later and may override.

    ``dual_span_skip_ids`` excludes nodes already positioned by
    :func:`_stem_autolayout_two_into_two_dual_spans` — a span child that shares its exact
    two-parent link with a sibling span child (the 2-into-2 case) is handled there as a pair
    instead of independently here, which would otherwise reposition both siblings to the same
    slot right after the dual-span pass correctly split them into two columns.
    """
    index = _stem_build_stem_node_index(roots)
    child_parent = _stem_child_parent_map(roots)

    span_nodes = [
        n
        for n in _iter_stem_forest(roots)
        if n.layout_span_union_parent_names
        and len(n.layout_span_union_parent_names) == 2
        and id(n) not in dual_span_skip_ids
    ]
    span_nodes.sort(key=lambda sn: sn.league.tier_num, reverse=True)

    for span_child in span_nodes:
        names = span_child.layout_span_union_parent_names
        tp = span_child.league.tier_num - 1
        pnodes = [index.get((tp, pname)) for pname in names]
        if any(pn is None for pn in pnodes):
            continue
        pa, pb = pnodes
        if frozenset(names) != frozenset({pa.league.league_name, pb.league.league_name}):
            continue
        if not _stem_two_parent_grandparent_ok(pa, pb, child_parent):
            continue
        if not ((span_child in pa.children) ^ (span_child in pb.children)):
            continue
        _stem_layout_span_collision_row(pa, pb, [span_child], equal_weight_pairs=equal_weight_pairs)


def _stem_apply_slot_strips(
    roots: list[StemTreeNode],
    strips: tuple[StemSlotStrip, ...],
    *,
    equal_weight_pairs: set[frozenset[int]],
) -> None:
    """Re-layout named leagues into weighted columns sharing one horizontal span."""
    if not strips:
        return
    index = _stem_build_stem_node_index(roots)
    gap = STEM_CHILD_GAP_PX

    for strip in strips:
        strip_boxes: list[tuple[float, float]] = []
        skip_strip = False
        for band in strip.bands:
            for nm in band.leagues:
                node = index.get((band.tier, nm))
                if node is None:
                    logger.warning(
                        "stem_slot_strips: missing league tier %d %r — skipping strip",
                        band.tier,
                        nm,
                    )
                    skip_strip = True
                    break
                strip_boxes.append((node.layout_x, node.layout_x + node.layout_w))
            if skip_strip:
                break
        if skip_strip or len(strip_boxes) < 2:
            continue

        strip_x0 = min(a for a, _ in strip_boxes)
        strip_x1 = max(b for _, b in strip_boxes)
        strip_width = strip_x1 - strip_x0

        for band in strip.bands:
            n_slots = len(band.leagues)
            if n_slots != len(band.weights) or n_slots == 0:
                continue
            tw = sum(band.weights)
            if tw <= 0:
                continue
            inner = max(0.0, strip_width - gap * max(0, n_slots - 1))
            pos = strip_x0
            for i, nm in enumerate(band.leagues):
                node = index.get((band.tier, nm))
                if node is None:
                    continue
                if i == n_slots - 1:
                    cw = max(1e-6, strip_x0 + strip_width - pos)
                else:
                    cw = inner * (band.weights[i] / tw)
                _stem_partition_subtree(node, pos, cw, equal_weight_pairs=equal_weight_pairs)
                pos += cw
                if i < n_slots - 1:
                    pos += gap


def _stem_collect_hierarchical_placements(
    roots: list[StemTreeNode],
) -> dict[int, list[tuple[LeagueData, float, float]]]:
    out: dict[int, list[tuple[LeagueData, float, float]]] = {}

    def walk(n: StemTreeNode) -> None:
        t = n.league.tier_num
        out.setdefault(t, []).append((n.league, n.layout_x, n.layout_w))
        for ch in n.children:
            walk(ch)

    for r in roots:
        walk(r)
    for cells in out.values():
        cells.sort(key=lambda row: row[1])
    return out


def _stem_orphan_root_geometry(
    orphan_nodes: list[StemTreeNode],
    stem_inner_w: float,
) -> list[tuple[StemTreeNode, float, float]]:
    """Equal-width slots spanning the stem interior for unattached subtree roots."""
    if not orphan_nodes:
        return []
    ordered = sorted(
        orphan_nodes,
        key=lambda sn: _stem_sort_key_league_name(sn.league.league_name),
    )
    n = len(ordered)
    cell_w_raw = stem_inner_w / n
    gap = min(8.0, cell_w_raw * 0.06)
    cell_w = cell_w_raw - gap

    placements: list[tuple[StemTreeNode, float, float]] = []
    for idx, sn in enumerate(ordered):
        cell_cx = (idx + 0.5) * cell_w_raw
        x_left = cell_cx - cell_w / 2
        placements.append((sn, x_left, cell_w))

    return placements


def _merit_canvas_horizontal_weight_pyramid(leagues_by_tier: dict[int, list[LeagueData]]) -> float:
    """Merit horizontal demand: max of scaled chord packing and raw league counts per band.

    ``n * w_row / w_nat`` captures deep wide rows; each band also contributes at least ``n`` so
    apex tiers with several leagues are not under-weighted when ``w_row ≪ w_nat``.
    """
    cap = max(leagues_by_tier.keys(), default=0)
    if cap < 1:
        return 1.0
    denom = max(PYRAMID_NUM_BANDS, cap)
    w_nat = max(1.0, _triangle_interior_width_at(_pyramid_bottom_y()))
    demand = 1.0
    bh = _pyramid_height_px() / float(denom)
    for t in range(1, cap + 1):
        row = leagues_by_tier.get(t, ())
        n = len(row)
        if n == 0:
            continue
        y_band_bottom = _pyramid_top_y() + t * bh
        w_row = max(1.0, _triangle_interior_width_at(y_band_bottom))
        scaled = float(n) * w_row / w_nat
        demand = max(demand, scaled, float(n))
    return max(demand, 1.0)


def _canvas_horizontal_weight(
    leagues_by_tier: dict[int, list[LeagueData]],
    stem_forest: tuple[list[StemTreeNode], dict[int, list[StemTreeNode]]] | None,
    *,
    is_merit: bool = False,
) -> float:
    """Horizontal packing demand: widest pyramid band vs stem footprint sums vs widest stem row."""
    if is_merit:
        pyramid_w = _merit_canvas_horizontal_weight_pyramid(leagues_by_tier)
    else:
        pyramid_w = max((len(leagues_by_tier.get(t, ())) for t in range(1, 7)), default=0)
    if stem_forest is None:
        return float(max(pyramid_w, 1))

    roots, orphans = stem_forest
    stem_roots_w = math.fsum(_stem_branch_column_weight(r) for r in roots)
    orphan_band_max = 0.0
    for lst in orphans.values():
        if lst:
            orphan_band_max = max(
                orphan_band_max,
                math.fsum(_stem_branch_column_weight(o) for o in lst),
            )

    stem_row_cells_m = 0
    stem_tiers = sorted(t for t in leagues_by_tier if t >= 7)
    for t in stem_tiers:
        leagues_here = leagues_by_tier.get(t, ())
        if not leagues_here:
            continue
        oc = len(orphans.get(t, ()))
        pc = len(leagues_here) - oc
        if pc > 0 and oc > 0:
            row_m = max(pc, oc)
        else:
            row_m = pc + oc
        stem_row_cells_m = max(stem_row_cells_m, row_m)

    return float(max(pyramid_w, stem_roots_w, orphan_band_max, stem_row_cells_m, 1.0))


@dataclass
class StemLayout:
    roots: list[StemTreeNode]
    orphans_by_tier: dict[int, list[StemTreeNode]]
    pure_tree_placements: dict[int, list[tuple[LeagueData, float, float]]]
    orphan_row_positions: dict[int, list[tuple[LeagueData, float, float]]]
    stem_inner_w: float


GRID_STEM_SEAM_GUTTER_PX = 8.0


def _grid_stem_column_spans(stem_inner_w: float) -> list[tuple[float, float]] | None:
    """Stem-relative x-ranges of the tile columns, each inset by a gutter at interior seams."""
    stem_left, _ = _stem_inner_playfield()
    rel = [s - stem_left for s in _grid_seams_x() if stem_left < s < stem_left + stem_inner_w]
    if not rel:
        return None
    g = GRID_STEM_SEAM_GUTTER_PX
    los = [0.0, *(s + g for s in rel)]
    his = [*(s - g for s in rel), stem_inner_w]
    return list(zip(los, his, strict=True))


GRID_STEM_REGION_COLUMNS: dict[str, int] = {
    "South West": 0,
    "Midlands": 1,
    "North": 1,
    "London & SE": 2,
}


def _stem_partition_roots_into_grid_columns(
    roots: list[StemTreeNode],
    stem_inner_w: float,
    *,
    equal_weight_pairs: set[frozenset[int]],
) -> bool:
    """Grid mode: put each Counties 1 root, with its whole subtree, in its RFU area's tile column.

    Columns follow :data:`GRID_STEM_REGION_COLUMNS` (keeping hint order within a column), so no
    seam separates a child from its parent and the area colours stay grouped. Each column is
    laid out by the default partition inside its span.
    """
    spans = _grid_stem_column_spans(stem_inner_w)
    if spans is None or len(spans) != 3:
        return False
    groups: list[list[StemTreeNode]] = [[] for _ in spans]
    for r in roots:
        area = league_rfu_region(r.league)
        col = GRID_STEM_REGION_COLUMNS.get(area or "")
        if col is None:
            logger.warning(
                "Stem root %r has no RFU area column (%s); placed in the middle.",
                r.league.league_name,
                area,
            )
            col = 1
        groups[col].append(r)
        for desc in _iter_stem_subtree(r):
            d_area = league_rfu_region(desc.league)
            if desc is not r and d_area != area:
                logger.warning(
                    "Stem region mismatch: %r (%s) under root %r (%s).",
                    desc.league.league_name,
                    d_area,
                    r.league.league_name,
                    area,
                )
    for c, ((lo, hi), group) in enumerate(zip(spans, groups, strict=True)):
        _stem_partition_roots(group, hi - lo, equal_weight_pairs=equal_weight_pairs, x0=lo)
        weight = sum(_stem_branch_column_weight(r) for r in group)
        logger.info(
            "Stem tile column %d: %d roots (weight %.0f, %.3f per px): %s",
            c + 1,
            len(group),
            weight,
            weight / max(1e-6, hi - lo),
            ", ".join(r.league.league_name for r in group),
        )
    return True


def _stem_verify_grid_columns(
    roots: list[StemTreeNode],
    pure_tree_placements: dict[int, list[tuple[LeagueData, float, float]]],
    orphan_row_positions: dict[int, list[tuple[LeagueData, float, float]]],
    stem_inner_w: float,
) -> int:
    """Log stem cells that straddle a tile seam or leave their parent's span / root's column."""
    spans = _grid_stem_column_spans(stem_inner_w)
    if spans is None:
        return 0
    cell: dict[int, tuple[float, float]] = {}
    by_name: dict[str, tuple[float, float]] = {}
    for rows in (pure_tree_placements, orphan_row_positions):
        for cells in rows.values():
            for lg, x, w in cells:
                cell[id(lg)] = by_name[lg.league_name] = (x, x + w)

    def col_of(x0: float, x1: float) -> int | None:
        for i, (lo, hi) in enumerate(spans):
            if lo - 0.5 <= x0 and x1 <= hi + 0.5:
                return i
        return None

    problems: list[str] = []
    for lg_id, (x0, x1) in cell.items():
        if col_of(x0, x1) is None:
            problems.append(f"cell {lg_id} [{x0:.0f}, {x1:.0f}] straddles a seam")
    for root in roots:
        root_box = cell.get(id(root.league))
        root_col = col_of(*root_box) if root_box else None
        for node in _iter_stem_subtree(root):
            box = cell.get(id(node.league))
            if box is None:
                continue
            if root_col is not None and col_of(*box) != root_col:
                problems.append(f"{node.league.league_name!r} not in its root's tile column")
            for ch in node.children:
                cb = cell.get(id(ch.league))
                parent_boxes = [box] + [
                    by_name[nm] for nm in ch.layout_span_union_parent_names if nm in by_name
                ]
                if cb is not None and not any(
                    cb[0] < pb[1] and pb[0] < cb[1] for pb in parent_boxes
                ):
                    problems.append(
                        f"{ch.league.league_name!r} not under parent {node.league.league_name!r}"
                    )
    for msg in problems:
        logger.warning("Stem grid check: %s", msg)
    logger.info("Stem grid check: %d violation(s).", len(problems))
    return len(problems)


def _stem_build_layout(
    leagues_by_tier: dict[int, list[LeagueData]],
    season: str,
    parent_overrides: StemParentOverrides | None = None,
    *,
    stem_slot_strips: tuple[StemSlotStrip, ...] = (),
    log_stem_orphans: bool = True,
    merit_competition: str | None = None,
    stem_forest: tuple[list[StemTreeNode], dict[int, list[StemTreeNode]]] | None = None,
) -> StemLayout | None:
    stem_tiers = sorted(t for t in leagues_by_tier if t >= 7)
    if not stem_tiers or not any(leagues_by_tier.get(t) for t in stem_tiers):
        return None

    if stem_forest is None:
        roots, orphans = _build_stem_forest(
            leagues_by_tier,
            season,
            parent_overrides=parent_overrides,
            log_unlinked=log_stem_orphans,
            merit_competition=merit_competition,
        )
    else:
        roots, orphans = stem_forest
    eq_pairs = _stem_dual_parent_equal_band_pairs(roots)
    two_into_two = _stem_two_into_two_dual_span_pairs(roots)
    for _cl, _cr, pa, pb in two_into_two:
        eq_pairs.add(frozenset({id(pa), id(pb)}))
    stem_left_x, stem_inner_w = _stem_inner_playfield()
    if not _stem_partition_roots_into_grid_columns(
        roots, stem_inner_w, equal_weight_pairs=eq_pairs
    ):
        root_groups = _stem_partition_roots_in_columns(
            roots,
            stem_inner_w,
            [s - stem_left_x for s in _instagram_seam_xs_cv.get()],
            equal_weight_pairs=eq_pairs,
        )
        if root_groups is None:
            _stem_partition_roots(roots, stem_inner_w, equal_weight_pairs=eq_pairs)
        else:
            logger.info(
                "Instagram grid stem columns: %s",
                " | ".join(
                    ", ".join(r.league.league_name for r in grp) or "-" for grp in root_groups
                ),
            )
    dual_skip = frozenset(nid for cl, cr, _, _ in two_into_two for nid in (id(cl), id(cr)))
    collided_spans = _stem_apply_multi_parent_span_layouts(
        roots, equal_weight_pairs=eq_pairs, dual_span_skip_ids=dual_skip
    )
    collided_dual_pairs = _stem_autolayout_two_into_two_dual_spans(
        two_into_two, roots, equal_weight_pairs=eq_pairs
    )
    if collided_dual_pairs:
        gap = STEM_CHILD_GAP_PX
        for c_left, c_right, x0, w in collided_dual_pairs:
            inner = max(0.0, w - gap)
            w_half = inner / 2.0 if inner > 0 else max(1e-6, w / 2.0)
            collided_spans.append((c_left, x0, max(1e-6, w_half)))
            collided_spans.append((c_right, x0 + w_half + gap, max(1e-6, w - w_half - gap)))
    # ``roots``/``orphans`` may be a prebuilt stem forest shared across multiple
    # ``_stem_build_layout`` calls (e.g. the primary render and its ``_Labels`` sibling) —
    # never mutate the shared tree structure. Collision detection is deterministic (layout_x/w
    # are reset fresh every call), so demoting collided spans to an orphan row is done purely
    # via local dicts scoped to this call.
    #
    # Unlike a true orphan (no parent link at all, so no natural geometry), a collided span
    # *does* have real, meaningful geometry — the union of its named parents' bands — so give it
    # that directly instead of an arbitrary equal share of the whole canvas.
    for node, x0, w in collided_spans:
        _stem_partition_subtree(node, x0, w, equal_weight_pairs=eq_pairs)
        if log_stem_orphans:
            logger.warning(
                "Stem tier %d: %r spans multiple parents already covered by other "
                "leagues at this tier — demoted to its own row using its real parent-union "
                "geometry.",
                node.league.tier_num,
                node.league.league_name,
            )
    _stem_autolayout_spanning_middle_three_feeders(
        roots, equal_weight_pairs=eq_pairs, dual_span_skip_ids=dual_skip
    )
    _stem_apply_slot_strips(roots, stem_slot_strips, equal_weight_pairs=eq_pairs)

    pure_tree_placements = _stem_collect_hierarchical_placements(roots)
    if collided_spans:
        # The collision that got a span onto this list was detected *before* the reflow passes
        # above (``_stem_autolayout_spanning_middle_three_feeders`` et al.) ran — and those passes
        # can resolve it, e.g. by narrowing the span's two named parents' lone non-span children to
        # make room. Re-check with each node's now-final geometry before demoting: only nodes that
        # *still* overlap another final placement at their tier actually lose their real linkage.
        final_by_tier: dict[int, list[StemTreeNode]] = defaultdict(list)
        for node in _iter_stem_forest(roots):
            final_by_tier[node.league.tier_num].append(node)
        collided_spans = [
            (n, x0, w)
            for n, x0, w in collided_spans
            if any(
                sn is not n
                and sn.layout_x < n.layout_x + n.layout_w - 1e-6
                and n.layout_x < sn.layout_x + sn.layout_w - 1e-6
                for sn in final_by_tier.get(n.league.tier_num, ())
            )
        ]
    if collided_spans:
        # These (and their own descendants) render from ``orphan_row_positions`` below instead —
        # they're still attached to the tree with the pre-collision degenerate placeholder width,
        # so drop that stale entry rather than double-drawing a near-invisible sliver.
        demoted_league_ids = {
            id(desc.league) for n, _x0, _w in collided_spans for desc in _iter_stem_subtree(n)
        }
        for t, cells in list(pure_tree_placements.items()):
            filtered = [c for c in cells if id(c[0]) not in demoted_league_ids]
            if filtered:
                pure_tree_placements[t] = filtered
            else:
                del pure_tree_placements[t]

    # Bucket every node reachable from a true orphan root, or from a demoted span (which already
    # has real ``(layout_x, layout_w)`` geometry set above), by its *own* tier — tagging which
    # family it came from. A collided span's real geometry is only safe to use as-is when it's
    # the only thing landing on that tier; if a true orphan's descendant or a second, unrelated
    # demoted span also lands there, fall back to one flat equal-width division across everyone
    # at that tier so nothing overlaps (the same safety net as before, now only paid when two
    # independent things genuinely compete for one row instead of on every demotion).
    orphan_nodes_by_tier: dict[int, list[tuple[bool, StemTreeNode]]] = defaultdict(list)
    for root_list in orphans.values():
        for root in root_list:
            for desc in _iter_stem_subtree(root):
                orphan_nodes_by_tier[desc.league.tier_num].append((False, desc))
    for node, _x0, _w in collided_spans:
        for desc in _iter_stem_subtree(node):
            orphan_nodes_by_tier[desc.league.tier_num].append((True, desc))

    orphan_row_positions: dict[int, list[tuple[LeagueData, float, float]]] = {}
    for t, tagged in orphan_nodes_by_tier.items():
        has_true_orphan = any(not has_real_geometry for has_real_geometry, _n in tagged)
        demoted_nodes = [n for has_real_geometry, n in tagged if has_real_geometry]
        overlaps_another_demoted = any(
            a.layout_x < b.layout_x + b.layout_w - 1e-6
            and b.layout_x < a.layout_x + a.layout_w - 1e-6
            for i, a in enumerate(demoted_nodes)
            for b in demoted_nodes[i + 1 :]
        )
        row: list[tuple[LeagueData, float, float]] = []
        if has_true_orphan or overlaps_another_demoted:
            nodes = [n for _has_real_geometry, n in tagged]
            for node, lx, lw in _stem_orphan_root_geometry(nodes, stem_inner_w):
                node.layout_x = lx
                node.layout_w = lw
                row.append((node.league, lx, lw))
        else:
            for _has_real_geometry, node in tagged:
                row.append((node.league, node.layout_x, node.layout_w))
        row.sort(key=lambda r: r[1])
        orphan_row_positions[t] = row

    _stem_verify_grid_columns(roots, pure_tree_placements, orphan_row_positions, stem_inner_w)
    return StemLayout(
        roots=roots,
        orphans_by_tier=orphans,
        pure_tree_placements=pure_tree_placements,
        orphan_row_positions=orphan_row_positions,
        stem_inner_w=stem_inner_w,
    )


def _stem_vertical_scale() -> float:
    return _effective_labels_under_layout_height_scale() * _stem_row_scale_cv.get()


def _stem_scaled_counties_row_height_px() -> float:
    return float(_layout().counties_row_height) * _stem_vertical_scale()


def _stem_scaled_orphan_row_height_px() -> float:
    return float(_layout().counties_orphan_row_height) * _stem_vertical_scale()


def _stem_scaled_tier_gap_px() -> float:
    return float(_layout().counties_tier_gap) * _stem_vertical_scale()


def _stem_scaled_orphan_row_gap_px() -> float:
    return float(STEM_ORPHAN_ROW_GAP_PX) * _stem_vertical_scale()


def _stem_scaled_bottom_margin_px() -> float:
    return float(_layout().stem_bottom_margin) * _stem_vertical_scale()


@dataclass
class StemRowPlan:
    """One horizontal row of stem league cells (absolute canvas x, width)."""

    top: float
    cell_h: float
    cells: list[tuple[LeagueData, float, float]]


@dataclass
class StemTierPlan:
    tier_num: int
    leagues: list[LeagueData]
    band_top: float
    band_bottom: float
    rows: list[StemRowPlan]


def _stem_render_plan(
    leagues_by_tier: dict[int, list[LeagueData]], layout: StemLayout | None
) -> tuple[list[StemTierPlan], float]:
    """Parent-aligned row geometry for every stem tier plus the stem bottom y.

    Each tier draws its tree placements in one row; orphan / demoted leagues get a second, shorter
    row beneath (or the main row when the tier has no tree placements).
    """
    if layout is None:
        return [], _pyramid_bottom_y()
    stem_tiers = sorted(t for t in leagues_by_tier if t >= 7 and leagues_by_tier.get(t))
    cursor_y = _stem_content_top_y()
    row_h = _stem_scaled_counties_row_height_px()
    oph_h = _stem_scaled_orphan_row_height_px()
    oph_gap = _stem_scaled_orphan_row_gap_px()
    tier_gap = _stem_scaled_tier_gap_px()
    trim = _stem_row_playable_vertical_trim_px()
    stem_left_x, _stem_inner_w = _stem_inner_playfield()
    plans: list[StemTierPlan] = []

    for tier_num in stem_tiers:
        pure = list(layout.pure_tree_placements.get(tier_num, []))
        orphan = list(layout.orphan_row_positions.get(tier_num, []))
        if not pure and not orphan:
            continue
        row_sets: list[tuple[list, float]] = [(pure, row_h)] if pure else [(orphan, row_h)]
        if pure and orphan:
            row_sets.append((orphan, oph_h))
        band_top = cursor_y
        rows: list[StemRowPlan] = []
        for ri, (cells_rel, nominal_h) in enumerate(row_sets):
            if ri > 0:
                cursor_y += oph_gap
            cells_abs = [(lg, stem_left_x + lx, lw) for lg, lx, lw in cells_rel]
            rows.append(StemRowPlan(top=cursor_y, cell_h=nominal_h - trim, cells=cells_abs))
            cursor_y += nominal_h
        plans.append(
            StemTierPlan(tier_num, list(leagues_by_tier[tier_num]), band_top, cursor_y, rows)
        )
        cursor_y += tier_gap

    if not plans:
        return [], _pyramid_bottom_y()
    return plans, cursor_y + _stem_scaled_bottom_margin_px()


def _stem_extension_bottom_y(
    leagues_by_tier: dict[int, list[LeagueData]], layout: StemLayout | None
) -> float:
    _plans, bottom = _stem_render_plan(leagues_by_tier, layout)
    return bottom


def _grid_page_height_px(canvas_w: float, grid: tuple[int, int]) -> int:
    """Page height giving 3:4 tiles for a ``(rows, cols)`` mosaic of width ``canvas_w``."""
    rows, cols = grid
    return int(round(canvas_w * 4.0 * rows / (3.0 * cols)))


def _stem_tier_bottoms_rel(
    leagues_by_tier: dict[int, list[LeagueData]], layout: StemLayout | None
) -> tuple[list[float], float]:
    """Stem tier bottoms and stem bottom, relative to :func:`_stem_content_top_y`."""
    plans, bottom = _stem_render_plan(leagues_by_tier, layout)
    top = _stem_content_top_y()
    return [p.band_bottom - top for p in plans], bottom - top


def _fit_grid_layout_vertically(
    lay: PyramidLayout,
    leagues_by_tier: dict[int, list[LeagueData]],
    stem_layout: StemLayout | None,
    page_h: float,
) -> PyramidLayout:
    """Solve band / Counties row heights so the page fills ``page_h`` exactly and seams miss crests.

    Tiers ``1..k`` (``grid_first_row_tiers``) split the first tile row below the header, so
    the first horizontal seam sits in the gap between bands ``k`` and ``k+1``. Tiers ``k+1..6``
    share one height and Counties rows another; both are chosen so the second seam falls in
    the gap between two stem tiers (whichever stem tier gives the most balanced heights) and
    the stem ends exactly at the footer margin. Any further seams are left unaligned.
    """
    assert lay.grid is not None
    rows = lay.grid[0]
    s = _effective_labels_under_layout_height_scale()
    k = max(1, min(int(lay.grid_first_row_tiers), PYRAMID_NUM_BANDS - 1))
    n_low = PYRAMID_NUM_BANDS - k
    p0 = lay.page_margin_top + lay.title_strip_height
    seam1 = page_h / rows if rows >= 2 else p0 + (page_h - p0) * 0.4
    b_top = (seam1 - p0) / k
    orphan_ratio = lay.counties_orphan_row_height / lay.counties_row_height

    def profile(r: float) -> tuple[list[float], float, float]:
        trial = replace(lay, counties_row_height=r, counties_orphan_row_height=r * orphan_ratio)
        with _pyramid_layout_scope(trial):
            bottoms, total = _stem_tier_bottoms_rel(leagues_by_tier, stem_layout)
            sep = _stem_content_top_y() - _pyramid_bottom_y()
        return bottoms, total, sep

    ra, rb = 100.0, 200.0
    bots_a, tot_a, sep = profile(ra)
    bots_b, tot_b, _ = profile(rb)
    if not bots_a or len(bots_a) != len(bots_b):
        return lay
    gap = lay.counties_tier_gap * s
    stem_end = page_h - lay.page_margin_bottom
    tot_slope = (tot_b - tot_a) / (rb - ra)
    tot_icpt = tot_a - tot_slope * ra

    def heights_for_floor(pyramid_bottom: float) -> float:
        return (pyramid_bottom - seam1) / n_low

    best: tuple[float, float, float] | None = None
    last2 = lay.grid_second_row_last_tier
    if rows >= 3 and last2 is not None and last2 <= PYRAMID_NUM_BANDS:
        seam2 = 2.0 * page_h / rows
        pyramid_bottom = seam2 - sep / 2.0
        r = (stem_end - pyramid_bottom - sep - tot_icpt) / tot_slope
        best = (0.0, r, heights_for_floor(pyramid_bottom))
    elif rows >= 3:
        seam2 = 2.0 * page_h / rows
        for m in range(len(bots_a) - 1):
            if last2 is not None and m != last2 - PYRAMID_NUM_BANDS - 1:
                continue
            slope_m = (bots_b[m] - bots_a[m]) / (rb - ra)
            icpt_m = bots_a[m] - slope_m * ra
            denom = tot_slope - slope_m
            if denom <= 1e-9:
                continue
            r = (stem_end - seam2 - (tot_icpt - icpt_m) + gap / 2.0) / denom
            pyramid_bottom = seam2 - gap / 2.0 - sep - (slope_m * r + icpt_m)
            b_low = heights_for_floor(pyramid_bottom)
            if r <= 0 or b_low <= 0:
                continue
            score = min(b_low, 1.1 * r)
            if best is None or score > best[0]:
                best = (score, r, b_low)
    if best is None:
        # No usable stem seam: keep the nominal band ratio and stretch rows to fill.
        b_low = lay.pyramid_band_heights[-1] * s if lay.pyramid_band_heights else b_top
        pyramid_bottom = seam1 + n_low * b_low
        r = (stem_end - pyramid_bottom - sep - tot_icpt) / tot_slope
        best = (0.0, r, b_low)
    _, r, b_low = best
    logger.info(
        "Instagram %dx%d fit (row 2 ends at tier %s): tiers 1-%d %.0f px, tiers %d-6 %.0f px, "
        "Counties rows %.0f px.",
        rows,
        lay.grid[1],
        last2 if last2 is not None else "auto",
        k,
        b_top,
        k + 1,
        b_low,
        r,
    )
    return replace(
        lay,
        pyramid_band_heights=tuple([b_top / s] * k + [b_low / s] * n_low),
        counties_row_height=r,
        counties_orphan_row_height=r * orphan_ratio,
    )


def _svg_outline_polygon(pts: str) -> str:
    return (
        f'<polygon points="{pts}" fill="none" stroke="{TRIANGLE_GLOW_COLOR}" '
        f'stroke-opacity="0.35" stroke-width="{TRIANGLE_STROKE_WIDTH * 3:.1f}" '
        f'stroke-linejoin="round" filter="url(#{OUTLINE_GLOW_FILTER_ID})"/>\n'
        f'<polygon points="{pts}" fill="none" stroke="{TRIANGLE_STROKE}" '
        f'stroke-opacity="{TRIANGLE_STROKE_OPACITY}" '
        f'stroke-width="{TRIANGLE_STROKE_WIDTH:.1f}" '
        f'stroke-linejoin="round" shape-rendering="geometricPrecision"/>'
    )


@dataclass
class StemExtensionLayout:
    stem_bottom_y: float
    parts: list[str]


def _render_stem_extension(
    leagues_by_tier: dict[int, list[LeagueData]],
    season: str,
    stem_bottom_y: float,
    layout: StemLayout | None,
    *,
    parent_overrides: StemParentOverrides | None = None,
    crest_href_remap: dict[str, str] | None = None,
    merit_competition: str | None = None,
    merit_local_offset: int = 0,
    mens_merge_merit_leagues: bool = False,
    labels_under_valid_crests: bool = False,
) -> StemExtensionLayout:
    plans, _bottom = _stem_render_plan(leagues_by_tier, layout)
    if not plans or stem_bottom_y <= _effective_pyramid_interior_floor_y() + 0.05:
        return StemExtensionLayout(stem_bottom_y=_effective_pyramid_interior_floor_y(), parts=[])

    parts: list[str] = []
    for plan in plans:
        tier_num = plan.tier_num
        for row in plan.rows:
            for lg, x_abs, w_abs in row.cells:
                bg, title_color = _league_cell_tier_colors(
                    lg, tier_num, "mens", mens_merge_merit_leagues=mens_merge_merit_leagues
                )
                parts.append(
                    _render_league_cell(
                        lg,
                        x_abs,
                        row.top,
                        w_abs,
                        row.cell_h,
                        bg,
                        title_color,
                        season,
                        crest_href_remap=crest_href_remap,
                        prefix_merged_merit_competition=mens_merge_merit_leagues,
                        labels_under_valid_crests=labels_under_valid_crests,
                    )
                )

        margin_override = None
        if merit_competition is not None:
            margin_override = _merit_band_margin_primary_label(
                leagues_by_tier,
                tier_num,
                season,
                "mens",
                merit_competition=merit_competition,
            )
        parts.append(
            _tier_margin_label_svg(
                tier_num,
                season,
                plan.band_top,
                plan.band_bottom,
                league_count=len(plan.leagues),
                total_teams=sum(lg.team_count for lg in plan.leagues),
                merit_competition=merit_competition,
                merit_local_offset=merit_local_offset,
                primary_label_override=margin_override,
            )
        )

    return StemExtensionLayout(stem_bottom_y=stem_bottom_y, parts=parts)


# ---------------------------------------------------------------------------
# Top-level SVG assembly
# ---------------------------------------------------------------------------


def render_pyramid_svg(
    season: str,
    leagues: list[LeagueData],
    *,
    gender: Gender = DEFAULT_GENDER,
    parent_overrides: StemParentOverrides | None = None,
    womens_parent_overrides: StemParentOverrides | None = None,
    stem_slot_strips: tuple[StemSlotStrip, ...] = (),
    transparent_white_crest_backgrounds: bool = False,
    crest_transparency_workers: int = 12,
    merit_competition: str | None = None,
    merit_local_offset: int = 0,
    mens_merge_merit_leagues: bool = False,
    warn_merged_merit_stem_orphans: bool = True,
    labels_under_valid_crests: bool = False,
    labels_under_layout_height_scale: float | None = None,
    diagram_main_title: str | None = None,
    diagram_subtitle: str | None = None,
    layout: PyramidLayout | None = None,
    instagram_grid: bool = False,
) -> str:
    """Render the full pyramid: tiers 1–6 taper plus integrated Counties stem (tier 7–11).

    ``parent_overrides`` maps ``(tier, child league_name) -> tuple of parent league names``.
    An empty tuple marks explicit unlink (JSON ``"-"``). One legacy string loads as a
    one-element tuple.     Multiple parents (JSON array) yield **one** stem cell spanning the
    horizontal union of those parents' bands at tier ``N−1``. Optional
    ``stem_slot_strips`` in the same JSON file then re-grid those rows to explicit
    relative widths within that union (e.g. upper 1.5+1.5 vs lower 1+1+1); the CLI reloads
    those strips from disk immediately before rendering.

    For ``gender == "womens"``, ``womens_parent_overrides`` carries optional ``(child_band,
    league_name)`` keys from the JSON ``women`` section for bands ``2``–``4`` only, layered on
    geographic prefix inference for the Premiership→Championship→NC1 taper.

    For merit mode, pass ``merit_competition`` (the geocoded directory name) and
    ``merit_local_offset`` (returned by :func:`load_merit_pyramid_leagues`). The men's tier
    1–6 weighted nesting helpers are skipped (merit comps don't follow NL2/Regional naming).
    Merit diagrams use a **variable-height** taper: only tiers with data are drawn, the outline
    closes at the lowest tier (not an empty six-row shell), and local tiers beyond band 6 keep
    the trapezoid taper instead of a rectangular stem. ``parent_overrides`` for merit are keyed
    by **visible band** (after offset translation by the caller). Skipped intra-merit rungs (JSON parent
    several bands above the child) gain diagram-only placeholder rows so narrow-column alignment still
    nests under that ancestor instead of stretching across the chord.

    When ``mens_merge_merit_leagues`` is True (``pyramid_All_Leagues``), national tiers 4–6 still
    use the usual NL2 / Regional / Counties nested layout; merit rows on those tiers share the
    band as extra equal-width columns in an outer strip. Bands 1–3 follow normal slot ordering
    (merit sorts after national when slots tie). The Counties stem still builds from the combined
    tier map (tiers 7+); ``merit_competition`` must remain ``None``.

    When ``transparent_white_crest_backgrounds`` is True, unique RFU ``image_url`` values are
    optionally remapped to inlined transparent-background PNG data URIs (see
    :func:`build_crest_white_corner_transparent_href_map`).

    When ``labels_under_valid_crests`` is True, crest slots reserve space beneath each logo URL row
    for the club label (tier stem included). Pyramid band span and Counties stem row heights scale by
    :data:`LEAGUE_LABELS_UNDER_VERTICAL_HEIGHT_SCALE` (or ``labels_under_layout_height_scale``, ≥ 1)
    within the active canvas scope so captions gain vertical room without changing the triangle width.

    ``layout`` swaps page proportions (default :data:`DEFAULT_PYRAMID_LAYOUT`). Grid layouts such as
    :data:`INSTAGRAM_3X3_LAYOUT` fix the canvas width, size the page to exact 3:4 tiles and refit
    band / Counties row heights around the tile seams (:func:`_fit_grid_layout_vertically`).

    When ``instagram_grid`` is True (men's national / All Leagues only) the canvas is re-proportioned
    to exactly 9:8 for a 3 × 2 Instagram profile-grid mosaic (:func:`instagram_grid_canvas_size`):
    the band height puts the boundary below :data:`INSTAGRAM_GRID_SEAM_AFTER_TIER` on ``y = H/2``,
    Counties stem rows stretch to fill the lower half, and the hero header / footer are kept
    between the ``x = W/3`` and ``x = 2W/3`` seams.
    """
    is_merit = merit_competition is not None
    lay0 = layout or DEFAULT_PYRAMID_LAYOUT
    if instagram_grid and (is_merit or gender != "mens"):
        raise ValueError("instagram_grid supports the men's national pyramid only")
    if instagram_grid and lay0.grid is not None:
        raise ValueError("instagram_grid cannot be combined with a grid layout")
    merit_legend_comps: list[str] = []
    if mens_merge_merit_leagues and gender == "mens" and not is_merit:
        area_rank = {a: i for i, a in enumerate(_MERIT_LEGEND_AREA_ORDER)}
        comp_area: dict[str, int] = {}
        for lg in leagues:
            comp = lg.merit_geocoded_competition
            if comp in MERIT_COMPETITION_COLORS and not getattr(
                lg, "merit_chain_placeholder", False
            ):
                rank = area_rank.get(league_rfu_region(lg) or "", len(area_rank))
                comp_area[comp] = min(rank, comp_area.get(comp, rank))
        merit_legend_comps = sorted(comp_area, key=lambda c: (comp_area[c], c))
    if merit_legend_comps and lay0.header_style == "hero":
        lay0 = replace(lay0, title_strip_height=lay0.title_strip_height + HERO_MERIT_LEGEND_ROW_PX)

    lu_layout_scale = 1.0
    if labels_under_valid_crests:
        if labels_under_layout_height_scale is not None:
            lu_layout_scale = max(1.0, min(float(labels_under_layout_height_scale), 2.5))
        else:
            lu_layout_scale = float(LEAGUE_LABELS_UNDER_VERTICAL_HEIGHT_SCALE)

    leagues_by_tier: dict[int, list[LeagueData]] = {}
    for lg in leagues:
        leagues_by_tier.setdefault(lg.tier_num, []).append(lg)

    merit_pyramid_parent_ov = parent_overrides
    if is_merit and merit_competition and parent_overrides:
        leagues_by_tier, merit_pyramid_parent_ov = merit_augment_skipped_parent_chains_for_pyramid(
            leagues_by_tier,
            parent_overrides,
            season=season,
            merit_competition=merit_competition,
            merit_local_offset=merit_local_offset,
        )

    merit_max_tier = 0
    if is_merit:
        merit_max_tier = max((t for t, ls in leagues_by_tier.items() if ls), default=0)

    stem_forest_prebuilt: tuple[list[StemTreeNode], dict[int, list[StemTreeNode]]] | None = None
    _warn_pyramid_leagues_without_parent(
        leagues_by_tier,
        season,
        gender=gender,
        parent_overrides=parent_overrides,
        womens_parent_overrides=womens_parent_overrides,
        merit_competition=merit_competition,
    )

    if gender == "mens":
        stem_tiers_chk = sorted(t for t in leagues_by_tier if t >= 7)
        if stem_tiers_chk and any(leagues_by_tier.get(t) for t in stem_tiers_chk):
            stem_forest_prebuilt = _build_stem_forest(
                leagues_by_tier,
                season,
                parent_overrides=parent_overrides,
                log_unlinked=False,
                merit_competition=None,
            )
            if mens_merge_merit_leagues and not is_merit and warn_merged_merit_stem_orphans:
                _warn_merged_merit_stem_orphans(
                    leagues_by_tier,
                    season,
                    parent_overrides,
                    stem_forest_prebuilt,
                )

    canvas_horizontal_weight = _canvas_horizontal_weight(
        leagues_by_tier, stem_forest_prebuilt, is_merit=is_merit
    )
    canvas_w = _compute_canvas_width_px(
        canvas_horizontal_weight,
        for_merit=is_merit,
        merit_widest_band=(
            max((len(row) for row in leagues_by_tier.values() if row), default=1) if is_merit else 1
        ),
    )

    reserve_left = lay0.tier_label_gutter
    reserve_right = reserve_left if lay0.grid is not None else 0.0
    canvas_w = int(math.ceil(canvas_w + reserve_left + reserve_right))
    if lay0.canvas_width is not None:
        canvas_w = int(lay0.canvas_width)
    grid_page_h = _grid_page_height_px(canvas_w, lay0.grid) if lay0.grid is not None else None
    layout_stack = contextlib.ExitStack()

    grid_size: tuple[int, int] | None = None
    grid_band_h: float | None = None
    if instagram_grid:
        grid_size = instagram_grid_canvas_size(canvas_w)
        canvas_w = grid_size[0]
        # Mirror the label gutter inside the fixed canvas so the pyramid and stem centre on W/2.
        reserve_right = reserve_left
        grid_band_h = (grid_size[1] / 2.0 - _pyramid_top_y()) / INSTAGRAM_GRID_SEAM_AFTER_TIER
        lo, hi = INSTAGRAM_GRID_BAND_HEIGHT_RANGE
        if not lo <= grid_band_h <= hi:
            logger.warning(
                "Instagram grid band height %.1f px is outside %.0f–%.0f px.", grid_band_h, lo, hi
            )
        logger.info(
            "Instagram grid canvas %d×%d (band height %.1f px, seam y=%d below tier %d).",
            grid_size[0],
            grid_size[1],
            grid_band_h,
            grid_size[1] // 2,
            INSTAGRAM_GRID_SEAM_AFTER_TIER,
        )

    with (
        _pyramid_layout_scope(lay0),
        layout_stack,
        _canvas_width_scope(float(canvas_w)),
        _side_reserve_scope(reserve_left, reserve_right),
        _region_mode_scope(gender == "mens" and not is_merit),
        _merit_pyramid_band_row_divisor_scope(merit_max_tier if is_merit else None),
        _labels_under_layout_height_scale_scope(lu_layout_scale),
        _labels_under_caption_cell_adjustments_scope(labels_under_valid_crests),
        _pyramid_band_height_override_scope(grid_band_h),
        _instagram_seam_xs_scope(
            [canvas_w * k / INSTAGRAM_GRID_COLS for k in range(1, INSTAGRAM_GRID_COLS)]
            if grid_size is not None
            else ()
        ),
        contextlib.ExitStack() as grid_stack,
    ):
        merit_interior_floor_y: float | None = (
            (
                _pyramid_top_y() + merit_max_tier * _pyramid_band_height_px()
                if merit_max_tier > 0
                else _pyramid_bottom_y()
            )
            if is_merit
            else None
        )
        with _pyramid_interior_floor_y_scope(merit_interior_floor_y if is_merit else None):
            nested_layout: NestedTier56Layout | None
            stem_layout: StemLayout | None
            womens_nested_layout: WomensNestedLayout | None = None
            if gender == "mens" and not is_merit and mens_merge_merit_leagues:
                national_by_tier_for_layout: dict[int, list[LeagueData]] = {
                    t: [lg for lg in ls if lg.merit_geocoded_competition is None]
                    for t, ls in leagues_by_tier.items()
                }
                leaf_order = order_pyramid_leaves(
                    national_by_tier_for_layout, parent_overrides=parent_overrides
                )
                slots = compute_league_slots(
                    national_by_tier_for_layout,
                    leaf_order,
                    parent_overrides=parent_overrides,
                )
                nested_layout = compute_nested_tier56_layout(
                    national_by_tier_for_layout,
                    slots,
                    parent_overrides=parent_overrides,
                )
                logger.info(
                    "Men's pyramid + merit: national tiers 4–6 use feeder/nested layout; "
                    "merged merit rows add equal-width strip columns per band."
                )
                stem_layout = _stem_build_layout(
                    leagues_by_tier,
                    season,
                    parent_overrides=parent_overrides,
                    stem_slot_strips=stem_slot_strips,
                    log_stem_orphans=False,
                    merit_competition=None,
                    stem_forest=stem_forest_prebuilt,
                )
                stem_bottom_y = _stem_extension_bottom_y(leagues_by_tier, stem_layout)
            elif gender == "mens" and not is_merit:
                leaf_order = order_pyramid_leaves(
                    leagues_by_tier, parent_overrides=parent_overrides
                )
                slots = compute_league_slots(
                    leagues_by_tier, leaf_order, parent_overrides=parent_overrides
                )
                nested_layout = compute_nested_tier56_layout(
                    leagues_by_tier, slots, parent_overrides=parent_overrides
                )

                stem_layout = _stem_build_layout(
                    leagues_by_tier,
                    season,
                    parent_overrides=parent_overrides,
                    stem_slot_strips=stem_slot_strips,
                    log_stem_orphans=False,
                    merit_competition=None,
                    stem_forest=stem_forest_prebuilt,
                )
                stem_bottom_y = _stem_extension_bottom_y(leagues_by_tier, stem_layout)
                if grid_page_h is not None and stem_layout is not None:
                    fitted = _fit_grid_layout_vertically(
                        lay0, leagues_by_tier, stem_layout, float(grid_page_h)
                    )
                    layout_stack.enter_context(_pyramid_layout_scope(fitted))
                    stem_bottom_y = _stem_extension_bottom_y(leagues_by_tier, stem_layout)
            elif is_merit:
                # Merit: variable-depth taper (all local tiers as trapezoid bands); no rectangular stem.
                slots = {}
                nested_layout = None
                stem_layout = None
                stem_bottom_y = merit_interior_floor_y or _pyramid_bottom_y()
            else:
                # Women's pyramid: taper bands 1–4 via prefixes + optional ``women`` section;
                # NC2/NC3 are equal-width rows. No stem.
                slots = {}
                nested_layout = None
                stem_layout = None
                stem_bottom_y = _pyramid_bottom_y()
                womens_nested_layout = compute_womens_nested_layout(
                    leagues_by_tier, womens_parent_overrides
                )
                if womens_nested_layout is None:
                    logger.info(
                        "Women's pyramid: feeder nesting unavailable — equal-width tier bands."
                    )

            if grid_size is not None and stem_layout is not None:
                content_top = _stem_content_top_y()
                natural_extent = stem_bottom_y - content_top
                if natural_extent > 0:
                    target_bottom = grid_size[1] - PAGE_MARGIN_BOTTOM
                    stem_scale = (target_bottom - content_top) / natural_extent
                    stem_scale = min(max(stem_scale, 1.0), INSTAGRAM_GRID_STEM_SCALE_MAX)
                    grid_stack.enter_context(_stem_row_scale_scope(stem_scale))
                    stem_bottom_y = _stem_extension_bottom_y(leagues_by_tier, stem_layout)
                    logger.info("Instagram grid: Counties stem rows scaled ×%.3f.", stem_scale)
            elif mens_merge_merit_leagues and stem_layout is not None and lay0.grid is None:
                content_top = _stem_content_top_y()
                natural_extent = stem_bottom_y - content_top
                target_bottom = (
                    canvas_w * ALL_LEAGUES_TARGET_HEIGHT_RATIO - _layout().page_margin_bottom
                )
                if natural_extent > 0 and target_bottom > stem_bottom_y:
                    stem_scale = min(
                        (target_bottom - content_top) / natural_extent, ALL_LEAGUES_STEM_SCALE_MAX
                    )
                    grid_stack.enter_context(_stem_row_scale_scope(stem_scale))
                    stem_bottom_y = _stem_extension_bottom_y(leagues_by_tier, stem_layout)
                    logger.info("All Leagues: Counties stem rows scaled ×%.3f.", stem_scale)

            merit_pyramid_band_orders: dict[int, list[LeagueData]] | None = None
            merit_equal_column_templates: dict[int, BandLayout] | None = None
            merit_max_column_count = 0
            merit_league_column_index: dict[str, int] = {}
            if is_merit:
                merit_max_column_count = max(
                    (len(row) for row in leagues_by_tier.values() if row),
                    default=0,
                )
                mct = _merit_equal_column_templates(leagues_by_tier, max_tier=merit_max_tier)
                merit_equal_column_templates = mct if mct else None
                merit_pyramid_band_orders = {}
                po_merit = merit_pyramid_parent_ov
                for t in range(1, merit_max_tier + 1):
                    row_m = list(leagues_by_tier.get(t, []))
                    if not row_m:
                        merit_pyramid_band_orders[t] = []
                        continue
                    prev_ord = merit_pyramid_band_orders.get(t - 1, [])
                    prev_nm: tuple[str, ...] | None = (
                        tuple(lg.league_name for lg in prev_ord) if t > 1 and prev_ord else None
                    )
                    merit_pyramid_band_orders[t] = _merit_pyramid_band_column_order(
                        t, row_m, prev_nm, po_merit
                    )

            crest_href_remap: dict[str, str] | None = None
            if transparent_white_crest_backgrounds:
                crest_href_remap = build_crest_white_corner_transparent_href_map(
                    leagues,
                    max_workers=max(1, min(int(crest_transparency_workers), 32)),
                )
                if not crest_href_remap:
                    crest_href_remap = None

            parts: list[str] = [""]
            tier_loop = range(1, merit_max_tier + 1) if is_merit else range(1, 7)
            for tier_num in tier_loop:
                parts.append(
                    _render_pyramid_band(
                        tier_num,
                        leagues_by_tier.get(tier_num, []),
                        slots,
                        season,
                        nested=nested_layout,
                        womens_nested=womens_nested_layout,
                        crest_href_remap=crest_href_remap,
                        gender=gender,
                        merit_competition=merit_competition,
                        merit_local_offset=merit_local_offset,
                        leagues_by_tier=leagues_by_tier,
                        merit_pyramid_band_orders=merit_pyramid_band_orders,
                        merit_equal_column_templates=merit_equal_column_templates,
                        merit_max_column_count=merit_max_column_count,
                        merit_league_column_index=merit_league_column_index if is_merit else None,
                        mens_merge_merit_leagues=mens_merge_merit_leagues,
                        merit_parent_overrides=merit_pyramid_parent_ov if is_merit else None,
                        labels_under_valid_crests=labels_under_valid_crests,
                    )
                )

            if gender == "mens" and not is_merit:
                # No tier 7+ data → ``_stem_build_layout`` returns None; stem render is a no-op.
                stem = _render_stem_extension(
                    leagues_by_tier,
                    season,
                    stem_bottom_y,
                    stem_layout,
                    parent_overrides=parent_overrides,
                    crest_href_remap=crest_href_remap,
                    merit_competition=merit_competition,
                    merit_local_offset=merit_local_offset,
                    mens_merge_merit_leagues=mens_merge_merit_leagues,
                    labels_under_valid_crests=labels_under_valid_crests,
                )
                parts.extend(stem.parts)
            parts[0] = _render_pyramid_outline(
                stem_bottom_y,
                pyramid_poly_bottom_y=(merit_interior_floor_y if is_merit else None),
            )

            image_height = int(stem_bottom_y + _layout().page_margin_bottom)
            grid_pad_x = 0.0
            if grid_page_h is not None:
                natural_h = int(math.ceil(stem_bottom_y + _layout().page_margin_bottom - 0.5))
                if natural_h > grid_page_h:
                    assert lay0.grid is not None
                    rows_g, cols_g = lay0.grid
                    wider = int(math.ceil(natural_h * 3.0 * cols_g / (4.0 * rows_g)))
                    grid_pad_x = (wider - canvas_w) / 2.0
                    logger.warning(
                        "Grid layout overflows %d px; padding width to %d px to keep 3:4 tiles.",
                        grid_page_h,
                        wider,
                    )
                    grid_page_h = natural_h
                image_height = int(grid_page_h)
            if grid_size is not None:
                if image_height > grid_size[1]:
                    logger.warning(
                        "Instagram grid: content needs %d px but the 9:8 canvas is %d px tall.",
                        image_height,
                        grid_size[1],
                    )
                image_height = grid_size[1]

            page_bg = PAGE_BG_WOMENS if gender == "womens" else PAGE_BG
            subtitle_fill = SUBTITLE_FILL_WOMENS if gender == "womens" else SUBTITLE_FILL_MENS
            if diagram_main_title is not None:
                main_title = diagram_main_title
            elif is_merit:
                comp_display = (merit_competition or "").replace("_", " ")
                main_title = f"{comp_display.upper()} MERIT PYRAMID".strip()
            elif gender == "womens":
                main_title = "ENGLISH WOMEN'S RUGBY PYRAMID"
            else:
                main_title = "ENGLISH RUGBY PYRAMID"
            if diagram_subtitle is not None:
                subtitle_text = diagram_subtitle
            elif is_merit:
                comp_display = (merit_competition or "").replace("_", " ")
                subtitle_text = f"{comp_display} merit leagues"
            elif gender == "womens":
                subtitle_text = "Women's leagues"
            elif mens_merge_merit_leagues:
                subtitle_text = "Men's pyramid + merit leagues"
            else:
                subtitle_text = "Men's leagues"
            real_leagues = [
                lg
                for ls in leagues_by_tier.values()
                for lg in ls
                if not getattr(lg, "merit_chain_placeholder", False)
                and not getattr(lg, "merit_column_spacer", False)
            ]
            tiers_with_data = sum(1 for ls in leagues_by_tier.values() if ls)
            stats_bits = [
                f"{tiers_with_data} tiers",
                f"{len(real_leagues)} leagues",
                f"{sum(lg.team_count for lg in real_leagues):,} teams",
            ]
            stats_text = "  ·  ".join(stats_bits)
            season_label = short_season(season).replace("-", "–")

            export_w = int(canvas_w)
            merit_crop_tx = 0.0
            if is_merit:
                title_half = max(
                    340.0,
                    len(main_title) * HERO_TITLE_FONT_PX * 0.26 + 36.0,
                    len(stats_text) * 8.5 + 36.0,
                )
                outline_pts = _extended_pyramid_outline_points(
                    stem_bottom_y,
                    pyramid_poly_bottom_y=merit_interior_floor_y,
                )
                min_ox = min(p[0] for p in outline_pts)
                max_ox = max(p[0] for p in outline_pts)
                sw = float(TRIANGLE_STROKE_WIDTH)
                left_gutter = TIER_LABEL_GUTTER_PX + MERIT_SVG_TIGHT_BOUNDS_EXTRA_RIGHT
                right_gutter = MERIT_SVG_TIGHT_BOUNDS_EXTRA_RIGHT
                cmin0 = min_ox - left_gutter - sw
                cmax0 = max_ox + right_gutter + sw
                cx_p = _pyramid_center_x()
                # Symmetric crop around the pyramid axis: label room is mostly on the left, so
                # using the midpoint of [cmin0, cmax0] shifted the frame left vs the trapezoid.
                content_left = min(cmin0, cx_p - title_half)
                content_right = max(cmax0, cx_p + title_half)
                half = max(cx_p - content_left, content_right - cx_p)
                cmin = cx_p - half
                cmax = cx_p + half
                export_w = max(MERIT_SVG_EXPORT_MIN_WIDTH, int(math.ceil(cmax - cmin)))
                merit_crop_tx = -cmin
                cx_title = cx_p
            else:
                cx_title = _pyramid_center_x()
            cx_footer = cx_title
            if grid_size is not None:
                left_seam = export_w / INSTAGRAM_GRID_COLS
                right_seam = export_w - left_seam
                header_half = _hero_header_half_width(
                    main_title=main_title,
                    info_line=f"{subtitle_text}  ·  {stats_text}",
                    show_region_legend=_region_mode_active(),
                    show_merit_legend=mens_merge_merit_leagues and _region_mode_active(),
                )
                cx_title = _clamp_centre_between_seams(cx_title, header_half, left_seam, right_seam)
                cx_footer = export_w / 2.0

            title_parts = _hero_header_svg(
                cx_title,
                main_title=main_title,
                subtitle_text=subtitle_text,
                stats_text=stats_text,
                season_label=season_label,
                subtitle_fill=subtitle_fill,
                merit_highlight=mens_merge_merit_leagues and gender == "mens" and not is_merit,
                show_region_legend=_region_mode_active(),
                show_merit_legend=mens_merge_merit_leagues and _region_mode_active(),
                merit_competitions=merit_legend_comps if _region_mode_active() else (),
            )
            if lay0.grid is not None:
                cx_footer = export_w / 2.0
            footer_el = _page_footer_svg(
                cx_footer,
                float(image_height),
                page_bg,
            )

            body = "\n".join(title_parts + parts + [footer_el])
            if is_merit:
                body = f'<g transform="translate({merit_crop_tx:.2f}, 0)">\n' f"{body}\n" f"</g>"
            if grid_pad_x > 0:
                export_w = int(round(canvas_w + 2 * grid_pad_x))
                body = f'<g transform="translate({grid_pad_x:.2f}, 0)">\n{body}\n</g>'

            svg = (
                f'<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
                f'<svg xmlns="http://www.w3.org/2000/svg" '
                f'xmlns:xlink="http://www.w3.org/1999/xlink" '
                f'viewBox="0 0 {export_w} {image_height}" '
                f'width="{export_w}" height="{image_height}">\n'
                f"{_font_import_style_svg()}\n"
                f"{_pyramid_svg_defs()}\n"
                f"{_page_background_svg(export_w, image_height, page_bg)}\n"
                f"{body}\n"
                f"</svg>\n"
            )
            return svg


# ---------------------------------------------------------------------------
# Interactive parent linker: pyramid tiers 5–6 + Counties stem (TTY only)
# ---------------------------------------------------------------------------
#
# Each interactive session starts from the saved tier-mapping file (when present) so
# partial work accumulates across runs. Choices are merged into
# ``data/rugby/tier_mappings/<season>.json`` and applied on subsequent non-interactive
# renders unless ``--ignore-saved-stem-parent-overrides`` is passed.


def stem_interactive_parent_overrides(
    leagues_by_tier: dict[int, list[LeagueData]],
    season: str,
    *,
    seed_overrides: StemParentOverrides | None = None,
    skip_tier7_column_order: bool = False,
) -> StemParentOverrides:
    """TTY-only: prompt for missing tier 5→4 and tier 6→5 mappings, then Counties stem orphans.

    Returns ``(child tier, child league_name) -> (parent league_name, ...)`` for links; an empty
    tuple marks explicitly unlinked children so heuristics stay off. ``s`` / ``stop`` exits early.

    ``seed_overrides`` (e.g. from ``data/rugby/tier_mappings/<season>.json``) is copied
    and updated so multi-session linking does not drop earlier choices.

    When ``skip_tier7_column_order`` is set (interactive-on-warnings), tier-7 column-order
    feeders are not prompted — they are layout metadata, not stem orphan links.
    """
    if not sys.stdin.isatty():
        raise RuntimeError(
            "--interactive-stem-orphans requires an interactive terminal (stdin is not a TTY)."
        )

    overrides: StemParentOverrides = dict(seed_overrides) if seed_overrides else {}
    n_t7_pending = _count_missing_tier7_sort_parents(leagues_by_tier, overrides)
    banner_lines = [
        "\nInteractive parent linker (men's pyramid)\n",
        "  — First: tier 5 (Regional 1) → tier 4 (NL2), then tier 6 (Regional 2) → tier 5\n",
    ]
    if skip_tier7_column_order:
        banner_lines.append(
            "  — Then: Counties stem orphans (tier 8+) only "
            "(tier-7 column order skipped — edit tier7_column_order in JSON)\n"
        )
    else:
        banner_lines.append(
            "  — Then: tier 7 / Counties 1 column order → feeder parent in tiers 1–6 (postfix list)\n"
            f"    ({n_t7_pending} tier-7 league(s) still need a column-order parent this run)\n"
            "  — Then: Counties stem orphans (tier 8+)\n"
        )
    banner_lines.extend(
        [
            "  blank or 0 — leave this league without a parent mapping (explicit unlinked)\n",
            "  number — single parent from the list below\n",
            "  comma-separated numbers — multiple parents (e.g. 1,2 stretches one stem cell)\n",
            "  s / stop — stop prompting (remaining work unchanged)\n",
        ]
    )
    print("".join(banner_lines))

    tier7_phase_announced = False
    while True:
        nxt = _interactive_next_missing_pyramid_feeder_prompt(leagues_by_tier, overrides)
        if nxt is None and not skip_tier7_column_order:
            nxt = _interactive_next_missing_tier7_sort_parent_prompt(leagues_by_tier, overrides)
            if nxt is not None and not tier7_phase_announced:
                tier7_phase_announced = True
                print(
                    "\n>>> Tier 7 / Counties 1 — choose a feeder parent for left-to-right column order\n"
                    "    (numbered list is tiers 1–6 in postfix tree order)\n",
                    flush=True,
                )
        if nxt is None:
            nxt = _stem_next_orphan_for_prompt(leagues_by_tier, season, overrides)
        if nxt is None:
            n_linked_children = sum(1 for v in overrides.values() if v)
            nexplicit = sum(1 for v in overrides.values() if not v)
            logger.info(
                "Interactive parent linker finished (%d child league(s) linked; %d explicitly unlinked).",
                n_linked_children,
                nexplicit,
            )
            return overrides

        tier, child, candidates = nxt
        choice = _stem_prompt_parent_pick(tier, child, candidates)
        if choice is None:
            logger.info(
                "Interactive parent linker stopped early (%d choice(s) recorded).", len(overrides)
            )
            return overrides

        if tier == 7:
            overrides[(7, child.league_name)] = (choice[0],) if choice else ()
        else:
            overrides[(child.tier_num, child.league_name)] = choice


def womens_interactive_feeder_overrides(
    leagues_by_tier: dict[int, list[LeagueData]],
    *,
    seed_overrides: StemParentOverrides | None = None,
) -> StemParentOverrides:
    """TTY-only: prompt for missing women's feeder links for visual bands 2→1, 3→2, 4→3.

    Writes choices into the same flat shape as :func:`womens_parent_overrides_load`
    (keys ``(band, child league_name)`` with ``2 ≤ band ≤ 4``). Blank / ``0`` sets explicit
    unlinked (``"-"`` on save); ``s`` / ``stop`` exits early.

    ``seed_overrides`` is merged so partial JSON from prior runs is preserved until each
    child is confirmed or skipped.
    """
    if not sys.stdin.isatty():
        raise RuntimeError(
            "--interactive-stem-orphans requires an interactive terminal (stdin is not a TTY)."
        )

    overrides: StemParentOverrides = dict(seed_overrides) if seed_overrides else {}
    print(
        "\nInteractive women's feeder linker (bands 2–4)\n"
        "  Band 2 — Championship → Premiership\n"
        "  Band 3 — Championship → Championship (feeder row above)\n"
        "  Band 4 — National Challenge 1 → Championship\n"
        "  blank or 0 — explicit unlinked for this league\n"
        "  number — single parent from the list below\n"
        "  comma-separated numbers — multiple parents\n"
        "  s / stop — stop prompting (remaining bands unchanged)\n"
    )

    while True:
        nxt = _interactive_next_missing_womens_feeder_prompt(leagues_by_tier, overrides)
        if nxt is None:
            wo = {k: v for k, v in overrides.items() if isinstance(k[0], int) and 2 <= k[0] <= 4}
            n_linked = sum(1 for v in wo.values() if v)
            n_explicit = sum(1 for v in wo.values() if not v)
            logger.info(
                "Women's interactive feeder linker finished (%d linked; %d explicitly unlinked).",
                n_linked,
                n_explicit,
            )
            return overrides

        band, child, candidates = nxt
        tp = band - 1
        choice = _stem_prompt_parent_pick(
            band,
            child,
            candidates,
            banner=(
                "Women's pyramid feeder — assign parent "
                f"(band {band} child → band {tp}; Premiership → Championship → NC1 taper)"
            ),
        )
        if choice is None:
            wo = {k: v for k, v in overrides.items() if isinstance(k[0], int) and 2 <= k[0] <= 4}
            logger.info(
                "Women's interactive feeder linker stopped early (%d feeder entries recorded).",
                len(wo),
            )
            return overrides

        overrides[(band, child.league_name)] = choice


def _interactive_next_missing_womens_feeder_prompt(
    leagues_by_tier: dict[int, list[LeagueData]],
    overrides: StemParentOverrides,
) -> tuple[int, LeagueData, list[LeagueData]] | None:
    """Next band 2–4 league with no ``(band, league_name)`` entry in ``overrides``."""
    for band in (2, 3, 4):
        candidates = list(leagues_by_tier.get(band - 1, ()))
        candidates.sort(key=lambda lg: lg.league_name)
        for lg in sorted(leagues_by_tier.get(band, ()), key=lambda lg: lg.league_name):
            if (band, lg.league_name) not in overrides:
                return (band, lg, candidates)
    return None


def merit_interactive_feeder_overrides(
    leagues_by_local_tier: dict[int, list[LeagueData]],
    competition: str,
    season: str,
    *,
    seed_overrides_local: StemParentOverrides | None = None,
) -> StemParentOverrides:
    """TTY-only: prompt for missing intra-merit links and apex → men's pyramid feeders.

    Operates on **local** merit tier numbers (JSON / disk convention). Apex rows (minimum local
    tier present) pick parents from the men's pyramid row at tier
    :func:`merit_pyramid_absolute_parent_tier`. Deeper rows prefer merit tier-(N−1); if that tier
    has no leagues in geocoded data, the prompt lists **every** merit league on a higher level
    (lower local tier), nearest tier first, so a child can attach multiple local tiers above.

    Blank / ``0`` records explicit unlink (``"-"``). Comma-separated indices assign multiple parents.
    ``s`` / ``stop`` exits early. ``seed_overrides_local`` seeds prior JSON work.
    """
    if not sys.stdin.isatty():
        raise RuntimeError(
            "--interactive-stem-orphans requires an interactive terminal (stdin is not a TTY)."
        )

    overrides: StemParentOverrides = dict(seed_overrides_local) if seed_overrides_local else {}
    merit_apply_parent_heuristics_local(leagues_by_local_tier, competition, overrides, season)
    comp_display = competition.replace("_", " ")
    tiers_present = sorted(leagues_by_local_tier.keys())
    if not tiers_present:
        logger.info("Merit %r has no local tiers — nothing to prompt.", competition)
        return overrides
    min_tier = tiers_present[0]

    apex_abs_parent = merit_pyramid_absolute_parent_tier(competition, min_tier, season)
    apex_parent_label = mens_current_tier_name(apex_abs_parent, season)
    mens_by_abs = _load_mens_pyramid_leagues_by_tier(season)
    apex_parent_count = len(mens_by_abs.get(apex_abs_parent, ()))

    extra_tier_note = ""
    if len(tiers_present) >= 2:
        extra_tier_note = (
            f"\n  Then intra-merit tiers {min_tier + 1} .. {tiers_present[-1]} "
            "(prefer merit tier-(N−1); if empty, choose any higher merit tier)."
        )

    print(
        f"\nInteractive parent linker — merit competition {comp_display!r}\n"
        f"  Apex (local tier {min_tier}): attach to men's {apex_parent_label!r} "
        f"(pyramid tier {apex_abs_parent}; {apex_parent_count} candidate league(s))\n"
        f"{extra_tier_note}\n"
        "  blank or 0 — explicit unlinked for this league\n"
        "  number — pick from the numbered list below\n"
        "  comma-separated numbers — multi-parent apex links\n"
        "  s / stop — stop prompting (remaining links unchanged)\n"
    )

    while True:
        nxt = _merit_next_missing_prompt(
            leagues_by_local_tier,
            overrides,
            min_tier,
            competition,
            season,
            mens_by_abs,
        )
        if nxt is None:
            n_linked = sum(1 for v in overrides.values() if v)
            n_explicit = sum(1 for v in overrides.values() if not v)
            logger.info(
                "Merit interactive linker %r finished (%d linked; %d explicitly unlinked).",
                competition,
                n_linked,
                n_explicit,
            )
            return overrides

        local_tier, child, candidates, intra_expanded_to_higher_merit = nxt
        if local_tier == min_tier:
            banner = (
                f"Merit pyramid {comp_display!r} — apex → men's pyramid "
                f"(local tier {local_tier}, target {mens_current_tier_name(apex_abs_parent, season)})"
            )
            pick_instruction = None
            show_merit_local_on_candidates = False
        else:
            if intra_expanded_to_higher_merit:
                banner = (
                    f"Merit pyramid {comp_display!r} — assign parent(s) "
                    f"(local tier {local_tier} child; no leagues at local tier {local_tier - 1})"
                )
                pick_instruction = (
                    "Pick parent league(s) from any higher merit tier "
                    f"(local tier ≤ {local_tier - 2}); nearest tier listed first:"
                )
            else:
                banner = (
                    f"Merit pyramid {comp_display!r} — assign parent(s) "
                    f"(local tier {local_tier} child → local tier {local_tier - 1})"
                )
                pick_instruction = f"Pick merit local tier {local_tier - 1} parent(s):"
            show_merit_local_on_candidates = True
        choice = _stem_prompt_parent_pick(
            local_tier,
            child,
            candidates,
            banner=banner,
            prompt_parent_numeric_tier=apex_abs_parent if local_tier == min_tier else None,
            pick_instruction=pick_instruction,
            show_candidate_merit_local_tier=show_merit_local_on_candidates,
        )
        if choice is None:
            logger.info(
                "Merit interactive linker %r stopped early (%d choice(s) recorded).",
                competition,
                len(overrides),
            )
            return overrides

        overrides[(local_tier, child.league_name)] = choice


def _merit_intra_parent_candidates(
    leagues_by_local_tier: dict[int, list[LeagueData]],
    child_local_tier: int,
    min_tier: int,
) -> tuple[list[LeagueData], bool]:
    """Parents for an intra-merit child at ``child_local_tier``.

    Prefer leagues at ``child_local_tier - 1``. If that tier is empty in geocoded data, use every
    league on tiers ``min_tier .. child_local_tier - 2`` (higher merit levels), descending tier so
    the nearest populated tier appears first; within each tier, alphabetical.

    Returns ``(candidates, expanded)`` where ``expanded`` is True when the immediate tier had no
    leagues and candidates were drawn from farther above.
    """
    immediate_parent_tier = child_local_tier - 1
    immediate = list(leagues_by_local_tier.get(immediate_parent_tier, ()))
    immediate.sort(key=lambda lg: lg.league_name)
    if immediate:
        return immediate, False

    merged: list[LeagueData] = []
    seen: set[str] = set()
    for t in range(child_local_tier - 2, min_tier - 1, -1):
        for lg in sorted(leagues_by_local_tier.get(t, ()), key=lambda x: x.league_name):
            if lg.league_name not in seen:
                seen.add(lg.league_name)
                merged.append(lg)
    return merged, True


def _merit_next_missing_prompt(
    leagues_by_local_tier: dict[int, list[LeagueData]],
    overrides: StemParentOverrides,
    min_tier: int,
    competition: str,
    season: str,
    mens_by_pyramid_abs_tier: dict[int, list[LeagueData]],
) -> tuple[int, LeagueData, list[LeagueData], bool] | None:
    """Next merit league missing overrides: apex → men's pyramid, then intra-merit feeders.

    Fourth tuple element is ``intra_expanded_to_higher_merit``: True when intra-merit parent
    candidates omit the immediate tier above because it had no leagues (see
    :func:`_merit_intra_parent_candidates`). Always ``False`` for apex rows.
    """
    feed_abs = merit_pyramid_absolute_parent_tier(competition, min_tier, season)
    pyramid_parents = sorted(
        mens_by_pyramid_abs_tier.get(feed_abs, ()), key=lambda lg: lg.league_name
    )
    if pyramid_parents:
        for lg in sorted(leagues_by_local_tier.get(min_tier, ()), key=lambda x: x.league_name):
            if (min_tier, lg.league_name) not in overrides:
                return (min_tier, lg, pyramid_parents, False)

    for tier in sorted(leagues_by_local_tier.keys()):
        if tier <= min_tier:
            continue
        candidates, expanded = _merit_intra_parent_candidates(leagues_by_local_tier, tier, min_tier)
        for lg in sorted(leagues_by_local_tier.get(tier, ()), key=lambda lg: lg.league_name):
            if (tier, lg.league_name) not in overrides:
                return (tier, lg, candidates, expanded)
    return None


def _interactive_next_missing_pyramid_feeder_prompt(
    leagues_by_tier: dict[int, list[LeagueData]],
    overrides: StemParentOverrides,
) -> tuple[int, LeagueData, list[LeagueData]] | None:
    """Next tier 5 or 6 league with no ``(tier, league_name)`` entry in ``overrides``."""
    tier4 = _ordered_tier4_leagues(leagues_by_tier.get(4, []))
    for lg in _alpha_sort_leagues(leagues_by_tier.get(5, [])):
        if (5, lg.league_name) not in overrides:
            return (5, lg, tier4)

    tier5 = _alpha_sort_leagues(leagues_by_tier.get(5, []))
    for lg in _alpha_sort_leagues(leagues_by_tier.get(6, [])):
        if (6, lg.league_name) not in overrides:
            return (6, lg, tier5)

    return None


def _tier7_sort_parent_candidates(
    leagues_by_tier: dict[int, list[LeagueData]],
    parent_overrides: StemParentOverrides | None,
) -> list[LeagueData]:
    """Tier 1–6 leagues offered as tier-7 column-order feeders (postfix, then fallback)."""
    ordered = _pyramid_above_tier7_postfix_order(leagues_by_tier, parent_overrides)
    if ordered:
        return ordered
    fallback: list[LeagueData] = []
    for t in range(1, 7):
        fallback.extend(leagues_by_tier.get(t, ()))
    return sorted(fallback, key=lambda lg: (lg.tier_num, lg.league_name))


def _count_missing_tier7_sort_parents(
    leagues_by_tier: dict[int, list[LeagueData]],
    overrides: StemParentOverrides,
) -> int:
    return sum(1 for lg in leagues_by_tier.get(7, ()) if (7, lg.league_name) not in overrides)


def _interactive_next_missing_tier7_sort_parent_prompt(
    leagues_by_tier: dict[int, list[LeagueData]],
    overrides: StemParentOverrides,
) -> tuple[int, LeagueData, list[LeagueData]] | None:
    """Next tier 7 league with no ``(7, league_name)`` sort-parent entry in ``overrides``."""
    candidates = _tier7_sort_parent_candidates(leagues_by_tier, overrides)
    for lg in _alpha_sort_leagues(leagues_by_tier.get(7, [])):
        if (7, lg.league_name) not in overrides:
            return (7, lg, candidates)
    return None


def _stem_interactive_parent_candidates(
    leagues_by_tier: dict[int, list[LeagueData]],
    child: LeagueData,
    season: str,
    parent_overrides: StemParentOverrides,
) -> list[LeagueData]:
    """Leagues offered as parent picks in the interactive linker (skip-a-level allowed on stem)."""
    t = child.tier_num
    if t == 7:
        return _tier7_sort_parent_candidates(leagues_by_tier, parent_overrides)
    if t <= 6:
        return list(
            _sorted_stem_leagues_at_tier(
                t - 1,
                leagues_by_tier.get(t - 1, []),
                season,
                leagues_by_tier=leagues_by_tier,
                parent_overrides=parent_overrides,
            )
        )
    merged: list[LeagueData] = []
    seen: set[str] = set()
    for pt in range(t - 1, 6, -1):
        for lg in _sorted_stem_leagues_at_tier(
            pt,
            leagues_by_tier.get(pt, []),
            season,
            leagues_by_tier=leagues_by_tier,
            parent_overrides=parent_overrides,
        ):
            if lg.merit_geocoded_competition is not None:
                continue
            if lg.league_name not in seen:
                seen.add(lg.league_name)
                merged.append(lg)
    return merged


def _stem_next_orphan_for_prompt(
    leagues_by_tier: dict[int, list[LeagueData]],
    season: str,
    overrides: StemParentOverrides,
) -> tuple[int, LeagueData, list[LeagueData]] | None:
    orphans = _build_stem_forest(
        leagues_by_tier,
        season,
        parent_overrides=overrides,
        log_unlinked=False,
    )[1]
    flat: list[tuple[int, LeagueData, list[LeagueData]]] = []
    for t in sorted(orphans.keys()):
        for sn in sorted(
            orphans[t], key=lambda n: _stem_sort_key_league_name(n.league.league_name)
        ):
            flat.append(
                (
                    t,
                    sn.league,
                    _stem_interactive_parent_candidates(
                        leagues_by_tier, sn.league, season, overrides
                    ),
                )
            )
    return flat[0] if flat else None


def _stem_prompt_parent_pick(
    tier: int,
    child: LeagueData,
    candidates: list[LeagueData],
    *,
    banner: str | None = None,
    prompt_parent_numeric_tier: int | None = None,
    pick_instruction: str | None = None,
    show_candidate_merit_local_tier: bool = False,
) -> tuple[str, ...] | None:
    """``None`` stops further prompts; ``()`` means explicit unlink; otherwise parent name(s).

    Multi-parent tuples preserve pick order when several indices are given (e.g. ``1,2``).

    Use ``prompt_parent_numeric_tier`` when the parent's band is not ``tier - 1`` (merit apex→men).

    ``pick_instruction`` overrides the default “Pick pyramid tier-…” line (used for merit intra).

    When ``candidates`` is empty, returns ``()`` immediately (no stdin prompt) so the linker
    advances; use hand-edited tier-mapping JSON to supply parents when pyramid data is absent.
    """
    tier_parent_show = (
        tier - 1 if prompt_parent_numeric_tier is None else prompt_parent_numeric_tier
    )
    if banner is not None:
        heading = banner
    elif tier == 7:
        heading = "Tier 7 / Counties 1 — assign column-order feeder parent"
    elif tier <= 6:
        heading = "Pyramid feeder — assign Regional / NL2 parent"
    else:
        heading = "Counties stem — assign parent (may skip levels)"
    if pick_instruction is None:
        if tier == 7:
            instr_line = (
                "    Pick the most appropriate feeder parent from tiers 1–6 "
                "(listed in postfix tree order):\n"
            )
        elif tier >= 8:
            instr_line = (
                f"    Pick a parent from tiers 7–{tier - 1} "
                "(nearest tier listed first; skip-a-level links are OK):\n"
            )
        else:
            instr_line = f"    Pick pyramid tier-{tier_parent_show} parent(s):\n"
    else:
        instr_line = f"    {pick_instruction}\n"
    print(
        f"\n--- {heading}\n" f"    Tier {tier} child: {child.league_name!r}\n" f"{instr_line}",
        flush=True,
    )
    upper = len(candidates)
    if upper == 0:
        if tier == 7:
            print(
                "    ERROR: no men's pyramid leagues at tiers 1–6 are loaded — cannot suggest "
                "feeders.\n"
                "    Check geocoded data for this season, or edit "
                f"{TIER7_COLUMN_ORDER_JSON_KEY!r} in tier_mappings JSON by hand.\n",
                flush=True,
            )
        else:
            print(
                "    (no leagues loaded at that tier — leaving unlinked; use JSON to set parents.)\n",
                flush=True,
            )
        return ()

    for i, p in enumerate(candidates, start=1):
        display = _strip_league_title_sponsors(p.league_name)
        if show_candidate_merit_local_tier:
            lt = p.merit_local_tier if p.merit_local_tier is not None else p.tier_num
            print(f"  [{i:2d}] (merit local {lt}) {display}", flush=True)
        elif tier == 7 or (tier >= 8 and p.tier_num < tier - 1):
            print(f"  [{i:2d}] (tier {p.tier_num}) {display}", flush=True)
        else:
            print(f"  [{i:2d}] {display}", flush=True)
    print("  [ 0] Leave unlinked", flush=True)
    print("       comma-separated picks for multiple parents (e.g. 1,2).", flush=True)
    print("       s / stop — stop prompting for other orphans.\n", flush=True)

    while True:
        raw = input(f"Choose 0-{upper} or comma-separated (blank=0, s=stop)> ").strip()
        lowered = raw.lower()
        if lowered in {"s", "stop"}:
            return None
        if raw == "" or raw == "0":
            return ()
        chunks = [c.strip() for c in raw.split(",")]
        if any(c == "" for c in chunks):
            print("  Invalid — empty chunk in list (use «1,2» not «1,,2»).")
            continue
        indices_raw: list[int] = []
        bad = False
        for c in chunks:
            if not c.isdigit():
                print(f"  Invalid — every entry must be a whole number in 0-{upper}.")
                bad = True
                break
            indices_raw.append(int(c))
        if bad:
            continue
        nonzero = [i for i in indices_raw if i != 0]
        if 0 in indices_raw and nonzero:
            print("  Invalid — cannot mix 0 (unlinked) with other selections.")
            continue
        if not nonzero:
            return ()

        picks: list[str] = []
        seen_slot: set[int] = set()
        for idx in indices_raw:
            if not (1 <= idx <= upper):
                print(f"  Invalid — each pick must be 1-{upper} (or bare 0 to unlink).")
                bad = True
                break
            if idx in seen_slot:
                continue
            seen_slot.add(idx)
            picks.append(candidates[idx - 1].league_name)
        if bad:
            continue
        return tuple(picks)


# ---------------------------------------------------------------------------
# Tier-mapping JSON I/O (data/rugby/tier_mappings/<season>.json)
# ---------------------------------------------------------------------------
#
# Schema v2 (read by :func:`stem_parent_json_load`):
#
#   {
#     "schema_version": 2,
#     "season": "2026-2027",
#     "men": {
#       "5": {"<child>": "<parent>" | ["<p1>", "<p2>"] | "-"},
#       "6": {...},
#       "7": {"<Counties 1>": "<feeder in tiers 1–6>" | "-"},  # column order only (not stem links)
#       "8": {...}, ...
#     },
#     "women": {
#       "2": {"<Women's Championship …>": "<Women's Premiership …>"},
#       "3": {"<Women's Championship …>": "<Women's Championship …>"},
#       "4": {"<Women's NC 1 …>": "<Women's Championship …>" | ["<p1>", "<p2>"]}
#     },
#     "<MeritCompetition>": {
#       "1": {"<merit apex>": "<men's pyramid parent at offset tier>" | [...]},
#       "2": {"<merit child>": "<merit parent>" | [...] | "-"},
#       "3": {...}, ...
#     },
#     "tier7_column_order": {
#       "<Counties 1 …>": "<feeder league in tiers 1–6>"
#     },
#     "stem_slot_strips": [
#       {"bands": [{"tier": N, "leagues": [...], "weights": [...]}, ...]}
#     ]
#   }
#
# Top-level keys are written in this order: ``schema_version``, ``season``, ``men``,
# ``tier7_column_order``, ``women``, then all other sections alphabetically (merit
# competitions, ``stem_slot_strips``, etc.).
#
# - ``men`` keys ``"5"`` and ``"6"`` drive Regional 1 → NL2 and Regional 2 → Regional 1
#   nesting. ``tier7_column_order`` sets Counties 1 left-to-right order via a feeder parent
#   in tiers 1–6 (postfix index); legacy ``men["7"]`` is still read. ``"8"`` and below in
#   ``men`` drive Counties stem parent links.
# - ``women`` keys are feeder **child visual bands** ``2``–``4`` only (bands ``5``–``6``
#   are equal-width rows with no feeder geometry). Omit the object for prefix-only
#   nesting on those three transitions.
# - Per-merit sections are keyed by the merit competition's geocoded directory name
#   (e.g. ``"Hampshire"``, ``"East_Midlands"`` — matches ``rugby.tiers.COMPETITION_OFFSETS``).
#   Keys are **local** merit tier numbers (1-based within the competition). The shallowest tier
#   present (apex) maps onto the men's pyramid feeder row at
#   ``local_tier + get_competition_offset(comp, season) - 1``; deeper tiers map onto merit tier
#   ``local - 1`` as before. Same string / array / ``"-"`` convention as ``men`` / ``women``.
# - String value = single parent. JSON array stretches one cell across the horizontal union at
#   the parent tier. ``"-"`` marks explicit unlink.
# - Saved entries are applied automatically unless
#   ``--ignore-saved-stem-parent-overrides`` (under ``--womens`` it suppresses
#   ``women`` only; under ``--merit <Comp>`` it suppresses that comp's section only).
# - ``stem_slot_strips`` reapportions stem cells within the horizontal union of
#   leagues listed on each band: integer ``tier`` (same as stem rows), ``leagues``
#   (ordered names), parallel ``weights`` (positive floats). Several bands in one
#   strip share one bbox so tier *N* and tier *N+1* columns can align (e.g. upper
#   1.5+1.5 over lower 1+1+1). Loaded in a fresh read immediately before rendering so
#   interactive saves and hand-edited strips apply on the same run. Skip with
#   ``--ignore-stem-slot-strips``.
# - Cross-season merge (:func:`stem_parent_overrides_merge_cross_season`,
#   :func:`womens_parent_overrides_merge_cross_season`,
#   :func:`merit_parent_overrides_merge_cross_season`) folds in parent links from
#   other seasons' tier-mapping files when both leagues resolve uniquely in the current
#   season; newly inferred links are written back so later runs do not repeat the inference.


# Top-level keys in tier_mappings JSON that are not merit competition sections.
TIER_MAPPINGS_RESERVED_TOP_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "season",
        "men",
        TIER7_COLUMN_ORDER_JSON_KEY,
        "women",
        "stem_slot_strips",
    }
)

# Fixed top-level key order when writing tier_mappings JSON (remaining keys: alphabetical).
TIER_MAPPINGS_TOP_KEY_ORDER: tuple[str, ...] = (
    "schema_version",
    "season",
    "men",
    TIER7_COLUMN_ORDER_JSON_KEY,
    "women",
)


def order_tier_mappings_payload(payload: dict[str, object]) -> dict[str, object]:
    """Return ``payload`` with stable top-level key order for tier_mappings JSON."""
    ordered: dict[str, object] = {}
    seen: set[str] = set()
    for key in TIER_MAPPINGS_TOP_KEY_ORDER:
        if key in payload:
            ordered[key] = payload[key]
            seen.add(key)
    for key in sorted(k for k in payload if k not in seen):
        ordered[key] = payload[key]
    return ordered


def write_tier_mappings_json(path: Path, payload: dict[str, object]) -> None:
    """Write tier_mappings JSON with :func:`order_tier_mappings_payload` key ordering."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(order_tier_mappings_payload(payload), indent=2) + "\n",
        encoding="utf-8",
    )


def stem_parent_overrides_store_path(season: str) -> Path:
    """Path to Counties stem linker JSON for ``season``.

    Stored as ``tier_mappings/<season>.json`` under :data:`~rugby.DATA_DIR`.
    """
    return TIER_MAPPINGS_DIR / f"{season}.json"


def _parse_stem_slot_strips(payload: object) -> tuple[StemSlotStrip, ...]:
    """Parse optional ``stem_slot_strips`` from ``tier_mappings/<season>.json``."""
    if not isinstance(payload, dict):
        return ()
    raw = payload.get("stem_slot_strips")
    if not isinstance(raw, list) or not raw:
        return ()
    strips: list[StemSlotStrip] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        bands_raw = item.get("bands")
        if not isinstance(bands_raw, list) or not bands_raw:
            continue
        bands_out: list[StemSlotBand] = []
        bad = False
        for band_obj in bands_raw:
            if not isinstance(band_obj, dict):
                bad = True
                break
            tier_v = band_obj.get("tier")
            if isinstance(tier_v, bool) or not isinstance(tier_v, int):
                bad = True
                break
            leagues_v = band_obj.get("leagues")
            weights_v = band_obj.get("weights")
            if (
                not isinstance(leagues_v, list)
                or not leagues_v
                or not isinstance(weights_v, list)
                or len(weights_v) != len(leagues_v)
            ):
                bad = True
                break
            if not all(isinstance(x, str) and x.strip() for x in leagues_v):
                bad = True
                break
            ws: list[float] = []
            for w in weights_v:
                if isinstance(w, bool) or not isinstance(w, int | float):
                    bad = True
                    break
                wf = float(w)
                if wf <= 0:
                    bad = True
                    break
                ws.append(wf)
            if bad:
                break
            bands_out.append(
                StemSlotBand(
                    tier=int(tier_v),
                    leagues=tuple(str(x).strip() for x in leagues_v),
                    weights=tuple(ws),
                )
            )
        if bad:
            logger.warning("stem_slot_strips: skipped invalid strip entry")
            continue
        if bands_out:
            strips.append(StemSlotStrip(bands=tuple(bands_out)))
    return tuple(strips)


def _stem_parent_override_read_payload(season: str) -> dict | None:
    """Return parsed stem JSON object for ``season``, or ``None`` if missing/unreadable."""
    return _stem_parent_override_read_payload_impl(season)


@functools.lru_cache(maxsize=16)
def _stem_parent_override_read_payload_impl(season: str) -> dict | None:
    """Cached JSON read; use :func:`_stem_parent_override_read_payload` in call sites."""
    path = stem_parent_overrides_store_path(season)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Could not parse stem parent overrides %s (%s)", path, exc)
        return None
    if not isinstance(payload, dict):
        logger.warning("Stem override file %s is not a JSON object", path)
        return None
    return payload


def stem_slot_strips_load(season: str) -> tuple[StemSlotStrip, ...]:
    """Load ``stem_slot_strips`` from disk (always re-reads the file path).

    Call this **after** :func:`stem_parent_overrides_save` so the SVG matches what was just
    written, including preserved ``stem_slot_strips`` and any edits made while interactive ran.
    """
    payload = _stem_parent_override_read_payload(season)
    if payload is None:
        return ()
    return _parse_stem_slot_strips(payload)


def stem_parent_json_load(
    season: str,
) -> tuple[StemParentOverrides | None, tuple[StemSlotStrip, ...]]:
    """Load the ``men`` section and optional ``stem_slot_strips`` for ``season``."""
    path = stem_parent_overrides_store_path(season)
    payload = _stem_parent_override_read_payload(season)
    if payload is None:
        return None, ()

    strips = _parse_stem_slot_strips(payload)
    file_season = payload.get("season") if isinstance(payload, dict) else None
    flat = _stem_payload_flat(payload)
    if flat is None:
        logger.warning("Invalid `men` structure in %s", path)
        return None, strips

    stored_schema = payload.get("schema_version") if isinstance(payload, dict) else None
    if stored_schema is not None:
        try:
            stored_sv = int(stored_schema)
        except (TypeError, ValueError):
            stored_sv = -1
        if stored_sv != STEM_PARENT_OVERRIDE_SCHEMA_VERSION:
            logger.warning(
                "Stem override file %s has schema_version %s (expected %s); reading anyway.",
                path,
                stored_schema,
                STEM_PARENT_OVERRIDE_SCHEMA_VERSION,
            )

    if file_season != season:
        logger.warning(
            "Stem override file claims season %r but CLI season is %r — applying anyway.",
            file_season,
            season,
        )

    tier7_map = tier7_column_order_from_payload(payload)
    if flat is None:
        flat = {}
    if tier7_map:
        tier7_column_order_into_overrides(flat, tier7_map)
    return (flat if flat else None, strips)


def womens_parent_overrides_from_payload(payload: object) -> StemParentOverrides | None:
    """Parse the ``women`` section from tier-mapping JSON (women's bands 2–4 feeders)."""
    if not isinstance(payload, dict):
        return None
    nested = payload.get("women")
    if nested is None:
        return None
    flat = stem_parent_overrides_flatten_nested(nested)
    if flat is None:
        return None
    filtered = {(t, n): v for (t, n), v in flat.items() if 2 <= t <= 4}
    return filtered if filtered else None


def merit_parent_overrides_from_payload(
    payload: object,
    competition: str,
) -> StemParentOverrides | None:
    """Parse a per-merit ``<competition>`` section from tier-mapping JSON.

    Returns ``StemParentOverrides`` keyed by ``(local_tier, child_name)`` for the named
    merit competition, or ``None`` when the section is absent or malformed. Rows from
    **local tier ``0`` onward** are kept — GRFU District and some other merits use
    ``"0"`` for the shared ``… District Premier`` apex that feeds the men's pyramid;
    tiers ``1+`` are intra-merit (or additional apex rows when no premier file exists).

    The interactive linker and :func:`merit_parent_overrides_merge_cross_season` use the
    shallowest **local** tier present in **geocoded** data as ``min_tier``; disk keys must
    match that numbering so saved links round-trip.
    """
    if not isinstance(payload, dict):
        return None
    nested = payload.get(competition)
    if nested is None:
        return None
    flat = stem_parent_overrides_flatten_nested(nested)
    if flat is None:
        return None
    filtered = {(t, n): v for (t, n), v in flat.items() if t >= 0}
    return filtered if filtered else None


def womens_parent_overrides_load(season: str) -> StemParentOverrides | None:
    """Read women's feeder overrides for :func:`compute_womens_nested_layout`, if any."""
    payload = _stem_parent_override_read_payload(season)
    if payload is None:
        return None
    return womens_parent_overrides_from_payload(payload)


def merit_parent_overrides_load(
    season: str,
    competition: str,
) -> StemParentOverrides | None:
    """Read merit-pyramid parent overrides for ``competition`` in ``season``, if any."""
    payload = _stem_parent_override_read_payload(season)
    if payload is None:
        return None
    return merit_parent_overrides_from_payload(payload, competition)


def _stem_override_parents_from_json_value(pn: object) -> tuple[str, ...] | None:
    """Parse JSON override value: string, list of strings, or invalid."""
    if isinstance(pn, str):
        s = pn.strip()
        if not s:
            return None
        low = s.lower()
        if low in {"-", "skip", "none"}:
            return ()
        return (s,)
    if isinstance(pn, list):
        acc: list[str] = []
        for item in pn:
            if not isinstance(item, str):
                return None
            t = item.strip()
            if not t:
                continue
            low = t.lower()
            if low in {"-", "skip", "none"}:
                return ()
            acc.append(t)
        return tuple(acc)
    return None


def stem_parent_overrides_flatten_nested(
    section: object,
) -> StemParentOverrides | None:
    """Translate ``{\"8\": {\"child\": \"parent\" | [\"p1\",\"p2\"]}}`` into keyed tuples."""
    if not isinstance(section, dict):
        return None
    out: StemParentOverrides = {}
    for tier_raw, cmap in section.items():
        if not isinstance(cmap, dict):
            return None
        try:
            tier_num = int(tier_raw)
        except (TypeError, ValueError):
            return None
        for cn, pn in cmap.items():
            if not isinstance(cn, str):
                return None
            tup = _stem_override_parents_from_json_value(pn)
            if tup is None:
                return None
            out[(tier_num, cn)] = tup
    return out


def _stem_payload_flat(payload: object) -> StemParentOverrides | None:
    if not isinstance(payload, dict):
        return None
    nested = payload.get("men")
    flat = stem_parent_overrides_flatten_nested(nested)
    if flat is None:
        return None
    # Tier 7 in ``men`` is column-order metadata only (see ``tier7_column_order`` I/O).
    return {k: v for k, v in flat.items() if k[0] != 7}


def tier7_column_order_from_payload(payload: object) -> dict[str, str]:
    """Parse tier-7 column-order map ``{Counties 1 child: feeder parent}`` from JSON."""
    if not isinstance(payload, dict):
        return {}
    out: dict[str, str] = {}

    def ingest(section: object) -> None:
        if not isinstance(section, dict):
            return
        for cn, pn in section.items():
            if not isinstance(cn, str):
                continue
            tup = _stem_override_parents_from_json_value(pn)
            if tup is None or not tup:
                continue
            out[cn] = tup[0]

    ingest(payload.get(TIER7_COLUMN_ORDER_JSON_KEY))
    men = payload.get("men")
    if isinstance(men, dict):
        ingest(men.get("7"))
    return out


def tier7_column_order_into_overrides(
    overrides: StemParentOverrides,
    column_order: dict[str, str],
) -> None:
    """Merge ``column_order`` into ``overrides`` as ``(7, child) -> (parent,)``."""
    for child_name, parent_name in column_order.items():
        overrides.setdefault((7, child_name), (parent_name,))


def tier7_column_order_from_overrides(
    overrides: StemParentOverrides,
) -> dict[str, str]:
    """Extract tier-7 column-order parents (non-empty only)."""
    out: dict[str, str] = {}
    for (t_num, child_name), parents in overrides.items():
        if t_num == 7 and parents:
            out[child_name] = parents[0]
    return out


def tier7_column_order_merge_cross_season(
    season: str,
    leagues_by_tier: dict[int, list[LeagueData]],
    base: dict[str, str],
) -> dict[str, str]:
    """Augment tier-7 column-order map from other seasons' tier_mappings files."""
    merged = dict(base)
    current_file = stem_parent_overrides_store_path(season).resolve()
    bundles: list[tuple[int, str, dict[str, str], Path]] = []

    tier_map_paths = sorted(TIER_MAPPINGS_DIR.glob("*.json")) if TIER_MAPPINGS_DIR.is_dir() else []
    for path in tier_map_paths:
        m = _TIER_MAPPING_FILENAME_RE.match(path.name)
        if not m:
            continue
        if path.resolve() == current_file:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        foreign_map = tier7_column_order_from_payload(payload)
        if not foreign_map:
            continue
        file_season = payload.get("season") if isinstance(payload, dict) else None
        fn_season = m.group("season")
        if isinstance(file_season, str) and _SEASON_RE.fullmatch(file_season):
            eff_foreign = file_season
        elif fn_season:
            eff_foreign = fn_season
        else:
            continue
        gap = abs(_season_start_year(eff_foreign) - _season_start_year(season))
        bundles.append((gap, eff_foreign, foreign_map, path))

    bundles.sort(key=lambda b: (b[0], str(b[3])))

    for gap, eff_foreign, foreign_map, path in bundles:
        for child_foreign, parent_foreign in foreign_map.items():
            children_tier = leagues_by_tier.get(7, [])
            child_here = _stem_resolve_league_identity(
                children_tier,
                child_foreign,
                7,
                season,
                eff_foreign,
            )
            if child_here is None:
                continue
            if child_here.league_name in merged:
                continue
            parent_here: LeagueData | None = None
            for pt in range(6, 0, -1):
                parent_here = _stem_resolve_league_identity(
                    leagues_by_tier.get(pt, []),
                    parent_foreign,
                    pt,
                    season,
                    eff_foreign,
                )
                if parent_here is not None:
                    break
            if parent_here is None:
                continue
            merged[child_here.league_name] = parent_here.league_name
            logger.info(
                "Tier-7 column-order inferred from %s (Δseason-years=%d): %r → %r",
                path.name,
                gap,
                child_here.league_name,
                parent_here.league_name,
            )

    return merged


def stem_parent_overrides_merge_merit_sections_for_absolute_tiers(
    season: str,
    base: StemParentOverrides,
) -> StemParentOverrides:
    """Fold per-merit JSON sections into ``(absolute_tier, child)`` keys for All Leagues stems.

    :func:`stem_parent_json_load` / :func:`stem_parent_overrides_load` only flatten the ``men``
    section. Apex and intra-merit links under ``CANDY``, ``Essex``, ``East_Midlands``, etc. are
    stored with *local* tier numbers; without this pass, :func:`_resolve_stem_parents` relies on
    heuristics and unrelated leagues (e.g. another county's ``Division 1``) can become the parent.

    Each competition is only merged when it appears under ``data/rugby/league_data`` for
    ``season`` and :func:`rugby.tiers.get_competition_offset` returns a positive offset. Existing
    ``base`` entries are never overwritten.
    """
    merged = dict(base)
    payload = _stem_parent_override_read_payload(season)
    if not isinstance(payload, dict):
        return merged
    reserved = TIER_MAPPINGS_RESERVED_TOP_KEYS
    merit_on_disk = frozenset(discover_merit_competitions(season))
    added = 0
    for comp, section in payload.items():
        if comp in reserved or not isinstance(section, dict):
            continue
        comp_s = str(comp)
        if comp_s not in merit_on_disk:
            continue
        off = int(get_competition_offset(comp_s, season))
        if off <= 0:
            continue
        local_flat = merit_parent_overrides_from_payload(payload, comp_s)
        if not local_flat:
            continue
        for (loc_t, child_name), parents in local_flat.items():
            abs_k = (int(loc_t) + off, child_name)
            if abs_k in merged:
                continue
            merged[abs_k] = parents
            added += 1
    if added > 0:
        logger.info(
            "Merged %d merit JSON feeder link(s) into All Leagues stem overrides (absolute tiers).",
            added,
        )
    return merged


def stem_parent_overrides_merge_cross_season(
    season: str,
    leagues_by_tier: dict[int, list[LeagueData]],
    base: StemParentOverrides,
) -> StemParentOverrides:
    """Augment ``base`` with parent links inferred from other seasons' tier mapping files.

    Entries already present in ``base`` are never replaced. Other files are tried in order
    of calendar proximity to ``season``. Each foreign ``(child tier, child name) → parent``
    pair is copied when both leagues resolve uniquely in the current season via
    :func:`_stem_identity_tail_key`.
    """
    merged = dict(base)
    current_file = stem_parent_overrides_store_path(season).resolve()
    bundles: list[tuple[int, str, StemParentOverrides, Path]] = []

    tier_map_paths = sorted(TIER_MAPPINGS_DIR.glob("*.json")) if TIER_MAPPINGS_DIR.is_dir() else []
    for path in tier_map_paths:
        m = _TIER_MAPPING_FILENAME_RE.match(path.name)
        if not m:
            continue
        if path.resolve() == current_file:
            continue
        fn_season = m.group("season")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        flat = _stem_payload_flat(payload)
        if not flat:
            continue
        file_season = payload.get("season") if isinstance(payload, dict) else None
        if isinstance(file_season, str) and _SEASON_RE.fullmatch(file_season):
            eff_foreign = file_season
        elif fn_season:
            eff_foreign = fn_season
        else:
            continue
        gap = abs(_season_start_year(eff_foreign) - _season_start_year(season))
        bundles.append((gap, eff_foreign, flat, path))

    bundles.sort(key=lambda b: (b[0], str(b[3])))

    for gap, eff_foreign, flat, path in bundles:
        for (t_child, child_foreign), parent_specs_foreign in flat.items():
            children_tier = leagues_by_tier.get(t_child, [])
            child_here = _stem_resolve_league_identity(
                children_tier,
                child_foreign,
                t_child,
                season,
                eff_foreign,
            )
            if child_here is None:
                continue
            key_new = (t_child, child_here.league_name)
            if key_new in merged:
                continue
            resolved_names: list[str] = []
            seen_rn: set[str] = set()
            if t_child == 7:
                continue
            parents_tier = leagues_by_tier.get(t_child - 1, [])
            for pf in parent_specs_foreign:
                parent_here = _stem_resolve_league_identity(
                    parents_tier,
                    pf,
                    t_child - 1,
                    season,
                    eff_foreign,
                )
                if parent_here is None and t_child >= 8:
                    national_pool = _national_stem_ancestor_candidate_pool(
                        leagues_by_tier, child_here
                    )
                    if national_pool:
                        parent_here = _match_parent_override_in_ancestor_pool(
                            national_pool,
                            pf,
                            season,
                            t_child,
                        )
                if parent_here is None:
                    continue
                nm = parent_here.league_name
                if nm not in seen_rn:
                    seen_rn.add(nm)
                    resolved_names.append(nm)
            if not resolved_names:
                continue
            merged[key_new] = tuple(resolved_names)
            logger.info(
                "Stem parent link(s) inferred from %s (Δseason-years=%d): %r → %r",
                path.name,
                gap,
                child_here.league_name,
                merged[key_new],
            )

    return merged


def womens_parent_overrides_merge_cross_season(
    season: str,
    leagues_by_tier: dict[int, list[LeagueData]],
    base: StemParentOverrides,
) -> StemParentOverrides:
    """Augment ``base`` with ``women`` section entries from other seasons' JSON files.

    Same calendar-distance ordering as :func:`stem_parent_overrides_merge_cross_season`. Only
    visual feeder bands ``2``–``4`` are considered; child/parent names are mapped into the
    current season via :func:`_womens_feeder_resolve_league_identity`. Entries already in
    ``base`` are never replaced.
    """
    merged = dict(base)
    current_file = stem_parent_overrides_store_path(season).resolve()
    bundles: list[tuple[int, str, StemParentOverrides, Path]] = []

    tier_map_paths = sorted(TIER_MAPPINGS_DIR.glob("*.json")) if TIER_MAPPINGS_DIR.is_dir() else []
    for path in tier_map_paths:
        m = _TIER_MAPPING_FILENAME_RE.match(path.name)
        if not m:
            continue
        if path.resolve() == current_file:
            continue
        fn_season = m.group("season")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        flat_w = womens_parent_overrides_from_payload(payload)
        if not flat_w:
            continue
        file_season = payload.get("season") if isinstance(payload, dict) else None
        if isinstance(file_season, str) and _SEASON_RE.fullmatch(file_season):
            eff_foreign = file_season
        elif fn_season:
            eff_foreign = fn_season
        else:
            continue
        gap = abs(_season_start_year(eff_foreign) - _season_start_year(season))
        bundles.append((gap, eff_foreign, flat_w, path))

    bundles.sort(key=lambda b: (b[0], str(b[3])))

    for gap, eff_foreign, flat, path in bundles:
        for (t_child, child_foreign), parent_specs_foreign in flat.items():
            if not isinstance(t_child, int) or not (2 <= t_child <= 4):
                continue
            children_tier = leagues_by_tier.get(t_child, [])
            parents_tier = leagues_by_tier.get(t_child - 1, [])
            child_here = _womens_feeder_resolve_league_identity(
                children_tier,
                child_foreign,
                t_child,
                season,
                eff_foreign,
            )
            if child_here is None:
                continue
            key_new = (t_child, child_here.league_name)
            if key_new in merged:
                continue
            resolved_names: list[str] = []
            seen_rn: set[str] = set()
            for pf in parent_specs_foreign:
                parent_here = _womens_feeder_resolve_league_identity(
                    parents_tier,
                    pf,
                    t_child - 1,
                    season,
                    eff_foreign,
                )
                if parent_here is None:
                    continue
                nm = parent_here.league_name
                if nm not in seen_rn:
                    seen_rn.add(nm)
                    resolved_names.append(nm)
            if not resolved_names:
                continue
            merged[key_new] = tuple(resolved_names)
            logger.info(
                "Women's feeder link(s) inferred from %s (Δseason-years=%d): %r → %r",
                path.name,
                gap,
                child_here.league_name,
                merged[key_new],
            )

    return merged


def merit_parent_overrides_merge_cross_season(
    season: str,
    competition: str,
    leagues_by_local_tier: dict[int, list[LeagueData]],
    base: StemParentOverrides,
) -> StemParentOverrides:
    """Augment ``base`` with per-merit section entries from other seasons' JSON files.

    Same calendar-distance ordering as :func:`stem_parent_overrides_merge_cross_season`.
    Keys are **local** merit tier numbers as in the current year's data. When the shallowest tier
    in the foreign mapping (apex / root leagues) differs from this season's numbering (e.g. local
    5 last year vs 7 now), apex rows still match against **this season's apex row**, then feed
    from **men's** pyramid tier :func:`merit_pyramid_absolute_parent_tier` computed from the
    current apex local tier. Deeper tiers still resolve merit tier-(N−1).
    """
    merged = dict(base)
    current_file = stem_parent_overrides_store_path(season).resolve()
    bundles: list[tuple[int, str, StemParentOverrides, Path]] = []

    tier_map_paths = sorted(TIER_MAPPINGS_DIR.glob("*.json")) if TIER_MAPPINGS_DIR.is_dir() else []
    for path in tier_map_paths:
        m = _TIER_MAPPING_FILENAME_RE.match(path.name)
        if not m:
            continue
        if path.resolve() == current_file:
            continue
        fn_season = m.group("season")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        flat_m = merit_parent_overrides_from_payload(payload, competition)
        if not flat_m:
            continue
        file_season = payload.get("season") if isinstance(payload, dict) else None
        if isinstance(file_season, str) and _SEASON_RE.fullmatch(file_season):
            eff_foreign = file_season
        elif fn_season:
            eff_foreign = fn_season
        else:
            continue
        gap = abs(_season_start_year(eff_foreign) - _season_start_year(season))
        bundles.append((gap, eff_foreign, flat_m, path))

    bundles.sort(key=lambda b: (b[0], str(b[3])))

    mens_by_abs = _load_mens_pyramid_leagues_by_tier(season)
    apex_local_here = min(leagues_by_local_tier) if leagues_by_local_tier else None

    for gap, eff_foreign, flat, path in bundles:
        foreign_apex_local = min(loc_t for (loc_t, _nm) in flat)
        for (t_child, child_foreign), parent_specs_foreign in flat.items():
            if t_child == foreign_apex_local:
                if apex_local_here is None:
                    continue
                apex_here_int: int = apex_local_here
                resolved_child_local: int = apex_here_int
                children_rows = leagues_by_local_tier.get(apex_here_int)
                children_tier_ld: list[LeagueData] = list(children_rows) if children_rows else []
                parent_feed_pyramid_tier = merit_pyramid_absolute_parent_tier(
                    competition, apex_here_int, season
                )
                parents_tier_ld = list(mens_by_abs.get(parent_feed_pyramid_tier) or ())
                parent_resolve_tier = parent_feed_pyramid_tier
            else:
                resolved_child_local = t_child
                children_rows_l = leagues_by_local_tier.get(t_child)
                children_tier_ld = list(children_rows_l) if children_rows_l else []
                parents_rows = leagues_by_local_tier.get(t_child - 1)
                parents_tier_ld = list(parents_rows) if parents_rows else []
                parent_resolve_tier = t_child - 1

            child_here = _stem_resolve_league_identity(
                children_tier_ld,
                child_foreign,
                resolved_child_local,
                season,
                eff_foreign,
            )
            if child_here is None:
                continue
            key_new = (resolved_child_local, child_here.league_name)
            if key_new in merged:
                continue
            resolved_names: list[str] = []
            seen_rn: set[str] = set()
            for pf in parent_specs_foreign:
                parent_here = _stem_resolve_league_identity(
                    parents_tier_ld,
                    pf,
                    parent_resolve_tier,
                    season,
                    eff_foreign,
                )
                if parent_here is None:
                    continue
                nm = parent_here.league_name
                if nm not in seen_rn:
                    seen_rn.add(nm)
                    resolved_names.append(nm)
            if not resolved_names:
                continue
            merged[key_new] = tuple(resolved_names)
            logger.info(
                "Merit %s parent link(s) inferred from %s (Δseason-years=%d): %r → %r",
                competition,
                path.name,
                gap,
                child_here.league_name,
                merged[key_new],
            )

    return merged


def stem_parent_overrides_load(season: str) -> StemParentOverrides | None:
    """Return saved stem links plus tier-7 column-order parents, or ``None`` if absent."""
    overrides, _strips = stem_parent_json_load(season)
    return overrides


def stem_parent_overrides_load_merged(
    season: str,
    leagues_by_tier: dict[int, list[LeagueData]],
    *,
    apply_cross_season: bool = True,
) -> StemParentOverrides:
    """Load disk overrides and optionally merge stem + tier-7 column-order from other seasons."""
    base_ov = stem_parent_overrides_load(season) or {}
    tier7_map = tier7_column_order_from_overrides(base_ov)
    stem_only = {k: v for k, v in base_ov.items() if k[0] != 7}
    if apply_cross_season:
        stem_only = stem_parent_overrides_merge_cross_season(season, leagues_by_tier, stem_only)
        tier7_map = tier7_column_order_merge_cross_season(season, leagues_by_tier, tier7_map)
    merged: StemParentOverrides = dict(stem_only)
    tier7_column_order_into_overrides(merged, tier7_map)
    return merged


def stem_parent_overrides_save(season: str, overrides: StemParentOverrides) -> Path | None:
    """Persist men's overrides (interactive choices and/or merged inferred links).

    Round-trips every unknown top-level section on disk (women's, per-merit, stem strips)
    so concurrent edits to other render targets are never lost.
    """
    if not overrides:
        return None
    path = stem_parent_overrides_store_path(season)
    preserved_other: dict[str, object] = {}
    if path.is_file():
        try:
            prev = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(prev, dict):
                for k, v in prev.items():
                    if k in {"schema_version", "season", "men", TIER7_COLUMN_ORDER_JSON_KEY}:
                        continue
                    preserved_other[k] = v
        except (OSError, json.JSONDecodeError):
            pass
    tier7_map = tier7_column_order_from_overrides(overrides)
    stem_only = {k: v for k, v in overrides.items() if k[0] != 7}
    ordered_tiers = _encode_overrides_for_json(stem_only)
    blob: dict[str, object] = dict(preserved_other)
    blob["schema_version"] = STEM_PARENT_OVERRIDE_SCHEMA_VERSION
    blob["season"] = season
    blob["men"] = ordered_tiers
    if tier7_map:
        blob[TIER7_COLUMN_ORDER_JSON_KEY] = dict(
            sorted(tier7_map.items(), key=lambda it: _stem_sort_key_league_name(it[0]))
        )
    write_tier_mappings_json(path, blob)
    return path


def _encode_overrides_for_json(
    overrides: StemParentOverrides,
) -> dict[str, dict[str, str | list[str]]]:
    """Flatten ``(tier, child) -> parents`` into nested JSON form with stable ordering.

    Tier 5/6 layout reads JSON insertion order for left-to-right placement. Tier 7 entries
    are Counties 1 column-order parents (re-sorted on render by feeder postfix index). Stem
    tiers 8+ are stored alphabetically (the stem code re-sorts internally; saved order is
    cosmetic for those rows).
    """
    by_tier: dict[str, dict[str, str | list[str]]] = {}
    for (t_num, child_name), parents_tuple in overrides.items():
        if not parents_tuple:
            enc: str | list[str] = "-"
        elif len(parents_tuple) == 1:
            enc = parents_tuple[0]
        else:
            enc = list(parents_tuple)
        by_tier.setdefault(str(t_num), {})[child_name] = enc
    ordered_tiers: dict[str, dict[str, str | list[str]]] = {}
    for k in sorted(by_tier.keys(), key=lambda tk: int(tk)):
        items = list(by_tier[k].items())
        if int(k) >= 8:
            items.sort(key=lambda it: _stem_sort_key_league_name(it[0]))
        ordered_tiers[k] = dict(items)
    return ordered_tiers


def _womens_flat_feeder_overrides_to_nested_json(
    flat: StemParentOverrides,
) -> dict[str, dict[str, str | list[str]]]:
    """Flat ``(band 2–4, child) → parents`` into JSON ``women`` section shape."""
    by_band: dict[int, dict[str, str | list[str]]] = {}
    for (t_num, child_name), parents_tuple in flat.items():
        if not isinstance(t_num, int) or not (2 <= t_num <= 4):
            continue
        if not parents_tuple:
            enc: str | list[str] = "-"
        elif len(parents_tuple) == 1:
            enc = parents_tuple[0]
        else:
            enc = list(parents_tuple)
        by_band.setdefault(t_num, {})[child_name] = enc
    out: dict[str, dict[str, str | list[str]]] = {}
    for k in sorted(by_band.keys()):
        items = sorted(by_band[k].items(), key=lambda it: _stem_sort_key_league_name(it[0]))
        out[str(k)] = dict(items)
    return out


def womens_parent_overrides_save(season: str, overrides: StemParentOverrides) -> Path | None:
    """Persist women's feeder overrides.

    Round-trips every unknown top-level section on disk (men's, per-merit, stem strips)
    so concurrent edits to other render targets are never lost.
    """
    subset = {k: v for k, v in overrides.items() if isinstance(k[0], int) and 2 <= k[0] <= 4}
    nested = _womens_flat_feeder_overrides_to_nested_json(subset)
    if not nested:
        return None

    path = stem_parent_overrides_store_path(season)
    preserved_other: dict[str, object] = {}
    schema_version: int = STEM_PARENT_OVERRIDE_SCHEMA_VERSION

    if path.is_file():
        try:
            prev = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(prev, dict):
                for k, v in prev.items():
                    if k in {"schema_version", "season", "women"}:
                        continue
                    preserved_other[k] = v
                sv = prev.get("schema_version")
                if sv is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        schema_version = int(sv)
        except (OSError, json.JSONDecodeError):
            pass

    blob: dict[str, object] = dict(preserved_other)
    blob["schema_version"] = schema_version
    blob["season"] = season
    blob["women"] = nested
    write_tier_mappings_json(path, blob)
    return path


def merit_parent_overrides_save(
    season: str,
    competition: str,
    overrides: StemParentOverrides,
) -> Path | None:
    """Persist per-merit-competition parent overrides.

    Round-trips every unknown top-level section on disk (men's, women's, other merit
    competitions, stem strips) so concurrent edits to other render targets are never lost.
    """
    if not overrides:
        return None

    nested = _encode_overrides_for_json(overrides)
    if not nested:
        return None

    path = stem_parent_overrides_store_path(season)
    preserved_other: dict[str, object] = {}
    schema_version: int = STEM_PARENT_OVERRIDE_SCHEMA_VERSION

    if path.is_file():
        try:
            prev = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(prev, dict):
                for k, v in prev.items():
                    if k in {"schema_version", "season", competition}:
                        continue
                    preserved_other[k] = v
                sv = prev.get("schema_version")
                if sv is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        schema_version = int(sv)
        except (OSError, json.JSONDecodeError):
            pass

    blob: dict[str, object] = dict(preserved_other)
    blob["schema_version"] = schema_version
    blob["season"] = season
    blob[competition] = nested
    write_tier_mappings_json(path, blob)
    return path


# ---------------------------------------------------------------------------
# PNG rasterisation (Playwright)
# ---------------------------------------------------------------------------

# Chromium can truncate ``foreignObject`` HTML subtrees on very tall single-shot
# screenshots while native SVG (background rects, polygons) still paints to the
# full viewport. Tile vertically and stitch so crest grids reach the stem foot.
PNG_TILE_HEIGHT_CSS = 2048


def _parse_svg_dimensions(svg_text: str) -> tuple[int, int]:
    width_match = re.search(r'<svg[^>]*\swidth="(\d+(?:\.\d+)?)"', svg_text)
    height_match = re.search(r'<svg[^>]*\sheight="(\d+(?:\.\d+)?)"', svg_text)
    if not width_match or not height_match:
        raise RuntimeError("Could not parse width/height from SVG header")
    return int(float(width_match.group(1))), int(float(height_match.group(1)))


def _playwright_imgs_done_js() -> str:
    return """\
(() => {
    for (const im of document.images) {
        if (!im.complete) {
            return false;
        }
    }
    return true;
})()
"""


def _wait_for_pyramid_crest_images(page, *, timeout_ms: float) -> None:
    t0 = time.monotonic()
    while (time.monotonic() - t0) * 1000.0 < timeout_ms:
        if page.evaluate(_playwright_imgs_done_js()):
            break
        page.wait_for_timeout(150)
    else:
        incomplete = page.evaluate("""(() => {
                let n = 0;
                for (const im of document.images) {
                    if (!im.complete) n++;
                }
                return n;
            })()""")
        logger.warning(
            "PNG: %d crest <img> nodes still loading after %.0f ms; "
            "capturing anyway (some crests may be incomplete).",
            int(incomplete),
            timeout_ms,
        )


def instagram_grid_raster_size(svg_width: int, scale: float) -> tuple[int, int]:
    """Exact 9:8 pixel size closest to ``svg_width * scale`` (width a multiple of 9)."""
    w = max(9, int(round(svg_width * float(scale) / 9.0)) * 9)
    return w, w * 8 // 9


def _exact_raster_tile_height_css(svg_height: int, out_height: int) -> int:
    """Largest capture tile height that splits ``svg_height`` evenly into whole output pixels."""
    for t in range(PNG_TILE_HEIGHT_CSS, 255, -1):
        if svg_height % t == 0 and (t * out_height) % svg_height == 0:
            return t
    return PNG_TILE_HEIGHT_CSS


def _stitch_png_tiles(
    tiles: list, out_path: Path, *, exact_size: tuple[int, int] | None = None
) -> None:
    from PIL import Image as PILImage

    if not tiles:
        raise RuntimeError("No PNG tiles to stitch")
    out_w = tiles[0].width
    canvas = PILImage.new("RGBA", (out_w, sum(img.height for img in tiles)), (0, 0, 0, 0))
    y = 0
    for img in tiles:
        if img.width != out_w:
            raise RuntimeError(f"PNG tile width mismatch: expected {out_w}, got {img.width}")
        canvas.paste(img, (0, y))
        y += img.height
    if exact_size is not None and canvas.size != tuple(exact_size):
        logger.info("Resizing stitched PNG %s → %s", canvas.size, tuple(exact_size))
        canvas = canvas.resize(tuple(exact_size), PILImage.Resampling.LANCZOS)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="PNG")


def rasterise_svg_to_png(
    svg_path: Path,
    png_path: Path,
    *,
    scale: float = 1.0,
    image_poll_timeout_ms: float = 120_000.0,
    tile_height_css: int = PNG_TILE_HEIGHT_CSS,
    exact_size: tuple[int, int] | None = None,
) -> None:
    """Render ``svg_path`` to ``png_path`` using Playwright (Chromium).

    Requires ``pip install playwright && playwright install chromium`` (already
    documented in ``requirements-dev.txt``).

    Crests load inside ``foreignObject`` ``<img>`` nodes. Navigation uses ``domcontentloaded``
    only — ``load`` would block until every crest URL finishes (which can hang indefinitely).
    We poll until each ``img`` is ``complete`` or ``image_poll_timeout_ms`` elapses, then shoot.

    Very tall SVGs are captured in vertical tiles (see ``PNG_TILE_HEIGHT_CSS``) and stitched
    with Pillow so ``foreignObject`` crest grids are not truncated mid-stem.
    """
    try:
        from playwright.sync_api import sync_playwright  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - convenience guard
        raise RuntimeError(
            "Playwright is required for PNG output. "
            "Run: pip install -r requirements-dev.txt && python -m playwright install chromium"
        ) from exc

    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "Pillow is required for tiled PNG output. Run: pip install Pillow"
        ) from exc

    svg_text = svg_path.read_text(encoding="utf-8")
    svg_w, svg_h = _parse_svg_dimensions(svg_text)
    svg_uri = svg_path.resolve().as_uri()

    timeout_ms = float(image_poll_timeout_ms)
    if timeout_ms <= 0:
        timeout_ms = 1_000.0

    tile_h = max(256, int(tile_height_css))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, timeout=120_000)
        try:
            first_tile_h = min(tile_h, svg_h) if svg_h > tile_h else svg_h
            ctx = browser.new_context(
                viewport={"width": svg_w, "height": first_tile_h},
                device_scale_factor=scale,
            )
            page = ctx.new_page()
            page.goto(svg_uri, wait_until="domcontentloaded", timeout=180_000)
            _wait_for_pyramid_crest_images(page, timeout_ms=timeout_ms)

            tiles: list[Image.Image] = []
            for tile_y in range(0, svg_h, tile_h):
                th = min(tile_h, svg_h - tile_y)
                page.set_viewport_size({"width": svg_w, "height": th})
                page.evaluate(
                    """(offsetY) => {
                        const root = document.documentElement;
                        root.style.transform = `translate(0, ${-offsetY}px)`;
                        root.style.transformOrigin = 'top left';
                    }""",
                    tile_y,
                )
                page.wait_for_timeout(200)
                png_bytes = page.screenshot(
                    full_page=False,
                    omit_background=True,
                    timeout=240_000,
                    type="png",
                )
                tiles.append(Image.open(io.BytesIO(png_bytes)).convert("RGBA"))

            _stitch_png_tiles(tiles, png_path, exact_size=exact_size)
            logger.info(
                "Wrote %s (%d×%d px, %d tile(s), scale=%.2f)",
                png_path,
                tiles[0].width,
                sum(t.height for t in tiles),
                len(tiles),
                scale,
            )
        finally:
            browser.close()


PYRAMID_PREVIEW_MAX_WIDTH = 760
# Wide national / football pyramids: sharper index thumbnails than the default 760px cap.
PYRAMID_PREVIEW_MAX_WIDTH_WIDE = 1520
# Above this estimated full-PNG pixel count, build ``*.preview.png`` from SVG (not the full PNG).
PYRAMID_PREVIEW_FROM_SVG_PIXEL_THRESHOLD = 80_000_000

_FULL_PNG_STEMS = frozenset(
    {
        PYRAMID_STEM,
        pyramid_labels_stem(PYRAMID_STEM),
        PYRAMID_STEM_ALL_LEAGUES,
        pyramid_labels_stem(PYRAMID_STEM_ALL_LEAGUES),
    }
)


def stem_wants_full_png(png_path: Path) -> bool:
    """True when ``png_path`` should get a full ``--png-scale`` raster, not preview-only."""
    return _stem_wants_full_png(resolve_pyramid_stem(png_path.stem))


def _effective_preview_raster_scale(svg_width: int, max_width: int) -> float:
    if svg_width <= max_width:
        return 1.0
    return max_width / svg_width


def _preview_png_path(png_path: Path) -> Path:
    """Index-page thumbnail beside the full PNG (``pyramid.png`` → ``pyramid.preview.png``)."""
    return png_path.with_name(f"{png_path.stem}.preview.png")


def _preview_png_max_width(stem: str, full_png_width: int) -> int:
    """Thumbnail width cap for season-index pyramid previews."""
    if (
        _stem_wants_full_png(resolve_pyramid_stem(stem))
        and full_png_width > PYRAMID_PREVIEW_MAX_WIDTH * 2
    ):
        return min(full_png_width, PYRAMID_PREVIEW_MAX_WIDTH_WIDE)
    return PYRAMID_PREVIEW_MAX_WIDTH


@contextlib.contextmanager
def _trusted_large_pyramid_image_policy():
    """Allow opening our own very large stitched pyramid PNGs for preview downscaling."""
    try:
        from PIL import Image
    except ImportError:
        yield
        return
    old = Image.MAX_IMAGE_PIXELS
    # ~512 MP — football ``pyramid_Labels`` at ``--png-scale`` 3 is ~200 MP.
    Image.MAX_IMAGE_PIXELS = 512 * 1024 * 1024
    try:
        yield
    finally:
        Image.MAX_IMAGE_PIXELS = old


def write_pyramid_preview_png(
    full_png_path: Path,
    preview_path: Path,
    *,
    max_width: int = PYRAMID_PREVIEW_MAX_WIDTH,
) -> bool:
    """Downscale a raster pyramid PNG for season-index thumbnails.

    Returns ``True`` when a preview file was written.
    """
    try:
        from PIL import Image
    except ImportError:
        logger.warning("Pillow not installed — skipping preview PNG for %s", full_png_path.name)
        return False

    with _trusted_large_pyramid_image_policy(), Image.open(full_png_path) as im:
        if im.mode in ("RGBA", "LA"):
            background = Image.new("RGB", im.size, (255, 255, 255))
            background.paste(im, mask=im.split()[-1])
            rgb = background
        elif im.mode == "P" and "transparency" in im.info:
            rgba = im.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            rgb = background
        else:
            rgb = im.convert("RGB")
        w, h = rgb.size
        if w > max_width:
            new_h = max(1, round(h * max_width / w))
            rgb = rgb.resize((max_width, new_h), Image.Resampling.LANCZOS)
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        rgb.save(preview_path, format="PNG", optimize=True)
    logger.info("Wrote preview %s (from %s)", preview_path, full_png_path.name)
    return True


def rasterise_svg_to_preview_png(
    svg_path: Path,
    preview_path: Path,
    *,
    max_width: int = PYRAMID_PREVIEW_MAX_WIDTH,
    image_poll_timeout_ms: float = 120_000.0,
    tile_height_css: int = PNG_TILE_HEIGHT_CSS,
) -> None:
    """Rasterise ``svg_path`` directly to a downscaled index thumbnail (no full PNG)."""
    import tempfile

    svg_text = svg_path.read_text(encoding="utf-8")
    svg_w, _svg_h = _parse_svg_dimensions(svg_text)
    scale = _effective_preview_raster_scale(svg_w, max_width)
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        rasterise_svg_to_png(
            svg_path,
            tmp_path,
            scale=scale,
            image_poll_timeout_ms=image_poll_timeout_ms,
            tile_height_css=tile_height_css,
        )
        write_pyramid_preview_png(
            tmp_path,
            preview_path,
            max_width=max_width,
        )
    finally:
        tmp_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _validate_season(value: str) -> str:
    if not _SEASON_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"season must be YYYY-YYYY, got {value!r}")
    return value


def _pyramid_labels_path(path: Path) -> Path:
    """Sibling path for club-name-labelled variant (``pyramid.svg`` → ``pyramid-labels.svg``)."""
    labels = pyramid_labels_stem(resolve_pyramid_stem(path.stem))
    return path.with_name(f"{labels}{path.suffix}")


def _labels_under_layout_scale(args: argparse.Namespace) -> float | None:
    if args.labels_under_layout_height_scale is not None:
        return args.labels_under_layout_height_scale
    return LEAGUE_LABELS_UNDER_VERTICAL_HEIGHT_SCALE


def _uses_custom_pyramid_output_paths(args: argparse.Namespace) -> bool:
    return args.output is not None or args.png_output is not None


def _pyramid_png_output_mode(png_path: Path, args: argparse.Namespace) -> str:
    """``none`` | ``full`` (full PNG + preview) | ``preview_only`` (thumbnail only)."""
    if not args.png:
        return "none"
    if _uses_custom_pyramid_output_paths(args) or getattr(args, "png_force_full", False):
        return "full"
    if stem_wants_full_png(png_path):
        return "full"
    return "preview_only"


def _write_pyramid_svg_and_png(
    svg: str,
    svg_path: Path,
    png_path: Path,
    args: argparse.Namespace,
) -> int:
    svg_path.parent.mkdir(parents=True, exist_ok=True)
    svg_path.write_text(svg, encoding="utf-8")
    logger.info("Wrote %s", svg_path)
    mode = _pyramid_png_output_mode(png_path, args)
    if mode == "none":
        return 0
    preview_path = _preview_png_path(png_path)
    try:
        if mode == "full":
            logger.info(
                "Rasterising %s to full PNG (scale=%.2f) …",
                svg_path.name,
                args.png_scale,
            )
            grid_raster = getattr(args, "instagram_grid", False)
            exact_size: tuple[int, int] | None = None
            tile_h_css = PNG_TILE_HEIGHT_CSS
            raster_scale = args.png_scale
            if grid_raster:
                svg_w, svg_h = _parse_svg_dimensions(svg)
                exact_size = instagram_grid_raster_size(svg_w, args.png_scale)
                raster_scale = exact_size[0] / svg_w
                tile_h_css = _exact_raster_tile_height_css(svg_h, exact_size[1])
            rasterise_svg_to_png(
                svg_path,
                png_path,
                scale=raster_scale,
                image_poll_timeout_ms=args.png_image_timeout_ms,
                tile_height_css=tile_h_css,
                exact_size=exact_size,
            )
            logger.info("Wrote %s", png_path)
            if not args.no_png_preview and not grid_raster:
                svg_w, svg_h = _parse_svg_dimensions(svg)
                full_est_px = int(svg_w * args.png_scale) * int(svg_h * args.png_scale)
                preview_max_w = _preview_png_max_width(
                    png_path.stem,
                    int(svg_w * args.png_scale),
                )
                thumb_max_w = (
                    preview_max_w
                    if args.png_preview_max_width == PYRAMID_PREVIEW_MAX_WIDTH
                    else args.png_preview_max_width
                )
                if full_est_px >= PYRAMID_PREVIEW_FROM_SVG_PIXEL_THRESHOLD:
                    logger.info(
                        "Rasterising %s to preview PNG (max width %d px; full export ~%d MP) …",
                        svg_path.name,
                        thumb_max_w,
                        full_est_px // 1_000_000,
                    )
                    rasterise_svg_to_preview_png(
                        svg_path,
                        preview_path,
                        max_width=thumb_max_w,
                        image_poll_timeout_ms=args.png_image_timeout_ms,
                    )
                else:
                    write_pyramid_preview_png(
                        png_path,
                        preview_path,
                        max_width=thumb_max_w,
                    )
        else:
            logger.info(
                "Rasterising %s to preview PNG only (max width %d px) …",
                svg_path.name,
                args.png_preview_max_width,
            )
            rasterise_svg_to_preview_png(
                svg_path,
                preview_path,
                max_width=args.png_preview_max_width,
                image_poll_timeout_ms=args.png_image_timeout_ms,
            )
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1
    return 0


def _write_labelled_pyramid_sibling(
    *,
    season: str,
    leagues: list[LeagueData],
    base_svg_path: Path,
    base_png_path: Path,
    args: argparse.Namespace,
    render_kwargs: dict[str, object],
) -> int:
    """When using default output paths, also write ``*_Labels.{svg,png}``."""
    if _uses_custom_pyramid_output_paths(args):
        return 0
    labels_svg_path = _pyramid_labels_path(base_svg_path)
    labels_png_path = _pyramid_labels_path(base_png_path)
    logger.info("Rendering labelled pyramid (%s) …", labels_svg_path.name)
    svg_labels = render_pyramid_svg(
        season,
        leagues,
        labels_under_valid_crests=True,
        labels_under_layout_height_scale=_labels_under_layout_scale(args),
        warn_merged_merit_stem_orphans=False,
        **render_kwargs,
    )
    return _write_pyramid_svg_and_png(svg_labels, labels_svg_path, labels_png_path, args)


def _default_svg_path(
    season: str,
    gender: Gender = DEFAULT_GENDER,
    *,
    merit_competition: str | None = None,
) -> Path:
    if merit_competition is not None:
        return DIST_DIR / season / f"{pyramid_merit_stem(merit_competition)}.svg"
    stem = PYRAMID_STEM_WOMEN if gender == "womens" else PYRAMID_STEM
    return DIST_DIR / season / f"{stem}.svg"


def _default_png_path(
    season: str,
    gender: Gender = DEFAULT_GENDER,
    *,
    merit_competition: str | None = None,
) -> Path:
    if merit_competition is not None:
        return DIST_DIR / season / f"{pyramid_merit_stem(merit_competition)}.png"
    stem = PYRAMID_STEM_WOMEN if gender == "womens" else PYRAMID_STEM
    return DIST_DIR / season / f"{stem}.png"


def _render_mens_standard_pyramid(
    season: str, args: argparse.Namespace, cw: int, *, all_leagues: bool = False
) -> int:
    """Write men's pyramid from geocode data + tier_mappings to fixed dist paths.

    Uses ``dist/<season>/pyramid.{svg,png}`` when ``all_leagues`` is false (normal men's run).
    When true (after ``--merit``), uses ``dist/<season>/pyramid_All_Leagues.{svg,png}`` so the
    national-only diagram is not overwritten.

    Ignores ``--output`` / ``--png-output`` so merit-specific paths are untouched.
    """
    gender: Gender = "mens"
    stem = PYRAMID_STEM_ALL_LEAGUES if all_leagues else PYRAMID_STEM
    svg_path = DIST_DIR / season / f"{stem}.svg"
    png_path = DIST_DIR / season / f"{stem}.png"

    logger.info(
        "Rendering men's pyramid (%s, %s) → %s …",
        season,
        stem,
        svg_path,
    )
    national_leagues = load_pyramid_leagues(season, gender=gender)
    national_by_tier: dict[int, list[LeagueData]] = {}
    for lg in national_leagues:
        national_by_tier.setdefault(lg.tier_num, []).append(lg)

    leagues = load_pyramid_leagues_with_merit(season) if all_leagues else national_leagues

    parent_overrides: StemParentOverrides | None = None
    stem_slot_strips: tuple[StemSlotStrip, ...] = ()

    if not args.ignore_saved_stem_parent_overrides:
        base_ov = stem_parent_overrides_load(season) or {}
        parent_overrides = stem_parent_overrides_load_merged(season, national_by_tier)
        if parent_overrides:
            n_base = len(base_ov)
            n_extra = len(parent_overrides) - n_base
            logger.info(
                "Men's pyramid (%s): %d stem override(s) (%d from %s%s)",
                stem,
                len(parent_overrides),
                n_base,
                stem_parent_overrides_store_path(season),
                f"; +{n_extra} inferred from other seasons" if n_extra else "",
            )
            if n_extra > 0:
                persisted = stem_parent_overrides_save(season, parent_overrides)
                if persisted is not None:
                    logger.info(
                        "Persisted inferred Counties stem links to %s (+%d new, %d total).",
                        persisted,
                        n_extra,
                        len(parent_overrides),
                    )

    parent_overrides, _, _ = _maybe_interactive_resolve_missing_parents(
        args=args,
        season=season,
        gender="mens",
        leagues_by_tier=national_by_tier,
        parent_overrides=parent_overrides,
        already_interactive=args.interactive_stem_orphans,
    )

    if all_leagues:
        parent_overrides = stem_parent_overrides_merge_merit_sections_for_absolute_tiers(
            season, dict(parent_overrides or {})
        )
        if not parent_overrides:
            parent_overrides = None

    if not args.ignore_stem_slot_strips:
        stem_slot_strips = stem_slot_strips_load(season)

    if stem_slot_strips:
        logger.info(
            "Applying %d stem_slot_strip(s) from %s (men's refresh).",
            len(stem_slot_strips),
            stem_parent_overrides_store_path(season),
        )

    render_kwargs: dict[str, object] = {
        "gender": gender,
        "parent_overrides": parent_overrides,
        "womens_parent_overrides": None,
        "stem_slot_strips": stem_slot_strips,
        "transparent_white_crest_backgrounds": args.transparent_white_crest_backgrounds,
        "crest_transparency_workers": cw,
        "mens_merge_merit_leagues": all_leagues,
    }
    use_labels_on_primary = (
        _uses_custom_pyramid_output_paths(args) and args.labels_under_valid_crests
    )
    svg = render_pyramid_svg(
        season,
        leagues,
        labels_under_valid_crests=use_labels_on_primary,
        labels_under_layout_height_scale=args.labels_under_layout_height_scale,
        **render_kwargs,
    )

    rc = _write_pyramid_svg_and_png(svg, svg_path, png_path, args)
    if rc != 0:
        return rc
    if not use_labels_on_primary:
        rc = _write_labelled_pyramid_sibling(
            season=season,
            leagues=leagues,
            base_svg_path=svg_path,
            base_png_path=png_path,
            args=args,
            render_kwargs=render_kwargs,
        )
        if rc != 0:
            return rc

    return 0


def _render_one_merit_pyramid(
    season: str,
    competition: str,
    args: argparse.Namespace,
    crest_bg_workers: int,
) -> int:
    """Load + render + (optionally) rasterise one merit competition's pyramid.

    Mirrors the men's branch of :func:`main` but keyed off the per-competition section
    in ``data/rugby/tier_mappings/<season>.json``. Returns ``0`` on success, non-zero on
    fatal errors (missing data, raster failure).
    """
    try:
        leagues_visible, offset = load_merit_pyramid_leagues(season, competition)
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 1
    if not leagues_visible:
        logger.warning(
            "Merit competition %r in %s has no loadable leagues — skipping.",
            competition,
            season,
        )
        return 0

    raw_local = load_merit_pyramid_leagues_raw(season, competition)
    leagues_by_local_tier: dict[int, list[LeagueData]] = {}
    for lg in raw_local:
        leagues_by_local_tier.setdefault(lg.tier_num, []).append(lg)

    logger.info(
        "Loaded %d %s merit leagues across local tiers %s (offset=%d)",
        len(leagues_visible),
        competition,
        sorted(leagues_by_local_tier.keys()),
        offset,
    )

    overrides_local: StemParentOverrides | None = None
    if args.interactive_stem_orphans:
        seed_local: StemParentOverrides | None = None
        if not args.ignore_saved_stem_parent_overrides:
            base_local = merit_parent_overrides_load(season, competition) or {}
            seed_local = merit_parent_overrides_merge_cross_season(
                season, competition, leagues_by_local_tier, dict(base_local)
            )
        overrides_local = merit_interactive_feeder_overrides(
            leagues_by_local_tier,
            competition,
            season,
            seed_overrides_local=seed_local,
        )
        saved = merit_parent_overrides_save(season, competition, overrides_local)
        if saved is not None:
            logger.info(
                "Saved merit %s overrides (%d entries) to %s",
                competition,
                len(overrides_local),
                saved,
            )
    else:
        base_loaded = merit_parent_overrides_load(season, competition) or {}
        base_keys = frozenset(base_loaded.keys())
        if args.ignore_saved_stem_parent_overrides:
            overrides_local = {}
        else:
            overrides_local = merit_parent_overrides_merge_cross_season(
                season, competition, leagues_by_local_tier, dict(base_loaded)
            )

        keys_after_cross = frozenset(overrides_local.keys())
        n_cross = len(keys_after_cross - base_keys)

        n_heur = merit_apply_parent_heuristics_local(
            leagues_by_local_tier, competition, overrides_local, season
        )

        if overrides_local:
            logger.info(
                "Merit %s parent overrides: %d loaded; +%d from other seasons; "
                "+%d from name heuristics (%d total)",
                competition,
                len(base_keys),
                n_cross,
                n_heur,
                len(overrides_local),
            )
        elif not args.ignore_saved_stem_parent_overrides:
            logger.info(
                "Merit %s: no saved parent overrides in %s",
                competition,
                stem_parent_overrides_store_path(season),
            )

        if not args.ignore_saved_stem_parent_overrides and (n_cross > 0 or n_heur > 0):
            persisted = merit_parent_overrides_save(season, competition, overrides_local)
            if persisted is not None:
                logger.info(
                    "Persisted merit %s overrides to %s (+%d cross-season, +%d heuristic; "
                    "%d total).",
                    competition,
                    persisted,
                    n_cross,
                    n_heur,
                    len(overrides_local),
                )

    leagues_by_visible: dict[int, list[LeagueData]] = {}
    for lg in leagues_visible:
        leagues_by_visible.setdefault(lg.tier_num, []).append(lg)
    _, _, overrides_from_prompt = _maybe_interactive_resolve_missing_parents(
        args=args,
        season=season,
        gender="mens",
        leagues_by_tier=leagues_by_visible,
        parent_overrides=None,
        merit_competition=competition,
        leagues_by_local_tier=leagues_by_local_tier,
        already_interactive=args.interactive_stem_orphans,
    )
    if overrides_from_prompt is not None:
        overrides_local = overrides_from_prompt

    overrides_visible: StemParentOverrides | None = None
    if overrides_local:
        overrides_visible = merit_overrides_local_to_visible(overrides_local, offset)
        if not overrides_visible:
            overrides_visible = None

    render_kwargs: dict[str, object] = {
        "gender": "mens",
        "parent_overrides": overrides_visible,
        "transparent_white_crest_backgrounds": args.transparent_white_crest_backgrounds,
        "crest_transparency_workers": crest_bg_workers,
        "merit_competition": competition,
        "merit_local_offset": offset,
    }
    use_labels_on_primary = (
        _uses_custom_pyramid_output_paths(args) and args.labels_under_valid_crests
    )
    svg = render_pyramid_svg(
        season,
        leagues_visible,
        labels_under_valid_crests=use_labels_on_primary,
        labels_under_layout_height_scale=args.labels_under_layout_height_scale,
        **render_kwargs,
    )

    svg_path = args.output or _default_svg_path(season, "mens", merit_competition=competition)
    png_path = args.png_output or _default_png_path(season, "mens", merit_competition=competition)

    rc = _write_pyramid_svg_and_png(svg, svg_path, png_path, args)
    if rc != 0:
        return rc
    if not use_labels_on_primary:
        rc = _write_labelled_pyramid_sibling(
            season=season,
            leagues=leagues_visible,
            base_svg_path=svg_path,
            base_png_path=png_path,
            args=args,
            render_kwargs=render_kwargs,
        )
        if rc != 0:
            return rc

    return 0


def main() -> int:
    setup_logging()

    parser = argparse.ArgumentParser(
        description=(
            "Generate a hierarchical pyramid image (SVG + optional PNG) of the "
            "English rugby pyramid for a given season. Defaults to the men's pyramid; "
            "pass --womens for the women's pyramid (Premiership → NC 3, no Counties stem), "
            "or --merit [COMPETITION] for one or all merit competition pyramids."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--season",
        type=_validate_season,
        default=CURRENT_SEASON,
        help=f"Season to render (e.g. {CURRENT_SEASON}).",
    )
    parser.add_argument(
        "--womens",
        action="store_true",
        help=(
            "Render the women's pyramid (Premiership → Championship → National Challenge). "
            "Outputs default to dist/<season>/pyramid_womens.{svg,png}. "
            "Optional `women` section (bands 2–4 only) in tier_mappings loads unless "
            "--ignore-saved-stem-parent-overrides is set. "
            "Men's interactive parent linker (--interactive-stem-orphans) and "
            "--ignore-stem-slot-strips have no effect with --womens."
        ),
    )
    parser.add_argument(
        "--pyramid-all-leagues-only",
        action="store_true",
        help=(
            "Render only dist/<season>/pyramid_All_Leagues.{svg,png} (national + merit at "
            "absolute tiers). For CI after parallel --merit COMP runs; not combinable with "
            "--womens or --merit."
        ),
    )
    parser.add_argument(
        "--merit",
        nargs="?",
        const="",
        default=None,
        metavar="COMPETITION",
        help=(
            "Render one or more merit competition pyramids. Pass a competition name "
            "(e.g. --merit Hampshire) to render just that competition, or --merit with "
            "no value to iterate every merit competition under "
            "data/rugby/league_data/<season>/merit/. Outputs default to "
            "dist/<season>/pyramid_merit_<Competition>.{svg,png}. Mutually exclusive "
            "with --womens. The per-merit section in tier_mappings JSON is read / "
            "written using the competition name as the key; --interactive-stem-orphans "
            "and --ignore-saved-stem-parent-overrides scope to that section. After merit "
            "SVGs are written, the men's merged pyramid (national + merit at absolute tiers) "
            "is regenerated at "
            "dist/<season>/pyramid_All_Leagues.{svg,png} (default paths; --output/--png-output "
            "apply only to merit outputs) unless --skip-all-leagues-regen is set. If that merit "
            "directory is missing or has no leagues, merit pyramids are skipped and only this "
            "merged diagram is produced (national only). Run without --merit for "
            "dist/<season>/pyramid.{svg,png}."
        ),
    )
    parser.add_argument(
        "--skip-all-leagues-regen",
        action="store_true",
        help=(
            "With --merit, skip the trailing pyramid_All_Leagues regeneration. For CI calling "
            "--merit COMP once per competition in a loop, where a single --pyramid-all-leagues-only "
            "pass afterwards already produces the merged diagram once instead of once per competition."
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=(
            "SVG output path (default: dist/<season>/pyramid.svg, "
            "or pyramid_womens.svg with --womens)."
        ),
    )
    parser.add_argument(
        "--png",
        action="store_true",
        help="Also rasterise the SVG to a PNG using Playwright.",
    )
    parser.add_argument(
        "--png-output",
        type=Path,
        default=None,
        help=(
            "PNG output path when --png is set (default: dist/<season>/pyramid.png, "
            "or pyramid_womens.png with --womens)."
        ),
    )
    parser.add_argument(
        "--png-scale",
        type=float,
        default=1.0,
        help="Device-scale-factor for the PNG (>1 for higher-DPI output).",
    )
    parser.add_argument(
        "--no-png-preview",
        action="store_true",
        help=(
            "Skip writing a downscaled *.preview.png beside each full PNG "
            "(season index thumbnails; default is to write previews)."
        ),
    )
    parser.add_argument(
        "--png-force-full",
        action="store_true",
        help=(
            "Rasterise every diagram at --png-scale (default: full PNG only for "
            "pyramid / pyramid_All_Leagues and their *_Labels siblings; other stems "
            "get *.preview.png only)."
        ),
    )
    parser.add_argument(
        "--png-preview-max-width",
        type=int,
        default=PYRAMID_PREVIEW_MAX_WIDTH,
        metavar="PX",
        help=(
            "Max width in pixels for *.preview.png thumbnails "
            f"(default {PYRAMID_PREVIEW_MAX_WIDTH})."
        ),
    )
    parser.add_argument(
        "--png-image-timeout-ms",
        type=float,
        default=120_000.0,
        help=(
            "Maximum time to poll for <img> crest loads before taking the PNG screenshot "
            "(avoids Playwright networkidle hangs on slow RFU URLs)."
        ),
    )
    parser.add_argument(
        "--transparent-white-crest-backgrounds",
        action="store_true",
        help=(
            "Fetch RFU crest PNGs: if the top-left 2×2 pixels are near-white, flood-fill the "
            "(0,0)-connected region into transparency; cache results and inline data: PNG URIs "
            "(enlarges SVG; requires Pillow)."
        ),
    )
    parser.add_argument(
        "--crest-bg-workers",
        type=int,
        default=12,
        help=(
            "Parallel RFU fetches for --transparent-white-crest-backgrounds (effective range 1–32)."
        ),
    )
    parser.add_argument(
        "--labels-under-valid-crests",
        action="store_true",
        help=(
            "Draw each club name beneath crest images that load; shrinks crest tile height so "
            "labels plus gap fit inside the existing grid square (women's pyramid and merit too)."
        ),
    )
    parser.add_argument(
        "--labels-under-layout-height-scale",
        type=float,
        default=None,
        metavar="FACTOR",
        help=(
            "With --labels-under-valid-crests only: stretches pyramid tiers 1–6 and Counties stem "
            f"rows/gaps vertically by FACTOR (default {LEAGUE_LABELS_UNDER_VERTICAL_HEIGHT_SCALE:g}; "
            "1 = no stretch). Ignored when crest labels are off."
        ),
    )
    parser.add_argument(
        "--instagram-3x3",
        action="store_true",
        help=(
            "Portrait layout for a 3×3 Instagram profile-grid mosaic: exact 3240×4320 page "
            "(nine 3:4 tiles; use --png-scale 2 for 6480×8640), taller tiers, narrow label gutter "
            "and seams kept between tier bands. Split with `python -m rugby.instagram_grid`. "
            "Men's / women's national pyramid only."
        ),
    )
    parser.add_argument(
        "--instagram-row-breaks",
        metavar="A,B",
        default=None,
        help=(
            "With --instagram-3x3: last tier of tile rows 1 and 2, e.g. 3,6 (tiers 1-3 / 4-6 / "
            "7+) or 3,7 (tiers 1-3 / 4-7 / 8+). Default: 3 and the most balanced stem tier."
        ),
    )
    parser.add_argument(
        "--no-interactive-on-warnings",
        action="store_true",
        help=(
            "When pyramid leagues lack parent mappings, the default on an interactive "
            "terminal is to launch the parent linker automatically (Counties stem tier 8+ "
            "and tier 5/6 feeders only — not tier-7 column order). Pass this flag to "
            "log warnings only (same as non-TTY runs)."
        ),
    )
    parser.add_argument(
        "--interactive-stem-orphans",
        action="store_true",
        help=(
            "TTY only: interactively edit data/rugby/tier_mappings/<season>.json. "
            "Default (men's): tier 5→4 and tier 6→5 feeders, tier 7 column-order parents "
            "(feeder in tiers 1–6, postfix list), then Counties stem orphans. "
            "With --womens: feeder links for women's visual bands 2→1, 3→2, and 4→3 only. "
            "With --merit: merit feeder prompts (then the run still writes merit + men's "
            "pyramid outputs as usual). "
            "blank/0 = explicit unlinked; s stops prompting."
        ),
    )
    parser.add_argument(
        "--ignore-saved-stem-parent-overrides",
        action="store_true",
        help=(
            "Skip loading parent_overrides from data/rugby/tier_mappings/<season>.json. This "
            "covers the tier 5/6 NL2-Regional nesting and the Counties stem links; men's "
            "tiers 4–6 fall back to equal-width and the stem uses its name-matching heuristic. "
            "With --womens, skips the ``women`` section only (prefix inference for feeders). "
            "stem_slot_strips still apply unless --ignore-stem-slot-strips."
        ),
    )
    parser.add_argument(
        "--ignore-stem-slot-strips",
        action="store_true",
        help=(
            "Skip stem_slot_strips from data/rugby/tier_mappings/<season>.json (pure default stem "
            "column widths)."
        ),
    )
    parser.add_argument(
        "--instagram-grid",
        action="store_true",
        help=(
            "Men's national pyramid only: re-proportion the canvas to exactly 9:8 for a 3 × 2 "
            "Instagram profile-grid mosaic (3:4 tiles), with the y = H/2 seam on the tier "
            f"{INSTAGRAM_GRID_SEAM_AFTER_TIER}/{INSTAGRAM_GRID_SEAM_AFTER_TIER + 1} boundary and "
            "the header inside the top-middle tile. Requires --output (and --png-output with "
            "--png); the PNG is forced to an exact 9:8 pixel size. Split it into posts with "
            "`python -m rugby.instagram_grid --rows 2 --cols 3`. Not combinable with "
            "--instagram-3x3."
        ),
    )
    args = parser.parse_args()

    season: str = args.season

    if args.instagram_grid and args.instagram_3x3:
        logger.error("--instagram-grid and --instagram-3x3 are mutually exclusive")
        return 1
    if args.instagram_grid:
        if args.womens or args.merit is not None or args.pyramid_all_leagues_only:
            logger.error("--instagram-grid supports the men's national pyramid only")
            return 1
        if args.output is None or (args.png and args.png_output is None):
            logger.error("--instagram-grid requires --output (and --png-output with --png)")
            return 1

    cw = int(args.crest_bg_workers)
    if cw < 1 or cw > 32:
        logger.error("--crest-bg-workers must be between 1 and 32")
        return 1

    if args.labels_under_layout_height_scale is not None:
        s = float(args.labels_under_layout_height_scale)
        if not math.isfinite(s) or s < 1.0 or s > 2.5:
            logger.error("--labels-under-layout-height-scale must be finite and between 1 and 2.5")
            return 1

    if args.png_scale <= 0 or args.png_scale > 4:
        logger.error("--png-scale must be > 0 and ≤ 4")
        return 1

    if args.png_preview_max_width < 120 or args.png_preview_max_width > 4096:
        logger.error("--png-preview-max-width must be between 120 and 4096")
        return 1

    if args.womens and args.merit is not None:
        logger.error("--womens and --merit are mutually exclusive")
        return 1

    if args.instagram_3x3 and (args.merit is not None or args.pyramid_all_leagues_only):
        logger.error(
            "--instagram-3x3 supports the national pyramid only (not --merit / all leagues)"
        )
        return 1
    row_breaks: tuple[int, int] | None = None
    if args.instagram_row_breaks is not None:
        parts = args.instagram_row_breaks.split(",")
        if (
            not args.instagram_3x3
            or len(parts) != 2
            or not all(p.strip().isdigit() for p in parts)
            or not (1 <= int(parts[0]) < PYRAMID_NUM_BANDS <= int(parts[1]))
        ):
            logger.error(
                "--instagram-row-breaks needs --instagram-3x3 and A,B with 1 <= A < 6 <= B "
                "(got %r)",
                args.instagram_row_breaks,
            )
            return 1
        row_breaks = (int(parts[0]), int(parts[1]))

    if args.pyramid_all_leagues_only:
        if args.womens or args.merit is not None:
            logger.error("--pyramid-all-leagues-only cannot be combined with --womens or --merit")
            return 1
        return _render_mens_standard_pyramid(season, args, cw, all_leagues=True)

    if args.merit is not None:
        if args.merit:
            comps = [args.merit]
        else:
            comps = discover_merit_competitions(season)
            if not comps:
                logger.warning(
                    "No merit competitions under data/rugby/league_data/%s/merit/; "
                    "skipping merit SVGs - pyramid_All_Leagues will use national tiers only.",
                    season,
                )
            else:
                logger.info(
                    "Rendering merit pyramids for %d competition(s): %s",
                    len(comps),
                    ", ".join(comps),
                )
        if (args.output is not None or args.png_output is not None) and len(comps) > 1:
            logger.error(
                "--output / --png-output cannot be combined with --merit covering "
                "multiple competitions; pass a single competition name instead."
            )
            return 1
        rc = 0
        for comp in comps:
            r = _render_one_merit_pyramid(season, comp, args, cw)
            if r != 0:
                rc = r
        if args.skip_all_leagues_regen:
            return rc
        rm = _render_mens_standard_pyramid(season, args, cw, all_leagues=True)
        if rm != 0:
            rc = rm
        return rc

    gender: Gender = "womens" if args.womens else "mens"
    svg_path: Path = args.output or _default_svg_path(season, gender)
    png_path: Path = args.png_output or _default_png_path(season, gender)

    logger.info("Loading league_data leagues for season %s (%s pyramid) …", season, gender)
    try:
        leagues = load_pyramid_leagues(season, gender=gender)
    except FileNotFoundError:
        logger.error("league_data/%s/ not found; skipping %s pyramid render", season, gender)
        return 0
    if gender == "womens":
        logger.info("Loaded %d women's pyramid leagues across tiers 1–6", len(leagues))
    else:
        logger.info("Loaded %d men's pyramid leagues across tiers 1–11", len(leagues))
    if not leagues:
        logger.warning("No %s pyramid leagues for %s; skipping render", gender, season)
        return 0

    leagues_by_tier: dict[int, list[LeagueData]] = {}
    for lg in leagues:
        leagues_by_tier.setdefault(lg.tier_num, []).append(lg)
    for t in sorted(leagues_by_tier):
        logger.debug("  Tier %d: %d league(s)", t, len(leagues_by_tier[t]))

    parent_overrides: StemParentOverrides | None = None
    womens_parent_overrides: StemParentOverrides | None = None
    stem_slot_strips: tuple[StemSlotStrip, ...] = ()

    if gender == "mens":
        if args.interactive_stem_orphans:
            seed: StemParentOverrides | None = None
            if not args.ignore_saved_stem_parent_overrides:
                merged_seed = stem_parent_overrides_load_merged(season, leagues_by_tier)
                seed = merged_seed if merged_seed else None
            parent_overrides = stem_interactive_parent_overrides(
                leagues_by_tier, season, seed_overrides=seed
            )
            saved = stem_parent_overrides_save(season, parent_overrides)
            if saved is not None:
                logger.info(
                    "Saved interactive parent overrides (%d entries) to %s",
                    len(parent_overrides),
                    saved,
                )
        elif not args.ignore_saved_stem_parent_overrides:
            base_ov = stem_parent_overrides_load(season) or {}
            parent_overrides = stem_parent_overrides_load_merged(season, leagues_by_tier)
            if parent_overrides:
                n_base = len(base_ov)
                n_extra = len(parent_overrides) - n_base
                logger.info(
                    "Loaded %d Counties stem parent override(s) (%d from %s%s)",
                    len(parent_overrides),
                    n_base,
                    stem_parent_overrides_store_path(season),
                    f"; +{n_extra} inferred from other seasons" if n_extra else "",
                )
                if n_extra > 0:
                    persisted = stem_parent_overrides_save(season, parent_overrides)
                    if persisted is not None:
                        logger.info(
                            "Persisted inferred Counties stem links to %s (+%d new, %d total).",
                            persisted,
                            n_extra,
                            len(parent_overrides),
                        )

        if not args.ignore_stem_slot_strips:
            stem_slot_strips = stem_slot_strips_load(season)

        if stem_slot_strips:
            logger.info(
                "Applying %d stem_slot_strip(s) from %s.",
                len(stem_slot_strips),
                stem_parent_overrides_store_path(season),
            )

        parent_overrides, _, _ = _maybe_interactive_resolve_missing_parents(
            args=args,
            season=season,
            gender="mens",
            leagues_by_tier=leagues_by_tier,
            parent_overrides=parent_overrides,
            already_interactive=args.interactive_stem_orphans,
        )
    else:
        if args.interactive_stem_orphans:
            seed_w: StemParentOverrides | None = None
            if not args.ignore_saved_stem_parent_overrides:
                base_w = womens_parent_overrides_load(season) or {}
                merged_w = womens_parent_overrides_merge_cross_season(
                    season, leagues_by_tier, base_w
                )
                seed_w = merged_w if merged_w else None
            womens_parent_overrides = womens_interactive_feeder_overrides(
                leagues_by_tier,
                seed_overrides=seed_w,
            )
            persisted = womens_parent_overrides_save(season, womens_parent_overrides)
            if persisted is not None:
                n_w = sum(
                    1 for (tb, _) in womens_parent_overrides if isinstance(tb, int) and 2 <= tb <= 4
                )
                logger.info(
                    "Saved women's feeder overrides (%d entries) to %s",
                    n_w,
                    persisted,
                )
        elif not args.ignore_saved_stem_parent_overrides:
            base_w = womens_parent_overrides_load(season) or {}
            womens_parent_overrides = womens_parent_overrides_merge_cross_season(
                season, leagues_by_tier, base_w
            )
            if womens_parent_overrides:
                n_base_w = len(base_w)
                n_extra_w = len(womens_parent_overrides) - n_base_w
                logger.info(
                    "Loaded %d women's feeder override(s) (%d from %s%s)",
                    len(womens_parent_overrides),
                    n_base_w,
                    stem_parent_overrides_store_path(season),
                    f"; +{n_extra_w} inferred from other seasons" if n_extra_w else "",
                )
                if n_extra_w > 0:
                    persisted_w = womens_parent_overrides_save(season, womens_parent_overrides)
                    if persisted_w is not None:
                        logger.info(
                            "Persisted inferred women's feeder links to %s (+%d new, %d total).",
                            persisted_w,
                            n_extra_w,
                            len(womens_parent_overrides),
                        )
        if args.ignore_stem_slot_strips:
            logger.info("--ignore-stem-slot-strips has no effect with --womens.")

        _, womens_parent_overrides, _ = _maybe_interactive_resolve_missing_parents(
            args=args,
            season=season,
            gender="womens",
            leagues_by_tier=leagues_by_tier,
            parent_overrides=parent_overrides,
            womens_parent_overrides=womens_parent_overrides,
            already_interactive=args.interactive_stem_orphans,
        )

    render_kwargs: dict[str, object] = {
        "gender": gender,
        "parent_overrides": parent_overrides,
        "womens_parent_overrides": womens_parent_overrides,
        "stem_slot_strips": stem_slot_strips,
        "transparent_white_crest_backgrounds": args.transparent_white_crest_backgrounds,
        "crest_transparency_workers": cw,
    }
    if args.instagram_3x3:
        render_kwargs["layout"] = (
            INSTAGRAM_3X3_LAYOUT
            if row_breaks is None
            else replace(
                INSTAGRAM_3X3_LAYOUT,
                grid_first_row_tiers=row_breaks[0],
                grid_second_row_last_tier=row_breaks[1],
            )
        )
    if args.instagram_grid:
        render_kwargs["instagram_grid"] = True
    use_labels_on_primary = (
        _uses_custom_pyramid_output_paths(args) and args.labels_under_valid_crests
    )
    svg = render_pyramid_svg(
        season,
        leagues,
        labels_under_valid_crests=use_labels_on_primary,
        labels_under_layout_height_scale=args.labels_under_layout_height_scale,
        **render_kwargs,
    )

    rc = _write_pyramid_svg_and_png(svg, svg_path, png_path, args)
    if rc != 0:
        return rc
    if not use_labels_on_primary:
        rc = _write_labelled_pyramid_sibling(
            season=season,
            leagues=leagues,
            base_svg_path=svg_path,
            base_png_path=png_path,
            args=args,
            render_kwargs=render_kwargs,
        )
        if rc != 0:
            return rc

    return 0


if __name__ == "__main__":
    sys.exit(main())
