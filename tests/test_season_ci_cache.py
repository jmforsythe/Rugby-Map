"""Tests for the per-season map page CI cache."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from core.config import REPO_ROOT
from rugby import season_ci_cache as cache


def test_season_is_over_after_august_of_its_second_year() -> None:
    assert cache.season_is_over("2025-2026", today=date(2026, 9, 1))
    assert not cache.season_is_over("2025-2026", today=date(2026, 8, 31))
    assert not cache.season_is_over("2026-2027", today=date(2026, 12, 22))


def test_live_season_has_no_digest() -> None:
    assert cache.season_maps_digest("2098-2099") is None


def test_code_closure_follows_map_imports_only() -> None:
    rels = {p.relative_to(REPO_ROOT).as_posix() for p in cache.code_closure(cache._ENTRY_MODULES)}
    assert {
        "rugby/maps.py",
        "rugby/match_day.py",
        "core/map_builder.py",
        "rugby/team_pages.py",
    } <= rels
    assert "rugby/pyramid_image.py" not in rels
    assert not any(r.startswith(("rugby/analysis/", "rugby/social/")) for r in rels)


def test_code_closure_resolves_relative_and_function_level_imports(
    tmp_path: Path, monkeypatch
) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text(
        "from . import b\n\ndef f():\n    from .c import x\n    return x\n", encoding="utf-8"
    )
    for name in ("b", "c", "unused"):
        (pkg / f"{name}.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(cache, "REPO_ROOT", tmp_path)

    names = {p.name for p in cache.code_closure(["pkg.a"])}
    assert names == {"__init__.py", "a.py", "b.py", "c.py"}


def _data_tree(tmp_path: Path, monkeypatch) -> Path:
    data = tmp_path / "data" / "rugby"
    for season in ("2013-2014", "2014-2015"):
        (data / "league_data" / season).mkdir(parents=True)
        (data / "league_data" / season / "National_1.json").write_text("{}", encoding="utf-8")
    (data / "distance_cache").mkdir()
    (data / "distance_cache" / "2013-2014.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cache, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(cache, "DATA_DIR", data)
    monkeypatch.setattr(cache, "DIST_DIR", tmp_path / "dist")
    monkeypatch.setattr(cache, "code_closure", lambda modules: [])
    monkeypatch.setattr(cache, "_season_team_page_links", lambda season: {})
    return data


def test_digest_tracks_own_season_data_only(tmp_path: Path, monkeypatch) -> None:
    data = _data_tree(tmp_path, monkeypatch)
    d1 = cache.season_maps_digest("2013-2014")
    assert d1 is not None and d1 == cache.season_maps_digest("2013-2014")

    (data / "league_data" / "2014-2015" / "National_1.json").write_text("[1]", encoding="utf-8")
    assert cache.season_maps_digest("2013-2014") == d1

    (data / "league_data" / "2013-2014" / "National_1.json").write_text("[1]", encoding="utf-8")
    d2 = cache.season_maps_digest("2013-2014")
    assert d2 != d1

    (data / "distance_cache" / "2013-2014.json").write_text("[2]", encoding="utf-8")
    assert cache.season_maps_digest("2013-2014") != d2


def test_digest_tracks_team_page_links_and_env(tmp_path: Path, monkeypatch) -> None:
    _data_tree(tmp_path, monkeypatch)
    d1 = cache.season_maps_digest("2013-2014")
    monkeypatch.setattr(cache, "_season_team_page_links", lambda season: {1: "a/"})
    d2 = cache.season_maps_digest("2013-2014")
    monkeypatch.setenv("GA_TRACKING_ID", "G-OTHER")
    d3 = cache.season_maps_digest("2013-2014")
    assert len({d1, d2, d3}) == 3


def test_save_restore_skips_pyramids_and_share_images(tmp_path: Path, monkeypatch) -> None:
    dist = tmp_path / "dist"
    monkeypatch.setattr(cache, "DIST_DIR", dist)
    monkeypatch.setattr(cache, "SEASON_MAPS_CACHE_ROOT", tmp_path / "_season_maps_cache")
    season_dir = dist / "2013-2014"
    (season_dir / "Counties_1").mkdir(parents=True)
    (season_dir / "Counties_1" / "index.html").write_text("map", encoding="utf-8")
    (season_dir / "Counties_1" / "og.jpg").write_bytes(b"jpeg")
    (season_dir / "pyramid.svg").write_text("<svg/>", encoding="utf-8")
    (season_dir / "pyramid-merit-surrey.preview.png").write_bytes(b"png")
    (season_dir / "fixtures" / "data").mkdir(parents=True)
    (season_dir / "fixtures" / "data" / "2013-12-07.json").write_text("{}", encoding="utf-8")
    digest = "a" * 32

    assert cache.save("2013-2014", digest) == 0
    for p in sorted(season_dir.rglob("*"), reverse=True):
        p.unlink() if p.is_file() else p.rmdir()

    assert cache.restore("2013-2014", "b" * 32) == 1
    assert cache.restore("2013-2014", digest) == 0
    restored = {p.relative_to(season_dir).as_posix() for p in season_dir.rglob("*") if p.is_file()}
    assert restored == {"Counties_1/index.html", "fixtures/data/2013-12-07.json"}
