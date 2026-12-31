"""Tests for rugby.league_data (id-list league files plus per-season ``_teams.json``)."""

import json
from pathlib import Path

import pytest

from rugby.league_data import (
    crest_url,
    load_season_teams,
    read_league,
    save_scraped_league,
    save_season_teams,
    stored_team_ids,
    team_url,
    write_league,
)
from scripts.maintenance.migrate_league_data_to_ids import migrate_season

SEASON = "2026-2027"
LEAGUE_URL = "https://x/?competition=1&division=2&season=2026-2027#tables"


def _team(name: str, team_id: int, crest_id: int | None = None) -> dict:
    return {
        "name": name,
        "url": f"https://x/?division=2&team={team_id}",
        "image_url": crest_url(crest_id or team_id),
    }


@pytest.fixture
def season_dir(tmp_path: Path) -> Path:
    path = tmp_path / SEASON
    path.mkdir()
    return path


def _names(path: Path) -> list[str]:
    return [t["name"] for t in read_league(path)["teams"]]


def test_read_expands_ids_in_order_including_merit_files(season_dir):
    save_season_teams(season_dir, {2: {"name": "Beta", "crest_id": 9}, 1: {"name": "Alpha"}})
    path = season_dir / "merit" / "Essex" / "L.json"
    path.parent.mkdir(parents=True)
    write_league(path, "L", LEAGUE_URL, [2, 1])
    assert read_league(path) == {
        "league_name": "L",
        "league_url": LEAGUE_URL,
        "teams": [
            {"name": "Beta", "url": team_url(2, SEASON), "image_url": crest_url(9)},
            {"name": "Alpha", "url": team_url(1, SEASON), "image_url": crest_url(1)},
        ],
        "team_count": 2,
    }


def test_read_passes_old_format_through(season_dir):
    data = {"league_name": "L", "league_url": "u", "teams": [_team("Alpha", 1)], "team_count": 1}
    path = season_dir / "L.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert read_league(path) == data
    assert stored_team_ids(data) == [1]


def test_read_empty_id_list_populates_team_count(season_dir):
    path = season_dir / "L.json"
    write_league(path, "L", LEAGUE_URL, [])
    assert read_league(path) == {
        "league_name": "L",
        "league_url": LEAGUE_URL,
        "teams": [],
        "team_count": 0,
    }


def test_unknown_id_is_an_error(season_dir):
    path = season_dir / "L.json"
    write_league(path, "L", LEAGUE_URL, [1])
    with pytest.raises(ValueError, match="missing from _teams.json"):
        read_league(path)


def test_rescrape_takes_standings_order_and_changes_one_line(season_dir):
    path = season_dir / "L.json"
    teams = [_team("Alpha", 1), _team("Beta", 2), _team("Gamma", 3)]
    save_scraped_league(path, "L", LEAGUE_URL, teams)
    before = path.read_text(encoding="utf-8").splitlines()
    save_scraped_league(path, "L", LEAGUE_URL, teams[::-1])
    after = path.read_text(encoding="utf-8").splitlines()
    assert _names(path) == ["Gamma", "Beta", "Alpha"]
    assert sum(a != b for a, b in zip(before, after, strict=True)) == 1


def test_rename_keeps_existing_name(season_dir):
    path = season_dir / "L.json"
    save_scraped_league(path, "L", LEAGUE_URL, [_team("Harrogate II", 1)])
    save_scraped_league(path, "L", LEAGUE_URL, [_team("Harrogate Georgians", 1)])
    assert _names(path) == ["Harrogate II"]


def test_reissued_id_keeps_old_crest_on_every_later_scrape(season_dir):
    path = season_dir / "L.json"
    save_scraped_league(path, "L", LEAGUE_URL, [_team("Northallerton", 14838)])
    for _ in range(2):
        save_scraped_league(path, "L", LEAGUE_URL, [_team("Northallerton", 131390)])
        team = read_league(path)["teams"][0]
        assert team["url"] == team_url(131390, SEASON)
        assert team["image_url"] == crest_url(14838)


def test_dropped_team_leaves_the_league(season_dir):
    path = season_dir / "L.json"
    save_scraped_league(path, "L", LEAGUE_URL, [_team("Alpha", 1), _team("Beta", 2)])
    save_scraped_league(path, "L", LEAGUE_URL, [_team("Beta", 2)])
    assert _names(path) == ["Beta"]


def test_migration_round_trips_and_is_repeatable(season_dir):
    teams = [_team("Beta", 2), _team("Northallerton", 131390, 14838)]
    path = season_dir / "L.json"
    path.write_text(
        json.dumps({"league_name": "L", "league_url": "u", "teams": teams, "team_count": 2}),
        encoding="utf-8",
    )
    assert migrate_season(season_dir) == (1, 2)
    assert _names(path) == ["Beta", "Northallerton"]
    assert load_season_teams(season_dir)[131390] == {"name": "Northallerton", "crest_id": 14838}
    assert migrate_season(season_dir) == (0, 2)


def test_migration_rejects_conflicting_names_without_writing(season_dir):
    for filename, name in (("A.json", "Alpha"), ("B.json", "Alpha RFC")):
        data = {"league_name": "L", "league_url": "u", "teams": [_team(name, 1)], "team_count": 1}
        (season_dir / filename).write_text(json.dumps(data), encoding="utf-8")
    before = (season_dir / "A.json").read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="but also"):
        migrate_season(season_dir)
    assert (season_dir / "A.json").read_text(encoding="utf-8") == before
    assert not (season_dir / "_teams.json").exists()


def test_scrape_meta_leagues_force_bypasses_cache(tmp_path: Path, monkeypatch) -> None:
    import rugby.scrape as scrape

    monkeypatch.setattr(scrape, "DATA_DIR", tmp_path)
    url = "https://www.englandrugby.com/fixtures-and-results/search-results?competition=1&season=2026-2027"
    cached = [{"name": "Old", "url": "https://x/?division=1", "parent_url": url}]
    fresh = [{"name": "New", "url": "https://x/?division=2", "parent_url": url}]
    scrape.save_meta_cache(SEASON, {url: cached})

    calls: list[str] = []

    def fake_scrape(page_url: str):
        calls.append(page_url)
        return fresh

    monkeypatch.setattr(scrape, "scrape_leagues_from_page", fake_scrape)

    leagues, _ = scrape.scrape_meta_leagues([url], SEASON, force=False)
    assert leagues == cached
    assert calls == []

    leagues, _ = scrape.scrape_meta_leagues([url], SEASON, force=True)
    assert leagues == fresh
    assert calls == [url]
    assert scrape.load_meta_cache(SEASON) == {url: fresh}


def test_committed_league_data_uses_valid_id_format() -> None:
    root = Path(__file__).resolve().parents[1] / "data" / "rugby" / "league_data"
    season_dirs = sorted(d for d in root.iterdir() if d.is_dir())
    assert season_dirs
    for season_dir in season_dirs:
        assert (season_dir / "_teams.json").is_file(), f"Missing _teams.json in {season_dir.name}"
        for path in sorted(season_dir.rglob("*.json")):
            if path.name.startswith("_"):
                continue
            raw = json.loads(path.read_text(encoding="utf-8"))
            assert "team_count" not in raw, f"{path} still has legacy team_count"
            assert all(isinstance(t, int) for t in raw["teams"]), f"{path} has non-int teams"
            league = read_league(path)
            assert league["team_count"] == len(league["teams"])
