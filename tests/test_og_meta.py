"""Tests for Open Graph share tags and map page descriptions."""

from __future__ import annotations

import json
import re
from html import escape
from pathlib import Path

from core.map_builder import MarkerItem
from rugby.maps import _map_contents_summary
from rugby.seo import (
    BASE_URL,
    OG_DEFAULT_IMAGE,
    OG_IMAGE_HEIGHT,
    OG_IMAGE_WIDTH,
    OG_PORTRAIT_IMAGE,
    OG_PORTRAIT_IMAGE_FILE,
    OG_PORTRAIT_IMAGE_HEIGHT,
    OG_PORTRAIT_IMAGE_WIDTH,
    OG_SHARE_IMAGE_FILE,
    REPO_ROOT,
    generate_sitemap,
    og_image_meta_html,
)


def _item(group: str, tier_num: int = 7) -> MarkerItem:
    return MarkerItem(
        name="Team", latitude=0.0, longitude=0.0, group=group, tier="T", tier_num=tier_num
    )


def test_og_meta_includes_site_wide_share_tags() -> None:
    html = og_image_meta_html(escape(OG_DEFAULT_IMAGE))
    assert '<meta property="og:site_name" content="RugbyUnionMap" />' in html
    assert '<meta property="og:locale" content="en_GB" />' in html
    assert f'<meta property="og:image:width" content="{OG_IMAGE_WIDTH}" />' in html
    assert '<meta property="og:image:alt"' in html
    assert '<meta name="twitter:image:alt"' in html
    assert '<meta name="robots" content="max-image-preview:large" />' in html


def test_og_meta_escapes_image_alt() -> None:
    html = og_image_meta_html(escape(OG_DEFAULT_IMAGE), image_alt='Bath & "Bristol"')
    assert 'content="Bath &amp; &quot;Bristol&quot;"' in html


def test_share_images_are_committed_at_declared_sizes() -> None:
    from PIL import Image

    with Image.open(REPO_ROOT / OG_SHARE_IMAGE_FILE) as im:
        assert im.size == (OG_IMAGE_WIDTH, OG_IMAGE_HEIGHT)
    with Image.open(REPO_ROOT / OG_PORTRAIT_IMAGE_FILE) as im:
        assert im.size == (OG_PORTRAIT_IMAGE_WIDTH, OG_PORTRAIT_IMAGE_HEIGHT)
        assert im.height > im.width


def test_og_meta_keeps_landscape_for_social_and_portrait_for_google() -> None:
    html = og_image_meta_html(escape(OG_DEFAULT_IMAGE))
    assert f'<meta property="og:image" content="{OG_DEFAULT_IMAGE}" />' in html
    ld = re.search(r'<script type="application/ld\+json">(.*?)</script>', html)
    assert ld is not None
    image = json.loads(ld.group(1))["primaryImageOfPage"]
    assert image["url"] == OG_PORTRAIT_IMAGE
    assert image["height"] > image["width"]


def test_sitemap_lists_portrait_image_on_home_page(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    (tmp_path / "stats").mkdir()
    (tmp_path / "stats" / "index.html").write_text("<html></html>", encoding="utf-8")
    xml = generate_sitemap(tmp_path, season_dates={})
    assert 'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"' in xml
    assert xml.count("<image:image>") == 1
    home = next(line for line in xml.splitlines() if f"<loc>{BASE_URL}/</loc>" in line)
    assert f"<image:loc>{OG_PORTRAIT_IMAGE}</image:loc>" in home


def test_map_contents_summary_single_tier() -> None:
    items = [_item(f"League {i % 3}") for i in range(10)]
    assert _map_contents_summary(items) == "10 teams in 3 leagues"


def test_map_contents_summary_multi_tier_and_singular() -> None:
    assert _map_contents_summary([_item("A")]) == "1 team in 1 league"
    items = [_item("A", 1), _item("B", 2)] * 600
    assert _map_contents_summary(items) == "1,200 teams in 2 leagues across 2 tiers"
