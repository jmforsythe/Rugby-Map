"""Shared pieces for screenshotting generated Folium map pages in headless Chromium.

Used by ``rugby.og_images`` (per-map share images at deploy time) and
``rugby.analysis.readme_example_screenshot`` (README and default share images).
"""

from __future__ import annotations

import json

# WGS84 bounding box of the RFU's area: mainland England plus the Channel Islands,
# whose clubs play in the English leagues. (south, west, north, east)
ENGLAND_BOUNDS = (49.160, -5.720, 55.811, 1.774)  # Jersey, W Cornwall, Scottish border, Ness Point

# Hide everything except the map itself: header, legend, search, Leaflet controls.
CHROME_CSS = """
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

LIGHT_THEME_INIT_JS = """\
try { localStorage.setItem('rugbyMapTheme', 'light'); } catch (e) {}
document.documentElement.setAttribute('data-rugby-effective', 'light');\
"""

INVALIDATE_LEAFLET_JS = """() => {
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

TILES_READY_JS = """() => {
  const imgs = document.querySelectorAll('.leaflet-tile-pane img.leaflet-tile');
  if (imgs.length < 6) {
    return false;
  }
  return Array.from(imgs).every(
    (img) => img.complete && img.naturalWidth > 0
  );
}"""


def fit_bounds_js(bounds: tuple[float, float, float, float], padding_frac: float) -> str:
    """JS that fits the Leaflet map to *bounds* (south, west, north, east).

    *padding_frac* is the space left on each side as a fraction of the frame.
    The function returns the new zoom, or null when no Leaflet map was found.
    """
    south, west, north, east = bounds
    leaflet_bounds = json.dumps([[south, west], [north, east]])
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
      m.fitBounds({leaflet_bounds}, {{ padding: padding, animate: false }});
      return m.getZoom();
    }}
  }}
  return null;
}}"""


def clamp_clip_to_viewport(
    x: float, y: float, w: float, h: float, vw: int, vh: int
) -> dict[str, int]:
    """A Playwright screenshot clip of the given box, kept inside the viewport."""
    nx = max(0, min(x, vw - 1))
    ny = max(0, min(y, vh - 1))
    nw = max(1, min(w, vw - nx))
    nh = max(1, min(h, vh - ny))
    return {"x": int(nx), "y": int(ny), "width": int(round(nw)), "height": int(round(nh))}
