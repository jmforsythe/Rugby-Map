"""Per-season CI cache for the pages ``rugby.maps`` and ``rugby.match_day`` write.

``scripts/ci/ci_rugby_season.sh`` restores a finished season's last output when
:func:`season_maps_digest` is unchanged. The digest covers the repo modules those stages
import, package versions, baked-in env vars, ``dist/`` and ``dist/shared/`` (extracted by
the prepare job), the season's data including ``distance_cache/<season>.json`` (so
``rugby.distances`` must run first), and team page links.

Seasons that aren't over get no digest and are always rebuilt: the match-day page reads
today's date until the season ends.

Usage::

    python -m rugby.season_ci_cache digest 2013-2014
    python -m rugby.season_ci_cache save 2013-2014 --digest <digest>
    python -m rugby.season_ci_cache restore 2013-2014 --digest <digest>
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import logging
import os
import re
import shutil
import sys
from collections.abc import Iterable
from datetime import date
from importlib import metadata
from pathlib import Path

from core.config import DIST_DIR, REPO_ROOT, setup_logging
from rugby import DATA_DIR
from rugby.league_data import stored_team_ids

logger = logging.getLogger(__name__)

SEASON_MAPS_CACHE_ROOT = REPO_ROOT / "_season_maps_cache"

# Bump to invalidate every cached season, e.g. when the CI commands for these stages change.
CACHE_VERSION = "1"

_ENTRY_MODULES = ("rugby.maps", "rugby.match_day")
# Read at runtime rather than imported: boundary GeoJSON is fetched by core.boundaries in
# the prepare job, and vendor JS/CSS by this script.
_EXTRA_INPUTS = ("core/boundaries.py", "scripts/fetch_vendor_assets.py", "requirements.txt")
_ENV_VARS = ("GA_TRACKING_ID", "CARTO_API_KEY", "CARTO_MAPS_API_KEY")

_SEASON_RE = re.compile(r"^(\d{4})-(\d{4})$")
_TEAM_ID_RES = (re.compile(rb"[?&]team=(\d+)"), re.compile(rb'_team_id"\s*:\s*(\d+)'))
# Written into dist/<season>/ by other CI stages; never part of a cached snapshot.
_FOREIGN_TOP_LEVEL = re.compile(r"^pyramid.*\.(svg|png)$")
_FOREIGN_ANYWHERE = frozenset({"og.jpg", "og-portrait.jpg"})
_MANIFEST = "digest.txt"


def season_is_over(season: str, *, today: date | None = None) -> bool:
    """True once the nominal Sep–Aug season bracket for ``YYYY-YYYY`` has ended."""
    m = _SEASON_RE.fullmatch(season)
    if not m:
        raise ValueError(f"season must be YYYY-YYYY, got {season!r}")
    return (today or date.today()) > date(int(m.group(2)), 8, 31)


def _module_file(name: str) -> Path | None:
    parts = name.split(".")
    if not (REPO_ROOT / parts[0] / "__init__.py").is_file():
        return None
    base = REPO_ROOT.joinpath(*parts)
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    return None


def _imported_names(module: str, path: Path) -> Iterable[str]:
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                anchor = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*anchor, node.module] if node.module else anchor)
            else:
                base = node.module or ""
            yield base
            yield from (f"{base}.{alias.name}" for alias in node.names)
        elif (
            isinstance(node, ast.Call)
            and getattr(node.func, "attr", getattr(node.func, "id", None)) == "import_module"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            yield node.args[0].value


def code_closure(entry_modules: Iterable[str]) -> list[Path]:
    """Repo source files reachable through imports (including function-level ones)."""
    seen: dict[str, Path] = {}
    todo = list(entry_modules)
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        path = _module_file(name)
        if path is None:
            continue
        seen[name] = path
        if "." in name:
            todo.append(name.rpartition(".")[0])
        todo.extend(_imported_names(name, path))
    return sorted(set(seen.values()), key=Path.as_posix)


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _files_under(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted((p for p in directory.rglob("*") if p.is_file()), key=Path.as_posix)


def _season_team_page_links(season: str) -> dict[int, str]:
    from rugby.team_pages import build_team_info_page_filenames

    ids: set[int] = set()
    for sub in ("league_data", "fixture_data"):
        for path in _files_under(DATA_DIR / sub / season):
            raw = path.read_bytes()
            for pattern in _TEAM_ID_RES:
                ids.update(int(m) for m in pattern.findall(raw))
            if sub == "league_data" and not path.name.startswith("_"):
                ids.update(stored_team_ids(json.loads(raw)))
    pages = build_team_info_page_filenames()
    return {team_id: pages[team_id] for team_id in sorted(ids) if team_id in pages}


def season_maps_digest(season: str) -> str | None:
    """Digest of everything the season's map pages depend on, or None while it's live."""
    if not season_is_over(season):
        return None
    distance_cache = DATA_DIR / "distance_cache" / f"{season}.json"
    if not distance_cache.is_file():
        raise FileNotFoundError(f"{_rel(distance_cache)} missing; run rugby.distances first")

    h = hashlib.sha256(f"season-maps:{CACHE_VERSION}:{season}".encode())

    def add(label: str, data: bytes) -> None:
        h.update(label.encode("utf-8"))
        h.update(b"\0")
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)

    inputs = [*code_closure(_ENTRY_MODULES), *(REPO_ROOT / rel for rel in _EXTRA_INPUTS)]
    inputs += sorted((p for p in DIST_DIR.glob("*") if p.is_file()), key=Path.as_posix)
    inputs += _files_under(DIST_DIR / "fonts")
    inputs += _files_under(DIST_DIR / "shared")
    inputs += sorted(DATA_DIR.glob("*.json"), key=Path.as_posix)
    inputs += _files_under(DATA_DIR / "league_data" / season)
    inputs += _files_under(DATA_DIR / "fixture_data" / season)
    inputs.append(distance_cache)
    for path in inputs:
        if path.is_file():
            add(_rel(path), path.read_bytes())

    packages = sorted(
        f"{dist.metadata['Name']}=={dist.version}".lower() for dist in metadata.distributions()
    )
    add("packages", "\n".join(packages).encode())
    for var in _ENV_VARS:
        add(f"env:{var}", os.environ.get(var, "").encode())
    add("team-pages", json.dumps(_season_team_page_links(season), sort_keys=True).encode())
    return h.hexdigest()[:32]


def _slot(season: str) -> Path:
    return SEASON_MAPS_CACHE_ROOT / season


def _snapshot_files(season_dir: Path) -> list[Path]:
    return [
        p
        for p in _files_under(season_dir)
        if p.name not in _FOREIGN_ANYWHERE
        and not (p.parent == season_dir and _FOREIGN_TOP_LEVEL.match(p.name))
    ]


def save(season: str, digest: str) -> int:
    """Snapshot ``dist/<season>/`` map pages (no pyramid rasters or share images)."""
    season_dir = DIST_DIR / season
    files = _snapshot_files(season_dir)
    if not files:
        logger.error("Nothing to cache under %s", season_dir)
        return 1
    slot = _slot(season)
    shutil.rmtree(slot, ignore_errors=True)
    for src in files:
        dest = slot / "files" / src.relative_to(season_dir)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
    (slot / _MANIFEST).write_text(digest + "\n", encoding="utf-8")
    logger.info("Cached %d map page file(s) for %s (digest %s)", len(files), season, digest)
    return 0


def restore(season: str, digest: str) -> int:
    """Copy cached map pages into ``dist/<season>/``; non-zero when there's no match."""
    slot = _slot(season)
    manifest = slot / _MANIFEST
    if not manifest.is_file() or manifest.read_text(encoding="utf-8").strip() != digest:
        logger.info("No cached map pages for %s (digest %s)", season, digest)
        return 1
    season_dir = DIST_DIR / season
    files = _files_under(slot / "files")
    for src in files:
        dest = season_dir / src.relative_to(slot / "files")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
    logger.info("Restored %d map page file(s) for %s from cache", len(files), season)
    return 0


def _validate_season(value: str) -> str:
    if not _SEASON_RE.fullmatch(value):
        raise argparse.ArgumentTypeError(f"season must be YYYY-YYYY, got {value!r}")
    return value


def _validate_digest(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        raise argparse.ArgumentTypeError(f"digest must be 32 hex characters, got {value!r}")
    return value


def _cli() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description="Season map page CI cache helpers")
    sub = parser.add_subparsers(dest="command", required=True)
    digest_p = sub.add_parser("digest", help="Print the digest (empty for live seasons)")
    digest_p.add_argument("season", type=_validate_season)
    for name in ("save", "restore"):
        p = sub.add_parser(name)
        p.add_argument("season", type=_validate_season)
        p.add_argument("--digest", type=_validate_digest, required=True)
    args = parser.parse_args()
    if args.command == "digest":
        print(season_maps_digest(args.season) or "")
        return 0
    if args.command == "save":
        return save(args.season, args.digest)
    return restore(args.season, args.digest)


if __name__ == "__main__":
    sys.exit(_cli())
