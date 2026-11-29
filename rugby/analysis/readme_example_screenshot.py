"""Capture a generated map page as a still image of England and the Channel Islands.

Produces the README ``example.png`` and the site's default share images:

- ``--preset readme``: ``example.png`` (709×901, portrait)
- ``--preset og``: ``og-default.png`` (1200×630, landscape) for social link cards
- ``--preset og-portrait``: ``og-default-portrait.png`` (1200×1500) for Google Images

Pipeline:

1. Open the map in headless Chromium at ``--render-scale`` × the output size.
2. Hide the header, legend, search box, and Leaflet controls.
3. Fit the view to the bounding box of England and the Channel Islands (Jersey to
   the Scottish border) with ``--fit-padding`` on every side, so nothing is cropped.
4. Screenshot ``.folium-map`` and downscale with Pillow to ``--width`` × ``--height``.

Production builds load assets from root-absolute ``/shared/`` paths, which do not
resolve over ``file://``. For those, serve ``dist/`` and pass ``--url``::

    python -m http.server 8765 --directory dist
    python -m rugby.analysis.readme_example_screenshot --preset og \\
        --url http://127.0.0.1:8765/2026-2027/Counties_1/

Requires::

    pip install -r requirements.txt
    pip install playwright Pillow
    python -m playwright install chromium
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import logging
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image

from core import setup_logging
from core.config import CURRENT_SEASON, REPO_ROOT

logger = logging.getLogger(__name__)

_SEASON_PATTERN = re.compile(r"^[12]\d{3}-[12]\d{3}$")
_SAFE_HTML_PATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(/index)?\.html$")


@dataclass(frozen=True)
class Preset:
    width: int
    height: int
    output: str
    # Viewport = output size × render_scale; a smaller viewport makes crests larger
    # relative to England. device_scale_factor makes up the resolution.
    render_scale: float = 1.45
    device_scale_factor: float = 1.0


PRESETS = {
    "readme": Preset(709, 901, "example.png"),
    "og": Preset(1200, 630, "og-default.png"),
    "og-portrait": Preset(
        1200, 1500, "og-default-portrait.png", render_scale=0.86, device_scale_factor=1.5
    ),
}

DEFAULT_FIT_PADDING = 0.03

# WGS84 bounding box of the RFU's area: mainland England plus the Channel Islands,
# whose clubs play in the English leagues.
_ENG_MAINLAND_SOUTH = 49.160  # South coast of Jersey
_ENG_MAINLAND_NORTH = 55.811  # Scottish border (N mainland)
_ENG_MAINLAND_WEST = -5.720  # W Cornwall
_ENG_MAINLAND_EAST = 1.774  # NE coast (e.g. Ness Point area)

_CHROME_CSS = """
#mapHeader,
.map-header,
.rugby-theme-float {
  display: none !important;
  visibility: hidden !important;
}
.map-legend {
  display: none !important;
  visibility: hidden !important;
}
.leaflet-control-container,
.rugby-search-control,
.rugby-zoom-stepper {
  display: none !important;
}
.leaflet-top.leaflet-left,
.leaflet-top.leaflet-right {
  top: 0 !important;
}
.leaflet-bottom.leaflet-left,
.leaflet-bottom.leaflet-right {
  bottom: 0 !important;
}
"""

_INVALIDATE_LEAFLET_JS = """() => {
  for (const k of Object.keys(window)) {
    if (!k.startsWith("map_")) {
      continue;
    }
    const v = window[k];
    if (v && typeof v.invalidateSize === "function" &&
        typeof v.getCenter === "function") {
      v.invalidateSize({ animate: false });
      break;
    }
  }
}"""

_TILES_READY_JS = """() => {
  const imgs = document.querySelectorAll('.leaflet-tile-pane img.leaflet-tile');
  if (imgs.length < 6) {
    return false;
  }
  return Array.from(imgs).every(
    (img) => img.complete && img.naturalWidth > 0
  );
}"""


def _fit_england_js(padding_frac: float) -> str:
    """Fit the Leaflet map to mainland England; returns the new zoom (or null)."""
    bounds = json.dumps(
        [[_ENG_MAINLAND_SOUTH, _ENG_MAINLAND_WEST], [_ENG_MAINLAND_NORTH, _ENG_MAINLAND_EAST]]
    )
    pad = json.dumps(float(padding_frac))
    return f"""() => {{
  for (const k of Object.keys(window)) {{
    if (!k.startsWith("map_")) {{
      continue;
    }}
    const m = window[k];
    if (m && typeof m.fitBounds === "function" && typeof m.getSize === "function") {{
      m.options.zoomSnap = 0;
      const size = m.getSize();
      const padding = [size.x * {pad}, size.y * {pad}];
      m.fitBounds({bounds}, {{ padding: padding, animate: false }});
      return m.getZoom();
    }}
  }}
  return null;
}}"""


def _validate_season(value: str) -> str:
    if not _SEASON_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError(f"season must match YYYY-YYYY, got {value!r}")
    return value


def _validate_map_file(value: str) -> str:
    if not _SAFE_HTML_PATH.fullmatch(value):
        raise argparse.ArgumentTypeError(f"disallowed map filename {value!r}")
    return value


def _validate_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise argparse.ArgumentTypeError(f"--url must be an http(s) URL, got {value!r}")
    return value


def _clamp_clip_viewport(
    x: float, y: float, w: float, h: float, vw: int, vh: int
) -> dict[str, int]:
    nx = max(0, min(x, vw - 1))
    ny = max(0, min(y, vh - 1))
    nw = max(1, min(w, vw - nx))
    nh = max(1, min(h, vh - ny))
    return {"x": int(nx), "y": int(ny), "width": int(round(nw)), "height": int(round(nh))}


def main() -> int:
    setup_logging()

    parser = argparse.ArgumentParser(
        description="Screenshot a rugby map page (default Counties 1) as a still of England.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--preset", choices=sorted(PRESETS), default="readme")
    parser.add_argument("--season", type=_validate_season, default=CURRENT_SEASON)
    parser.add_argument(
        "--map-file",
        type=_validate_map_file,
        default="Counties_1/index.html",
        help="Map HTML under dist/<season>/ (ignored with --url).",
    )
    parser.add_argument(
        "--url", type=_validate_url, default=None, help="Capture this URL instead of a file."
    )
    parser.add_argument("--output", type=str, default=None, help="Default: the preset's file.")
    parser.add_argument(
        "--repo-root",
        type=lambda s: Path(s).expanduser().resolve(strict=False),
        default=None,
    )
    parser.add_argument("--width", type=int, default=None, help="Default: the preset's width.")
    parser.add_argument("--height", type=int, default=None, help="Default: the preset's height.")
    parser.add_argument(
        "--render-scale",
        type=float,
        default=None,
        help="Browser viewport as a multiple of the output size; larger shrinks crests.",
    )
    parser.add_argument(
        "--device-scale-factor",
        type=float,
        default=None,
        metavar="N",
        help=(
            "Chromium device pixel ratio. At 2 on large viewports, headless Chromium "
            "can skip painting the basemap and territory canvas."
        ),
    )
    parser.add_argument(
        "--fit-padding",
        type=float,
        default=DEFAULT_FIT_PADDING,
        metavar="FRAC",
        help="Space around England on each side, as a fraction of the frame.",
    )
    parser.add_argument("--settle-ms", type=int, default=2800)
    parser.add_argument("--fit-settle-ms", type=int, default=4000)
    parser.add_argument("--dry-run", action="store_true")
    opts = parser.parse_args()

    preset = PRESETS[opts.preset]
    width = opts.width or preset.width
    height = opts.height or preset.height
    repo_root = Path(opts.repo_root or REPO_ROOT).resolve(strict=False)

    if opts.url:
        url = opts.url
    else:
        html_path = (repo_root / "dist" / opts.season / opts.map_file).resolve(strict=False)
        if not html_path.is_file():
            logger.error("Missing HTML: %s (build maps first)", html_path)
            return 1
        url = html_path.as_uri()

    dest = (
        Path(opts.output).expanduser().resolve(strict=False)
        if opts.output
        else repo_root / preset.output
    )

    render_scale = opts.render_scale or preset.render_scale
    dpf = opts.device_scale_factor or preset.device_scale_factor
    if render_scale <= 0 or dpf <= 0:
        logger.error("--render-scale and --device-scale-factor must be positive")
        return 1
    if not 0.0 <= opts.fit_padding <= 0.3:
        logger.error("--fit-padding must be between 0 and 0.3")
        return 1
    vw = max(480, int(round(width * render_scale)))
    vh = max(480, int(round(height * render_scale)))

    logger.info(
        "Screenshot %s -> viewport %dx%d dpr=%s padding=%.3f -> %s (%dx%d)",
        url,
        vw,
        vh,
        dpf,
        opts.fit_padding,
        dest.name,
        width,
        height,
    )
    if opts.dry_run:
        return 0

    try:
        _pw_sync = importlib.import_module("playwright.sync_api")
    except ImportError:
        logger.error("Install Playwright and run: python -m playwright install chromium")
        return 2

    playwright_timeout = _pw_sync.TimeoutError
    sync_playwright = _pw_sync.sync_playwright

    init_js = """\
try { localStorage.setItem('rugbyMapTheme', 'light'); } catch (e) {}
document.documentElement.setAttribute('data-rugby-effective', 'light');\
"""

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": vw, "height": vh}, device_scale_factor=dpf)
            page = ctx.new_page()
            page.add_init_script(init_js)

            page.goto(url, wait_until="domcontentloaded", timeout=180_000)
            page.add_style_tag(content=_CHROME_CSS)

            try:
                page.wait_for_function(_TILES_READY_JS, timeout=120_000)
            except playwright_timeout:
                logger.warning("Tile wait timed out; continuing")
            if opts.settle_ms > 0:
                page.wait_for_timeout(opts.settle_ms)

            page.evaluate(_INVALIDATE_LEAFLET_JS)
            page.wait_for_timeout(400)

            zoom = page.evaluate(_fit_england_js(opts.fit_padding))
            if zoom is None:
                logger.warning("Could not find the Leaflet map; keeping its default view")
            else:
                logger.info("Fitted England at zoom %.3f", zoom)
            page.wait_for_timeout(500)
            try:
                page.wait_for_function(_TILES_READY_JS, timeout=120_000)
            except playwright_timeout:
                logger.warning("Post-fit tile wait timed out; continuing")
            if opts.fit_settle_ms > 0:
                page.wait_for_timeout(opts.fit_settle_ms)

            map_el = page.locator(".folium-map").first
            map_el.wait_for(state="visible", timeout=60_000)
            box = map_el.bounding_box()
            if box is None:
                logger.error(".folium-map bounding box missing")
                return 3

            clip = _clamp_clip_viewport(box["x"], box["y"], box["width"], box["height"], vw, vh)
            dest.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(tmp_path), clip=clip)
            browser.close()

        with Image.open(tmp_path) as im:
            im.convert("RGB").resize((width, height), Image.Resampling.LANCZOS).save(
                dest, format="PNG", optimize=True
            )

    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()

    logger.info("Wrote %s", dest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
