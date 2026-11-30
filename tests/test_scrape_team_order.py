"""Tests for rugby.scrape.merge_team_order (current-season rescrapes keep file order)."""

from rugby.scrape import merge_team_order

_URL = "https://www.englandrugby.com/fixtures-and-results/search-results?division=1&team={}"


def _team(name: str, team_id: int, image: str | None = None) -> dict:
    return {"name": name, "url": _URL.format(team_id), "image_url": image}


def _names(teams: list[dict]) -> list[str]:
    return [t["name"] for t in teams]


def test_standings_order_is_ignored():
    existing = [_team("Alpha", 1), _team("Beta", 2), _team("Gamma", 3)]
    scraped = [_team("Gamma", 3), _team("Alpha", 1), _team("Beta", 2)]
    assert _names(merge_team_order(existing, scraped)) == ["Alpha", "Beta", "Gamma"]


def test_reissued_team_id_keeps_its_slot_and_takes_new_url():
    existing = [_team("Alpha", 1), _team("Northallerton", 14838, "14838.png"), _team("Zeta", 9)]
    scraped = [_team("Zeta", 9), _team("Northallerton", 131390, "131390.png"), _team("Alpha", 1)]
    merged = merge_team_order(existing, scraped)
    assert _names(merged) == ["Alpha", "Northallerton", "Zeta"]
    assert merged[1]["url"].endswith("team=131390")
    assert merged[1]["image_url"] == "14838.png"


def test_rename_keeps_existing_name_but_takes_new_crest():
    existing = [_team("Harrogate II", 1, "old.png")]
    scraped = [_team("Harrogate Georgians", 1, "new.png")]
    assert merge_team_order(existing, scraped) == [_team("Harrogate II", 1, "new.png")]


def test_reordered_url_params_are_not_a_change():
    existing = [{"name": "Alpha", "url": "https://x/?division=1&competition=2&team=1"}]
    scraped = [{"name": "Alpha", "url": "https://x/?competition=2&division=1&team=1#t"}]
    assert merge_team_order(existing, scraped) == existing


def test_division_change_updates_url():
    existing = [{"name": "Alpha", "url": "https://x/?division=1&team=1"}]
    scraped = [{"name": "Alpha", "url": "https://x/?division=2&team=1"}]
    assert merge_team_order(existing, scraped) == scraped


def test_new_team_slots_in_alphabetically_and_missing_team_is_dropped():
    existing = [_team("Beccles II", 1770), _team("Cromer", 5), _team("Thetford", 6)]
    scraped = [_team("Thetford", 6), _team("Norwich II", 15039), _team("Cromer", 5)]
    assert _names(merge_team_order(existing, scraped)) == ["Cromer", "Norwich II", "Thetford"]


def test_new_team_appended_when_existing_order_is_not_alphabetical():
    existing = [_team("Gamma", 3), _team("Alpha", 1)]
    scraped = [_team("Alpha", 1), _team("Beta", 2), _team("Gamma", 3)]
    assert _names(merge_team_order(existing, scraped)) == ["Gamma", "Alpha", "Beta"]
