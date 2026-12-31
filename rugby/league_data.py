"""Read and write ``data/rugby/league_data/<season>/`` files.

A league file stores its teams as RFU team ids in table order::

    {"league_name": "Premiership", "league_url": "...", "teams": [42, 49, 46]}

Names live once per season in ``<season>/_teams.json``, keyed by team id::

    {"42": "Bath Rugby", "131390": {"name": "Northallerton", "crest_id": 14838}}

They are per season, not global, because clubs rename between seasons. The object
form is for a team whose crest is served under another id (the RFU sometimes
re-issues a team's id, and the new id has no crest yet). Team and crest URLs are
derived from the ids.

Seasons that have not been migrated store full team objects instead;
:func:`read_league` returns the same :class:`~core.types.League` shape for both.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from core.types import League, Team

TEAMS_FILENAME = "_teams.json"

_TEAM_ID_RE = re.compile(r"[?&]team=(\d+)")
_CREST_ID_RE = re.compile(r"/club_images/(\d+)\.png$")
_SEASON_RE = re.compile(r"\d{4}-\d{4}")


class StoredLeague(TypedDict):
    """On-disk rugby ``league_data/<season>/*.json`` record (team ids in table order)."""

    league_name: str
    league_url: str
    teams: list[int]


class TeamEntry(TypedDict):
    """One team in ``_teams.json``."""

    name: str
    crest_id: NotRequired[int]


def team_id_from_url(url: str | None) -> int | None:
    match = _TEAM_ID_RE.search(url or "")
    return int(match.group(1)) if match else None


def crest_id_from_url(url: str | None) -> int | None:
    match = _CREST_ID_RE.search(url or "")
    return int(match.group(1)) if match else None


def team_url(team_id: int, season: str) -> str:
    return (
        "https://www.englandrugby.com/fixtures-and-results/search-results"
        f"?team={team_id}&season={season}"
    )


def crest_url(crest_id: int) -> str:
    return f"https://images.englandrugby.com/club_images/{crest_id}.png"


def season_dir_for(league_path: Path) -> Path:
    """The ``<season>`` directory containing *league_path* (which may be under ``merit/``)."""
    for parent in league_path.parents:
        if _SEASON_RE.fullmatch(parent.name):
            return parent
    raise ValueError(f"{league_path} is not inside a <season> directory")


@functools.lru_cache(maxsize=64)
def _parse_season_teams(path: Path, _mtime_ns: int, _size: int) -> dict[int, TeamEntry]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return {
        int(team_id): {"name": entry} if isinstance(entry, str) else entry
        for team_id, entry in raw.items()
    }


def load_season_teams(season_dir: Path) -> dict[int, TeamEntry]:
    """Team id -> entry from the season's ``_teams.json`` (empty if there is none)."""
    path = season_dir / TEAMS_FILENAME
    if not path.is_file():
        return {}
    stat = path.stat()
    return dict(_parse_season_teams(path, stat.st_mtime_ns, stat.st_size))


def save_season_teams(season_dir: Path, teams: dict[int, TeamEntry]) -> None:
    """Write ``_teams.json``: sorted by id, one team per line."""
    lines = []
    for team_id, entry in sorted(teams.items()):
        value = entry if "crest_id" in entry else entry["name"]
        lines.append(f'  "{team_id}": {json.dumps(value, ensure_ascii=False)}')
    text = "{\n" + ",\n".join(lines) + "\n}\n" if lines else "{}\n"
    (season_dir / TEAMS_FILENAME).write_text(text, encoding="utf-8", newline="\n")


def stored_team_ids(payload: object) -> list[int]:
    """Team ids in a raw league payload, in table order, for either format."""
    teams = payload.get("teams") if isinstance(payload, dict) else None
    ids: list[int] = []
    for team in teams or []:
        team_id = team if isinstance(team, int) else team_id_from_url(team.get("url"))
        if team_id is not None:
            ids.append(team_id)
    return ids


def read_league(path: Path) -> League:
    """Load a league file with its teams expanded to ``{name, url, image_url}``.

    Raises ``ValueError`` if the file lists an id missing from ``_teams.json``.
    """
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    raw_teams = data.get("teams")
    if not raw_teams:
        return {
            "league_name": data.get("league_name", ""),
            "league_url": data.get("league_url", ""),
            "teams": [],
            "team_count": 0,
        }
    if not isinstance(raw_teams[0], int):
        return {
            "league_name": data.get("league_name", ""),
            "league_url": data.get("league_url", ""),
            "teams": raw_teams,
            "team_count": data.get("team_count", len(raw_teams)),
        }

    season_dir = season_dir_for(path)
    entries = load_season_teams(season_dir)
    missing = [team_id for team_id in raw_teams if team_id not in entries]
    if missing:
        raise ValueError(f"{path}: team ids missing from {TEAMS_FILENAME}: {missing}")

    teams: list[Team] = [
        {
            "name": entries[team_id]["name"],
            "url": team_url(team_id, season_dir.name),
            "image_url": crest_url(entries[team_id].get("crest_id", team_id)),
        }
        for team_id in raw_teams
    ]
    return {
        "league_name": data["league_name"],
        "league_url": data["league_url"],
        "teams": teams,
        "team_count": len(teams),
    }


def dump_league(league_name: str, league_url: str, team_ids: Iterable[int]) -> str:
    """Serialize a league file, with all ids on one line so a reorder is a one-line diff."""
    return (
        "{\n"
        f'  "league_name": {json.dumps(league_name, ensure_ascii=False)},\n'
        f'  "league_url": {json.dumps(league_url, ensure_ascii=False)},\n'
        f'  "teams": {json.dumps(list(team_ids))}\n'
        "}\n"
    )


def write_league(path: Path, league_name: str, league_url: str, team_ids: Iterable[int]) -> None:
    path.write_text(dump_league(league_name, league_url, team_ids), encoding="utf-8", newline="\n")


def save_scraped_league(path: Path, league_name: str, league_url: str, scraped: list[Team]) -> None:
    """Save a freshly scraped table in RFU standings order.

    A team already in ``_teams.json`` keeps its stored name: a mid-season RFU rename
    (e.g. "Harrogate II" -> "Harrogate Georgians") can lose the team its
    ``club_names.json`` mapping and so its map location. When a team reappears in
    this league under a new id, the new id keeps using the old id's crest, since
    re-issued ids usually have none yet.
    """
    season_dir = season_dir_for(path)
    entries = load_season_teams(season_dir)
    team_ids: list[int] = []
    for team in scraped:
        team_id = team_id_from_url(team["url"])
        if team_id is None:
            raise ValueError(f"{league_name}: no RFU team id in {team['url']!r}")
        team_ids.append(team_id)

    replaced: dict[str, Team] = {}
    if path.is_file():
        try:
            previous = read_league(path)["teams"]
        except (json.JSONDecodeError, OSError):
            previous = []
        replaced = {
            old["name"].casefold(): old
            for old in previous
            if team_id_from_url(old["url"]) not in team_ids
        }

    changed = False
    for team_id, team in zip(team_ids, scraped, strict=True):
        known = entries.get(team_id)
        if known:
            if known["name"] != team["name"]:
                print(
                    f"  RFU now lists {known['name']!r} as {team['name']!r}; "
                    "keeping the existing name"
                )
            continue
        old = replaced.get(team["name"].casefold())
        entry: TeamEntry = {"name": old["name"] if old else team["name"]}
        crest_id = crest_id_from_url(old["image_url"] if old else team["image_url"])
        if crest_id is not None and crest_id != team_id:
            entry["crest_id"] = crest_id
        entries[team_id] = entry
        changed = True

    # Names first, so an interrupted scrape never leaves a league with unknown ids.
    if changed:
        save_season_teams(season_dir, entries)
    write_league(path, league_name, league_url, team_ids)
