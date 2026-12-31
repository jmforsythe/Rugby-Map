"""Tests for RFU league URL normalization and comparison."""

from __future__ import annotations

import json
from pathlib import Path

from rugby.fixtures import _discover_leagues
from rugby.scrape import get_womens_leagues, normalize_rfu_league_url, rfu_league_url_key


def test_womens_premiership_url_for_current_season() -> None:
    leagues = get_womens_leagues("2026-2027")
    assert len(leagues) == 1
    assert leagues[0]["name"] == "Women's Premiership"
    assert rfu_league_url_key(leagues[0]["url"]) == ("1764", "77343", "2026-2027")


def test_rfu_league_url_key_ignores_fragment() -> None:
    old = (
        "https://www.englandrugby.com/fixtures-and-results/search-results"
        "?competition=104&season=2026-2027&division=77284#tables"
    )
    new = (
        "https://www.englandrugby.com/fixtures-and-results/search-results"
        "?competition=104&season=2026-2027&division=79185#fixtures"
    )
    assert rfu_league_url_key(old) == ("104", "77284", "2026-2027")
    assert rfu_league_url_key(new) == ("104", "79185", "2026-2027")
    assert rfu_league_url_key(old) != rfu_league_url_key(new)


def test_normalize_rfu_league_url_adds_season_and_tables_fragment() -> None:
    url = (
        "https://www.englandrugby.com/fixtures-and-results/search-results"
        "?competition=104&division=79185"
    )
    normalized = normalize_rfu_league_url(url, "2026-2027")
    assert normalized.endswith("#tables")
    assert rfu_league_url_key(normalized) == ("104", "79185", "2026-2027")


def test_discover_leagues_prefers_meta_cache_when_division_differs(tmp_path: Path) -> None:
    season = "2026-2027"
    league_dir = tmp_path / "league_data" / season / "merit" / "Eastern_Counties"
    league_dir.mkdir(parents=True)
    stale_url = (
        "https://www.englandrugby.com/fixtures-and-results/search-results"
        "?competition=104&season=2026-2027&division=77284#tables"
    )
    (league_dir / "Eastern_Counties_Division_One_North.json").write_text(
        json.dumps(
            {
                "league_name": "Eastern Counties Division One North",
                "league_url": stale_url,
                "teams": [],
                "team_count": 0,
            }
        ),
        encoding="utf-8",
    )
    meta_url = (
        "https://www.englandrugby.com/fixtures-and-results/search-results"
        "?competition=104&season=2026-2027&division=79185"
    )
    (tmp_path / "league_data" / season / "_meta_leagues_cache.json").write_text(
        json.dumps(
            {
                "https://example.com/meta": [
                    {
                        "name": "Eastern Counties Division One North",
                        "url": meta_url,
                        "parent_url": "https://example.com/meta",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    import rugby.fixtures as fixtures_mod

    original_data_dir = fixtures_mod.DATA_DIR
    try:
        fixtures_mod.DATA_DIR = tmp_path
        discovered = _discover_leagues(season)
    finally:
        fixtures_mod.DATA_DIR = original_data_dir

    assert len(discovered) == 1
    _, league_url, _, used_meta = discovered[0]
    assert used_meta is True
    assert rfu_league_url_key(league_url) == ("104", "79185", "2026-2027")


def test_discover_leagues_ignores_same_named_league_in_another_competition(
    tmp_path: Path, monkeypatch
) -> None:
    season = "2026-2027"
    base = "https://www.englandrugby.com/fixtures-and-results/search-results"
    essex_url = f"{base}?competition=1694&season={season}&division=77125#tables"
    middlesex_url = f"{base}?competition=1596&season={season}&division=77122#tables"
    league_dir = tmp_path / "league_data" / season / "merit" / "Essex"
    league_dir.mkdir(parents=True)
    (league_dir / "Division_2.json").write_text(
        json.dumps({"league_name": "Division 2", "league_url": essex_url, "teams": []}),
        encoding="utf-8",
    )
    (tmp_path / "league_data" / season / "_meta_leagues_cache.json").write_text(
        json.dumps(
            {
                "essex": [{"name": "Division 2", "url": essex_url, "parent_url": "essex"}],
                "middlesex": [
                    {"name": "Division 2", "url": middlesex_url, "parent_url": "middlesex"}
                ],
            }
        ),
        encoding="utf-8",
    )
    import rugby.fixtures as fixtures_mod
    import rugby.scrape as scrape_mod

    monkeypatch.setattr(fixtures_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(scrape_mod, "DATA_DIR", tmp_path)
    [(_, league_url, _, used_meta)] = _discover_leagues(season)
    assert used_meta is False
    assert rfu_league_url_key(league_url) == ("1694", "77125", season)


def test_scrape_league_list_keeps_one_file_per_division(tmp_path: Path, monkeypatch) -> None:
    import rugby.scrape as scrape

    monkeypatch.setattr(
        scrape,
        "scrape_teams_from_league",
        lambda *_a, **_k: [
            {"name": "Cambridge Women", "url": "https://x/?team=1", "image_url": ""}
        ],
    )
    url = (
        "https://www.englandrugby.com/fixtures-and-results/search-results"
        "?competition=1782&season=2026-2027&division=76181"
    )
    leagues = [
        {"name": "Women's NC 1 Midlands (East)", "url": url, "parent_url": url},
        {"name": "Women's NC 1 Midlands 1 (East)", "url": url, "parent_url": url},
    ]
    skipped, _ = scrape._scrape_league_list(leagues, tmp_path / "2026-2027", "2026-2027")
    assert [p.name for p in tmp_path.glob("2026-2027/[!_]*.json")] == [
        "Women_NC_1_Midlands_(East).json"
    ]
    assert [lg["name"] for lg in skipped] == ["Women's NC 1 Midlands 1 (East)"]


def test_committed_league_data_has_one_file_per_division() -> None:
    root = Path(__file__).resolve().parents[1] / "data" / "rugby" / "league_data"
    duplicates = []
    for directory in sorted({p.parent for p in root.rglob("*.json")}):
        seen: dict[str, str] = {}
        for path in sorted(directory.glob("*.json")):
            try:
                url = json.loads(path.read_text(encoding="utf-8")).get("league_url")
            except (json.JSONDecodeError, AttributeError):
                continue
            division = rfu_league_url_key(url)[1] if isinstance(url, str) else ""
            if division and division in seen:
                duplicates.append(f"{directory.relative_to(root)}: {seen[division]} / {path.name}")
            elif division:
                seen[division] = path.name
    assert duplicates == []
