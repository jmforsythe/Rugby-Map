"""Generate SEO files: sitemap.xml and robots.txt for the rugby maps site."""

from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import date
from html import escape
from pathlib import Path
from urllib.parse import quote

from core.config import DIST_DIR, REPO_ROOT, set_config
from core.slugs import FEATURE_FIXTURES, LEGACY_FEATURE_MATCH_DAY
from rugby import BRAND

BASE_URL = "https://rugbyunionmap.uk"

# Encode each path segment for URLs; keep apostrophe literal for legacy team pages.
_PATH_SEGMENT_SAFE = "'"


def encode_url_path(site_path: str) -> str:
    """Return a pathname (leading ``/``) with per-segment quoting for ``<loc>``/canonical."""
    if not site_path or site_path == "/":
        return "/"
    trailing_slash = site_path.endswith("/")
    parts = [p for p in site_path.strip("/").split("/") if p]
    encoded = "/" + "/".join(quote(p, safe=_PATH_SEGMENT_SAFE) for p in parts)
    return encoded + "/" if trailing_slash else encoded


def absolute_url(site_path: str) -> str:
    """``BASE_URL`` + encoded pathname (``/`` for site root)."""
    if site_path in ("", "/"):
        return f"{BASE_URL}/"
    return f"{BASE_URL}{encode_url_path(site_path)}"


def absolute_url_for_dist_file(dist_dir: Path, html_file: Path) -> str:
    """Public URL for a file under *dist_dir* (``index.html`` → directory URL)."""
    rel = html_file.relative_to(dist_dir)
    if rel.name == "index.html":
        parent = rel.parent.as_posix()
        site_path = "/" if parent == "." else f"/{parent}/"
    else:
        site_path = f"/{rel.as_posix()}"
    return absolute_url(site_path)


# Share image deployed at site root (copied from the repo root in main()).
# Link cards on Facebook, LinkedIn, Slack and X crop to roughly 1.91:1, and
# Google Discover needs images at least 1200px wide.
OG_SHARE_IMAGE_FILE = "og-default.png"
OG_IMAGE_WIDTH = 1200
OG_IMAGE_HEIGHT = 630
OG_DEFAULT_IMAGE = f"{BASE_URL}/{OG_SHARE_IMAGE_FILE}"
OG_DEFAULT_IMAGE_ALT = (
    "Map of England with rugby union league territories shaded in colour "
    "and club crests at each ground"
)
OG_LOCALE = "en_GB"

# England is taller than it is wide, so Google Images gets a portrait version
# through structured data and the image sitemap; og:image stays landscape.
OG_PORTRAIT_IMAGE_FILE = "og-default-portrait.png"
OG_PORTRAIT_IMAGE_WIDTH = 1200
OG_PORTRAIT_IMAGE_HEIGHT = 1500
OG_PORTRAIT_IMAGE = f"{BASE_URL}/{OG_PORTRAIT_IMAGE_FILE}"

# Per-map captures written beside a map's index.html by rugby.og_images, at the
# same sizes as the defaults above.
MAP_OG_IMAGE_FILE = "og.jpg"
MAP_OG_PORTRAIT_FILE = "og-portrait.jpg"


def primary_image_json_ld(
    image_url: str = OG_PORTRAIT_IMAGE, *, image_alt: str = OG_DEFAULT_IMAGE_ALT
) -> str:
    """JSON-LD WebPage naming *image_url* (unescaped) as the page's primary image."""
    data = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "primaryImageOfPage": {
            "@type": "ImageObject",
            "url": image_url,
            "width": OG_PORTRAIT_IMAGE_WIDTH,
            "height": OG_PORTRAIT_IMAGE_HEIGHT,
            "caption": image_alt,
        },
    }
    return json.dumps(data, ensure_ascii=True)


def og_image_meta_html(
    escaped_image_url: str, *, indent: str = "", image_alt: str = OG_DEFAULT_IMAGE_ALT
) -> str:
    """Open Graph / Twitter image tags plus the site-wide share tags every page needs.

    *escaped_image_url* must be HTML-escaped; *image_alt* is escaped here. Also
    emits the portrait primary image as JSON-LD for Google.
    """
    pad = indent
    alt = escape(image_alt)
    return (
        f'{pad}<meta property="og:site_name" content="{escape(BRAND)}" />\n'
        f'{pad}<meta property="og:locale" content="{OG_LOCALE}" />\n'
        f'{pad}<meta property="og:image" content="{escaped_image_url}" />\n'
        f'{pad}<meta property="og:image:type" content="image/png" />\n'
        f'{pad}<meta property="og:image:width" content="{OG_IMAGE_WIDTH}" />\n'
        f'{pad}<meta property="og:image:height" content="{OG_IMAGE_HEIGHT}" />\n'
        f'{pad}<meta property="og:image:alt" content="{alt}" />\n'
        f'{pad}<meta name="twitter:image" content="{escaped_image_url}" />\n'
        f'{pad}<meta name="twitter:image:alt" content="{alt}" />\n'
        f'{pad}<meta name="robots" content="max-image-preview:large" />\n'
        f'{pad}<script type="application/ld+json">'
        f"{primary_image_json_ld(image_alt=image_alt)}</script>"
    )


def breadcrumb_list_json_ld(items: list[tuple[str, str]]) -> str:
    """JSON-LD BreadcrumbList. *items* are (name, absolute_url) root-to-leaf."""
    data = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": i + 1,
                "name": name,
                "item": url,
            }
            for i, (name, url) in enumerate(items)
        ],
    }
    return json.dumps(data, ensure_ascii=True)


def breadcrumb_ld_script(items: list[tuple[str, str]], *, indent: str = "    ") -> str:
    """A single <script type=\"application/ld+json\"> block for BreadcrumbList."""
    return f'{indent}<script type="application/ld+json">{breadcrumb_list_json_ld(items)}</script>'


def copy_share_image(dist_dir: Path) -> None:
    """Copy the repo share images to dist so OG URLs stay on-site."""
    for name in (OG_SHARE_IMAGE_FILE, OG_PORTRAIT_IMAGE_FILE):
        src = REPO_ROOT / name
        if src.is_file():
            shutil.copy2(src, dist_dir / name)


FIXTURE_DATA_DIR = REPO_ROOT / "data" / "rugby" / "fixture_data"

# Set on team pages' <html> tag so the sitemap can date them without reloading
# every season's league data.
LATEST_SEASON_ATTR = "data-latest-season"
_LATEST_SEASON_ATTR_RE = re.compile(rf'{LATEST_SEASON_ATTR}="(\d{{4}}-\d{{4}})"')
_SEASON_PATH_RE = re.compile(r"^/(\d{4}-\d{4})/")

# Site-wide pages rebuilt from the current season's data.
_CURRENT_SEASON_PATHS = frozenset(
    {"/", "/teams/", "/stats/", "/custom-map/", "/constituent-bodies/"}
)


def season_scrape_dates(fixture_dir: Path | None = None) -> dict[str, str]:
    """Season slug -> ``YYYY-MM-DD`` of its last fixture scrape (``last_updated.txt``).

    Every deploy rebuilds all of dist/, so file mtimes are always the build date
    and would claim every URL changed. The committed scrape timestamps are stable
    for closed seasons and advance with the weekly fixtures cron for the live one.
    """
    root = fixture_dir or FIXTURE_DATA_DIR
    dates: dict[str, str] = {}
    for ts_path in root.glob("*/last_updated.txt"):
        if not _SEASON_DIR_NAME.fullmatch(ts_path.parent.name):
            continue
        try:
            day = date.fromisoformat(ts_path.read_text(encoding="utf-8").strip()[:10])
        except (OSError, ValueError):
            continue
        dates[ts_path.parent.name] = day.isoformat()
    return dates


def _page_season(site_path: str, html_file: Path, latest_season: str) -> str:
    """Season whose data a page is built from; ``""`` when unknown."""
    m = _SEASON_PATH_RE.match(site_path)
    if m:
        return m.group(1)
    if site_path in _CURRENT_SEASON_PATHS:
        return latest_season
    if site_path.startswith("/teams/"):
        try:
            head = html_file.read_text(encoding="utf-8", errors="replace")[:800]
        except OSError:
            return ""
        m = _LATEST_SEASON_ATTR_RE.search(head)
        return m.group(1) if m else ""
    return ""


# Path on site (pathname + query is empty): "/2025-2026/", "/teams/foo.html".
# Relative sitemap hints only; crawlers mostly use these weakly versus internal links.
_SEASON_ROOT_INDEX = re.compile(r"^/\d{4}-\d{4}/$")
_FIXTURES_INDEX = re.compile(rf"^/\d{{4}}-\d{{4}}/{FEATURE_FIXTURES}/$")
_LEGACY_MATCH_DAY_INDEX = re.compile(rf"^/\d{{4}}-\d{{4}}/{LEGACY_FEATURE_MATCH_DAY}/$")
_SEASON_DIR_NAME = re.compile(r"^\d{4}-\d{4}$")
_SITEMAP_SKIP_HTML = frozenset({"404.html"})


def _is_redirect_stub(html_file: Path) -> bool:
    """True when *html_file* is a generated legacy redirect (marked in HTML)."""
    try:
        head = html_file.read_text(encoding="utf-8", errors="replace")[:800]
    except OSError:
        return False
    return 'data-rugby-redirect="1"' in head


def _discover_latest_season(dist_dir: Path) -> str:
    """Highest ``YYYY-YYYY`` season slug under *dist_dir*; ``""`` if none."""
    seasons = [
        item.name
        for item in dist_dir.iterdir()
        if item.is_dir() and _SEASON_DIR_NAME.fullmatch(item.name)
    ]
    return sorted(seasons, reverse=True)[0] if seasons else ""


def _priority_for_site_path(site_path: str, *, latest_season: str = "") -> float:
    """Higher = more prominent in ``<priority>`` (relative inside this domain only).

    When *latest_season* is supplied (e.g. ``"2025-2026"``), its hub index and
    match-day page get a small bump above older seasons so crawlers can pick up
    the current year's content as the canonical entry point.
    """
    if site_path == "/":
        return 1.0
    if latest_season and site_path in (
        f"/{latest_season}/",
        f"/{latest_season}/{FEATURE_FIXTURES}/",
    ):
        return 0.9
    if site_path in ("/teams/", "/custom-map/", "/constituent-bodies/", "/stats/"):
        return 0.85
    if (
        _SEASON_ROOT_INDEX.fullmatch(site_path)
        or _FIXTURES_INDEX.fullmatch(site_path)
        or _LEGACY_MATCH_DAY_INDEX.fullmatch(site_path)
    ):
        return 0.85
    return 0.5


def _skip_sitemap_html(dist_dir: Path, html_file: Path, rel_path: Path) -> bool:
    """True when *html_file* should not appear in the sitemap."""
    if rel_path.name in _SITEMAP_SKIP_HTML:
        return True
    if rel_path.parts and rel_path.parts[0] == "football":
        return True
    if _is_redirect_stub(html_file):
        return True
    # Dev flat tier/team pages when a production directory URL exists for the same page.
    if rel_path.suffix == ".html" and rel_path.name != "index.html":
        parts = rel_path.parts
        if len(parts) == 2 and _SEASON_DIR_NAME.fullmatch(parts[0]):
            tier_dir_index = dist_dir / parts[0] / rel_path.stem / "index.html"
            if tier_dir_index.is_file():
                return True
        if len(parts) == 2 and parts[0] == "teams":
            team_dir_index = dist_dir / "teams" / rel_path.stem / "index.html"
            if team_dir_index.is_file():
                return True
    return False


# Child sitemaps listed from the sitemap.xml index. Search Console reports
# indexing per submitted sitemap, so each section's coverage shows separately.
SITEMAP_SECTIONS = ("current", "teams", "recent-seasons", "archive-seasons")
RECENT_SEASON_COUNT = 5


def _sitemap_section(site_path: str, latest_season: str, recent_seasons: frozenset[str]) -> str:
    """Which child sitemap *site_path* belongs to (see :data:`SITEMAP_SECTIONS`)."""
    if site_path.startswith("/teams/") and site_path != "/teams/":
        return "teams"
    m = _SEASON_PATH_RE.match(site_path)
    if not m or m.group(1) == latest_season:
        return "current"
    return "recent-seasons" if m.group(1) in recent_seasons else "archive-seasons"


SitemapRow = tuple[float, str, str, str, tuple[str, ...]]


def _page_images(dist_dir: Path, html_file: Path, loc: str) -> tuple[str, ...]:
    """Image-sitemap URLs for a page: site-wide entries plus a map's own portrait."""
    images = SITEMAP_IMAGES.get(loc, ())
    portrait = html_file.parent / MAP_OG_PORTRAIT_FILE
    if html_file.name == "index.html" and portrait.is_file():
        rel = portrait.relative_to(dist_dir).as_posix()
        images += (absolute_url(f"/{rel}"),)
    return images


def _sitemap_rows(dist_dir: Path, season_dates: dict[str, str] | None) -> list[SitemapRow]:
    """``(priority, loc, lastmod, section, images)`` per sitemap URL, highest priority first."""
    url_parts: list[SitemapRow] = []
    latest_season = _discover_latest_season(dist_dir)
    if season_dates is None:
        season_dates = season_scrape_dates()
    seasons = sorted(
        (d.name for d in dist_dir.iterdir() if d.is_dir() and _SEASON_DIR_NAME.fullmatch(d.name)),
        reverse=True,
    )
    recent_seasons = frozenset([s for s in seasons if s != latest_season][:RECENT_SEASON_COUNT])

    for html_file in sorted(dist_dir.rglob("*.html")):
        try:
            rel_path = html_file.relative_to(dist_dir)
        except ValueError:
            continue

        if _skip_sitemap_html(dist_dir, html_file, rel_path):
            continue

        loc = absolute_url_for_dist_file(dist_dir, html_file)
        if rel_path.name == "index.html":
            parent = rel_path.parent.as_posix()
            site_path = "/" if parent == "." else f"/{parent}/"
        else:
            site_path = f"/{rel_path.as_posix()}"
        url_path = encode_url_path(site_path)
        prio = _priority_for_site_path(url_path, latest_season=latest_season)
        lm = season_dates.get(_page_season(site_path, html_file, latest_season), "")
        section = _sitemap_section(site_path, latest_season, recent_seasons)
        images = _page_images(dist_dir, html_file, loc)
        url_parts.append((prio, loc, lm, section, images))

    url_parts.sort(key=lambda row: (-row[0], row[1]))
    return url_parts


# Image-sitemap entries by page URL. Map pages draw everything in JavaScript, so
# Google Images only finds pictures of them listed here. The shared portrait sits
# on the home page alone: listing one image under every URL just gets deduplicated.
# Maps with their own captured portrait (rugby.og_images) list that instead.
SITEMAP_IMAGES: dict[str, tuple[str, ...]] = {f"{BASE_URL}/": (OG_PORTRAIT_IMAGE,)}


def _urlset_xml(rows: list[SitemapRow]) -> str:
    url_lines = []
    for prio, loc, lm, _section, images in rows:
        prio_s = f"{prio:.10g}"
        chunk = f"  <url><loc>{loc}</loc><priority>{prio_s}</priority>"
        if lm:
            chunk += f"<lastmod>{lm}</lastmod>"
        for image_url in images:
            chunk += f"<image:image><image:loc>{escape(image_url)}</image:loc></image:image>"
        chunk += "</url>"
        url_lines.append(chunk)

    xml_entries = "\n".join(url_lines)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">\n'
        f"{xml_entries}\n"
        "</urlset>\n"
    )


def generate_sitemap(dist_dir: Path, season_dates: dict[str, str] | None = None) -> str:
    """Walk dist/ HTML and produce a single urlset of every sitemap URL.

    Emits trailing-slash URLs for ``index.html`` (directory canonical form) and
    full paths for every other ``*.html`` (tier maps, team pages, etc.).

    ``<priority>`` reflects hub vs leaf tiers; the latest season's hub gets a
    small boost above older seasons. Entries are sorted with higher priority
    first then by URL.

    ``<lastmod>`` is the fixture scrape date of the season a page is built from
    (*season_dates*, default :func:`season_scrape_dates`), and is omitted when
    that season is unknown rather than guessed.
    """
    return _urlset_xml(_sitemap_rows(dist_dir, season_dates))


def sitemap_filename(section: str) -> str:
    return f"sitemap-{section}.xml"


def generate_sitemap_files(
    dist_dir: Path, season_dates: dict[str, str] | None = None
) -> dict[str, str]:
    """``sitemap.xml`` (a sitemap index) plus one urlset file per non-empty section."""
    rows = _sitemap_rows(dist_dir, season_dates)
    files: dict[str, str] = {}
    index_lines = []
    for section in SITEMAP_SECTIONS:
        section_rows = [row for row in rows if row[3] == section]
        if not section_rows:
            continue
        name = sitemap_filename(section)
        files[name] = _urlset_xml(section_rows)
        chunk = f"  <sitemap><loc>{BASE_URL}/{name}</loc>"
        newest = max((row[2] for row in section_rows if row[2]), default="")
        if newest:
            chunk += f"<lastmod>{newest}</lastmod>"
        index_lines.append(chunk + "</sitemap>")
    files["sitemap.xml"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(index_lines)
        + "\n</sitemapindex>\n"
    )
    return files


def generate_robots() -> str:
    """Produce a robots.txt string."""
    return "User-agent: *\n" "Allow: /\n" f"\nSitemap: {BASE_URL}/sitemap.xml\n"


# Comments and insignificant whitespace only -- no attempt to shorten colours,
# merge rules, or otherwise change semantics. Safe for hand-written stylesheets
# that don't rely on significant whitespace inside string values (checked
# against dist/styles.css: its only quoted content: "..." values are short,
# single-line glyphs with no embedded braces/comment markers).
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_WHITESPACE_RE = re.compile(r"\s+")
_CSS_PUNCTUATION_WHITESPACE_RE = re.compile(r"\s*([{}:;,])\s*")


def minify_css(css: str) -> str:
    """Strip comments and collapse insignificant whitespace in *css*."""
    css = _CSS_COMMENT_RE.sub("", css)
    css = _CSS_WHITESPACE_RE.sub(" ", css)
    css = _CSS_PUNCTUATION_WHITESPACE_RE.sub(r"\1", css)
    return css.replace(";}", "}").strip()


_DIST_CSS_FILES = ("styles.css", "team-pages.css")


def minify_styles_css(dist_dir: Path) -> None:
    """Minify git-tracked CSS under *dist_dir* in place (production builds only).

    Source files are hand-edited and kept readable locally; minification runs
    as part of the production SEO step.
    """
    for name in _DIST_CSS_FILES:
        styles_path = dist_dir / name
        if not styles_path.is_file():
            continue
        original = styles_path.read_text(encoding="utf-8")
        minified = minify_css(original)
        styles_path.write_text(minified, encoding="utf-8")
        print(f"Minified {styles_path} ({len(original)} -> {len(minified)} bytes)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate SEO files for the rugby maps site.")
    parser.add_argument(
        "--production",
        action="store_true",
        help="Also minify dist/styles.css (skipped locally to keep it readable/editable)",
    )
    args = parser.parse_args()

    if args.production:
        set_config(is_production=True)

    dist_dir = DIST_DIR
    if not dist_dir.exists():
        print(f"Error: {dist_dir} directory not found")
        return

    copy_share_image(dist_dir)

    if args.production:
        minify_styles_css(dist_dir)

    for stale in dist_dir.glob("sitemap-*.xml"):
        stale.unlink()
    for name, xml in generate_sitemap_files(dist_dir).items():
        (dist_dir / name).write_text(xml, encoding="utf-8")
        if name == "sitemap.xml":
            print(f"Created {dist_dir / name} (index of {xml.count('<sitemap>')} sitemaps)")
        else:
            print(f"Created {dist_dir / name} ({xml.count('<url>')} URLs)")

    robots = generate_robots()
    robots_path = dist_dir / "robots.txt"
    robots_path.write_text(robots, encoding="utf-8")
    print(f"Created {robots_path}")

    from rugby.redirects import generate_legacy_redirects

    redirect_count = generate_legacy_redirects(dist_dir)
    print(f"Legacy redirect stubs: {redirect_count} written or updated")


if __name__ == "__main__":
    main()
