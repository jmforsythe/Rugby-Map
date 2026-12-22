"""Tests for per-map share images (framing, caching, and HTML patching)."""

from __future__ import annotations

import json
import re
from html import escape
from pathlib import Path

from rugby.map_capture import ENGLAND_BOUNDS
from rugby.og_images import (
    SHOTS,
    apply_map_og_images,
    content_digest,
    count_pending,
    discover_map_pages,
    frame_bounds,
    map_image_alt,
    prune_cache,
    restore_from_cache,
    save_to_cache,
    team_bounds,
)
from rugby.seo import (
    BASE_URL,
    MAP_OG_IMAGE_FILE,
    MAP_OG_PORTRAIT_FILE,
    OG_DEFAULT_IMAGE,
    generate_sitemap,
    og_image_meta_html,
)

PAGE_URL = f"{BASE_URL}/2026-2027/Counties_1/"


def _map_page_html(title: str = "Counties 1 | 2026-27 | RugbyUnionMap") -> str:
    return (
        "<html><head>\n"
        f'<meta property="og:title" content="{escape(title)}" />\n'
        + og_image_meta_html(escape(OG_DEFAULT_IMAGE))
        + '\n</head><body>og-default.png in body text<div class="folium-map"></div></body></html>'
    )


def _write_map(dist: Path, rel: str, teams: list[dict]) -> Path:
    map_dir = dist / rel
    map_dir.mkdir(parents=True)
    (map_dir / "index.html").write_text(_map_page_html(), encoding="utf-8")
    (map_dir / "search.json").write_text(json.dumps(teams), encoding="utf-8")
    return map_dir


def test_patch_points_tags_at_the_maps_own_images() -> None:
    patched = apply_map_og_images(_map_page_html(), PAGE_URL)
    assert patched is not None
    head = patched.split("</head>")[0]
    assert f'content="{PAGE_URL}{MAP_OG_IMAGE_FILE}"' in head
    assert head.count(f"{PAGE_URL}{MAP_OG_IMAGE_FILE}") == 2  # og:image and twitter:image
    assert 'content="image/jpeg"' in head
    assert "og-default.png" not in head
    assert "Map of Counties 1 2026-27" in head
    ld = re.search(r'<script type="application/ld\+json">(.*?)</script>', head)
    assert ld is not None
    image = json.loads(ld.group(1))["primaryImageOfPage"]
    assert image["url"] == f"{PAGE_URL}{MAP_OG_PORTRAIT_FILE}"
    assert image["caption"].startswith("Map of Counties 1 2026-27")
    # Only the head is touched.
    assert "og-default.png in body text" in patched


def test_patch_is_idempotent_and_skips_pages_without_default_tags() -> None:
    once = apply_map_og_images(_map_page_html(), PAGE_URL)
    assert once is not None
    assert apply_map_og_images(once, PAGE_URL) == once
    assert apply_map_og_images("<html><head></head></html>", PAGE_URL) is None


def test_map_image_alt_drops_brand_and_unescapes() -> None:
    alt = map_image_alt("Hampshire &amp; IoW | 2026-27 | RugbyUnionMap")
    assert alt.startswith("Map of Hampshire & IoW 2026-27:")


def test_frame_national_maps_on_england() -> None:
    national = (50.3, -4.5, 54.9, 1.3)  # Plymouth to Newcastle
    assert frame_bounds(national) == ENGLAND_BOUNDS
    assert frame_bounds(None) == ENGLAND_BOUNDS


def test_frame_regional_maps_on_their_teams_with_a_minimum_span() -> None:
    south, west, north, east = frame_bounds((50.9, -1.4, 50.95, -1.35))
    assert north - south >= 0.6
    assert east - west >= 1.0
    assert south < 50.9 and north > 50.95
    assert (south, west, north, east) != ENGLAND_BOUNDS


def test_team_bounds_and_discovery(tmp_path: Path) -> None:
    teams = [{"n": "A", "lat": 51.0, "lng": -1.0}, {"n": "B", "lat": 52.0, "lng": 0.5}]
    map_dir = _write_map(tmp_path, "2026-2027/Counties_1", teams)
    (tmp_path / "2026-2027" / "fixtures").mkdir()
    (tmp_path / "2026-2027" / "fixtures" / "index.html").write_text("x", encoding="utf-8")
    (tmp_path / "2026-2027" / "index.html").write_text("<html>landing</html>", encoding="utf-8")
    (tmp_path / "2026-2027" / "search.json").write_text(json.dumps(teams), encoding="utf-8")
    assert team_bounds(map_dir / "search.json") == (51.0, -1.0, 52.0, 0.5)
    assert discover_map_pages(tmp_path, "2026-2027") == [map_dir / "index.html"]


def test_cache_round_trip_and_digest_changes_with_teams(tmp_path: Path) -> None:
    dist, cache = tmp_path / "dist", tmp_path / "cache"
    map_dir = _write_map(dist, "2026-2027/Counties_1", [{"n": "A", "lat": 51.0, "lng": -1.0}])
    digest = content_digest(map_dir)
    assert not restore_from_cache(cache, dist, map_dir, digest)

    for shot in SHOTS:
        (map_dir / shot.filename).write_bytes(b"jpeg")
    save_to_cache(cache, dist, map_dir, digest)
    for shot in SHOTS:
        (map_dir / shot.filename).unlink()
    assert restore_from_cache(cache, dist, map_dir, digest)
    assert all((map_dir / shot.filename).is_file() for shot in SHOTS)

    (map_dir / "search.json").write_text("[]", encoding="utf-8")
    assert content_digest(map_dir) != digest


def test_count_pending_only_counts_maps_without_current_cached_images(tmp_path: Path) -> None:
    dist, cache = tmp_path / "dist", tmp_path / "cache"
    cached = _write_map(dist, "2026-2027/Counties_1", [{"n": "A", "lat": 51.0, "lng": -1.0}])
    _write_map(dist, "2026-2027/Counties_2", [{"n": "B", "lat": 52.0, "lng": -1.0}])
    for shot in SHOTS:
        (cached / shot.filename).write_bytes(b"jpeg")
    save_to_cache(cache, dist, cached, content_digest(cached))

    assert count_pending("2026-2027", dist_dir=dist, cache_dir=cache) == 1
    assert count_pending("2026-2027", dist_dir=dist, cache_dir=None) == 2
    (cached / "search.json").write_text("[]", encoding="utf-8")
    assert count_pending("2026-2027", dist_dir=dist, cache_dir=cache) == 2


def test_digest_ignores_folium_layer_names_in_territories(tmp_path: Path) -> None:
    map_dir = _write_map(tmp_path, "2026-2027/Counties_1", [{"n": "A", "lat": 51.0, "lng": -1.0}])
    layer = {"groups": {"Counties 1 North": {"geometry": {"type": "Polygon"}, "style": {}}}}
    territories = map_dir / "territories.json"
    territories.write_text(json.dumps({"feature_group_abc": layer}), encoding="utf-8")
    digest = content_digest(map_dir)
    territories.write_text(json.dumps({"feature_group_def": layer}), encoding="utf-8")
    assert content_digest(map_dir) == digest
    layer["groups"]["Counties 1 North"]["style"] = {"fillColor": "#f00"}
    territories.write_text(json.dumps({"feature_group_def": layer}), encoding="utf-8")
    assert content_digest(map_dir) != digest


def test_prune_cache_drops_maps_that_no_longer_exist(tmp_path: Path) -> None:
    dist, cache = tmp_path / "dist", tmp_path / "cache"
    kept = _write_map(dist, "2026-2027/Counties_1", [])
    gone = _write_map(dist, "2026-2027/Counties_9", [])
    for map_dir in (kept, gone):
        for shot in SHOTS:
            (map_dir / shot.filename).write_bytes(b"jpeg")
        save_to_cache(cache, dist, map_dir, "d")
    assert prune_cache(cache, dist, "2026-2027", {kept}) == 1
    assert (cache / "2026-2027" / "Counties_1" / "digest.txt").is_file()
    assert not (cache / "2026-2027" / "Counties_9").exists()


def test_sitemap_lists_each_maps_own_portrait(tmp_path: Path) -> None:
    map_dir = _write_map(tmp_path, "2026-2027/Counties_1", [])
    (map_dir / MAP_OG_PORTRAIT_FILE).write_bytes(b"jpeg")
    _write_map(tmp_path, "2026-2027/Counties_2", [])
    xml = generate_sitemap(tmp_path, season_dates={})
    line = next(row for row in xml.splitlines() if "<loc>" + PAGE_URL + "</loc>" in row)
    assert f"<image:loc>{PAGE_URL}{MAP_OG_PORTRAIT_FILE}</image:loc>" in line
    other = next(row for row in xml.splitlines() if "Counties_2/</loc>" in row)
    assert "<image:image>" not in other
