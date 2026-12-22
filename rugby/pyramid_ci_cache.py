"""Content-addressed CI cache for pyramid PNG rasters, keyed by the SVG they were taken from.

Chromium's PNGs differ by a few anti-aliased pixels between runs, so rasters are keyed by
the SVG bytes, raster settings and rasterising code instead. Crests are referenced by URL,
so a crest redrawn at the same URL isn't noticed until something else in the diagram
changes. ``prune`` drops entries the run didn't use and writes ``manifest.txt`` for the
Actions cache key.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import shutil
import sys
from pathlib import Path

from core.config import REPO_ROOT, setup_logging

logger = logging.getLogger(__name__)

RASTER_FULL = "full.png"
RASTER_PREVIEW = "preview.png"

USED_FILE = "used.txt"
MISSES_FILE = "misses.txt"
MANIFEST_FILE = "manifest.txt"

_KEY_LEN = 40


class PyramidRasterCache:
    """PNG rasters for SVGs already rendered, under ``<root>/<key>/{full,preview}.png``.

    ``salt`` should change whenever the rasterising code does. With ``offline`` set, a
    miss is recorded in ``misses.txt`` instead of being rasterised.
    """

    def __init__(self, root: Path, *, salt: str, offline: bool = False) -> None:
        self.root = root
        self.salt = salt
        self.offline = offline

    def key(self, svg: str, variant: str) -> str:
        h = hashlib.sha256()
        for part in (self.salt, variant, svg):
            h.update(part.encode("utf-8"))
            h.update(b"\0")
        return h.hexdigest()[:_KEY_LEN]

    def _record(self, filename: str, line: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / filename).open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def restore(self, key: str, outputs: dict[str, Path]) -> bool:
        """Copy cached rasters to ``outputs`` (cache filename → destination) if all exist."""
        entry = self.root / key
        if not all((entry / name).is_file() for name in outputs):
            return False
        for name, dest in outputs.items():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(entry / name, dest)
        self._record(USED_FILE, key)
        return True

    def store(self, key: str, outputs: dict[str, Path]) -> None:
        """Save freshly written rasters; skipped when any of them is missing."""
        if not all(path.is_file() for path in outputs.values()):
            return
        entry = self.root / key
        staging = self.root / f"{key}.tmp"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        for name, src in outputs.items():
            shutil.copyfile(src, staging / name)
        shutil.rmtree(entry, ignore_errors=True)
        staging.rename(entry)
        self._record(USED_FILE, key)

    def record_miss(self, svg_path: Path) -> None:
        self._record(MISSES_FILE, svg_path.name)


def prune(root: Path) -> int:
    """Keep only entries used since the last prune; write ``manifest.txt``. Returns kept count."""
    used_file = root / USED_FILE
    used = set(used_file.read_text(encoding="utf-8").split()) if used_file.is_file() else set()
    kept: list[str] = []
    removed = 0
    if root.is_dir():
        for entry in root.iterdir():
            if not entry.is_dir():
                continue
            if entry.name in used:
                kept.append(entry.name)
            else:
                shutil.rmtree(entry)
                removed += 1
    root.mkdir(parents=True, exist_ok=True)
    (root / MANIFEST_FILE).write_text("".join(f"{k}\n" for k in sorted(kept)), encoding="utf-8")
    used_file.unlink(missing_ok=True)
    (root / MISSES_FILE).unlink(missing_ok=True)
    logger.info("Pyramid raster cache %s: kept %d, removed %d", root, len(kept), removed)
    return len(kept)


def repo_dir(value: str) -> Path:
    """A directory inside the repo (keeps CLI-supplied paths from escaping it)."""
    path = (REPO_ROOT / value).resolve()
    if not path.is_relative_to(REPO_ROOT.resolve()):
        raise argparse.ArgumentTypeError(f"{value!r} must be inside the repository")
    return path


def _cli() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(description="Pyramid raster CI cache helpers")
    sub = parser.add_subparsers(dest="command", required=True)
    prune_p = sub.add_parser("prune", help="Drop entries unused this run and write manifest.txt")
    prune_p.add_argument("cache_dir", type=repo_dir)
    args = parser.parse_args()
    if args.command == "prune":
        prune(args.cache_dir)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(_cli())
