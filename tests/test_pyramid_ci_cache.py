"""Tests for the SVG-keyed pyramid raster CI cache."""

from __future__ import annotations

from pathlib import Path

from rugby import pyramid_ci_cache as cache


def _cache(tmp_path: Path, *, salt: str = "code-v1", offline: bool = False):
    return cache.PyramidRasterCache(tmp_path / "rasters", salt=salt, offline=offline)


def test_key_depends_on_svg_variant_and_salt(tmp_path: Path) -> None:
    c = _cache(tmp_path)
    base = c.key("<svg>a</svg>", "full scale=2.0")
    assert base == c.key("<svg>a</svg>", "full scale=2.0")
    assert base != c.key("<svg>b</svg>", "full scale=2.0")
    assert base != c.key("<svg>a</svg>", "full scale=1.0")
    assert base != _cache(tmp_path, salt="code-v2").key("<svg>a</svg>", "full scale=2.0")


def test_store_then_restore_round_trip(tmp_path: Path) -> None:
    c = _cache(tmp_path)
    full, preview = tmp_path / "out" / "pyramid.png", tmp_path / "out" / "pyramid.preview.png"
    full.parent.mkdir()
    full.write_bytes(b"full")
    preview.write_bytes(b"preview")
    outputs = {cache.RASTER_FULL: full, cache.RASTER_PREVIEW: preview}
    key = c.key("<svg/>", "full")

    assert not c.restore(key, outputs)
    c.store(key, outputs)
    full.unlink()
    preview.unlink()

    assert c.restore(key, outputs)
    assert full.read_bytes() == b"full"
    assert preview.read_bytes() == b"preview"


def test_store_skips_incomplete_outputs(tmp_path: Path) -> None:
    c = _cache(tmp_path)
    full = tmp_path / "pyramid.png"
    full.write_bytes(b"full")
    outputs = {cache.RASTER_FULL: full, cache.RASTER_PREVIEW: tmp_path / "missing.png"}
    c.store("k", outputs)
    assert not (c.root / "k").exists()


def test_prune_keeps_only_entries_used_this_run(tmp_path: Path) -> None:
    c = _cache(tmp_path)
    png = tmp_path / "p.png"
    png.write_bytes(b"x")
    c.store("old", {cache.RASTER_PREVIEW: png})
    c.store("new", {cache.RASTER_PREVIEW: png})
    cache.prune(c.root)
    assert (c.root / cache.MANIFEST_FILE).read_text(encoding="utf-8") == "new\nold\n"

    # Next run only touches "new".
    assert c.restore("new", {cache.RASTER_PREVIEW: tmp_path / "again.png"})
    c.record_miss(tmp_path / "changed.svg")
    assert cache.prune(c.root) == 1
    assert not (c.root / "old").exists()
    assert (c.root / cache.MANIFEST_FILE).read_text(encoding="utf-8") == "new\n"
    assert not (c.root / cache.USED_FILE).exists()
    assert not (c.root / cache.MISSES_FILE).exists()
