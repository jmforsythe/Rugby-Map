"""Convert one season of ``league_data/`` to id lists plus ``_teams.json``.

Usage::

    python -m scripts.maintenance.migrate_league_data_to_ids --season 2026-2027

Everything is checked in memory before any file is written, then re-read afterwards
to confirm that names, order, team ids and crests are unchanged. Team URLs are
standardized to ``?team=<id>&season=<season>``. Already-migrated files are left alone.
See :mod:`rugby.league_data` for the format.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.types import League  # noqa: E402
from rugby import DATA_DIR  # noqa: E402
from rugby.league_data import (  # noqa: E402
    TeamEntry,
    crest_id_from_url,
    crest_url,
    load_season_teams,
    read_league,
    save_season_teams,
    team_id_from_url,
    write_league,
)

_LEAGUE_KEYS = {"league_name", "league_url", "teams", "team_count"}
_TEAM_KEYS = {"name", "url", "image_url"}


def _comparable(league: League) -> tuple:
    return (
        league["league_name"],
        league["league_url"],
        [(t["name"], team_id_from_url(t["url"]), t["image_url"]) for t in league["teams"]],
    )


def migrate_season(season_dir: Path) -> tuple[int, int]:
    """Migrate every league file in *season_dir*; returns ``(files, teams)``."""
    entries = load_season_teams(season_dir)
    pending: dict[Path, League] = {}
    for path in sorted(p for p in season_dir.rglob("*.json") if not p.name.startswith("_")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw["teams"] and isinstance(raw["teams"][0], int):
            continue
        if extra := set(raw) - _LEAGUE_KEYS:
            raise ValueError(f"{path}: unexpected keys {sorted(extra)}")
        for team in raw["teams"]:
            if extra := set(team) - _TEAM_KEYS:
                raise ValueError(f"{path}: unexpected team keys {sorted(extra)}")
            team_id = team_id_from_url(team["url"])
            if team_id is None:
                raise ValueError(f"{path}: no team id in {team['url']!r}")
            crest_id = crest_id_from_url(team["image_url"])
            if crest_id is None or team["image_url"] != crest_url(crest_id):
                raise ValueError(f"{path}: unexpected crest {team['image_url']!r}")
            entry: TeamEntry = {"name": team["name"]}
            if crest_id != team_id:
                entry["crest_id"] = crest_id
            if entries.setdefault(team_id, entry) != entry:
                raise ValueError(f"{path}: team {team_id} is {entry} but also {entries[team_id]}")
        pending[path] = raw

    if not pending:
        return 0, len(entries)
    save_season_teams(season_dir, entries)
    for path, league in pending.items():
        ids = [team_id_from_url(t["url"]) for t in league["teams"]]
        write_league(
            path, league["league_name"], league["league_url"], [i for i in ids if i is not None]
        )
    for path, league in pending.items():
        if _comparable(read_league(path)) != _comparable(league):
            raise RuntimeError(f"{path}: contents changed during migration")
    return len(pending), len(entries)


def main() -> None:
    # Restricted to existing directory names, so the argument can't form an arbitrary path.
    seasons = sorted(d.name for d in (DATA_DIR / "league_data").iterdir() if d.is_dir())
    parser = argparse.ArgumentParser(description="Migrate league_data season(s) to id lists.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--season", choices=seasons, metavar="YYYY-YYYY")
    group.add_argument("--all", action="store_true", help="Migrate every season under league_data/")
    args = parser.parse_args()
    targets = seasons if args.all else [args.season]
    total_files = 0
    for season in targets:
        files, teams = migrate_season(DATA_DIR / "league_data" / season)
        total_files += files
        print(f"{season}: migrated {files} league files; {teams} teams in _teams.json")
    if args.all:
        print(f"Total: migrated {total_files} league files across {len(targets)} seasons")


if __name__ == "__main__":
    main()
