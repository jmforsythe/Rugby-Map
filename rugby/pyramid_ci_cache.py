"""Per-season CI cache for pyramid SVG/PNG raster outputs.

Rebuild when league_data, any season's tier_mappings (cross-season parent links are
merged in), club coordinates, or :mod:`rugby.pyramid_image` and its helpers change.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import shutil
import sys
from pathlib import Path

from core.config import DIST_DIR, REPO_ROOT, setup_logging

logger = logging.getLogger(__name__)

PYRAMID_RASTER_CACHE_ROOT = REPO_ROOT / "_pyramid_raster_cache"

_PYRAMID_CODE_RELPATHS: tuple[str, ...] = (
    "rugby/pyramid_image.py",
    "rugby/tiers.py",
    "rugby/clubs.py",
    "rugby/addresses.py",
    "rugby/distance_lookup.py",
    "core/slugs.py",
)

# Tier-7 sibling ordering uses league centroids built from these.
_CLUB_DATA_RELPATHS: tuple[str, ...] = (
    "data/rugby/club_names.json",
    "data/rugby/club_addresses.json",
    "data/rugby/club_geocodes.json",
)


def pyramid_code_paths() -> tuple[Path, ...]:
    """Source files whose contents invalidate the cache.

    Resolved on each call so a patched ``REPO_ROOT`` is honoured.
    """
    return tuple(REPO_ROOT / rel for rel in _PYRAMID_CODE_RELPATHS)


_PYRAMID_GLOB_PATTERNS: tuple[str, ...] = (
    "pyramid*.svg",
    "pyramid*.png",
    "pyramid*.preview.png",
)


def _hash_file(hasher: hashlib._Hash, path: Path) -> None:
    hasher.update(path.relative_to(REPO_ROOT).as_posix().encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(path.read_bytes())


def pyramid_raster_inputs_digest(season: str) -> str:
    """Stable digest of inputs that affect pyramid diagrams for ``season``."""
    hasher = hashlib.sha256()
    for code_path in pyramid_code_paths():
        if code_path.is_file():
            _hash_file(hasher, code_path)
    for rel in _CLUB_DATA_RELPATHS:
        if (REPO_ROOT / rel).is_file():
            _hash_file(hasher, REPO_ROOT / rel)
    league_data = REPO_ROOT / "data" / "rugby" / "league_data" / season
    if league_data.is_dir():
        for fp in sorted(league_data.rglob("*")):
            if fp.is_file():
                _hash_file(hasher, fp)
    tier_mappings = REPO_ROOT / "data" / "rugby" / "tier_mappings"
    if tier_mappings.is_dir():
        for fp in sorted(tier_mappings.glob("*.json")):
            _hash_file(hasher, fp)
    return hasher.hexdigest()[:32]


def pyramid_raster_cache_slot(season: str) -> Path:
    """Directory used with ``actions/cache`` path ``_pyramid_raster_cache/<season>``."""
    return PYRAMID_RASTER_CACHE_ROOT / season


def list_pyramid_artifacts(season_dir: Path) -> list[Path]:
    if not season_dir.is_dir():
        return []
    found: list[Path] = []
    for pattern in _PYRAMID_GLOB_PATTERNS:
        found.extend(season_dir.glob(pattern))
    return sorted({p.resolve() for p in found})


def _season_dist_dir(season: str) -> Path:
    return DIST_DIR / season


def cache_manifest_path(slot: Path) -> Path:
    return slot / ".manifest_digest"


def cache_is_valid(season: str, *, digest: str | None = None) -> bool:
    """True when the cache slot holds artifacts for the current inputs digest."""
    slot = pyramid_raster_cache_slot(season)
    digest = digest if digest is not None else pyramid_raster_inputs_digest(season)
    manifest = cache_manifest_path(slot)
    if not manifest.is_file() or manifest.read_text(encoding="utf-8").strip() != digest:
        return False
    cached = list_pyramid_artifacts(slot)
    if len(cached) < 2:
        return False
    names = {p.name for p in cached}
    if "pyramid.svg" not in names:
        return False
    if not any(n.endswith(".preview.png") for n in names):
        return False
    return True


def save_pyramid_raster_cache(season: str, *, digest: str | None = None) -> int:
    """Copy ``dist/<season>/pyramid*`` into the cache slot for Actions to persist.

    Accepts a precomputed ``digest`` (see :func:`restore_pyramid_raster_cache`)
    so the manifest written here can't drift from the key ``actions/cache`` saved
    the slot under.
    """
    digest = digest if digest is not None else pyramid_raster_inputs_digest(season)
    src = _season_dist_dir(season)
    artifacts = list_pyramid_artifacts(src)
    if not artifacts:
        logger.error("No pyramid artifacts under %s", src)
        return 1
    slot = pyramid_raster_cache_slot(season)
    if slot.exists():
        shutil.rmtree(slot)
    slot.mkdir(parents=True, exist_ok=True)
    for path in artifacts:
        dest = slot / path.name
        shutil.copy2(path, dest)
    cache_manifest_path(slot).write_text(digest + "\n", encoding="utf-8")
    logger.info(
        "Saved %d pyramid artifact(s) for %s (digest %s) → %s",
        len(artifacts),
        season,
        digest,
        slot,
    )
    return 0


def restore_pyramid_raster_cache(season: str, *, digest: str | None = None) -> int:
    """Restore cached pyramid artifacts into ``dist/<season>/`` when valid.

    Accepts a precomputed ``digest`` so callers that already paid for the hash
    (e.g. the CI cache-key step) don't pay for it twice in the same job --
    recomputing independently opened a window where the two computations could
    disagree and silently fall back to a full, ~1hr rebuild on an exact cache hit.
    """
    digest = digest if digest is not None else pyramid_raster_inputs_digest(season)
    if not cache_is_valid(season, digest=digest):
        logger.info("Pyramid raster cache miss for %s (digest %s)", season, digest)
        return 1
    slot = pyramid_raster_cache_slot(season)
    dest = _season_dist_dir(season)
    dest.mkdir(parents=True, exist_ok=True)
    restored = 0
    for path in list_pyramid_artifacts(slot):
        shutil.copy2(path, dest / path.name)
        restored += 1
    logger.info("Restored %d pyramid artifact(s) for %s from cache", restored, season)
    return 0


def _cli() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description="Pyramid raster CI cache helpers")
    sub = parser.add_subparsers(dest="command", required=True)

    key_p = sub.add_parser("digest", help="Print inputs digest for a season")
    key_p.add_argument("season")

    save_p = sub.add_parser("save", help="Save dist pyramid outputs to cache slot")
    save_p.add_argument("season")
    save_p.add_argument("--digest", help="Reuse a previously computed digest instead of rehashing")

    restore_p = sub.add_parser("restore", help="Restore cache into dist/<season>/")
    restore_p.add_argument("season")
    restore_p.add_argument(
        "--digest", help="Reuse a previously computed digest instead of rehashing"
    )

    check_p = sub.add_parser("check", help="Exit 0 if cache slot is valid")
    check_p.add_argument("season")
    check_p.add_argument("--digest", help="Reuse a previously computed digest instead of rehashing")

    args = parser.parse_args()
    season: str = args.season
    if args.command == "digest":
        print(pyramid_raster_inputs_digest(season))
        return 0
    if args.command == "save":
        return save_pyramid_raster_cache(season, digest=args.digest)
    if args.command == "restore":
        return 0 if restore_pyramid_raster_cache(season, digest=args.digest) == 0 else 1
    if args.command == "check":
        return 0 if cache_is_valid(season, digest=args.digest) else 1
    return 1


if __name__ == "__main__":
    sys.exit(_cli())
