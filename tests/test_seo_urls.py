"""Tests for public URL encoding and legacy redirect resolution."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from core.config import get_config
from rugby import team_pages
from rugby.maps import _render_popup_html
from rugby.redirects import (
    _redirect_target_url,
    _resolve_team_slug,
    discover_apostrophe_tier_redirects,
    discover_feature_rename_redirects,
    discover_legacy_team_html_redirects,
    generate_legacy_redirects,
    resolve_not_found_redirect,
    resolve_redirect_target,
)
from rugby.seo import (
    absolute_url,
    encode_url_path,
    generate_sitemap,
    generate_sitemap_files,
    season_scrape_dates,
)
from rugby.team_pages import discover_team_rename_redirects, team_info_page_filename


@pytest.fixture(scope="module", autouse=True)
def _load_teams_data_once() -> Iterator[None]:
    """Every season's team data takes seconds to load and the redirect code only reads it."""
    data = team_pages.collect_all_teams_data()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(team_pages, "collect_all_teams_data", lambda: data)
        yield


def test_encode_url_path_keeps_apostrophe_in_team_paths() -> None:
    path = "/teams/Bishop's_Stortford.html"
    assert encode_url_path(path) == path
    assert absolute_url(path) == f"https://rugbyunionmap.uk{path}"


def test_encode_url_path_encodes_spaces() -> None:
    assert "%20" in encode_url_path("/teams/Foo Bar.html")


def test_resolve_merit_404_to_season(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "2016-2017").mkdir(parents=True)
    (dist / "2016-2017" / "index.html").write_text("<html></html>", encoding="utf-8")
    target = resolve_redirect_target(
        "/2016-2017/merit/Midlands_Reserve/Midlands_Reserve_4/",
        dist,
        set(),
    )
    assert target == "/2016-2017/"


def test_resolve_team_to_teams_index(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    (dist / "teams").mkdir(parents=True)
    (dist / "teams" / "index.html").write_text("<html></html>", encoding="utf-8")
    target = resolve_redirect_target("/teams/Missing_Club.html", dist, {"Other"})
    assert target == "/teams/"


def test_resolve_team_redirect_to_directory_slug(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    teams = dist / "teams"
    (teams / "Bath_Rugby").mkdir(parents=True)
    (teams / "Bath_Rugby" / "index.html").write_text("<html></html>", encoding="utf-8")
    target = resolve_redirect_target("/teams/Bath.html", dist, {"Bath_Rugby"})
    assert target == "/teams/Bath_Rugby/"


def test_resolve_county_team_pages_to_constituent_bodies(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    slugs = {"Kent_Vets", "Durham_City", "Bath_Rugby"}
    for path in (
        "/teams/Kent.html",
        "/teams/Durham.html",
        "/teams/Staffordshire_County_RFU_(CB)_1st_XV_Men.html",
    ):
        assert resolve_redirect_target(path, dist, slugs) == "/constituent-bodies/"
    assert resolve_redirect_target("/teams/Bath.html", dist, slugs) == "/teams/Bath_Rugby/"


def test_resolve_county_name_with_real_team_page_is_not_redirected_to_cbs(
    tmp_path: Path,
) -> None:
    target = resolve_redirect_target("/teams/Cornwall.html", tmp_path, {"Cornwall"})
    assert target != "/constituent-bodies/"


def test_resolve_truncated_custom_map_path(tmp_path: Path) -> None:
    assert resolve_redirect_target("/custom-/", tmp_path, set()) == "/custom-map/"


def test_resolve_not_found_redirect_to_parent_index() -> None:
    assert (
        resolve_not_found_redirect("/2024-2025/merit/Hampshire/Missing_Map/", is_prod=True)
        == "/2024-2025/merit/Hampshire/"
    )
    assert resolve_not_found_redirect("/teams/Missing_Club.html", is_prod=True) == "/teams/"
    assert resolve_not_found_redirect("/2024-2025", is_prod=True) == "/"
    assert resolve_not_found_redirect("/", is_prod=True) == "/"


def test_resolve_not_found_redirect_local_preview() -> None:
    assert (
        resolve_not_found_redirect("/2024-2025/National_League_1/foo", is_prod=False)
        == "/2024-2025/National_League_1/index.html"
    )
    assert resolve_not_found_redirect("/2024-2025", is_prod=False) == "/index.html"


def test_discover_team_rename_redirects_includes_apostrophe_rename() -> None:
    pairs = dict(discover_team_rename_redirects())
    assert pairs["/teams/Heathfield_and_Wald'n.html"] == "/teams/Heathfield_and_Waldron.html"


def test_discover_team_rename_redirects_targets_directory_in_production(monkeypatch) -> None:
    monkeypatch.setattr(get_config(), "is_production", True)
    pairs = dict(discover_team_rename_redirects())
    assert pairs["/teams/Heathfield_and_Wald'n.html"] == "/teams/Heathfield_and_Waldron/"


def test_team_info_page_filename_uses_canonical_name() -> None:
    lookup = {13794: "Middlesbrough_III.html"}
    assert (
        team_info_page_filename(
            "https://www.englandrugby.com/fixtures-and-results/search-results?team=13794",
            "Middlesbrough 'A' XV",
            lookup,
        )
        == "Middlesbrough_III.html"
    )


def test_render_popup_links_to_canonical_team_page() -> None:
    lookup = {13794: "Middlesbrough_III.html"}
    html = _render_popup_html(
        "Middlesbrough 'A' XV",
        "CANDY 3 South",
        "https://example.com/league",
        "https://www.englandrugby.com/fixtures-and-results/search-results?team=13794",
        "Acklam Park",
        None,
        team_info_pages=lookup,
    )
    assert "teams/Middlesbrough_III.html" in html
    assert "Middlesbrough_'A'_XV.html" not in html


def test_generate_legacy_redirects_writes_team_rename_stub(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(get_config(), "is_production", True)
    dist = tmp_path / "dist"
    teams = dist / "teams"
    teams.mkdir(parents=True)
    (teams / "Heathfield_and_Waldron").mkdir()
    (teams / "Heathfield_and_Waldron" / "index.html").write_text("<html></html>", encoding="utf-8")

    written = generate_legacy_redirects(dist)
    assert written >= 1

    stub = dist / "teams" / "Heathfield_and_Wald'n.html"
    assert stub.is_file()
    text = stub.read_text(encoding="utf-8")
    assert 'data-rugby-redirect="1"' in text
    assert "/teams/Heathfield_and_Waldron/" in text
    assert "rugbyunionmap.uk" not in text.split("location.replace", 1)[-1]
    assert 'rel="canonical" href="https://rugbyunionmap.uk/teams/Heathfield_and_Waldron/"' in text


def test_sitemap_omits_team_rename_redirect_stubs(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    teams = dist / "teams"
    teams.mkdir(parents=True)
    (teams / "Middlesbrough_III").mkdir()
    (teams / "Middlesbrough_III" / "index.html").write_text("<html></html>", encoding="utf-8")
    (teams / "Middlesbrough_'A'_XV.html").write_text(
        '<html data-rugby-redirect="1"></html>',
        encoding="utf-8",
    )

    sitemap = generate_sitemap(dist)
    assert "Middlesbrough_III/" in sitemap
    assert "Middlesbrough_'A'_XV.html" not in sitemap


def test_redirect_target_url_prefers_explicit_rename(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    explicit = {"/teams/Middlesbrough_'A'_XV.html": "/teams/Middlesbrough_III/"}
    target = _redirect_target_url(
        "/teams/Middlesbrough_'A'_XV.html",
        dist,
        set(),
        explicit,
    )
    assert target == "/teams/Middlesbrough_III/"


def test_discover_feature_rename_redirects_match_day_to_fixtures(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    season = dist / "2026-2027"
    (season / "fixtures").mkdir(parents=True)
    (season / "fixtures" / "index.html").write_text("<html></html>", encoding="utf-8")
    pairs = dict(discover_feature_rename_redirects(dist))
    assert pairs["/2026-2027/match_day/"] == "/2026-2027/fixtures/"
    assert pairs["/fixtures/"] == "/2026-2027/fixtures/"
    assert pairs["/fixtures/index.html"] == "/2026-2027/fixtures/"


def test_resolve_redirect_target_root_fixtures_to_latest_season(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    season = dist / "2026-2027"
    (season / "fixtures").mkdir(parents=True)
    (season / "fixtures" / "index.html").write_text("<html></html>", encoding="utf-8")
    target = resolve_redirect_target("/fixtures/", dist, set())
    assert target == "/2026-2027/fixtures/"


def test_discover_apostrophe_tier_redirects(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    season = dist / "2024-2025"
    (season / "Premiership_Women").mkdir(parents=True)
    (season / "Premiership_Women" / "index.html").write_text("<html></html>", encoding="utf-8")
    (season / "Premiership_Women's").mkdir(parents=True)
    pairs = dict(discover_apostrophe_tier_redirects(dist))
    assert pairs["/2024-2025/Premiership_Women's/"] == "/2024-2025/Premiership_Women/"


def test_sitemap_skips_flat_tier_html_when_directory_exists(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    season = dist / "2026-2027"
    tier = season / "Counties_1"
    tier.mkdir(parents=True)
    (tier / "index.html").write_text("<html></html>", encoding="utf-8")
    (season / "Counties_1.html").write_text("<html></html>", encoding="utf-8")
    sitemap = generate_sitemap(dist)
    assert "Counties_1/" in sitemap
    assert "Counties_1.html" not in sitemap


def test_sitemap_omits_404_html(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "404.html").write_text("<html></html>", encoding="utf-8")
    sitemap = generate_sitemap(dist)
    assert "404.html" not in sitemap


def test_discover_legacy_team_html_redirects(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    teams = dist / "teams"
    (teams / "Bath_Rugby").mkdir(parents=True)
    (teams / "Bath_Rugby" / "index.html").write_text("<html></html>", encoding="utf-8")
    # Flat-only orphan — no directory canonical, must not produce a redirect.
    (teams / "Orphan_Club.html").write_text("<html></html>", encoding="utf-8")

    pairs = dict(discover_legacy_team_html_redirects(dist))
    assert pairs["/teams/Bath_Rugby.html"] == "/teams/Bath_Rugby/"
    assert "/teams/Orphan_Club.html" not in pairs


def test_generate_legacy_redirects_writes_flat_stub_from_directory_only(
    tmp_path: Path,
) -> None:
    dist = tmp_path / "dist"
    teams = dist / "teams"
    (teams / "Bath_Rugby").mkdir(parents=True)
    (teams / "Bath_Rugby" / "index.html").write_text(
        "<html><body>Real team page</body></html>", encoding="utf-8"
    )

    written = generate_legacy_redirects(dist)
    assert written >= 1

    stub = teams / "Bath_Rugby.html"
    assert stub.is_file()
    text = stub.read_text(encoding="utf-8")
    assert 'data-rugby-redirect="1"' in text
    assert "/teams/Bath_Rugby/" in text


def test_generate_legacy_redirects_overwrites_flat_team_html_when_directory_exists(
    tmp_path: Path,
) -> None:
    dist = tmp_path / "dist"
    teams = dist / "teams"
    (teams / "Bath_Rugby").mkdir(parents=True)
    (teams / "Bath_Rugby" / "index.html").write_text(
        "<html><body>Real team page</body></html>", encoding="utf-8"
    )
    (teams / "Bath_Rugby.html").write_text(
        "<html><body>Old flat team page</body></html>", encoding="utf-8"
    )

    written = generate_legacy_redirects(dist)
    assert written >= 1

    stub = teams / "Bath_Rugby.html"
    text = stub.read_text(encoding="utf-8")
    assert 'data-rugby-redirect="1"' in text
    assert "/teams/Bath_Rugby/" in text


def test_team_page_href_and_canonical_are_directory_style_in_production(
    monkeypatch,
) -> None:
    monkeypatch.setattr(get_config(), "is_production", True)
    from rugby.team_pages import _team_page_href, _team_page_output_path

    assert _team_page_href("Bath_Rugby") == "Bath_Rugby/"
    assert _team_page_output_path(Path("teams"), "Bath_Rugby") == Path(
        "teams/Bath_Rugby/index.html"
    )


def _sitemap_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    for season in ("2025-2026", "2026-2027"):
        (dist / season / "Counties_1").mkdir(parents=True)
        (dist / season / "index.html").write_text("<html>hub</html>", encoding="utf-8")
        (dist / season / "Counties_1" / "index.html").write_text("<html></html>", encoding="utf-8")
    (dist / "index.html").write_text("<html>home</html>", encoding="utf-8")
    return dist


_SEASON_DATES = {"2025-2026": "2026-05-10", "2026-2027": "2026-09-21"}


def _lastmod(sitemap: str, loc: str) -> str | None:
    m = re.search(
        rf"<loc>{re.escape(loc)}</loc><priority>[^<]*</priority>(?:<lastmod>([^<]*))?", sitemap
    )
    assert m, loc
    return m.group(1)


def test_sitemap_dates_season_pages_from_that_seasons_scrape(tmp_path: Path) -> None:
    sitemap = generate_sitemap(_sitemap_dist(tmp_path), _SEASON_DATES)
    base = "https://rugbyunionmap.uk"
    assert _lastmod(sitemap, f"{base}/2025-2026/Counties_1/") == "2026-05-10"
    assert _lastmod(sitemap, f"{base}/2026-2027/") == "2026-09-21"


def test_sitemap_dates_site_wide_pages_from_latest_season(tmp_path: Path) -> None:
    sitemap = generate_sitemap(_sitemap_dist(tmp_path), _SEASON_DATES)
    assert _lastmod(sitemap, "https://rugbyunionmap.uk/") == "2026-09-21"


def test_sitemap_dates_team_pages_from_their_latest_season(tmp_path: Path) -> None:
    dist = _sitemap_dist(tmp_path)
    for slug, attr in (("Old_Club", ' data-latest-season="2025-2026"'), ("No_History", "")):
        (dist / "teams" / slug).mkdir(parents=True)
        (dist / "teams" / slug / "index.html").write_text(
            f'<!DOCTYPE html>\n<html lang="en"{attr}></html>', encoding="utf-8"
        )
    sitemap = generate_sitemap(dist, _SEASON_DATES)
    assert _lastmod(sitemap, "https://rugbyunionmap.uk/teams/Old_Club/") == "2026-05-10"
    assert _lastmod(sitemap, "https://rugbyunionmap.uk/teams/No_History/") is None


def test_sitemap_omits_lastmod_for_undated_seasons(tmp_path: Path) -> None:
    sitemap = generate_sitemap(_sitemap_dist(tmp_path), {"2026-2027": "2026-09-21"})
    assert _lastmod(sitemap, "https://rugbyunionmap.uk/2025-2026/") is None


def test_season_scrape_dates_reads_last_updated(tmp_path: Path) -> None:
    for season, stamp in (("2025-2026", "2026-05-10T07:00:00.1"), ("2026-2027", "garbage")):
        (tmp_path / season).mkdir()
        (tmp_path / season / "last_updated.txt").write_text(stamp, encoding="utf-8")
    assert season_scrape_dates(tmp_path) == {"2025-2026": "2026-05-10"}


def test_sitemap_files_split_by_section(tmp_path: Path) -> None:
    dist = _sitemap_dist(tmp_path)
    (dist / "2010-2011").mkdir()
    (dist / "2010-2011" / "index.html").write_text("<html></html>", encoding="utf-8")
    (dist / "teams" / "Bath_Rugby").mkdir(parents=True)
    (dist / "teams" / "index.html").write_text("<html></html>", encoding="utf-8")
    (dist / "teams" / "Bath_Rugby" / "index.html").write_text("<html></html>", encoding="utf-8")

    files = generate_sitemap_files(dist, _SEASON_DATES)
    base = "https://rugbyunionmap.uk"

    index = files["sitemap.xml"]
    assert "<sitemapindex" in index
    assert f"<loc>{base}/sitemap-current.xml</loc><lastmod>2026-09-21</lastmod>" in index
    assert "<url>" not in index

    current = files["sitemap-current.xml"]
    assert f"<loc>{base}/</loc>" in current
    assert f"<loc>{base}/teams/</loc>" in current
    assert f"<loc>{base}/2026-2027/Counties_1/</loc>" in current
    assert "2025-2026" not in current
    assert f"<loc>{base}/teams/Bath_Rugby/</loc>" in files["sitemap-teams.xml"]
    assert f"<loc>{base}/2025-2026/Counties_1/</loc>" in files["sitemap-recent-seasons.xml"]
    assert f"<loc>{base}/2010-2011/</loc>" in files["sitemap-recent-seasons.xml"]

    total = sum(xml.count("<url>") for name, xml in files.items() if name != "sitemap.xml")
    assert total == generate_sitemap(dist, _SEASON_DATES).count("<url>")


def test_sitemap_files_archive_seasons_beyond_recent_window(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    for year in range(2015, 2027):
        season = dist / f"{year}-{year + 1}"
        season.mkdir(parents=True)
        (season / "index.html").write_text("<html></html>", encoding="utf-8")

    files = generate_sitemap_files(dist, {})
    recent = files["sitemap-recent-seasons.xml"]
    archive = files["sitemap-archive-seasons.xml"]
    assert "/2025-2026/" in recent and "/2021-2022/" in recent
    assert "/2020-2021/" in archive and "/2020-2021/" not in recent
    assert "/2026-2027/" in files["sitemap-current.xml"]


def test_sitemap_gives_home_page_top_priority(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>home</html>", encoding="utf-8")
    sitemap = generate_sitemap(dist, {})
    assert "<loc>https://rugbyunionmap.uk/</loc><priority>1</priority>" in sitemap


def test_discover_apostrophe_tier_redirects_on_clean_build(tmp_path: Path) -> None:
    # CI builds from scratch, so the legacy apostrophe directory never exists.
    dist = tmp_path / "dist"
    tier = dist / "2024-2025" / "Premiership_Women"
    tier.mkdir(parents=True)
    (tier / "index.html").write_text("<html></html>", encoding="utf-8")
    pairs = dict(discover_apostrophe_tier_redirects(dist))
    assert pairs == {"/2024-2025/Premiership_Women's/": "/2024-2025/Premiership_Women/"}


def test_resolve_team_slug_prefix_matches_multi_word_names() -> None:
    slugs = {"Stratford_Upon_Avon"}
    assert _resolve_team_slug("Stratford_Upon_Avon_II.html", slugs) == "Stratford_Upon_Avon"


def test_resolve_team_slug_ignores_curly_apostrophes() -> None:
    assert _resolve_team_slug("CCS_Women\u2019s_Rugby.html", {"CCS_Women's_Rugby"}) == (
        "CCS_Women's_Rugby"
    )
