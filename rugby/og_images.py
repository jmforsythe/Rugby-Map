"""Per-map share images: screenshot each map page and point its OG tags at them.

Runs after ``rugby.maps --production`` for a season (in CI, at the end of
``scripts/ci/ci_rugby_season.sh``). For every map folder under
``dist/<season>/`` (one with ``index.html`` and ``search.json``) it writes:

- ``og.jpg`` (1200×630): the map's ``og:image`` / ``twitter:image`` for link cards
- ``og-portrait.jpg`` (1200×1500): the page's JSON-LD primary image, listed in the
  image sitemap by ``rugby.seo`` so Google Images has a portrait of each map

Each map is framed on its own teams, or on all of England and the Channel Islands
when its teams span the country. Pages whose capture fails keep the default
images. ``--cache-dir`` reuses images for maps whose teams and territories haven't
changed, keyed by a digest of ``search.json`` and ``territories*.json``.

Usage::

    python -m rugby.og_images --season 2026-2027 --cache-dir _og_image_cache
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import hashlib
import html
import importlib
import io
import json
import logging
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image

from core import setup_logging
from core.config import CURRENT_SEASON, DIST_DIR, REPO_ROOT
from rugby import BRAND
from rugby.map_capture import (
    CHROME_CSS,
    ENGLAND_BOUNDS,
    INVALIDATE_LEAFLET_JS,
    LIGHT_THEME_INIT_JS,
    TILES_READY_JS,
    clamp_clip_to_viewport,
    fit_bounds_js,
)
from rugby.seo import (
    MAP_OG_IMAGE_FILE,
    MAP_OG_PORTRAIT_FILE,
    OG_DEFAULT_IMAGE,
    OG_DEFAULT_IMAGE_ALT,
    OG_IMAGE_HEIGHT,
    OG_IMAGE_WIDTH,
    OG_PORTRAIT_IMAGE_HEIGHT,
    OG_PORTRAIT_IMAGE_WIDTH,
    absolute_url_for_dist_file,
)

logger = logging.getLogger(__name__)

# Bump when framing or capture settings change, so cached images are retaken.
CAPTURE_VERSION = "1"

_SEASON_PATTERN = re.compile(r"^\d{4}-\d{4}$")
_MAP_MARKER = 'class="folium-map'
_OG_TITLE_RE = re.compile(r'<meta property="og:title" content="([^"]*)"')
_PRIMARY_IMAGE_LD_RE = re.compile(
    r'<script type="application/ld\+json">(\{[^<]*"primaryImageOfPage"[^<]*\})</script>'
)

# Maps whose teams span at least this fraction of England's height or width get
# the whole-country frame, so national maps all look alike.
NATIONAL_SPAN_FRACTION = 0.5
# Smallest frame around a regional map's teams, in degrees (latitude, longitude),
# so a map with a handful of nearby clubs still shows some geography.
MIN_REGIONAL_SPAN = (0.6, 1.0)
REGIONAL_MARGIN_FRACTION = 0.12
FIT_PADDING = 0.03
JPEG_QUALITY = 85


@dataclass(frozen=True)
class Shot:
    """One image per map. Same viewport settings as the default-image presets in
    ``rugby.analysis.readme_example_screenshot``."""

    filename: str
    width: int
    height: int
    render_scale: float
    device_scale_factor: float


SHOTS = (
    Shot(MAP_OG_IMAGE_FILE, OG_IMAGE_WIDTH, OG_IMAGE_HEIGHT, 1.45, 1.0),
    Shot(MAP_OG_PORTRAIT_FILE, OG_PORTRAIT_IMAGE_WIDTH, OG_PORTRAIT_IMAGE_HEIGHT, 0.86, 1.5),
)

Bounds = tuple[float, float, float, float]  # south, west, north, east


# ---------------------------------------------------------------------------
# Discovery, framing, and caching
# ---------------------------------------------------------------------------


def discover_map_pages(dist_dir: Path, season: str) -> list[Path]:
    """Every map ``index.html`` under ``dist/<season>/`` that has a team index.

    Index pages such as the season landing page also ship a ``search.json``,
    so a page only counts when it contains a Folium map.
    """
    season_dir = dist_dir / season
    if not season_dir.is_dir():
        return []
    pages = []
    for p in season_dir.rglob("search.json"):
        page = p.parent / "index.html"
        if page.is_file() and _MAP_MARKER in page.read_text(encoding="utf-8", errors="ignore"):
            pages.append(page)
    return sorted(pages)


def team_bounds(search_json: Path) -> Bounds | None:
    """Bounding box of the teams in a map's ``search.json``, or None if it has none."""
    try:
        teams = json.loads(search_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    points = [
        (float(t["lat"]), float(t["lng"]))
        for t in teams
        if isinstance(t, dict) and t.get("lat") is not None and t.get("lng") is not None
    ]
    if not points:
        return None
    lats = [p[0] for p in points]
    lngs = [p[1] for p in points]
    return (min(lats), min(lngs), max(lats), max(lngs))


def frame_bounds(teams: Bounds | None) -> Bounds:
    """What to fit the map to: England for national maps, else the teams plus a margin."""
    if teams is None:
        return ENGLAND_BOUNDS
    south, west, north, east = teams
    e_south, e_west, e_north, e_east = ENGLAND_BOUNDS
    if north - south >= NATIONAL_SPAN_FRACTION * (
        e_north - e_south
    ) or east - west >= NATIONAL_SPAN_FRACTION * (e_east - e_west):
        return ENGLAND_BOUNDS

    def widen(lo: float, hi: float, min_span: float) -> tuple[float, float]:
        span = max(hi - lo, min_span)
        span *= 1 + 2 * REGIONAL_MARGIN_FRACTION
        mid = (lo + hi) / 2
        return mid - span / 2, mid + span / 2

    south, north = widen(south, north, MIN_REGIONAL_SPAN[0])
    west, east = widen(west, east, MIN_REGIONAL_SPAN[1])
    return (south, west, north, east)


def _territories_digest_bytes(path: Path) -> bytes:
    """Territory sidecar content without its top-level keys, which are Folium layer
    variable names (``feature_group_<random>``) that change on every map build."""
    raw = path.read_bytes()
    try:
        layers = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(layers, dict):
        return raw
    return "\n".join(sorted(json.dumps(v, sort_keys=True) for v in layers.values())).encode()


def content_digest(map_dir: Path) -> str:
    """Digest of what a map's image depends on: its teams and territory shading."""
    h = hashlib.sha256(f"og-images:{CAPTURE_VERSION}".encode())
    for path in sorted([map_dir / "search.json", *map_dir.glob("territories*.json")]):
        if path.is_file():
            h.update(path.name.encode())
            if path.name.startswith("territories"):
                h.update(_territories_digest_bytes(path))
            else:
                h.update(path.read_bytes())
    return h.hexdigest()


def _cache_slot(cache_dir: Path, dist_dir: Path, map_dir: Path) -> Path:
    return cache_dir / map_dir.relative_to(dist_dir)


def cache_is_current(cache_dir: Path, dist_dir: Path, map_dir: Path, digest: str) -> bool:
    """True when the cache holds every image for *map_dir*, taken from the same content."""
    slot = _cache_slot(cache_dir, dist_dir, map_dir)
    stamp = slot / "digest.txt"
    if not stamp.is_file() or stamp.read_text(encoding="utf-8").strip() != digest:
        return False
    return all((slot / shot.filename).is_file() for shot in SHOTS)


def restore_from_cache(cache_dir: Path, dist_dir: Path, map_dir: Path, digest: str) -> bool:
    """Copy cached images into *map_dir* when they were taken from the same content."""
    if not cache_is_current(cache_dir, dist_dir, map_dir, digest):
        return False
    slot = _cache_slot(cache_dir, dist_dir, map_dir)
    for shot in SHOTS:
        shutil.copy2(slot / shot.filename, map_dir / shot.filename)
    return True


def prune_cache(cache_dir: Path, dist_dir: Path, season: str, map_dirs: set[Path]) -> int:
    """Drop cached images for *season* maps that no longer exist; returns how many."""
    season_cache = cache_dir / season
    if not season_cache.is_dir():
        return 0
    removed = 0
    for stamp in list(season_cache.rglob("digest.txt")):
        slot = stamp.parent
        if dist_dir / slot.relative_to(cache_dir) not in map_dirs:
            shutil.rmtree(slot)
            removed += 1
    return removed


def save_to_cache(cache_dir: Path, dist_dir: Path, map_dir: Path, digest: str) -> None:
    slot = _cache_slot(cache_dir, dist_dir, map_dir)
    slot.mkdir(parents=True, exist_ok=True)
    for shot in SHOTS:
        shutil.copy2(map_dir / shot.filename, slot / shot.filename)
    (slot / "digest.txt").write_text(digest + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# HTML patching
# ---------------------------------------------------------------------------


def map_image_alt(og_title: str) -> str:
    """Alt text naming the map, from its ``og:title`` (e.g. ``Counties 1 | 2026-27 | …``)."""
    parts = [p for p in html.unescape(og_title).split(" | ") if p and p != BRAND]
    name = " ".join(parts) or "English rugby union"
    return f"Map of {name}: league territories shaded in colour and club crests at each ground"


def apply_map_og_images(page_html: str, page_url: str) -> str | None:
    """Point a map page's share tags at its own images in *page_url*'s folder.

    Returns the patched HTML, or None when the page doesn't carry the default
    share tags (e.g. a non-production build), in which case it's left alone.
    """
    head_end = page_html.find("</head>")
    if head_end < 0:
        return None
    head, rest = page_html[:head_end], page_html[head_end:]
    landscape_url = page_url + MAP_OG_IMAGE_FILE
    portrait_url = page_url + MAP_OG_PORTRAIT_FILE
    if f'content="{html.escape(landscape_url)}"' in head:
        return page_html
    default_image_attr = f'content="{html.escape(OG_DEFAULT_IMAGE)}"'
    if default_image_attr not in head:
        return None

    title_match = _OG_TITLE_RE.search(head)
    alt = map_image_alt(title_match.group(1) if title_match else "")

    head = head.replace(default_image_attr, f'content="{html.escape(landscape_url)}"')
    head = head.replace(
        '<meta property="og:image:type" content="image/png" />',
        '<meta property="og:image:type" content="image/jpeg" />',
    )
    head = head.replace(
        f'content="{html.escape(OG_DEFAULT_IMAGE_ALT)}"', f'content="{html.escape(alt)}"'
    )

    def _patch_ld(match: re.Match[str]) -> str:
        data = json.loads(match.group(1))
        data["primaryImageOfPage"]["url"] = portrait_url
        data["primaryImageOfPage"]["caption"] = alt
        payload = json.dumps(data, ensure_ascii=True)
        return f'<script type="application/ld+json">{payload}</script>'

    head = _PRIMARY_IMAGE_LD_RE.sub(_patch_ld, head)
    return head + rest


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


def _serve(directory: Path) -> tuple[ThreadingHTTPServer, str]:
    """Serve *directory* on localhost: production maps load root-absolute ``/shared/``."""
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


async def _capture_shot(browser, url: str, bounds: Bounds, shot: Shot, dest: Path) -> None:
    vw = round(shot.width * shot.render_scale)
    vh = round(shot.height * shot.render_scale)
    ctx = await browser.new_context(
        viewport={"width": vw, "height": vh}, device_scale_factor=shot.device_scale_factor
    )
    try:
        page = await ctx.new_page()
        await page.add_init_script(LIGHT_THEME_INIT_JS)
        await page.goto(url, wait_until="domcontentloaded", timeout=120_000)
        await page.add_style_tag(content=CHROME_CSS)
        await page.wait_for_function(TILES_READY_JS, timeout=90_000)
        await page.wait_for_timeout(2000)
        await page.evaluate(INVALIDATE_LEAFLET_JS)
        if await page.evaluate(fit_bounds_js(bounds, FIT_PADDING)) is None:
            raise RuntimeError("no Leaflet map on page")
        await page.wait_for_timeout(500)
        await page.wait_for_function(TILES_READY_JS, timeout=90_000)
        await page.wait_for_timeout(2000)
        box = await page.locator(".folium-map").first.bounding_box()
        if box is None:
            raise RuntimeError(".folium-map has no bounding box")
        clip = clamp_clip_to_viewport(box["x"], box["y"], box["width"], box["height"], vw, vh)
        # All Leagues and national maps can be slow to paint; Playwright defaults to 30s.
        png = await page.screenshot(clip=clip, timeout=120_000)
    finally:
        await ctx.close()

    with Image.open(io.BytesIO(png)) as im:
        im.convert("RGB").resize((shot.width, shot.height), Image.Resampling.LANCZOS).save(
            dest, format="JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True
        )


async def _capture_all(
    jobs: list[tuple[Path, str, Bounds]],
    workers: int,
    *,
    cache_dir: Path | None = None,
    dist_dir: Path | None = None,
    digests: dict[Path, str] | None = None,
) -> set[Path]:
    """Capture every shot for each ``(map_dir, url, bounds)``; returns the dirs that failed."""
    pw_async = importlib.import_module("playwright.async_api")
    failed: set[Path] = set()
    sem = asyncio.Semaphore(workers)

    async with pw_async.async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)

        async def run(map_dir: Path, url: str, bounds: Bounds) -> None:
            async with sem:
                logger.info("Capturing %s", map_dir)
                try:
                    for shot in SHOTS:
                        await _capture_shot(browser, url, bounds, shot, map_dir / shot.filename)
                except Exception as exc:  # noqa: BLE001 - one bad map must not stop the rest
                    logger.warning("Capture failed for %s: %s", map_dir, exc)
                    failed.add(map_dir)
                    for shot in SHOTS:
                        (map_dir / shot.filename).unlink(missing_ok=True)
                    return
                if cache_dir is not None and dist_dir is not None and digests is not None:
                    save_to_cache(cache_dir, dist_dir, map_dir, digests[map_dir])

        await asyncio.gather(*(run(*job) for job in jobs))
        await browser.close()
    return failed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _validate_season(value: str) -> str:
    if not _SEASON_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError(f"season must match YYYY-YYYY, got {value!r}")
    return value


def _repo_dir(value: str) -> Path:
    """A directory inside the repo (keeps CLI-supplied paths from escaping it)."""
    path = (REPO_ROOT / value).resolve()
    if not path.is_relative_to(REPO_ROOT.resolve()):
        raise argparse.ArgumentTypeError(f"{value!r} must be inside the repository")
    return path


def count_pending(season: str, *, dist_dir: Path = DIST_DIR, cache_dir: Path | None = None) -> int:
    """How many of *season*'s maps would need a fresh capture (no matching cached images)."""
    return sum(
        1
        for index in discover_map_pages(dist_dir, season)
        if cache_dir is None
        or not cache_is_current(cache_dir, dist_dir, index.parent, content_digest(index.parent))
    )


def generate_og_images(
    season: str, *, dist_dir: Path = DIST_DIR, cache_dir: Path | None = None, workers: int = 3
) -> tuple[int, int, int]:
    """Capture (or restore) and apply images for *season*. Returns (cached, captured, failed)."""
    pages = discover_map_pages(dist_dir, season)
    logger.info("%d map pages under %s/%s", len(pages), dist_dir.name, season)

    ready: list[Path] = []
    jobs: list[tuple[Path, str, Bounds]] = []
    digests: dict[Path, str] = {}
    server, base_url = _serve(dist_dir)
    try:
        for index in pages:
            map_dir = index.parent
            digests[map_dir] = content_digest(map_dir)
            if cache_dir and restore_from_cache(cache_dir, dist_dir, map_dir, digests[map_dir]):
                ready.append(map_dir)
                continue
            rel = map_dir.relative_to(dist_dir).as_posix()
            bounds = frame_bounds(team_bounds(map_dir / "search.json"))
            jobs.append((map_dir, f"{base_url}/{rel}/", bounds))

        cached = len(ready)
        logger.info("%d restored from cache, %d to capture", cached, len(jobs))
        failed = (
            asyncio.run(
                _capture_all(
                    jobs,
                    workers,
                    cache_dir=cache_dir,
                    dist_dir=dist_dir,
                    digests=digests,
                )
            )
            if jobs
            else set()
        )
    finally:
        server.shutdown()

    for map_dir, _url, _bounds in jobs:
        if map_dir in failed:
            continue
        ready.append(map_dir)
        if cache_dir:
            save_to_cache(cache_dir, dist_dir, map_dir, digests[map_dir])
    if cache_dir:
        prune_cache(cache_dir, dist_dir, season, {index.parent for index in pages})

    patched = 0
    for map_dir in ready:
        index = map_dir / "index.html"
        page_url = absolute_url_for_dist_file(dist_dir, index)
        new_html = apply_map_og_images(index.read_text(encoding="utf-8"), page_url)
        if new_html is None:
            logger.warning("No default share tags in %s; left unpatched", index)
            continue
        index.write_text(new_html, encoding="utf-8")
        patched += 1
    logger.info("Pointed %d map pages at their own share images", patched)
    return cached, len(jobs) - len(failed), len(failed)


def main() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--season", type=_validate_season, default=CURRENT_SEASON)
    parser.add_argument(
        "--cache-dir",
        type=_repo_dir,
        default=None,
        help="Directory (inside the repo) to reuse images from between runs.",
    )
    parser.add_argument("--workers", type=int, default=3, help="Maps captured at once.")
    parser.add_argument(
        "--count-pending",
        action="store_true",
        help="Print how many maps need a fresh capture and exit without changing anything.",
    )
    opts = parser.parse_args()
    if not 1 <= opts.workers <= 8:
        parser.error("--workers must be between 1 and 8")

    pending = count_pending(opts.season, cache_dir=opts.cache_dir)
    if opts.count_pending:
        print(pending)
        return 0

    if pending:
        try:
            importlib.import_module("playwright.async_api")
        except ImportError:
            logger.error("Install Playwright and run: python -m playwright install chromium")
            return 2

    start = time.monotonic()
    cached, captured, failed = generate_og_images(
        opts.season, cache_dir=opts.cache_dir, workers=opts.workers
    )
    logger.info(
        "Map share images for %s: %d cached, %d captured, %d failed (kept defaults) in %.0fs",
        opts.season,
        cached,
        captured,
        failed,
        time.monotonic() - start,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
